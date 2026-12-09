"""
core/pg_incremental.py — PostgreSQL incremental sync engine.

Supports three sync modes after the initial full copy:

  1. TIMESTAMP   — WHERE {ts_col} > last_sync_time
                   Uses INSERT … ON CONFLICT DO UPDATE (upsert).
                   Requires a monotonically updated timestamp column.

  2. PK_CURSOR   — WHERE {pk_col} > last_max_pk
                   Append-only tables (IDs only ever grow).
                   Pure INSERT, no upsert needed.

  3. CDC         — PostgreSQL logical replication via pg_recvlogical / pgoutput.
                   Captures INSERT / UPDATE / DELETE from WAL.
                   Requires wal_level = logical on source and REPLICATION privilege.

Each table has its own SyncTask record (persisted as JSON).
The TaskRunner picks up pending tasks and executes them in a thread pool.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from loguru import logger

# ── Config ─────────────────────────────────────────────────────────────────────

_TASK_FILE = Path.home() / ".dbmigratepro" / "pg_sync_tasks.json"


# ── Enums ──────────────────────────────────────────────────────────────────────

class SyncMode(str, Enum):
    FULL        = "full"         # one-time binary COPY (no scheduling)
    TIMESTAMP   = "timestamp"    # recurring: WHERE ts_col > last_sync
    PK_CURSOR   = "pk_cursor"    # recurring: WHERE pk > last_pk (append-only)
    CDC         = "cdc"          # logical replication slot


class SyncStatus(str, Enum):
    PENDING  = "pending"
    RUNNING  = "running"
    OK       = "ok"
    ERROR    = "error"
    PAUSED   = "paused"


# ── SyncTask dataclass ─────────────────────────────────────────────────────────

@dataclass
class SyncTask:
    task_id:       str          = field(default_factory=lambda: str(uuid.uuid4())[:8])
    src_dsn:       str          = ""
    tgt_dsn:       str          = ""
    # src_schema / tgt_schema allow migration to a DIFFERENT schema on target
    src_schema:    str          = "public"
    tgt_schema:    str          = "public"
    # legacy: keep 'schema' as alias for src_schema for backwards compat
    schema:        str          = field(default="", init=True)
    table:         str          = ""
    mode:          SyncMode     = SyncMode.TIMESTAMP
    ts_column:     str          = "updated_at"   # for TIMESTAMP mode
    pk_column:     str          = "id"           # for PK_CURSOR / CDC upsert
    interval_sec:  int          = 300            # run every N seconds (0 = manual)
    last_sync_ts:  Optional[str]= None           # ISO timestamp of last successful sync
    last_sync_pk:  Optional[int]= None           # last max PK (PK_CURSOR mode)
    last_run_at:   Optional[str]= None           # wall-clock of last run
    rows_last_run: int          = 0
    status:        SyncStatus   = SyncStatus.PENDING
    error_msg:     str          = ""
    repl_slot:     str          = ""             # CDC replication slot name
    enabled:       bool         = True

    def __post_init__(self):
        # Backwards compat: if old 'schema' field is set, mirror to src_schema
        if self.schema and not self.src_schema:
            self.src_schema = self.schema
        if self.src_schema and not self.schema:
            self.schema = self.src_schema
        if not self.tgt_schema:
            self.tgt_schema = self.src_schema

    @property
    def fqt_src(self) -> str:
        return f'"{self.src_schema}"."{self.table}"'

    @property
    def fqt_tgt(self) -> str:
        return f'"{self.tgt_schema}"."{self.table}"'

    @property
    def fqt(self) -> str:
        """Alias for backwards compat."""
        return self.fqt_src

    def next_run_at(self) -> float:
        """Unix timestamp of next scheduled run. 0 = run immediately."""
        if not self.last_run_at or self.interval_sec <= 0:
            return 0.0
        import datetime
        try:
            last = datetime.datetime.fromisoformat(self.last_run_at).timestamp()
        except Exception:
            return 0.0
        return last + self.interval_sec


# ── Task store ─────────────────────────────────────────────────────────────────

class SyncTaskStore:
    """JSON-backed persistent store for SyncTask objects."""

    def __init__(self, path: Path = _TASK_FILE):
        self._path = path
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._tasks: Dict[str, SyncTask] = {}
        self._load()

    def _load(self):
        if self._path.exists():
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                for d in data:
                    t = SyncTask(**{
                        k: v for k, v in d.items()
                        if k in SyncTask.__dataclass_fields__
                    })
                    t.mode   = SyncMode(t.mode)
                    t.status = SyncStatus(t.status)
                    # Don't preserve RUNNING across restarts
                    if t.status == SyncStatus.RUNNING:
                        t.status = SyncStatus.PENDING
                    self._tasks[t.task_id] = t
            except Exception as e:
                logger.warning(f"[SyncStore] Load error: {e}")

    def _save(self):
        try:
            data = [asdict(t) for t in self._tasks.values()]
            self._path.write_text(
                json.dumps(data, indent=2, default=str), encoding="utf-8"
            )
        except Exception as e:
            logger.warning(f"[SyncStore] Save error: {e}")

    def all(self) -> List[SyncTask]:
        with self._lock:
            return list(self._tasks.values())

    def get(self, task_id: str) -> Optional[SyncTask]:
        with self._lock:
            return self._tasks.get(task_id)

    def upsert(self, task: SyncTask):
        with self._lock:
            self._tasks[task.task_id] = task
            self._save()

    def delete(self, task_id: str):
        with self._lock:
            self._tasks.pop(task_id, None)
            self._save()

    def update_status(self, task_id: str, status: SyncStatus,
                      error: str = "", rows: int = 0):
        import datetime
        with self._lock:
            t = self._tasks.get(task_id)
            if t:
                t.status       = status
                t.error_msg    = error
                t.rows_last_run= rows
                t.last_run_at  = datetime.datetime.now().isoformat(timespec="seconds")
                self._save()


# ── Sync helpers ───────────────────────────────────────────────────────────────

def _connect(dsn: str, autocommit: bool = False):
    import psycopg
    return psycopg.connect(
        dsn, autocommit=autocommit,
        options="-c application_name=DBMigratePro_Sync -c statement_timeout=0"
    )


def _get_all_columns(conn, schema: str, table: str) -> List[str]:
    rows = conn.execute(
        """
        SELECT attname FROM pg_attribute
        WHERE  attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped
        ORDER  BY attnum
        """,
        (f"{schema}.{table}",),
    ).fetchall()
    return [r[0] for r in rows]


def _get_pk_columns(conn, schema: str, table: str) -> List[str]:
    rows = conn.execute(
        """
        SELECT a.attname
        FROM   pg_constraint c
        JOIN   pg_attribute  a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
        WHERE  c.conrelid = %s::regclass AND c.contype = 'p'
        ORDER  BY array_position(c.conkey, a.attnum)
        """,
        (f"{schema}.{table}",),
    ).fetchall()
    return [r[0] for r in rows]


def _get_unique_columns(conn, schema: str, table: str) -> List[str]:
    """Columns of the first UNIQUE constraint — usable as an ON CONFLICT target
    when the table has no primary key."""
    rows = conn.execute(
        """
        SELECT c.conname, a.attname
        FROM   pg_constraint c
        JOIN   pg_attribute  a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
        WHERE  c.conrelid = %s::regclass AND c.contype = 'u'
        ORDER  BY c.conname, array_position(c.conkey, a.attnum)
        """,
        (f"{schema}.{table}",),
    ).fetchall()
    if not rows:
        return []
    first = rows[0][0]
    return [r[1] for r in rows if r[0] == first]


def _resolve_conflict_columns(conn, schema: str, table: str,
                              columns: List[str], configured_pk: str) -> List[str]:
    """Pick the ON CONFLICT target for an incremental upsert.

    Order: primary key → first unique constraint → a configured pk_column that
    actually exists. If none can be resolved, raise a clear error instead of
    falling back to a hardcoded "id" that may not exist on the table.
    """
    pk = _get_pk_columns(conn, schema, table)
    if pk:
        return pk
    uq = _get_unique_columns(conn, schema, table)
    if uq:
        return uq
    if configured_pk and configured_pk in columns:
        return [configured_pk]
    raise RuntimeError(
        f'Table "{schema}"."{table}" has no primary key or unique constraint to '
        f'upsert on (configured pk_column={configured_pk!r} does not exist on the '
        f'table). Incremental upsert needs a conflict key — add a PK or unique '
        f'index, or run this table in FULL mode.'
    )


def _build_upsert_sql(schema: str, table: str,
                      columns: List[str], pk_cols: List[str]) -> str:
    """
    Build: INSERT INTO t (cols) VALUES (%s,...) ON CONFLICT (pk) DO UPDATE SET non_pk=EXCLUDED.non_pk
    """
    fqt      = f'"{schema}"."{table}"'
    col_list = ", ".join(f'"{c}"' for c in columns)
    val_ph   = ", ".join("%s" for _ in columns)
    pk_list  = ", ".join(f'"{c}"' for c in pk_cols)
    updates  = ", ".join(
        f'"{c}" = EXCLUDED."{c}"'
        for c in columns if c not in pk_cols
    )
    if updates:
        conflict_clause = f"DO UPDATE SET {updates}"
    else:
        conflict_clause = "DO NOTHING"
    return (
        f"INSERT INTO {fqt} ({col_list}) VALUES ({val_ph}) "
        f"ON CONFLICT ({pk_list}) {conflict_clause}"
    )


def _do_initial_full_copy(task: SyncTask, on_log: Optional[Callable] = None) -> int:
    """Binary COPY full table. Returns bytes copied."""
    from core.pg_fast_copy import (
        PgCopyConfig, PgFastCopyEngine
    )
    def _progress(ev):
        if on_log and ev.event in ("table_done", "error"):
            on_log(ev)

    cfg = PgCopyConfig(
        src_dsn=task.src_dsn,
        tgt_dsn=task.tgt_dsn,
        schemas=[task.src_schema],
        tables=[task.table],
        workers=16,
        copy_indexes=True,
        copy_fkeys=False,    # FKs added after all tables loaded
        copy_sequences=True,
        validate=False,
        drop_target=True,    # fresh copy
        on_progress=_progress,
    )
    result = PgFastCopyEngine(cfg).run()
    return result.total_bytes


# ── Timestamp-based incremental sync ──────────────────────────────────────────

def sync_timestamp(task: SyncTask, on_log: Optional[Callable] = None) -> int:
    """
    Fetch rows WHERE ts_col > last_sync_ts and upsert into target.
    Returns row count synced.
    """
    import datetime
    src = _connect(task.src_dsn)
    tgt = _connect(task.tgt_dsn)
    try:
        columns = _get_all_columns(src, task.src_schema, task.table)
        pk_cols = _resolve_conflict_columns(src, task.src_schema, task.table, columns, task.pk_column)
        upsert  = _build_upsert_sql(task.tgt_schema, task.table, columns, pk_cols)
        col_list= ", ".join(f'"{c}"' for c in columns)

        # Verify the configured ts_column actually exists. If not, auto-detect
        # the best timestamp column on the source table. If none exists, fail
        # with a human-readable message instead of letting Postgres throw
        # `column "updated_at" does not exist`.
        if task.ts_column not in columns:
            detected = detect_ts_column(task.src_dsn, task.src_schema, task.table)
            if not detected:
                raise RuntimeError(
                    f'Table "{task.src_schema}"."{task.table}" has no '
                    f"timestamp column suitable for TIMESTAMP-mode incremental "
                    f"sync (configured ts_column={task.ts_column!r} does not "
                    f"exist, and no fallback timestamptz column found). "
                    f"Switch this task to PK_CURSOR or FULL mode."
                )
            if on_log:
                on_log(
                    f"ts_column={task.ts_column!r} not found on "
                    f"{task.src_schema}.{task.table}; auto-detected {detected!r}"
                )
            task.ts_column = detected

        last_ts = task.last_sync_ts or "1970-01-01 00:00:00"
        fqt_src = task.fqt_src

        # >= , not > : a row committed later with a timestamp equal to the
        # watermark (same second, a slow transaction) was skipped for good.
        # Re-reading the boundary rows is harmless — the write is an upsert.
        fetch_sql = (
            f'SELECT {col_list} FROM {fqt_src} '
            f'WHERE "{task.ts_column}" >= %s '
            f'ORDER BY "{task.ts_column}" ASC'
        )
        ts_idx = columns.index(task.ts_column)
        BATCH = 5_000
        total = 0
        new_ts = None
        # server-side cursor: a big day is streamed, not held in memory
        with src.cursor(name=f"dbmp_ts_{task.task_id}") as scur, tgt.cursor() as cur:
            scur.execute(fetch_sql, (last_ts,))
            while True:
                batch = scur.fetchmany(BATCH)
                if not batch:
                    break
                cur.executemany(upsert, batch)
                tgt.commit()
                total += len(batch)
                hi = max((r[ts_idx] for r in batch if r[ts_idx] is not None), default=None)
                if hi is not None and (new_ts is None or hi > new_ts):
                    new_ts = hi
                if on_log:
                    on_log(f"Upserted {total:,} rows into {task.fqt_tgt}")
        if not total and on_log:
            on_log(f"No new rows since {last_ts}")
        if new_ts is not None:
            task.last_sync_ts = (
                new_ts.isoformat() if hasattr(new_ts, "isoformat") else str(new_ts)
            )
        return total

    finally:
        src.close()
        tgt.close()


# ── PK cursor incremental (append-only) ───────────────────────────────────────

def sync_pk_cursor(task: SyncTask, on_log: Optional[Callable] = None) -> int:
    """
    Fetch rows WHERE pk_col > last_max_pk (append-only tables).
    Returns row count synced.
    """
    src = _connect(task.src_dsn)
    tgt = _connect(task.tgt_dsn)
    try:
        columns = _get_all_columns(src, task.src_schema, task.table)
        col_list= ", ".join(f'"{c}"' for c in columns)
        fqt_src = task.fqt_src
        fqt_tgt = task.fqt_tgt
        last_pk = task.last_sync_pk or 0

        rows = src.execute(
            f'SELECT {col_list} FROM {fqt_src} '
            f'WHERE "{task.pk_column}" > %s '
            f'ORDER BY "{task.pk_column}" ASC',
            (last_pk,),
        ).fetchall()

        if not rows:
            return 0

        pk_idx = columns.index(task.pk_column)
        col_def  = ", ".join(f'"{c}"' for c in columns)
        val_ph   = ", ".join("%s" for _ in columns)
        insert   = f'INSERT INTO {fqt_tgt} ({col_def}) VALUES ({val_ph}) ON CONFLICT DO NOTHING'

        BATCH = 10_000
        total = 0
        with tgt.cursor() as cur:
            for i in range(0, len(rows), BATCH):
                batch = rows[i: i + BATCH]
                cur.executemany(insert, batch)
                tgt.commit()
                total += len(batch)

        task.last_sync_pk = int(max(r[pk_idx] for r in rows))
        if on_log:
            on_log(f"Inserted {total:,} new rows into {task.fqt_tgt} (last pk={task.last_sync_pk})")
        return total

    finally:
        src.close()
        tgt.close()


# ── CDC via PostgreSQL logical replication ─────────────────────────────────────

def setup_cdc_slot(task: SyncTask) -> str:
    """
    Create the task's publication and logical replication slot on the source.
    Returns the slot name.
    Requires: wal_level=logical on source, REPLICATION privilege.
    (PostgreSQL has no CREATE PUBLICATION IF NOT EXISTS — the old statement
    failed, so CDC tasks could never start; cdc.pg_logical checks first.)
    """
    from cdc.pg_logical import PGLogicalReader

    slot_name = f"dbmp_{task.src_schema}_{task.table}_{task.task_id}"[:63]
    reader = PGLogicalReader(_reader_config(task.src_dsn),
                             tables=[f"{task.src_schema}.{task.table}"],
                             slot_name=slot_name,
                             publication=f"dbmp_pub_{task.task_id}"[:63])
    try:
        reader.setup()
    finally:
        if reader._conn is not None:
            reader._conn.close()
    logger.info(f"[CDC] Slot '{slot_name}' / publication 'dbmp_pub_{task.task_id}' ready")
    task.repl_slot = slot_name
    return slot_name


def _reader_config(dsn: str) -> dict:
    from psycopg.conninfo import conninfo_to_dict
    d = conninfo_to_dict(dsn)
    return {"host": d.get("host", "localhost"), "port": d.get("port", 5432),
            "database": d.get("dbname", ""), "user": d.get("user", ""),
            "password": d.get("password", "")}


def sync_cdc(task: SyncTask, on_log: Optional[Callable] = None,
             max_messages: int = 10_000) -> int:
    """
    Apply the changes waiting in the task's logical replication slot.

    The pgoutput stream is decoded by cdc.pg_logical; each source transaction
    is applied by cdc.chain.PostgresApplier and committed together with its
    checkpoint, and only then is the slot advanced past it. (This used to
    consume the slot, apply nothing and report the messages as applied.)

    Returns the number of row changes applied.
    """
    from cdc.chain import PostgresApplier
    from cdc.pg_logical import PGLogicalReader

    if not task.repl_slot:
        setup_cdc_slot(task)
    cfg = _reader_config

    reader = PGLogicalReader(cfg(task.src_dsn), tables=[f"{task.src_schema}.{task.table}"],
                             slot_name=task.repl_slot,
                             publication=f"dbmp_pub_{task.task_id}"[:63],
                             batch_changes=max_messages)
    applier = PostgresApplier(cfg(task.tgt_dsn), link_name=f"pgsync_{task.task_id}")
    applied = 0
    try:
        reader.setup()
        ckpt = applier.read_checkpoint()
        if ckpt:
            reader.skip_through = ckpt
        last = None
        for txn in reader.poll_once():
            for ev in txn:
                if not applier.apply(ev, task.fqt_tgt):
                    raise RuntimeError(f"apply failed at LSN {ev.scn}; slot not advanced")
                applied += 1
            applier.commit()
            last = txn[-1].commit_scn
        if reader._pending_ack:
            last = max(last or 0, reader._pending_ack)
        if last:
            reader.ack(last)
        if on_log:
            on_log(f"CDC: applied {applied:,} row change(s) to {task.fqt_tgt}")
        return applied
    finally:
        try:
            if applier._conn is not None:
                applier._conn.close()
            if reader._conn is not None:
                reader._conn.close()
        except Exception:
            pass


# ── TaskRunner ─────────────────────────────────────────────────────────────────

class TaskRunner:
    """
    Background scheduler: polls the SyncTaskStore and executes due tasks.
    Uses a single background thread + per-task executor threads.
    """

    def __init__(
        self,
        store: SyncTaskStore,
        on_task_update: Optional[Callable] = None,
        max_concurrent: int = 4,
    ):
        self._store          = store
        self._on_update      = on_task_update
        self._max_concurrent = max_concurrent
        self._running        = False
        self._thread: Optional[threading.Thread] = None
        self._active: Dict[str, threading.Thread] = {}

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread  = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        logger.info("[TaskRunner] Started")

    def stop(self):
        self._running = False
        logger.info("[TaskRunner] Stopped")

    def run_now(self, task_id: str):
        """Force a task to run immediately regardless of schedule."""
        task = self._store.get(task_id)
        if task and task_id not in self._active:
            self._execute(task)

    def _loop(self):
        while self._running:
            now = time.time()
            for task in self._store.all():
                if (
                    task.enabled
                    and task.status != SyncStatus.RUNNING
                    and task.interval_sec > 0
                    and task.task_id not in self._active
                    and len(self._active) < self._max_concurrent
                    and task.next_run_at() <= now
                ):
                    self._execute(task)
            # Clean finished threads
            for tid in list(self._active):
                if not self._active[tid].is_alive():
                    del self._active[tid]
            time.sleep(5)

    def _execute(self, task: SyncTask):
        t = threading.Thread(
            target=self._run_task, args=(task,), daemon=True
        )
        self._active[task.task_id] = t
        t.start()

    def _run_task(self, task: SyncTask):
        self._store.update_status(task.task_id, SyncStatus.RUNNING)
        if self._on_update:
            self._on_update(task.task_id, SyncStatus.RUNNING, "")

        logs = []
        def _log(msg):
            logs.append(str(msg))
            if self._on_update:
                self._on_update(task.task_id, SyncStatus.RUNNING, str(msg))

        try:
            import datetime
            # Check if target table has data (initial full copy needed?)
            tgt = _connect(task.tgt_dsn)
            try:
                cnt = tgt.execute(
                    f"SELECT COUNT(*) FROM {task.fqt_tgt}"
                ).fetchone()
                target_rows = cnt[0] if cnt else 0
            except Exception:
                target_rows = 0
            finally:
                tgt.close()

            if target_rows == 0 or task.mode == SyncMode.FULL:
                _log(f"Initial full copy for {task.fqt_src} → {task.fqt_tgt}…")
                _do_initial_full_copy(task, _log)
                task.last_sync_ts = datetime.datetime.now().isoformat(timespec="seconds")
                self._store.upsert(task)
                rows = -1   # full copy, rows unknown
            elif task.mode == SyncMode.TIMESTAMP:
                rows = sync_timestamp(task, _log)
                self._store.upsert(task)   # persist updated last_sync_ts
            elif task.mode == SyncMode.PK_CURSOR:
                rows = sync_pk_cursor(task, _log)
                self._store.upsert(task)
            elif task.mode == SyncMode.CDC:
                rows = sync_cdc(task, _log)
            else:
                rows = 0

            self._store.update_status(task.task_id, SyncStatus.OK, rows=max(rows, 0))
            if self._on_update:
                self._on_update(task.task_id, SyncStatus.OK, "\n".join(logs[-3:]))

        except Exception as e:
            # A configuration error will not fix itself by running again. Left
            # enabled, such a task re-fails on every tick and every app start,
            # filling the log with the same line forever — which buries the
            # transient failures that do deserve a retry. Park it instead, so
            # it shows as PAUSED with the reason and waits for a human.
            if _is_permanent_failure(e):
                logger.error(
                    f"[TaskRunner] Task {task.task_id} paused — needs "
                    f"configuration, not a retry: {e}"
                )
                task.enabled = False
                self._store.upsert(task)
                self._store.update_status(task.task_id, SyncStatus.PAUSED, str(e))
                if self._on_update:
                    self._on_update(task.task_id, SyncStatus.PAUSED, str(e))
            else:
                logger.error(f"[TaskRunner] Task {task.task_id} failed: {e}")
                self._store.update_status(task.task_id, SyncStatus.ERROR, str(e))
                if self._on_update:
                    self._on_update(task.task_id, SyncStatus.ERROR, str(e))


#: Failures that describe the task's own configuration rather than a passing
#: condition. Retrying these produces the identical error indefinitely.
_PERMANENT_FAILURE_MARKERS = (
    "has no primary key or unique constraint",
    "does not exist on the table",
    "unknown sync mode",
    "no timestamp column",
    "password authentication failed",
)

#: Server-side refusals naming an object the task points at that is not there:
#: a dropped or mistyped database or login role. A missing table stays out on
#: purpose — the initial copy can still create it.
_PERMANENT_FAILURE_PATTERNS = (
    re.compile(r'\b(database|role) "[^"]*" does not exist'),
)


def _is_permanent_failure(exc: Exception) -> bool:
    """True when re-running the task cannot possibly change the outcome."""
    text = str(exc).lower()
    return (any(marker in text for marker in _PERMANENT_FAILURE_MARKERS)
            or any(p.search(text) for p in _PERMANENT_FAILURE_PATTERNS))


# ── DB introspection helpers ───────────────────────────────────────────────────

def list_schemas(dsn: str) -> List[str]:
    """Return user schemas from source DB."""
    conn = _connect(dsn)
    try:
        rows = conn.execute(
            """
            SELECT nspname FROM pg_namespace
            WHERE  nspname NOT IN ('pg_catalog','information_schema',
                                   'pg_toast','pg_temp_1','pg_toast_temp_1')
              AND  nspname NOT LIKE %s
            ORDER  BY nspname
            """,
            ("pg_%",),
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        conn.close()


def list_tables(dsn: str, schema: str) -> List[Tuple[str, int, str, str, str]]:
    """
    Return [(table_name, estimated_rows, size_pretty, ts_col, pk_col), ...].

    ts_col — best timestamp column for incremental sync, "" if none found.
    pk_col — first primary-key column, "" if no PK.

    Both are detected via bulk pg_catalog queries (single round-trip each)
    so the call is fast even for schemas with many tables.
    """
    from collections import defaultdict

    # Preferred timestamp column names, in priority order
    _TS_PREFERRED = [
        "updated_at", "modified_at", "updated", "modified",
        "last_update", "last_updated", "update_time",
        "modified_date", "updated_date", "ts", "created_at",
    ]

    conn = _connect(dsn)
    try:
        # ── 1. Basic table info ───────────────────────────────────────────────
        table_rows = conn.execute(
            """
            SELECT
                c.relname,
                GREATEST(c.reltuples::BIGINT, 0),
                pg_size_pretty(pg_total_relation_size(c.oid))
            FROM   pg_class c
            JOIN   pg_namespace n ON n.oid = c.relnamespace
            WHERE  c.relkind = 'r' AND n.nspname = %s
            ORDER  BY c.relpages DESC
            """,
            (schema,),
        ).fetchall()

        if not table_rows:
            return []

        # ── 2. Bulk detect timestamp columns for every table in schema ────────
        ts_rows = conn.execute(
            """
            SELECT c.relname, a.attname
            FROM   pg_class c
            JOIN   pg_namespace n  ON n.oid = c.relnamespace
            JOIN   pg_attribute a  ON a.attrelid = c.oid
            WHERE  c.relkind = 'r'
              AND  n.nspname = %s
              AND  a.attnum > 0
              AND  NOT a.attisdropped
              AND  format_type(a.atttypid, a.atttypmod) LIKE 'timestamp%%'
            ORDER  BY c.relname, a.attnum
            """,
            (schema,),
        ).fetchall()

        # ── 3. Bulk detect primary-key columns ────────────────────────────────
        pk_rows = conn.execute(
            """
            SELECT c.relname, a.attname
            FROM   pg_constraint con
            JOIN   pg_class c  ON c.oid = con.conrelid
            JOIN   pg_namespace n ON n.oid = c.relnamespace
            JOIN   pg_attribute a ON a.attrelid = c.oid
                   AND a.attnum = ANY(con.conkey)
            WHERE  con.contype = 'p'
              AND  n.nspname = %s
              AND  c.relkind = 'r'
            ORDER  BY c.relname, array_position(con.conkey, a.attnum)
            """,
            (schema,),
        ).fetchall()

        # ── Build lookup maps ─────────────────────────────────────────────────
        ts_map: dict = defaultdict(list)
        for tbl, col in ts_rows:
            ts_map[tbl].append(col)

        pk_map: dict = {}          # table → first PK column only
        for tbl, col in pk_rows:
            if tbl not in pk_map:
                pk_map[tbl] = col

        # ── Assemble result ───────────────────────────────────────────────────
        result = []
        for relname, est_rows, size_pretty in table_rows:
            candidates = ts_map.get(relname, [])
            ts_col = ""
            for pref in _TS_PREFERRED:
                if pref in candidates:
                    ts_col = pref
                    break
            if not ts_col and candidates:
                ts_col = candidates[0]   # first timestamp col found

            pk_col = pk_map.get(relname, "")
            result.append((relname, int(est_rows), size_pretty, ts_col, pk_col))

        return result
    finally:
        conn.close()


def detect_ts_column(dsn: str, schema: str, table: str) -> Optional[str]:
    """
    Auto-detect a timestamp column suitable for incremental sync.
    Preference: updated_at > modified_at > created_at > any timestamptz
    """
    conn = _connect(dsn)
    try:
        rows = conn.execute(
            """
            SELECT attname, format_type(atttypid, atttypmod)
            FROM   pg_attribute
            WHERE  attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped
            ORDER  BY attnum
            """,
            (f"{schema}.{table}",),
        ).fetchall()
        ts_cols = [(n, t) for n, t in rows if "timestamp" in t.lower()]
        preferred = ["updated_at", "modified_at", "updated", "modified", "created_at"]
        for pref in preferred:
            if any(n == pref for n, _ in ts_cols):
                return pref
        return ts_cols[0][0] if ts_cols else None
    finally:
        conn.close()


def detect_pk_column(dsn: str, schema: str, table: str) -> Optional[str]:
    """Return first PK column, or 'id' if none."""
    cols = _get_pk_columns(_connect(dsn), schema, table)
    return cols[0] if cols else "id"
