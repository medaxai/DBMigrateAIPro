"""
PostgreSQL Connector — uses psycopg3 binary COPY for maximum bulk load speed.
COPY FROM STDIN is the fastest way to load data into PostgreSQL (~500MB/s+).
"""
import io
from typing import Any, Iterator, Optional

from loguru import logger

from .base import (
    BaseConnector, ColumnMeta, ConnectionConfig, TableMeta,
    FullTableMeta, IndexMeta, ForeignKeyMeta, CheckConstraintMeta,
    UniqueConstraintMeta, SequenceMeta, TriggerMeta,
)


class PostgresConnector(BaseConnector):
    """
    High-performance PostgreSQL connector.
    Uses COPY FROM STDIN (binary/text) for bulk loads — up to 10x faster than INSERT.
    """

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)

    @staticmethod
    def _resolve_local_host(host: str) -> str:
        """
        If the user typed their machine name (e.g. DESKTOP-U3NHLLG) instead of
        localhost/127.0.0.1, PostgreSQL — which listens only on 127.0.0.1 by
        default — will time-out on every network IP the hostname resolves to.
        Detect this and silently redirect to 127.0.0.1.
        """
        import socket
        local_names = {"localhost", "127.0.0.1", "::1", ""}
        if host.lower() in local_names:
            return host
        try:
            machine = socket.gethostname().lower()
            if host.lower() in (machine, machine.split(".")[0]):
                logger.debug(
                    f"Host '{host}' is this machine — redirecting to 127.0.0.1 "
                    f"(PostgreSQL listens on loopback only by default)"
                )
                return "127.0.0.1"
        except Exception:
            pass
        return host

    #: libpq TLS parameters passed through from extra_params when present.
    _TLS_FILES = ("sslrootcert", "sslcert", "sslkey", "sslcrl")

    def _conn_kwargs(self) -> dict:
        """libpq connection parameters, as separate values.

        Passed as keyword arguments rather than a "key=value ..." string: the
        string form put the password in unquoted, so a password containing a
        space, quote or '=' broke the connection or was split into other
        parameters.

        TLS: sslmode=prefer tries TLS then falls back — it adds 5-30 s on local
        servers — so the default stays 'disable'. ssl=True gives 'verify-full'
        when a CA certificate (sslrootcert) is supplied — the server's
        certificate and host name are checked — and 'require' otherwise, which
        encrypts but cannot tell the real server from an impostor; that case
        is logged. extra_params can set sslmode and the certificate files
        explicitly.
        """
        extra   = self.config.extra_params or {}
        ssl_mode = "disable"
        if self.config.ssl:
            ssl_mode = "verify-full" if extra.get("sslrootcert") else "require"
        ssl_mode = extra.get("sslmode", ssl_mode)
        if ssl_mode in ("require", "prefer", "allow"):
            logger.warning(
                f"[PG] sslmode={ssl_mode}: the connection may be encrypted but the "
                f"server's identity is not verified. Supply a CA certificate "
                f"(sslrootcert) for sslmode=verify-full.")

        kw = {
            "host": self._resolve_local_host(self.config.host or "127.0.0.1"),
            "port": self.config.port or 5432,
            "dbname": self.config.database,
            "user": self.config.username,
            "password": self.config.password,
            "sslmode": ssl_mode,
            "connect_timeout": extra.get("connect_timeout", 10),   # fail fast
            "application_name": "DBMigratePro",
            "keepalives": 1, "keepalives_idle": 30,
            "keepalives_interval": 10, "keepalives_count": 3,
        }
        for k in self._TLS_FILES:
            if extra.get(k):
                kw[k] = extra[k]
        return kw

    def connect(self) -> None:
        try:
            import psycopg
        except ImportError:
            raise RuntimeError(
                "psycopg not installed — run: pip install \"psycopg[binary]\""
            )

        host = self._resolve_local_host(self.config.host or "127.0.0.1")
        port = self.config.port or 5432
        if host != self.config.host:
            logger.info(
                f"[PG] Hostname '{self.config.host}' resolved to this machine — "
                f"connecting via 127.0.0.1 instead (PostgreSQL listens on loopback only)"
            )

        # Force UTF-8: the bulk-load path encodes COPY payloads as UTF-8, so the
        # session client_encoding must match. Otherwise a server on a non-UTF-8
        # locale (e.g. WIN1252 on Windows) silently corrupts non-ASCII data.
        self._conn = psycopg.connect(**self._conn_kwargs(), client_encoding="UTF8")
        self._conn.autocommit = False
        logger.info(f"[PG] Connected: {host}:{port}/{self.config.database}")

    def disconnect(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def execute(self, sql: str, params: Any = None) -> None:
        """Execute DDL/DML that produces no rows (CREATE, DROP, ALTER, INSERT, etc.).

        A failure rolls back before re-raising. PostgreSQL aborts the whole
        transaction on the first error and refuses everything after it with
        "current transaction is aborted, commands ignored until end of
        transaction block" — so without this, one bad statement makes the
        connection useless and every later call fails for a reason that has
        nothing to do with it.

        Code migration showed what that costs: one procedure failed on a real
        conversion defect, and the three triggers and one package after it
        were all reported as failures too, including a trivial trigger that
        would have applied. Four objects lost to one error, and the log
        blamed each of them individually.
        """
        try:
            with self._conn.cursor() as cur:
                cur.execute(sql, params)
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass          # connection already gone; the original error wins
            raise

    def execute_atomic(self, statements) -> None:
        """Run several statements as one transaction: all of them, or none.

        A converted trigger is a trigger function plus a CREATE TRIGGER. Run
        one execute() each, a failure in the second left the first committed
        — an orphan function on the target for a trigger reported as failed.
        """
        try:
            with self._conn.cursor() as cur:
                for sql in statements:
                    cur.execute(sql)
            self._conn.commit()
        except Exception:
            try:
                self._conn.rollback()
            except Exception:
                pass
            raise

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchone()

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        """Execute SQL and return all rows. For DDL use execute() instead."""
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            # DDL / DML returns no rows — return empty list instead of raising
            if cur.description is None:
                self._conn.commit()
                return []
            return cur.fetchall()

    def stream_rows(
        self,
        table: str,
        where: str,
        columns: list[str],
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[list[tuple]]:
        """
        Stream rows using a psycopg3 server-side cursor.
        No client-side buffering — safe for 1TB tables.
        """
        col_list = ", ".join(f'"{c}"' for c in columns)
        sql = f'SELECT {col_list} FROM {table}'
        if where:
            sql += f' WHERE {where}'
        if order_by:
            sql += f' ORDER BY {order_by}'

        # psycopg3 server-side cursor: use conn.cursor() then declare explicitly
        cursor_name = f"flash_{id(self)}"
        with self._conn.cursor() as cur:
            cur.execute(f'DECLARE "{cursor_name}" CURSOR FOR {sql}')
            while True:
                cur.execute(f'FETCH {batch_size} FROM "{cursor_name}"')
                rows = cur.fetchall()
                if not rows:
                    break
                yield rows
            cur.execute(f'CLOSE "{cursor_name}"')

    def list_tables(self, schema: str = "public") -> list[str]:
        sql = """
            SELECT tablename FROM pg_tables
            WHERE schemaname = %s
            ORDER BY tablename
        """
        rows = self.fetchall(sql, (schema,))
        return [r[0] for r in rows]

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        # Fast row count estimate from pg_class (no COUNT(*))
        size_sql = """
            SELECT
                reltuples::BIGINT,
                pg_total_relation_size(oid)
            FROM pg_class
            WHERE relname = %s AND relnamespace = (
                SELECT oid FROM pg_namespace WHERE nspname = %s
            )
        """
        row = self.fetchone(size_sql, (table, schema))
        row_count = row[0] if row else 0
        size_bytes = row[1] if row else 0

        col_sql = """
            SELECT
                a.attname,
                pg_catalog.format_type(a.atttypid, a.atttypmod),
                NOT a.attnotnull,
                (SELECT numeric_precision FROM information_schema.columns
                 WHERE table_schema=%s AND table_name=%s AND column_name=a.attname),
                (SELECT numeric_scale FROM information_schema.columns
                 WHERE table_schema=%s AND table_name=%s AND column_name=a.attname),
                (SELECT character_maximum_length FROM information_schema.columns
                 WHERE table_schema=%s AND table_name=%s AND column_name=a.attname),
                a.attidentity
            FROM pg_attribute a
            WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
        """
        fqt = f"{schema}.{table}"
        col_rows = self.fetchall(col_sql, (
            schema, table, schema, table, schema, table, fqt
        ))

        pk_sql = """
            SELECT a.attname
            FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
            WHERE i.indrelid = %s::regclass AND i.indisprimary
        """
        pk_rows = self.fetchall(pk_sql, (fqt,))
        pk_cols = {r[0] for r in pk_rows}

        columns = [
            ColumnMeta(
                name=r[0],
                data_type=r[1],
                nullable=r[2],
                precision=r[3],
                scale=r[4],
                length=r[5],
                is_primary_key=(r[0] in pk_cols),
                identity=(r[6] or ""),
            )
            for r in col_rows
        ]

        return TableMeta(schema=schema, name=table,
                         row_count=row_count, size_bytes=size_bytes,
                         columns=columns)

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        """Extract complete table metadata from PostgreSQL system catalogs."""
        import re

        # Base metadata (columns, row count)
        base = self.get_table_meta(schema, table)
        fqt  = f"{schema}.{table}"

        # ── Primary Key ─────────────────────────────────────────────
        try:
            pk_rows = self.fetchall("""
                SELECT a.attname
                FROM pg_constraint c
                JOIN pg_attribute a ON a.attrelid = c.conrelid
                    AND a.attnum = ANY(c.conkey)
                WHERE c.conrelid = %s::regclass AND c.contype = 'p'
                ORDER BY array_position(c.conkey, a.attnum)
            """, (fqt,))
            primary_key = [r[0] for r in pk_rows]
        except Exception as e:
            logger.warning(f"[PG] primary key extraction failed for {fqt}: {e}")
            primary_key = []

        # ── Indexes ──────────────────────────────────────────────────
        try:
            idx_rows = self.fetchall("""
                SELECT
                    i.relname                      AS index_name,
                    ix.indisunique                 AS is_unique,
                    ix.indisprimary                AS is_primary,
                    am.amname                      AS index_type,
                    pg_get_indexdef(ix.indexrelid) AS index_def
                FROM pg_index ix
                JOIN pg_class i  ON i.oid  = ix.indexrelid
                JOIN pg_class t  ON t.oid  = ix.indrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                JOIN pg_am am    ON am.oid  = i.relam
                WHERE n.nspname = %s AND t.relname = %s
                ORDER BY i.relname
            """, (schema, table))

            indexes = []
            for row in idx_rows:
                idx_name, is_uniq, is_pk, idx_type, idx_def = row
                col_match = re.search(r'\(([^)]+)\)', idx_def or "")
                cols = [c.strip().strip('"') for c in col_match.group(1).split(",")] if col_match else []
                where_match = re.search(r'\bWHERE\b(.+)$', idx_def or "", re.IGNORECASE)
                condition = where_match.group(1).strip() if where_match else ""
                indexes.append(IndexMeta(
                    name=idx_name, columns=cols,
                    is_unique=bool(is_uniq), is_primary=bool(is_pk),
                    index_type=(idx_type or "btree").upper(),
                    condition=condition,
                ))
        except Exception as e:
            logger.warning(f"[PG] index extraction failed for {fqt}: {e}")
            indexes = []

        # ── Foreign Keys ─────────────────────────────────────────────
        try:
            fk_rows = self.fetchall("""
                SELECT
                    c.conname,
                    array_agg(a.attname ORDER BY array_position(c.conkey, a.attnum))  AS cols,
                    fn.nspname                                                          AS ref_schema,
                    ft.relname                                                          AS ref_table,
                    array_agg(ra.attname ORDER BY array_position(c.confkey, ra.attnum)) AS ref_cols,
                    CASE c.confdeltype
                        WHEN 'a' THEN 'NO ACTION' WHEN 'r' THEN 'RESTRICT'
                        WHEN 'c' THEN 'CASCADE'   WHEN 'n' THEN 'SET NULL'
                        WHEN 'd' THEN 'SET DEFAULT' ELSE 'NO ACTION' END AS on_delete,
                    CASE c.confupdtype
                        WHEN 'a' THEN 'NO ACTION' WHEN 'r' THEN 'RESTRICT'
                        WHEN 'c' THEN 'CASCADE'   WHEN 'n' THEN 'SET NULL'
                        WHEN 'd' THEN 'SET DEFAULT' ELSE 'NO ACTION' END AS on_update
                FROM pg_constraint c
                JOIN pg_attribute a  ON a.attrelid = c.conrelid  AND a.attnum = ANY(c.conkey)
                JOIN pg_class ft     ON ft.oid = c.confrelid
                JOIN pg_namespace fn ON fn.oid = ft.relnamespace
                JOIN pg_attribute ra ON ra.attrelid = c.confrelid AND ra.attnum = ANY(c.confkey)
                WHERE c.conrelid = %s::regclass AND c.contype = 'f'
                GROUP BY c.conname, fn.nspname, ft.relname, c.confdeltype, c.confupdtype,
                         c.conkey, c.confkey
            """, (fqt,))

            foreign_keys = [
                ForeignKeyMeta(
                    name=r[0], columns=list(r[1]),
                    ref_schema=r[2], ref_table=r[3], ref_columns=list(r[4]),
                    on_delete=r[5], on_update=r[6],
                )
                for r in fk_rows
            ]
        except Exception as e:
            logger.warning(f"[PG] foreign key extraction failed for {fqt}: {e}")
            foreign_keys = []

        # ── Check Constraints ────────────────────────────────────────
        try:
            chk_rows = self.fetchall("""
                SELECT c.conname, pg_get_constraintdef(c.oid, true)
                FROM pg_constraint c
                WHERE c.conrelid = %s::regclass AND c.contype = 'c'
                  AND c.conname NOT LIKE '%%not_null%%'
            """, (fqt,))
            check_constraints = []
            for r in chk_rows:
                m = re.match(r'CHECK\s*\((.+)\)$', r[1].strip(), re.IGNORECASE | re.DOTALL)
                condition = m.group(1) if m else r[1]
                check_constraints.append(CheckConstraintMeta(name=r[0], condition=condition))
        except Exception as e:
            logger.warning(f"[PG] check constraint extraction failed for {fqt}: {e}")
            check_constraints = []

        # ── Unique Constraints ───────────────────────────────────────
        try:
            uniq_rows = self.fetchall("""
                SELECT c.conname,
                       array_agg(a.attname ORDER BY array_position(c.conkey, a.attnum))
                FROM pg_constraint c
                JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                WHERE c.conrelid = %s::regclass AND c.contype = 'u'
                GROUP BY c.conname, c.conkey
            """, (fqt,))
            unique_constraints = [
                UniqueConstraintMeta(name=r[0], columns=list(r[1]))
                for r in uniq_rows
            ]
        except Exception as e:
            logger.warning(f"[PG] unique constraint extraction failed for {fqt}: {e}")
            unique_constraints = []

        # ── Sequences ────────────────────────────────────────────────
        # Strategy: detect sequences via pg_depend OWNED BY (deptype='a') first,
        # then fall back to scanning column defaults for nextval() references.
        try:
            import re as _re
            sequences = []
            seen_seqs: set = set()

            # Method A: formal OWNED BY dependency
            owned_rows = self.fetchall("""
                SELECT
                    sc.relname                   AS seq_name,
                    a.attname                    AS col_name,
                    s.start_value::bigint,
                    s.increment::bigint,
                    s.minimum_value::bigint,
                    s.maximum_value::bigint,
                    s.cycle_option
                FROM pg_class tc
                JOIN pg_namespace tn ON tn.oid = tc.relnamespace
                JOIN pg_depend d    ON d.refobjid = tc.oid AND d.deptype = 'a'
                JOIN pg_class sc    ON sc.oid = d.objid AND sc.relkind = 'S'
                JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
                JOIN information_schema.sequences s ON s.sequence_name = sc.relname
                    AND s.sequence_schema = tn.nspname
                WHERE tn.nspname = %s AND tc.relname = %s
            """, (schema, table))

            for r in owned_rows:
                seq_name = r[0]
                if seq_name not in seen_seqs:
                    seen_seqs.add(seq_name)
                    sequences.append(SequenceMeta(
                        name=seq_name,
                        start_value=int(r[2]), increment_by=int(r[3]),
                        min_value=int(r[4]), max_value=int(r[5]),
                        cycle=(r[6] == 'YES'),
                        owned_column=f"{table}.{r[1]}",
                    ))

            # Method B: scan column defaults for nextval() — catches unowned sequences
            def_rows = self.fetchall("""
                SELECT a.attname, pg_get_expr(d.adbin, d.adrelid)
                FROM pg_attrdef d
                JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
                WHERE d.adrelid = %s::regclass
            """, (fqt,))

            for col_name, default_expr in def_rows:
                if not default_expr:
                    continue
                m = _re.search(r"nextval\('([^']+)'", default_expr)
                if not m:
                    continue
                # Extract plain sequence name (strip schema prefix)
                raw_seq = m.group(1).split(".")[-1].strip('"')
                if raw_seq in seen_seqs:
                    continue
                # Fetch sequence details
                seq_detail = self.fetchone("""
                    SELECT start_value::bigint, increment::bigint,
                           minimum_value::bigint, maximum_value::bigint, cycle_option
                    FROM information_schema.sequences
                    WHERE sequence_schema = %s AND sequence_name = %s
                """, (schema, raw_seq))
                if seq_detail:
                    seen_seqs.add(raw_seq)
                    sequences.append(SequenceMeta(
                        name=raw_seq,
                        start_value=int(seq_detail[0]), increment_by=int(seq_detail[1]),
                        min_value=int(seq_detail[2]), max_value=int(seq_detail[3]),
                        cycle=(seq_detail[4] == 'YES'),
                        owned_column=f"{table}.{col_name}",
                    ))

        except Exception as e:
            logger.warning(f"[PG] sequence extraction failed for {fqt}: {e}")
            sequences = []

        # ── Triggers ─────────────────────────────────────────────────
        try:
            trig_rows = self.fetchall("""
                SELECT
                    t.trigger_name,
                    t.action_timing,
                    string_agg(t.event_manipulation, ',' ORDER BY t.event_manipulation) AS events,
                    p.prosrc        AS function_body,
                    p.proname       AS function_name,
                    t.action_condition
                FROM information_schema.triggers t
                JOIN pg_trigger pt ON pt.tgname = t.trigger_name
                    AND pt.tgrelid = (
                        SELECT c.oid FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE c.relname = t.event_object_table
                          AND n.nspname = t.event_object_schema
                    )
                JOIN pg_proc p ON p.oid = pt.tgfoid
                WHERE t.event_object_schema = %s AND t.event_object_table = %s
                GROUP BY t.trigger_name, t.action_timing, p.prosrc, p.proname, t.action_condition
                ORDER BY t.trigger_name
            """, (schema, table))

            triggers = [
                TriggerMeta(
                    name=r[0],
                    timing=r[1],
                    events=[e.strip() for e in (r[2] or "").split(",") if e.strip()],
                    body=r[3] or "",
                    function_name=r[4] or "",
                    when_clause=r[5] or "",
                )
                for r in trig_rows
            ]
        except Exception as e:
            logger.warning(f"[PG] trigger extraction failed for {fqt}: {e}")
            triggers = []

        # ── Column Comments ──────────────────────────────────────────
        try:
            cmt_rows = self.fetchall("""
                SELECT a.attname, d.description
                FROM pg_attribute a
                JOIN pg_description d ON d.objoid = a.attrelid AND d.objsubid = a.attnum
                WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
            """, (fqt,))
            column_comments = {r[0]: r[1] for r in cmt_rows}
        except Exception as e:
            logger.warning(f"[PG] column comment extraction failed for {fqt}: {e}")
            column_comments = {}

        # ── Table Comment ────────────────────────────────────────────
        try:
            tcmt_row = self.fetchone(
                "SELECT obj_description(%s::regclass, 'pg_class')", (fqt,)
            )
            table_comment = tcmt_row[0] if tcmt_row and tcmt_row[0] else ""
        except Exception as e:
            logger.warning(f"[PG] table comment extraction failed for {fqt}: {e}")
            table_comment = ""

        # ── Column Defaults ──────────────────────────────────────────
        try:
            def_rows = self.fetchall("""
                SELECT a.attname, pg_get_expr(d.adbin, d.adrelid)
                FROM pg_attrdef d
                JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum
                WHERE d.adrelid = %s::regclass
            """, (fqt,))
            column_defaults = {r[0]: r[1] for r in def_rows}
        except Exception as e:
            logger.warning(f"[PG] column default extraction failed for {fqt}: {e}")
            column_defaults = {}

        return FullTableMeta(
            schema=schema, name=table,
            row_count=base.row_count, size_bytes=base.size_bytes,
            columns=base.columns,
            primary_key=primary_key,
            indexes=indexes,
            foreign_keys=foreign_keys,
            check_constraints=check_constraints,
            unique_constraints=unique_constraints,
            sequences=sequences,
            triggers=triggers,
            column_comments=column_comments,
            table_comment=table_comment,
            column_defaults=column_defaults,
        )

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """
        PostgreSQL COPY FROM STDIN — the fastest bulk load method.
        Achieves 500MB/s+ on local NVMe.
        data_iter yields CSV-formatted bytes chunks (tab-delimited, \\N for NULL).
        """
        import psycopg

        # An empty column list produces `COPY "s"."t" () FROM STDIN`, which
        # PostgreSQL rejects with a syntax error pointing at the ")" — once
        # per chunk, eight times for one table, with the real cause (no
        # columns were discovered on the source) nowhere in the message.
        # Refuse here instead, naming the cause.
        if not columns:
            raise ValueError(
                f"{schema}.{table}: no columns to load. The source table's "
                f"column list came back empty, so there is nothing to COPY — "
                f"check that the source name's case matches what Oracle stored."
            )

        col_list = ", ".join(f'"{c}"' for c in columns)
        copy_sql = (
            f'COPY "{schema}"."{table}" ({col_list}) '
            f"FROM STDIN WITH (FORMAT text, DELIMITER E'\\t', NULL '\\N')"
        )

        total_rows = 0
        with self._conn.cursor() as cur:
            with cur.copy(copy_sql) as copy:
                for chunk in data_iter:
                    copy.write(chunk)
                    # count newlines as approximate row count
                    total_rows += chunk.count(b"\n")

        self._conn.commit()
        logger.debug(f"COPY loaded ~{total_rows:,} rows into {schema}.{table}")
        return total_rows

    def create_table_from_ddl(self, ddl: str) -> None:
        """Execute a CREATE TABLE statement."""
        with self._conn.cursor() as cur:
            cur.execute(ddl)
        self._conn.commit()

    def create_indexes(self, index_sqls: list[str]) -> None:
        """Create indexes concurrently (non-blocking)."""
        with self._conn.cursor() as cur:
            for sql in index_sqls:
                # inject CONCURRENTLY for non-blocking index build
                if "CREATE INDEX" in sql.upper() and "CONCURRENTLY" not in sql.upper():
                    sql = sql.replace("CREATE INDEX", "CREATE INDEX CONCURRENTLY", 1)
                cur.execute(sql)
        self._conn.commit()

    def table_exists(self, schema: str, table: str) -> bool:
        row = self.fetchone(
            "SELECT 1 FROM pg_tables WHERE schemaname=%s AND tablename=%s",
            (schema, table),
        )
        return row is not None
