"""
CDC Chain Manager
Connects multiple CDC sources → targets in a directed pipeline.

Examples:
  Oracle  → PostgreSQL   (live replication)
  MySQL   → Snowflake    (warehouse sync)
  Oracle  → PG → Kafka   (fan-out)

Each link in the chain:
  - Reads CDCEvents from a source reader (LogMiner / Binlog)
  - Optionally transforms events (column mapping, filter)
  - Applies events to a target connector (INSERT/UPDATE/DELETE)

Usage::

    chain = CDCChain("oracle_to_pg")
    chain.add_link(
        source=LogMinerReader(oracle_cfg, tables=["HR.EMPLOYEES"]),
        target=PostgresApplier(pg_cfg),
        table_map={"HR.EMPLOYEES": "public.employees"},
    )
    chain.start()    # runs in background threads
    chain.join()
"""
from __future__ import annotations

import queue
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from loguru import logger

from .logminer import CDCEvent, CDCOperation

import re as _re

#: Temporal text exactly as PostgreSQL itself prints it.
_PG_NATIVE_TEMPORAL = _re.compile(
    r"^(?:\d{4,}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:[+-]\d{2}(?::?\d{2}){0,2})?"
    r"(?: BC)?|\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[+-]\d{2}(?::?\d{2})?)?|-?infinity)$")


# ── Applier base ──────────────────────────────────────────────────────────────

class BaseApplier:
    """Apply CDC events to a target database."""

    def apply(self, event: CDCEvent, target_table: str) -> bool:
        raise NotImplementedError

    def begin(self):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass


class PostgresApplier(BaseApplier):
    """Apply CDC events to PostgreSQL.

    Row changes are buffered per source transaction and sent at its commit:
    consecutive statements with the same SQL text go as one pipelined
    executemany (one network round trip per run instead of per row), in the
    original order, inside the same target transaction as the checkpoint.
    If a batch fails, the transaction is replayed row by row under savepoints
    so only the failing rows are lost — each reported through ``on_error``.
    """

    # Resume checkpoint: one row per link, holding the commit SCN of the last
    # FULLY-applied source transaction. Written inside the same target
    # transaction as that transaction's data (see _commit_txn) so the data and
    # the resume point are durable together — never one without the other.
    # restart_scn: where the reader must resume MINING so that transactions
    # still open at the checkpoint are seen from their first change (see
    # CDCEvent.restart_scn). Resuming from commit_scn alone dropped them.
    _CHECKPOINT_DDL = """
        CREATE TABLE IF NOT EXISTS _cdc_checkpoint (
            link_name  text PRIMARY KEY,
            commit_scn numeric NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now()
        );
        ALTER TABLE _cdc_checkpoint ADD COLUMN IF NOT EXISTS restart_scn numeric
    """

    def __init__(self, config: dict, batch_size: int = 10000,
                 link_name: str = "", defer_constraints: bool = True,
                 checkpoint: bool = True):
        self.config = config
        # NORMAL commits happen on the SOURCE transaction boundary (COMMIT event
        # / XID change) in apply() — NOT on a fixed row count. `batch_size` is
        # only a safety valve: a single source transaction larger than this is
        # flushed early to bound target WAL/lock footprint, at the cost of
        # splitting that one transaction's atomicity (logged when it happens).
        self.batch_size = batch_size
        self.link_name = link_name
        self.defer_constraints = defer_constraints
        self.checkpoint = checkpoint
        self._conn = None
        self._pending = 0
        self._cur_xid = None
        self._cur_commit_scn = 0
        self._cur_restart_scn = 0
        self._txn_open = False        # SET CONSTRAINTS issued for the open txn?
        self._pk_cache: dict[str, list[str]] = {}
        self._col_cache: dict[str, dict] = {}   # table -> {UPPER(col): actual_col}
        self._type_cache: dict[str, dict] = {}  # table -> {UPPER(col): pg type}
        self._schema_ready = False
        self.metrics = None                     # optional CDCMetrics (set by the chain)
        # Statements of the open source transaction not yet sent to the
        # target: [(sql, params, event, target_table)], flushed by _flush.
        self._stmts: list = []
        # on_error(event, exc): a buffered row failed when its transaction was
        # flushed (set by the chain to count and queue the error).
        self.on_error: Optional[Callable] = None

    def _get_conn(self):
        if self._conn is None:
            import psycopg
            self._conn = psycopg.connect(
                host=self.config.get("host", "localhost"),
                port=self.config.get("port", 5432),
                dbname=self.config.get("database", ""),
                user=self.config.get("user", self.config.get("username", "")),
                password=self.config.get("password", ""),
                autocommit=False,
            )
            if self.checkpoint and not self._schema_ready:
                c = self._conn.cursor()
                c.execute(self._CHECKPOINT_DDL)
                self._conn.commit()
                self._schema_ready = True
        return self._conn

    # ── Checkpoint ────────────────────────────────────────────────────────────

    @staticmethod
    def _checkpoint_upsert_sql() -> str:
        return (
            "INSERT INTO _cdc_checkpoint (link_name, commit_scn, restart_scn, updated_at) "
            "VALUES (%s, %s, %s, now()) "
            "ON CONFLICT (link_name) DO UPDATE SET "
            "commit_scn = EXCLUDED.commit_scn, restart_scn = EXCLUDED.restart_scn, "
            "updated_at = now()"
        )

    def read_restart_scn(self) -> Optional[int]:
        """SCN to resume mining from (with read_checkpoint's commit SCN), or
        None when the checkpoint predates restart points."""
        if not (self.checkpoint and self.link_name):
            return None
        try:
            conn = self._get_conn()
            cur = conn.cursor()
            cur.execute("SELECT restart_scn FROM _cdc_checkpoint WHERE link_name = %s",
                        [self.link_name])
            row = cur.fetchone()
            conn.commit()
            return int(row[0]) if row and row[0] is not None else None
        except Exception as e:
            logger.warning(f"read_restart_scn failed: {e}")
            return None

    def read_checkpoint(self) -> Optional[int]:
        """Last durably-applied commit SCN for this link, or None. CDC resumes
        mining from here so no committed transaction is lost or double-applied."""
        if not (self.checkpoint and self.link_name):
            return None
        try:
            conn = self._get_conn()
            cur = conn.cursor()
            cur.execute(
                "SELECT commit_scn FROM _cdc_checkpoint WHERE link_name = %s",
                [self.link_name],
            )
            row = cur.fetchone()
            conn.commit()
            return int(row[0]) if row and row[0] is not None else None
        except Exception as e:
            logger.warning(f"read_checkpoint failed: {e}")
            return None

    def _flush(self, conn):
        """Send the buffered statements of the open transaction, in order.
        Consecutive statements with identical SQL go as one executemany
        (psycopg pipelines it: one round trip per run, not per row)."""
        stmts, self._stmts = self._stmts, []
        if not stmts:
            return
        cur = conn.cursor()
        try:
            i = 0
            while i < len(stmts):
                j = i + 1
                while j < len(stmts) and stmts[j][0] == stmts[i][0]:
                    j += 1
                if j - i == 1:
                    cur.execute(stmts[i][0], stmts[i][1])
                else:
                    self._execute_run(cur, stmts[i:j])
                i = j
        except Exception as e:
            logger.warning(f"[apply] batch of {len(stmts)} rows failed ({e}); "
                           f"replaying row by row to isolate the failing rows")
            conn.rollback()
            self._replay(conn, stmts)

    def _execute_run(self, cur, run) -> None:
        """One pipelined executemany for consecutive identical statements."""
        cur.executemany(run[0][0], [p for _s, p, _e, _t in run])

    def _release_savepoint(self, cur) -> None:
        cur.execute("RELEASE SAVEPOINT dbm_cdc_row")

    def _replay(self, conn, stmts):
        """Re-apply a failed batch one row at a time, each under a savepoint:
        good rows are kept, each failing row is rolled back and reported.
        A failure of the savepoint itself (connection lost) propagates."""
        cur = conn.cursor()
        if self.defer_constraints:
            cur.execute("SET CONSTRAINTS ALL DEFERRED")
        for sql, params, event, _table in stmts:
            cur.execute("SAVEPOINT dbm_cdc_row")
            try:
                cur.execute(sql, params)
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT dbm_cdc_row")
                logger.error(f"Apply error op={getattr(event, 'operation', '?')} "
                             f"scn={getattr(event, 'scn', '?')}: {e}")
                if self.on_error is not None:
                    self.on_error(event, e)
                continue
            self._release_savepoint(cur)

    def _commit_txn(self, conn):
        """Commit the current source transaction AND advance the checkpoint to
        its commit SCN in the SAME target transaction — atomically."""
        self._flush(conn)
        if self.checkpoint and self.link_name and self._cur_commit_scn > 0:
            cur = conn.cursor()
            cur.execute(self._checkpoint_upsert_sql(),
                        [self.link_name, self._cur_commit_scn,
                         self._cur_restart_scn or None])
        conn.commit()
        self._pending = 0
        self._txn_open = False
        if self.metrics is not None and self._cur_commit_scn:
            self.metrics.record_txn_committed(self._cur_commit_scn)

    def apply(self, event: CDCEvent, target_table: str) -> bool:
        # A COMMIT marker ends the current source transaction: flush it as one
        # atomic unit. (With COMMITTED_DATA_ONLY the reader filters COMMIT rows
        # out, so in practice the XID-change path below is what fires — but if a
        # source ever surfaces COMMIT events, honour them here too.)
        if event.operation == CDCOperation.COMMIT:
            self.commit()
            self._cur_xid = None
            return True
        if event.operation == CDCOperation.DDL:
            return True   # DDL replication is out of scope for this apply path

        conn = self._get_conn()
        cur = conn.cursor()

        try:
            # A new source XID means the previous transaction is complete — commit
            # it (with its checkpoint) before opening the next, so the target only
            # ever exposes whole Oracle transactions. Events arrive grouped by
            # COMMIT_SCN (see LogMiner _CONTENTS_SQL ORDER BY), so this boundary
            # fires exactly once per transaction and never mid-transaction.
            if (self._cur_xid is not None and event.tx_id
                    and event.tx_id != self._cur_xid and self._pending > 0):
                self._commit_txn(conn)
            self._cur_xid = event.tx_id or self._cur_xid
            if event.commit_scn:
                self._cur_commit_scn = event.commit_scn
            if getattr(event, "restart_scn", 0):
                self._cur_restart_scn = event.restart_scn

            # Start of a target transaction: defer constraint checks to COMMIT so
            # intra-transaction FK ordering (e.g. child before parent) is legal.
            # No-op for non-DEFERRABLE constraints, so always safe to issue.
            if not self._txn_open:
                if self.defer_constraints:
                    cur.execute("SET CONSTRAINTS ALL DEFERRED")
                self._txn_open = True

            if event.operation == CDCOperation.INSERT:
                stmt = self._apply_insert(cur, target_table, event.row_data)
            elif event.operation == CDCOperation.UPDATE:
                stmt = self._apply_update(cur, target_table, event.row_data, event.old_data)
            elif event.operation == CDCOperation.DELETE:
                stmt = self._apply_delete(cur, target_table, event.old_data or event.row_data)
            else:
                return True
            if stmt is None:
                return True
            self._stmts.append((stmt[0], stmt[1], event, target_table))

            self._pending += 1
            if self._pending >= self.batch_size:
                # Oversized single transaction — flush DATA to bound memory/locks,
                # but do NOT advance the checkpoint (the transaction isn't complete
                # yet). A crash before its true COMMIT resumes from the previous
                # checkpoint and re-applies the whole transaction; idempotent DML
                # (upsert / keyed update+delete) makes that replay safe.
                logger.warning(
                    f"Source transaction xid={self._cur_xid} exceeds "
                    f"{self.batch_size} rows — flushing early; its atomicity is "
                    f"split across target commits."
                )
                self._flush(conn)
                conn.commit()
                self._pending = 0
                self._txn_open = False

            return True

        except Exception as e:
            logger.error(
                f"Apply error on {target_table} op={event.operation} "
                f"scn={getattr(event, 'scn', '?')}: {e}"
            )
            conn.rollback()
            self._stmts = []
            self._pending = 0
            self._txn_open = False
            self._cur_xid = None
            return False

    def commit(self):
        # Flush the final open transaction (with its checkpoint) at end of stream.
        if self._conn and self._pending > 0:
            try:
                self._commit_txn(self._conn)
            except Exception:
                # Connection-level failure: neither this transaction nor its
                # checkpoint is durable, so a restart re-applies it. Reset the
                # state and let the caller see the failure.
                self.rollback()
                raise

    def close(self):
        """Close the target connection (pending work must be committed first)."""
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def rollback(self):
        self._stmts = []
        if self._conn:
            self._conn.rollback()
            self._pending = 0
            self._txn_open = False
            self._cur_xid = None

    def _get_pk(self, cur, table: str) -> list[str]:
        """Primary-key column names for the target table (cached). Empty list if
        none / unknown, in which case INSERT falls back to ON CONFLICT DO NOTHING."""
        if table in self._pk_cache:
            return self._pk_cache[table]
        pk: list[str] = []
        try:
            cur.execute(
                """
                SELECT a.attname
                FROM pg_index i
                JOIN pg_attribute a
                  ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                WHERE i.indrelid = %s::regclass AND i.indisprimary
                ORDER BY array_position(i.indkey, a.attnum)
                """,
                [table],
            )
            pk = [r[0] for r in cur.fetchall()]   # actual target casing
        except Exception as e:
            logger.debug(f"PK lookup failed for {table}: {e}")
        self._pk_cache[table] = pk
        return pk

    def _target_cols(self, cur, table: str) -> dict:
        """Map UPPER(column) -> actual target column name (cached). Oracle redo
        emits identifiers upper-cased; the migrated PG table is usually
        lower-case — this bridges the two so generated DML quotes the real name."""
        if table in self._col_cache:
            return self._col_cache[table]
        cols: dict = {}
        types: dict = {}
        try:
            cur.execute(
                "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
                "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped",
                [table],
            )
            for row in cur.fetchall():
                name = row[0]
                cols[name.upper()] = name
                if len(row) > 1:
                    types[name.upper()] = (row[1] or "").lower()
        except Exception as e:
            # The name mapping matters more than the type lookup: without it
            # every column keeps Oracle's upper-case name and no DML matches
            # the target at all. Retry for names alone rather than lose both.
            logger.debug(f"target column+type lookup failed for {table}: {e}")
            try:
                cur.execute(
                    "SELECT attname FROM pg_attribute "
                    "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped",
                    [table],
                )
                cols = {r[0].upper(): r[0] for r in cur.fetchall()}
            except Exception as e2:
                logger.debug(f"target column lookup failed for {table}: {e2}")
        self._col_cache[table] = cols
        self._type_cache[table] = types
        return cols

    #: PostgreSQL types that will reject Oracle's NLS rendering of a datetime.
    _TEMPORAL = ("timestamp", "date", "time")

    def _coerce_temporal(self, table: str, upper_col: str, value):
        """Parse a datetime that arrived as Oracle-formatted text.

        LogMiner renders a TIMESTAMP column's value as a bare quoted literal
        in Oracle's NLS display format ("10-OCT-26 03.36.36.690000 PM"), not
        as TO_TIMESTAMP(...), so it reaches the applier as a plain string.
        PostgreSQL rejects it — "invalid input syntax for type timestamp" —
        and the row is lost. The reader cannot tell that string from any other
        VARCHAR; only the target's column type settles it, which is why this
        belongs here rather than in the parser.
        """
        if not isinstance(value, str) or not value.strip():
            return value
        target_type = self._type_cache.get(table, {}).get(upper_col, "")
        if not any(t in target_type for t in self._TEMPORAL):
            return value
        from cdc.logminer import parse_oracle_datetime

        parsed = parse_oracle_datetime(value)
        if parsed is None and _PG_NATIVE_TEMPORAL.match(value):
            # PostgreSQL's own rendering (a PostgreSQL source: time-zone
            # offsets, BC dates, infinity, bare times) — the target reads it
            # as it is.
            return value
        if parsed is None:
            logger.warning(
                f"[apply] {table}.{upper_col} is {target_type} but the value "
                f"{value!r} did not parse as a datetime; passing it through"
            )
            return value
        return parsed

    def _to_target(self, cur, table: str, data: dict) -> dict:
        """Remap a source-keyed row (Oracle upper-case names) onto the target's
        actual column names, dropping columns the target does not have. If the
        target columns can't be read, keep the row as-is (best effort)."""
        cmap = self._target_cols(cur, table)
        if not cmap:
            return dict(data)
        out = {}
        for k, v in data.items():
            upper = str(k).upper()
            actual = cmap.get(upper)
            if actual is not None:
                out[actual] = self._coerce_temporal(table, upper, v)
        return out

    @staticmethod
    def _build_insert_sql(table: str, cols: list[str], pk_cols: list[str]) -> str:
        """INSERT that is idempotent under replay. With a known PK it upserts
        (ON CONFLICT (pk) DO UPDATE), so re-applying an already-applied row
        converges to the source value instead of erroring or being dropped."""
        col_list = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join(["%s"] * len(cols))
        base = f'INSERT INTO {table} ({col_list}) VALUES ({placeholders})'
        pk_present = [c for c in pk_cols if c in cols] if pk_cols else []
        if not pk_present:
            return f"{base} ON CONFLICT DO NOTHING"
        conflict = ", ".join(f'"{c}"' for c in pk_present)
        non_pk = [c for c in cols if c not in pk_present]
        if not non_pk:
            return f"{base} ON CONFLICT ({conflict}) DO NOTHING"
        set_clause = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in non_pk)
        return f"{base} ON CONFLICT ({conflict}) DO UPDATE SET {set_clause}"

    def _key_cols(self, cur, table: str, before: dict) -> list[str]:
        """Columns to key an UPDATE/DELETE on: the primary key when the target
        has one and the before-image carries it; otherwise the full before-image."""
        pk = self._get_pk(cur, table)
        if pk and all(c in before for c in pk):
            return pk
        return list(before.keys())

    def _apply_insert(self, cur, table: str, data: dict):
        data = self._to_target(cur, table, data)
        if not data:
            # An INSERT with no columns means the redo parse or column mapping
            # failed — never silently succeed, or the checkpoint would advance
            # past a row that was never applied.
            raise ValueError(f"INSERT into {table} produced no columns (parse/map failure)")
        cols = list(data.keys())
        vals = [data[c] for c in cols]
        sql = self._build_insert_sql(table, cols, self._get_pk(cur, table))
        return sql, vals

    def _apply_update(self, cur, table: str, new_data: dict, old_data: dict):
        new_t = self._to_target(cur, table, new_data)
        old_t = self._to_target(cur, table, old_data)
        if not new_t:
            return
        set_cols = list(new_t.keys())
        set_clause = ", ".join(f'"{c}" = %s' for c in set_cols)
        # Key the row by PK from the before-image (falls back to full before-image,
        # then to the SET columns only if no before-image is available at all).
        where_cols = self._key_cols(cur, table, old_t) if old_t else set_cols
        set_vals = [new_t[c] for c in set_cols]
        where_vals = [old_t.get(c, new_t.get(c)) for c in where_cols]
        where_clause = " AND ".join(f'"{c}" = %s' for c in where_cols)
        sql = f'UPDATE {table} SET {set_clause} WHERE {where_clause}'
        return sql, set_vals + where_vals

    def _apply_delete(self, cur, table: str, key_data: dict):
        key_t = self._to_target(cur, table, key_data)
        if not key_t:
            return
        where_cols = self._key_cols(cur, table, key_t)
        vals = [key_t[c] for c in where_cols]
        where_clause = " AND ".join(f'"{c}" = %s' for c in where_cols)
        sql = f'DELETE FROM {table} WHERE {where_clause}'
        return sql, vals


class OracleApplier(PostgresApplier):
    """Apply CDC events to Oracle (Oracle → Oracle replication).

    Same transaction semantics as PostgresApplier — one target transaction per
    source transaction, committed with its checkpoint row, pipelined runs of
    identical statements, savepoint replay that isolates a failing row —
    with Oracle SQL:

      * checkpoint table DBM_CDC_CHECKPOINT in the connecting user's schema;
      * INSERT stays a plain (array) INSERT; a row rejected with ORA-00001 —
        an insert replayed after a crash — is turned into an UPDATE by key,
        which lands on the same row state an upsert would. (MERGE … USING
        (SELECT :b FROM dual) cannot carry LOB values past 32 KB.)
      * the session's NLS masks are the ones LogMiner's reader pins, so the
        textual timestamps / intervals the reader hands over convert back
        exactly.
    """

    _NLS = (
        "ALTER SESSION SET NLS_DATE_FORMAT = 'YYYY-MM-DD HH24:MI:SS'",
        "ALTER SESSION SET NLS_TIMESTAMP_FORMAT = 'YYYY-MM-DD HH24:MI:SS.FF6'",
        "ALTER SESSION SET NLS_TIMESTAMP_TZ_FORMAT = 'YYYY-MM-DD HH24:MI:SS.FF6 TZH:TZM'",
        "ALTER SESSION SET NLS_NUMERIC_CHARACTERS = '.,'",
    )
    _CHECKPOINT_TABLE = "DBM_CDC_CHECKPOINT"

    def _get_conn(self):
        if self._conn is None:
            import oracledb
            c = self.config
            self._conn = oracledb.connect(
                user=c.get("user", c.get("username", "")), password=c.get("password", ""),
                host=c.get("host", "localhost"), port=int(c.get("port", 1521)),
                service_name=c.get("database") or c.get("service_name", ""))
            self._conn.autocommit = False
            self._conn.call_timeout = 0
            cur = self._conn.cursor()
            for stmt in self._NLS:
                cur.execute(stmt)
            if self.checkpoint and not self._schema_ready:
                cur.execute(f"""
                    BEGIN
                      EXECUTE IMMEDIATE 'CREATE TABLE {self._CHECKPOINT_TABLE} (
                          link_name VARCHAR2(200) PRIMARY KEY, commit_scn NUMBER NOT NULL,
                          restart_scn NUMBER, updated_at TIMESTAMP DEFAULT SYSTIMESTAMP)';
                    EXCEPTION WHEN OTHERS THEN
                      IF SQLCODE <> -955 THEN RAISE; END IF;   -- already exists
                    END;""")
                self._schema_ready = True
        return self._conn

    def _commit_txn(self, conn):
        self._flush(conn)
        if self.checkpoint and self.link_name and self._cur_commit_scn > 0:
            conn.cursor().execute(f"""
                MERGE INTO {self._CHECKPOINT_TABLE} k
                USING (SELECT :1 AS l, :2 AS c, :3 AS r FROM dual) s ON (k.link_name = s.l)
                WHEN MATCHED THEN UPDATE SET k.commit_scn = s.c, k.restart_scn = s.r,
                                             k.updated_at = SYSTIMESTAMP
                WHEN NOT MATCHED THEN INSERT (link_name, commit_scn, restart_scn)
                                      VALUES (s.l, s.c, s.r)""",
                [self.link_name, self._cur_commit_scn, self._cur_restart_scn or None])
        conn.commit()
        self._pending = 0
        self._txn_open = False
        if self.metrics is not None and self._cur_commit_scn:
            self.metrics.record_txn_committed(self._cur_commit_scn)

    def _read_checkpoint_col(self, col: str) -> Optional[int]:
        if not (self.checkpoint and self.link_name):
            return None
        try:
            conn = self._get_conn()
            cur = conn.cursor()
            cur.execute(f"SELECT {col} FROM {self._CHECKPOINT_TABLE} WHERE link_name = :1",
                        [self.link_name])
            row = cur.fetchone()
            conn.commit()
            return int(row[0]) if row and row[0] is not None else None
        except Exception as e:
            logger.warning(f"read {col} checkpoint failed: {e}")
            return None

    def read_checkpoint(self) -> Optional[int]:
        return self._read_checkpoint_col("commit_scn")

    def read_restart_scn(self) -> Optional[int]:
        return self._read_checkpoint_col("restart_scn")

    @staticmethod
    def _owner_table(table: str):
        parts = [p.strip('"') for p in table.split(".")]
        if len(parts) == 2:
            return parts[0].upper(), parts[1].upper()
        return None, parts[-1].upper()

    def _get_pk(self, cur, table: str) -> list:
        if table in self._pk_cache:
            return self._pk_cache[table]
        owner, name = self._owner_table(table)
        cur.execute("""
            SELECT cc.column_name FROM all_constraints c
            JOIN all_cons_columns cc ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name
            WHERE c.constraint_type = 'P' AND c.table_name = :1
              AND c.owner = NVL(:2, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'))
            ORDER BY cc.position""", [name, owner])
        pk = [r[0] for r in cur.fetchall()]
        self._pk_cache[table] = pk
        return pk

    def _target_cols(self, cur, table: str) -> dict:
        if table in self._col_cache:
            return self._col_cache[table]
        owner, name = self._owner_table(table)
        cur.execute("""
            SELECT column_name, data_type FROM all_tab_cols
            WHERE table_name = :1 AND owner = NVL(:2, SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA'))
              AND virtual_column = 'NO' AND hidden_column = 'NO'""", [name, owner])
        rows = cur.fetchall()
        cols = {r[0].upper(): r[0] for r in rows}
        self._col_cache[table] = cols
        self._type_cache[table] = {r[0].upper(): (r[1] or "").lower() for r in rows}
        return cols

    def _coerce_temporal(self, table: str, upper_col: str, value):
        # The session masks equal the reader's: text converts back exactly.
        return value

    def _release_savepoint(self, cur) -> None:
        pass                                    # Oracle has no RELEASE SAVEPOINT

    @staticmethod
    def _q(col: str) -> str:
        return '"' + col.replace('"', '""') + '"'

    def _apply_insert(self, cur, table: str, data: dict):
        data = self._to_target(cur, table, data)
        if not data:
            raise ValueError(f"INSERT into {table} produced no columns (parse/map failure)")
        cols = list(data)
        sql = (f"INSERT INTO {table} ({', '.join(self._q(c) for c in cols)}) "
               f"VALUES ({', '.join(f':{i + 1}' for i in range(len(cols)))})")
        return sql, [data[c] for c in cols]

    def _apply_update(self, cur, table: str, new_data: dict, old_data: dict):
        new_t = self._to_target(cur, table, new_data)
        old_t = self._to_target(cur, table, old_data)
        if not new_t:
            return None
        set_cols = list(new_t)
        where_cols = self._key_cols(cur, table, old_t) if old_t else set_cols
        n = len(set_cols)
        sql = (f"UPDATE {table} SET "
               + ", ".join(f"{self._q(c)} = :{i + 1}" for i, c in enumerate(set_cols))
               + " WHERE " + " AND ".join(f"{self._q(c)} = :{n + i + 1}"
                                          for i, c in enumerate(where_cols)))
        return sql, [new_t[c] for c in set_cols] + [old_t.get(c, new_t.get(c)) for c in where_cols]

    def _apply_delete(self, cur, table: str, key_data: dict):
        key_t = self._to_target(cur, table, key_data)
        if not key_t:
            return None
        where_cols = self._key_cols(cur, table, key_t)
        sql = f"DELETE FROM {table} WHERE " + " AND ".join(
            f"{self._q(c)} = :{i + 1}" for i, c in enumerate(where_cols))
        return sql, [key_t[c] for c in where_cols]

    def _execute_run(self, cur, run) -> None:
        if not run[0][0].startswith("INSERT INTO "):
            cur.executemany(run[0][0], [p for _s, p, _e, _t in run])
            return
        cur.executemany(run[0][0], [p for _s, p, _e, _t in run], batcherrors=True)
        failed = []
        for err in cur.getbatcherrors():
            if err.code == 1:                      # ORA-00001: replayed insert
                _s, _p, event, table = run[err.offset]
                upd = self._apply_update(cur, table, event.row_data, event.row_data)
                if upd:
                    cur.execute(*upd)
            else:
                failed.append(err)
        if failed:
            raise RuntimeError(f"ORA-{failed[0].code:05d}: {failed[0].message}")


class SnowflakeApplier(BaseApplier):
    """Apply CDC events to Snowflake using MERGE statements."""

    def __init__(self, config: dict, batch_size: int = 500):
        self.config = config
        self.batch_size = batch_size
        self._buffer: list[tuple[CDCEvent, str]] = []

    def apply(self, event: CDCEvent, target_table: str) -> bool:
        self._buffer.append((event, target_table))
        if len(self._buffer) >= self.batch_size:
            return self._flush()
        return True

    def commit(self):
        self._flush()

    def _flush(self) -> bool:
        if not self._buffer:
            return True
        try:
            import snowflake.connector
            conn = snowflake.connector.connect(
                account=self.config["account"],
                user=self.config["user"],
                password=self.config["password"],
                warehouse=self.config.get("warehouse"),
                database=self.config.get("database"),
                schema=self.config.get("schema", "PUBLIC"),
            )
            cur = conn.cursor()
            for event, table in self._buffer:
                self._apply_one(cur, event, table)
            conn.commit()
            conn.close()
            self._buffer.clear()
            return True
        except Exception as e:
            logger.error(f"Snowflake applier flush error: {e}")
            self._buffer.clear()
            return False

    def _apply_one(self, cur, event: CDCEvent, table: str):
        if event.operation == CDCOperation.DELETE:
            if event.old_data:
                col = list(event.old_data.keys())[0]
                val = event.old_data[col]
                cur.execute(f"DELETE FROM {table} WHERE \"{col}\" = %s", (val,))
        elif event.operation in (CDCOperation.INSERT, CDCOperation.UPDATE):
            if event.row_data:
                cols = list(event.row_data.keys())
                vals = [event.row_data[c] for c in cols]
                col_list = ", ".join(f'"{c}"' for c in cols)
                placeholders = ", ".join(["%s"] * len(cols))
                cur.execute(
                    f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})",
                    vals,
                )


# ── Chain link ────────────────────────────────────────────────────────────────

@dataclass
class ChainLink:
    """One source→target link in a CDC chain."""
    name: str
    source: object              # LogMinerReader | BinlogReader
    target: BaseApplier
    table_map: dict[str, str]   # source_fqn → target_fqn
    transform: Optional[Callable[[CDCEvent], Optional[CDCEvent]]] = None
    resume_pos: object = None   # BinlogPosition | int (SCN) — explicit override
    # Lowest-priority start point: the SCN captured by `migrate` before the
    # initial load. Used only when no explicit resume_pos AND no durable
    # checkpoint exist (i.e. the very first CDC run after a load).
    initial_scn: object = None
    # Mining start for that first run: the oldest transaction open at the
    # snapshot SCN (its changes are not in the snapshot and must be mined
    # from their start). None → mine from initial_scn.
    initial_restart_scn: object = None

    # Runtime stats
    events_applied: int = field(default=0, init=False)
    events_skipped: int = field(default=0, init=False)
    errors: int = field(default=0, init=False)
    # Per-operation breakdown of applied events (for the sync status view).
    inserts: int = field(default=0, init=False)
    updates: int = field(default=0, init=False)
    deletes: int = field(default=0, init=False)
    last_event_time: Optional[datetime] = field(default=None, init=False)


# ── Chain manager ─────────────────────────────────────────────────────────────

class CDCChain:
    """
    Manages one or more CDC chain links running in parallel threads.

    Usage::

        chain = CDCChain("prod_sync")
        chain.add_link(
            source=LogMinerReader(oracle_cfg, tables=["HR.EMPLOYEES"]),
            target=PostgresApplier(pg_cfg),
            table_map={"HR.EMPLOYEES": "public.employees"},
        )
        chain.start()
        # ... later
        chain.stop()
        chain.join()
    """

    def __init__(self, name: str, error_queue_size: int = 1000, metrics=None):
        self.name = name
        self._links: list[ChainLink] = []
        self._threads: list[threading.Thread] = []
        self._error_queue: queue.Queue = queue.Queue(maxsize=error_queue_size)
        self._stop_event = threading.Event()
        self.metrics = metrics   # optional cdc.metrics.CDCMetrics for the live dashboard

    def add_link(
        self,
        source,
        target: BaseApplier,
        table_map: dict[str, str],
        name: str = "",
        transform: Optional[Callable] = None,
        resume_pos=None,
        initial_scn=None,
        initial_restart_scn=None,
    ) -> "CDCChain":
        link = ChainLink(
            # The name keys the durable checkpoint: derive it from the source
            # and table set rather than the link's position, which every run
            # shared ("link_0") so one run resumed from another's SCN.
            name=name or checkpoint_name("cdc", getattr(source, "config", None), table_map),
            source=source,
            target=target,
            table_map={k.upper(): v for k, v in table_map.items()},
            transform=transform,
            resume_pos=resume_pos,
            initial_scn=initial_scn,
            initial_restart_scn=initial_restart_scn,
        )
        self._links.append(link)
        return self   # fluent

    def start(self):
        """Start all chain links in background threads."""
        self._stop_event.clear()
        for link in self._links:
            t = threading.Thread(
                target=self._run_link,
                args=(link,),
                name=f"cdc-{self.name}-{link.name}",
                daemon=True,
            )
            self._threads.append(t)
            t.start()
            logger.info(f"CDC chain '{self.name}' link '{link.name}' started")

    def stop(self):
        """Signal all links to stop."""
        self._stop_event.set()
        for link in self._links:
            if hasattr(link.source, "stop"):
                link.source.stop()
        logger.info(f"CDC chain '{self.name}' stop requested")

    def pause(self):
        for link in self._links:
            if hasattr(link.source, "pause"):
                link.source.pause()
        logger.info(f"CDC chain '{self.name}' paused")

    def resume(self):
        for link in self._links:
            if hasattr(link.source, "resume"):
                link.source.resume()
        logger.info(f"CDC chain '{self.name}' resumed")

    def join(self, timeout: float = 30.0):
        """Wait for all threads to finish."""
        for t in self._threads:
            t.join(timeout=timeout)

    def status(self) -> list[dict]:
        """Return stats for each link."""
        result = []
        for link in self._links:
            result.append({
                "link": link.name,
                "events_applied": link.events_applied,
                "events_skipped": link.events_skipped,
                "errors": link.errors,
                "inserts": link.inserts,
                "updates": link.updates,
                "deletes": link.deletes,
                "last_event": link.last_event_time.isoformat() if link.last_event_time else None,
            })
        return result

    def get_errors(self) -> list[dict]:
        """Drain and return queued errors."""
        errors = []
        while not self._error_queue.empty():
            try:
                errors.append(self._error_queue.get_nowait())
            except queue.Empty:
                break
        return errors

    # ── Thread worker ─────────────────────────────────────────────────────────

    def _run_link(self, link: ChainLink):
        logger.info(f"CDC link '{link.name}' streaming started")

        # Tag the applier with this link's name so its checkpoint rows are
        # per-link, then resume from the last durably-applied commit SCN when the
        # caller hasn't pinned an explicit start position.
        resume_pos = link.resume_pos
        target = link.target
        if self.metrics is not None:
            setattr(target, "metrics", self.metrics)   # applier reports txn commits
        if hasattr(target, "on_error"):
            def _row_failed(event, exc, link=link):
                # A buffered row failed at its transaction's flush: it was
                # counted as applied when queued, so move it to the errors.
                link.events_applied = max(0, link.events_applied - 1)
                link.errors += 1
                if self.metrics is not None:
                    op = getattr(getattr(event, "operation", None), "value", "?")
                    self.metrics.record_error(
                        f"Failed to apply {op} (scn={getattr(event, 'scn', '?')}): {exc}")
                self._enqueue_error(link, event, str(exc))
            target.on_error = _row_failed
        if getattr(target, "link_name", None) == "":
            target.link_name = link.name
        restart_scn = None
        if resume_pos is None and hasattr(target, "read_checkpoint"):
            ckpt = target.read_checkpoint()
            if ckpt is not None:
                resume_pos = ckpt
                if hasattr(target, "read_restart_scn"):
                    restart_scn = target.read_restart_scn()
                logger.info(f"CDC link '{link.name}' resuming from checkpoint SCN {ckpt}"
                            + (f" (mining from {restart_scn})" if restart_scn else ""))
        handoff = getattr(link, "initial_scn", None)
        if resume_pos is not None and link.resume_pos is None and handoff is not None \
                and int(handoff) > int(resume_pos):
            # The target was reloaded after the checkpoint was written: the
            # snapshot already holds every change up to the handoff SCN, and
            # the redo behind the older checkpoint may no longer exist.
            logger.info(f"CDC link '{link.name}' checkpoint SCN {resume_pos} predates the "
                        f"migrate snapshot (SCN {handoff}); starting from the snapshot")
            resume_pos = None
        if resume_pos is None and handoff is not None:
            resume_pos = link.initial_scn
            restart_scn = getattr(link, "initial_restart_scn", None)
            logger.info(f"CDC link '{link.name}' starting from migrate snapshot "
                        f"handoff SCN {resume_pos}"
                        + (f" (mining from {restart_scn})" if restart_scn else ""))

        import inspect as _inspect
        stream_kw = {"resume_pos": resume_pos}
        if restart_scn and "restart_scn" in _inspect.signature(link.source.stream).parameters:
            stream_kw["restart_scn"] = restart_scn
        try:
            for event in link.source.stream(**stream_kw):
                if self._stop_event.is_set():
                    break

                # End-of-batch flush from the reader: commit the trailing
                # transaction so it becomes visible without waiting for the next
                # source transaction. (Not a row change — no table to resolve.)
                if event.operation == CDCOperation.COMMIT:
                    link.target.commit()
                    continue

                # Resolve target table
                source_fqn = event.table_fqn.upper()
                target_table = link.table_map.get(source_fqn)
                if target_table is None:
                    # Try just table name without schema
                    target_table = link.table_map.get(event.table.upper())
                if target_table is None:
                    link.events_skipped += 1
                    continue

                # Optional transform
                if link.transform:
                    event = link.transform(event)
                    if event is None:
                        link.events_skipped += 1
                        continue

                # Apply to target
                op = getattr(event, "operation", None)
                if self.metrics is not None:
                    self.metrics.record_captured(getattr(event, "commit_scn", 0) or getattr(event, "scn", 0))
                ok = link.target.apply(event, target_table)
                if ok:
                    link.events_applied += 1
                    if op == CDCOperation.INSERT:
                        link.inserts += 1
                    elif op == CDCOperation.UPDATE:
                        link.updates += 1
                    elif op == CDCOperation.DELETE:
                        link.deletes += 1
                    link.last_event_time = event.timestamp
                    if self.metrics is not None:
                        self.metrics.record_applied(
                            target_table, op.value if op else "", event.timestamp)
                else:
                    link.errors += 1
                    if self.metrics is not None:
                        self.metrics.record_error(
                            f"Failed to apply {op.value if op else '?'} on "
                            f"{target_table} (scn={getattr(event, 'scn', '?')})")
                    self._enqueue_error(link, event)

        except Exception as e:
            logger.error(f"CDC link '{link.name}' fatal error: {e}")
            self._enqueue_error(link, None, str(e))
        finally:
            # Flush any buffered writes, then release the target session (a
            # stopped link kept it open: the target user could not even be
            # dropped — ORA-01940).
            try:
                link.target.commit()
            except Exception:
                pass
            try:
                close = getattr(link.target, "close", None)
                if close:
                    close()
            except Exception:
                pass
            logger.info(
                f"CDC link '{link.name}' finished: "
                f"applied={link.events_applied} "
                f"skipped={link.events_skipped} "
                f"errors={link.errors}"
            )

    def _enqueue_error(self, link: ChainLink, event: Optional[CDCEvent], msg: str = ""):
        try:
            self._error_queue.put_nowait({
                "link": link.name,
                "time": datetime.now().isoformat(),
                "event": str(event) if event else None,
                "error": msg,
            })
        except queue.Full:
            pass  # drop oldest errors if queue is full


# ── CDC Chain builder helper ──────────────────────────────────────────────────

def checkpoint_name(prefix: str, source_cfg, tables) -> str:
    """A checkpoint key unique to one source database and one table set:
    ``<prefix>_<10 hex>``. Two runs share a checkpoint only when they
    replicate the same tables from the same source."""
    import hashlib
    cfg = source_cfg if isinstance(source_cfg, dict) else {}
    src = "/".join(str(cfg.get(k) or "").lower() for k in
                   ("host", "port", "service", "service_name", "database", "dsn"))
    tbls = ",".join(sorted(str(t).upper() for t in (tables or [])))
    return f"{prefix}_{hashlib.sha1(f'{src}|{tbls}'.encode()).hexdigest()[:10]}"


class CDCChainBuilder:
    """
    Fluent builder for common chain patterns.

    Example::

        chain = (CDCChainBuilder()
            .oracle_to_postgres(oracle_cfg, pg_cfg, {"HR.EMPLOYEES": "public.employees"})
            .build("my_chain"))
        chain.start()
    """

    def __init__(self):
        self._steps: list[dict] = []

    def oracle_to_postgres(
        self,
        oracle_cfg: dict,
        pg_cfg: dict,
        table_map: dict,
        tables: list[str] | None = None,
        start_scn: int | None = None,
        initial_scn: int | None = None,
        initial_restart_scn: int | None = None,
    ) -> "CDCChainBuilder":
        from .logminer import LogMinerReader
        self._steps.append({
            "source": LogMinerReader(oracle_cfg, tables=tables or list(table_map.keys())),
            "target": PostgresApplier(pg_cfg),
            "table_map": table_map,
            # The checkpoint row is keyed by this name, so it must identify the
            # source and the table set: a shared fixed name let a new run on
            # other tables (or another database) resume from a stale run's SCN.
            "name": checkpoint_name("oracle_to_pg", oracle_cfg, tables or list(table_map.keys())),
            "resume_pos": start_scn,     # explicit --start-scn override
            "initial_scn": initial_scn,  # migrate snapshot handoff (first run)
            "initial_restart_scn": initial_restart_scn,
        })
        return self

    def mysql_to_postgres(
        self,
        mysql_cfg: dict,
        pg_cfg: dict,
        table_map: dict,
    ) -> "CDCChainBuilder":
        from .binlog import BinlogReader
        db = list({t.split(".")[0] for t in table_map if "." in t})
        self._steps.append({
            "source": BinlogReader(mysql_cfg, databases=db or None),
            "target": PostgresApplier(pg_cfg),
            "table_map": table_map,
            "name": "mysql_to_pg",
        })
        return self

    def build(self, name: str = "chain") -> CDCChain:
        chain = CDCChain(name)
        for step in self._steps:
            chain.add_link(**step)
        return chain
