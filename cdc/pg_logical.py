"""
PostgreSQL Logical Replication CDC Reader
Streams INSERT/UPDATE/DELETE events from PostgreSQL WAL using logical decoding.

Requires:
  - PostgreSQL 10+ with wal_level=logical in postgresql.conf
  - REPLICATION privilege (or superuser) to create the slot
  - psycopg (v3) installed

Decoding: the built-in ``pgoutput`` plugin, read through the SQL slot API as
binary (pg_logical_slot_peek_binary_changes) and parsed per the documented
logical replication message formats (PostgreSQL manual, "Logical Replication
Message Formats"; protocol version 1, column values in text form).

No change is lost or applied twice:

  * changes are *peeked*, never consumed on read;
  * each source transaction is yielded whole, followed by a COMMIT event —
    the chain then commits it on the target together with its checkpoint
    (commit LSN, see cdc.chain.PostgresApplier);
  * only on the next poll — when every yielded transaction has been
    committed — is the slot advanced past them (pg_replication_slot_advance);
  * after a crash between the target commit and the advance, the re-peeked
    transactions are skipped by comparing their commit LSN with ``resume_pos``
    (the checkpoint the chain hands back).

Usage::

    reader = PGLogicalReader(config, tables=["public.employees"])
    for event in reader.stream():
        print(event)
"""
from __future__ import annotations

import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, Generator, List, Optional, Tuple

from loguru import logger

from .logminer import CDCEvent, CDCOperation   # reuse event model


SLOT_NAME = "dbmigrate_cdc"
PUBLICATION = "dbmigrate_pub"
PLUGIN = "pgoutput"

_PG_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)


def lsn_to_int(lsn: str) -> int:
    """'16/B374D848' → integer."""
    hi, lo = lsn.split("/")
    return (int(hi, 16) << 32) + int(lo, 16)


def int_to_lsn(n: int) -> str:
    return f"{n >> 32:X}/{n & 0xFFFFFFFF:X}"


# ── pgoutput protocol v1 ──────────────────────────────────────────────────────

class _Buf:
    """Cursor over one binary pgoutput message (network byte order)."""

    def __init__(self, data: bytes, encoding: str = "utf-8"):
        self.d = bytes(data)
        self.i = 0
        self.enc = encoding     # pgoutput sends text in the *server* encoding

    def byte(self) -> str:
        c = self.d[self.i:self.i + 1].decode()
        self.i += 1
        return c

    def int8(self) -> int:
        v = self.d[self.i]
        self.i += 1
        return v

    def int16(self) -> int:
        (v,) = struct.unpack_from("!h", self.d, self.i)
        self.i += 2
        return v

    def int32(self) -> int:
        (v,) = struct.unpack_from("!i", self.d, self.i)
        self.i += 4
        return v

    def int64(self) -> int:
        (v,) = struct.unpack_from("!q", self.d, self.i)
        self.i += 8
        return v

    def string(self) -> str:
        end = self.d.index(b"\x00", self.i)
        s = self.d[self.i:end].decode(self.enc)
        self.i = end + 1
        return s

    def tuple_data(self, columns: List[str]) -> Dict[str, Optional[str]]:
        """TupleData → {column: text value | None}. Unchanged TOAST values
        ('u') are left out: the row keeps whatever it has on the target."""
        n = self.int16()
        row: Dict[str, Optional[str]] = {}
        for k in range(n):
            kind = self.byte()
            name = columns[k] if k < len(columns) else f"col{k}"
            if kind == "n":
                row[name] = None
            elif kind == "u":
                continue
            elif kind in ("t", "b"):
                ln = self.int32()
                raw = self.d[self.i:self.i + ln]
                self.i += ln
                row[name] = raw.decode(self.enc) if kind == "t" else raw
            else:
                raise ValueError(f"unknown tuple column kind {kind!r}")
        return row


class Relation:
    __slots__ = ("schema", "name", "columns", "key_columns")

    def __init__(self, schema, name, columns, key_columns):
        self.schema, self.name = schema, name
        self.columns, self.key_columns = columns, key_columns


class PgOutputDecoder:
    """Turns pgoutput messages into CDCEvents, transaction by transaction."""

    def __init__(self, encoding: str = "utf-8"):
        self.encoding = encoding
        self.relations: Dict[int, Relation] = {}
        self.xid = 0
        self.commit_ts: Optional[datetime] = None
        self.truncated: List[str] = []

    @staticmethod
    def _ts(micros: int) -> datetime:
        return (_PG_EPOCH + timedelta(microseconds=micros)).replace(tzinfo=None)

    def decode(self, lsn: int, data: bytes) -> Tuple[str, Optional[object]]:
        """Returns (kind, payload): ('B', None), ('C', commit end LSN),
        ('E', CDCEvent) for a row change, or ('-', None) for anything else."""
        b = _Buf(data, self.encoding)
        tag = b.byte()
        if tag == "B":
            b.int64()                                  # final LSN
            self.commit_ts = self._ts(b.int64())
            self.xid = b.int32()
            return "B", None
        if tag == "C":
            b.int8()                                   # flags
            b.int64()                                  # LSN of the commit record
            # The transaction's position is where its commit record *ends*:
            # the slot re-sends every transaction ending past its confirmed
            # position, so advancing to the commit's start re-read it forever.
            return "C", b.int64()
        if tag == "R":
            relid = b.int32()
            schema, name = b.string(), b.string()
            b.int8()                                   # replica identity setting
            cols, keys = [], []
            for _ in range(b.int16()):
                flags = b.int8()
                col = b.string()
                b.int32()                              # type oid
                b.int32()                              # typmod
                cols.append(col)
                if flags & 1:
                    keys.append(col)
            self.relations[relid] = Relation(schema, name, cols, keys)
            return "-", None
        if tag in ("I", "U", "D"):
            rel = self.relations[b.int32()]
            new, old = {}, {}
            if tag == "I":
                b.byte()                               # 'N'
                new = b.tuple_data(rel.columns)
                op = CDCOperation.INSERT
            elif tag == "U":
                kind = b.byte()
                if kind in ("K", "O"):
                    old = b.tuple_data(rel.columns)
                    kind = b.byte()                    # then 'N'
                new = b.tuple_data(rel.columns)
                op = CDCOperation.UPDATE
                if not old:
                    # key unchanged: the new row's key identifies it
                    old = {k: new[k] for k in rel.key_columns if k in new}
            else:
                b.byte()                               # 'K' or 'O'
                old = b.tuple_data(rel.columns)
                if rel.key_columns:
                    old = {k: v for k, v in old.items() if k in rel.key_columns}
                op = CDCOperation.DELETE
            return "E", CDCEvent(
                scn=lsn, timestamp=self.commit_ts or datetime.now(), operation=op,
                schema=rel.schema, table=rel.name, row_data=new, old_data=old,
                tx_id=str(self.xid))
        if tag == "T":
            nrels = b.int32()
            b.int8()
            for _ in range(nrels):
                rel = self.relations.get(b.int32())
                if rel:
                    self.truncated.append(f"{rel.schema}.{rel.name}")
            return "-", None
        return "-", None                               # O(rigin), Y(type), M(essage)


# ── Reader ────────────────────────────────────────────────────────────────────

class PGLogicalReader:
    """
    Poll a PostgreSQL logical replication slot for CDC events.

    Parameters
    ----------
    config : dict
        PG connection kwargs (host, port, database, user/username, password).
    tables : list[str]
        Table names to track (schema-qualified preferred, e.g. "public.orders").
    poll_interval : float
        Seconds between polls when idle (default 2s).
    schema : str
        Default schema if table names are unqualified.
    slot_name / publication : str
        Names of the replication slot and publication (one pair per link).
    """

    def __init__(
        self,
        config: dict,
        tables: list[str] | None = None,
        poll_interval: float = 2.0,
        schema: str = "",
        slot_name: str = SLOT_NAME,
        publication: str = PUBLICATION,
        batch_changes: int = 5000,
    ):
        self.config = config
        self.schema = schema.lower() if schema else "public"
        qualified = []
        for t in tables or []:
            t_lower = t.lower()
            qualified.append(t_lower if "." in t_lower else f"{self.schema}.{t_lower}")
        self.tables = set(qualified)
        self.poll_interval = poll_interval
        self.slot_name = slot_name
        self.publication = publication
        self.batch_changes = batch_changes
        self._stop_event = threading.Event()
        self._conn = None
        self._decoder = PgOutputDecoder()
        self._pending_ack: Optional[int] = None   # commit LSN yielded, not yet acked
        self.skip_through = 0                     # commit LSN already on the target

    # -- Public API -----------------------------------------------------------

    def get_current_scn(self) -> int:
        """Current WAL LSN as an integer (start point)."""
        cur = self._get_connection().cursor()
        cur.execute("SELECT pg_current_wal_lsn()::text")
        return lsn_to_int(cur.fetchone()[0])

    def setup(self) -> None:
        conn = self._get_connection()
        self._decoder.encoding = self._server_encoding(conn)
        self._ensure_publication(conn)
        self._ensure_slot(conn)

    def poll_once(self) -> List[List[CDCEvent]]:
        """Peek the next batch of changes; returns whole transactions (each a
        list of row events, commit LSN on every event). Nothing is consumed:
        call ``ack`` with the last applied commit LSN afterwards."""
        cur = self._get_connection().cursor()
        cur.execute(
            "SELECT lsn::text, data FROM pg_logical_slot_peek_binary_changes("
            "%s, NULL, %s, 'proto_version', '1', 'publication_names', %s)",
            (self.slot_name, self.batch_changes, self.publication))
        rows = cur.fetchall()
        txns: List[List[CDCEvent]] = []
        current: List[CDCEvent] = []
        in_txn = False
        for lsn_text, data in rows:
            kind, payload = self._decoder.decode(lsn_to_int(lsn_text), data)
            if kind == "B":
                current, in_txn = [], True
            elif kind == "E" and in_txn:
                ev = payload
                fqn = f"{ev.schema}.{ev.table}".lower()
                if not self.tables or fqn in self.tables:
                    current.append(ev)
            elif kind == "C" and in_txn:
                commit_lsn = payload
                for ev in current:
                    ev.commit_scn = commit_lsn
                if commit_lsn > self.skip_through:
                    txns.append(current)
                else:
                    self._pending_ack = max(self._pending_ack or 0, commit_lsn)
                if not current:
                    # an empty (filtered-out) transaction still moves the slot
                    self._pending_ack = max(self._pending_ack or 0, commit_lsn)
                in_txn = False
        # A transaction cut off by the batch limit is re-read next time; an
        # oversized one (bigger than the batch) needs a bigger batch.
        if in_txn and not txns and len(rows) >= self.batch_changes:
            self.batch_changes *= 2
        for t in self._decoder.truncated:
            logger.warning(f"[PG CDC] TRUNCATE on {t} is not replicated — re-load that table")
        self._decoder.truncated.clear()
        return [t for t in txns if t]

    def ack(self, commit_lsn: int) -> None:
        """Advance the slot past ``commit_lsn`` (already durable on the target)."""
        cur = self._get_connection().cursor()
        cur.execute("SELECT pg_replication_slot_advance(%s, %s::pg_lsn)",
                    (self.slot_name, int_to_lsn(commit_lsn)))

    def stream(
        self,
        start_scn: Optional[int] = None,
        resume_pos: Optional[int] = None,
        callback=None,
    ) -> Generator[CDCEvent, None, None]:
        """Yield CDC events; a COMMIT event closes every source transaction."""
        if resume_pos is not None:
            self.skip_through = int(resume_pos)
        elif start_scn is not None:
            self.skip_through = int(start_scn)
        self.setup()
        logger.info(f"PG CDC streaming slot '{self.slot_name}' "
                    f"(publication '{self.publication}')")
        try:
            while not self._stop_event.is_set():
                # Everything yielded by the previous poll has been applied and
                # committed by now (the chain commits on each COMMIT event).
                if self._pending_ack:
                    self.ack(self._pending_ack)
                    self.skip_through = max(self.skip_through, self._pending_ack)
                    self._pending_ack = None
                txns = self.poll_once()
                for txn in txns:
                    for ev in txn:
                        if callback:
                            callback(ev)
                        else:
                            yield ev
                    commit = CDCEvent(
                        scn=txn[-1].commit_scn, timestamp=txn[-1].timestamp,
                        operation=CDCOperation.COMMIT, schema="", table="",
                        row_data={}, old_data={}, tx_id=txn[-1].tx_id,
                        commit_scn=txn[-1].commit_scn)
                    if callback:
                        callback(commit)
                    else:
                        yield commit
                    self._pending_ack = txn[-1].commit_scn
                if not txns:
                    if self._pending_ack:
                        continue                      # ack the filtered-out ones now
                    self._stop_event.wait(self.poll_interval)
        finally:
            try:
                if self._conn is not None:
                    self._conn.close()
            except Exception:
                pass
            self._conn = None

    def stop(self):
        self._stop_event.set()

    def drop_slot(self) -> None:
        """Remove the slot (and stop retaining WAL for it)."""
        cur = self._get_connection().cursor()
        cur.execute("SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots "
                    "WHERE slot_name = %s", (self.slot_name,))

    # -- Internal -------------------------------------------------------------

    def _get_connection(self):
        if self._conn is None:
            import psycopg
            self._conn = psycopg.connect(
                host=self.config.get("host", "localhost"),
                port=int(self.config.get("port", 5432)),
                dbname=self.config.get("database", ""),
                user=self.config.get("user", self.config.get("username", "")),
                password=self.config.get("password", ""),
                autocommit=True,
            )
        return self._conn

    @staticmethod
    def _server_encoding(conn) -> str:
        """Python codec for the server encoding (WIN1252 → cp1252, …)."""
        (enc,) = conn.execute("SHOW server_encoding").fetchone()
        if enc.upper() == "SQL_ASCII":
            return "latin-1"            # bytes pass through unchanged
        try:
            from psycopg._encodings import pg2pyenc
            return pg2pyenc(enc.encode())
        except Exception:
            return "utf-8"

    def _ensure_slot(self, conn):
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM pg_replication_slots WHERE slot_name = %s", (self.slot_name,))
        if cur.fetchone() is None:
            cur.execute("SELECT pg_create_logical_replication_slot(%s, %s)",
                        (self.slot_name, PLUGIN))
            logger.info(f"Created replication slot '{self.slot_name}' ({PLUGIN})")

    def _ensure_publication(self, conn):
        from psycopg import sql

        cur = conn.cursor()
        cur.execute("SELECT 1 FROM pg_publication WHERE pubname = %s", (self.publication,))
        pub = sql.Identifier(self.publication)
        tables = [sql.Identifier(*t.split(".", 1)) for t in sorted(self.tables)]
        if cur.fetchone() is None:
            if tables:
                cur.execute(sql.SQL("CREATE PUBLICATION {} FOR TABLE {}").format(
                    pub, sql.SQL(", ").join(tables)))
            else:
                cur.execute(sql.SQL("CREATE PUBLICATION {} FOR ALL TABLES").format(pub))
            logger.info(f"Created publication '{self.publication}'")
            return
        # an existing publication must cover every tracked table
        cur.execute("SELECT schemaname || '.' || tablename FROM pg_publication_tables "
                    "WHERE pubname = %s", (self.publication,))
        have = {r[0].lower() for r in cur.fetchall()}
        missing = [t for t in sorted(self.tables) if t not in have]
        if missing:
            cur.execute(sql.SQL("ALTER PUBLICATION {} ADD TABLE {}").format(
                pub, sql.SQL(", ").join(sql.Identifier(*t.split(".", 1)) for t in missing)))

    @staticmethod
    def _lsn_to_int(lsn_str: str) -> int:
        try:
            return lsn_to_int(lsn_str)
        except (ValueError, TypeError, AttributeError):
            return 0
