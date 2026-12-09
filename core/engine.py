"""
Flash Migration Engine — the central orchestrator.
Coordinates: schema convert → partition → extract → load → validate → CDC.
"""
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import pyarrow as pa
from loguru import logger

from .arrow_buffer import ArrowBufferManager
from .auto_scaler import AutoScaler
from .checkpoint import CheckpointManager
from .extractor import ParallelExtractor
from .loader import ParallelLoader
from .partition import PartitionSplitter
from .resource_monitor import ResourceMonitor
from .type_mapper import TypeMapper

from connectors import db_family, is_document_target


_LOB_TYPE_TOKENS = ("CLOB", "NCLOB", "BLOB", "LONG", "XMLTYPE", "BFILE")


def _columns_have_lob(columns) -> bool:
    """True if any column is a LOB type whose payload rides in every fetched
    row (CLOB/NCLOB/BLOB/LONG/XMLType/BFILE). Such tables must use a small
    fetch batch or the Oracle read buffer blows up memory and stalls."""
    for c in columns or []:
        dt = (getattr(c, "data_type", "") or "").upper()
        if any(tok in dt for tok in _LOB_TYPE_TOKENS):
            return True
    return False


def _warn_non_utf8_target(tgt_conn, job_id: str) -> Optional[str]:
    """Warn before the load when the target database is not UTF8.

    The pipe sends UTF8; a WIN1252 / LATIN1 database rejects any character it
    has no code for, and the whole chunk holding it fails mid-load with
    `character with byte sequence ... has no equivalent in encoding "WIN1252"`.
    A default Windows install creates exactly such a database. Returns the
    encoding when it is not UTF8 (for tests), else None."""
    try:
        enc = (tgt_conn.fetchall("SHOW server_encoding") or [[""]])[0][0]
    except Exception:
        return None
    if str(enc).upper() in ("UTF8", "UTF-8", ""):
        return None
    logger.warning(
        f"[{job_id}] Target database encoding is {enc}, not UTF8: any character "
        f"outside {enc} fails the chunk holding it. Use a database created "
        f"WITH ENCODING 'UTF8' for a full-fidelity copy.")
    return str(enc)


def _copy_type_hint(data_type: str):
    """Classify a source column's type for the direct-pipe COPY formatter.

    Returns ``"array"`` for PG array types (``int[]``, ``text[]``), ``"json"``
    for json/jsonb, else ``None`` (scalar). Used so a Python list is formatted
    as a PG array literal vs JSON text correctly.
    """
    d = (data_type or "").strip().lower()
    if d.endswith("[]") or d.startswith("array") or d == "array":
        return "array"
    # Oracle 23ai VECTOR arrives from the driver as array.array; it is loaded
    # into a DOUBLE PRECISION[] column.
    if d.startswith("vector"):
        return "array"
    if d in ("json", "jsonb"):
        return "json"
    return None


@dataclass
class MigrationConfig:
    # Source
    source_connector_cls: type
    source_config: dict
    source_schema: str
    source_table: str

    # Target
    target_connector_cls: type
    target_config: dict
    target_schema: str
    target_table: str

    # Performance
    num_workers: int = 64
    batch_size: int = 10_000
    source_db_type: str = "oracle"
    target_db_type: str = "postgres"

    # Options
    enable_checkpoint: bool = True
    enable_validation: bool = False
    drop_target_if_exists: bool = False
    job_id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])

    # Phase control
    # skip_post_data=True → omit Step 5 (indexes, FKs, triggers).
    # Use this when the caller wants to apply post-data objects itself
    # after ALL tables are loaded (avoids FK violations during bulk insert).
    skip_post_data: bool = False
    # schema_only=True → create the target table (and its sequences) and stop:
    # no partitioning, no rows. Post-data still follows (here, or in the
    # caller's phase 2 when skip_post_data is set), so the result is the
    # full structure, empty — "metadata only".
    schema_only: bool = False

    # Transform: optional WHERE clause filter from Transform node
    # e.g. "product_id >= 350" — applied during data extraction
    where_clause: str = ""

    # v1.1 Merkle validation (Pro+ only)
    # enable_merkle=True: hash target rows inline during COPY, then run a
    # separate source hash pass, compare roots, and persist the report.
    # Default False — opt-in, backward-compatible.
    enable_merkle: bool = False
    # Directory where merkle roots + HTML report are written.
    # Defaults to <project_dir>/05_validation/ when None.
    merkle_validation_dir: Optional[Path] = None


@dataclass
class MigrationStats:
    job_id: str
    source_table: str
    target_table: str
    total_rows: int = 0
    rows_extracted: int = 0
    rows_loaded: int = 0
    chunks_total: int = 0
    chunks_done: int = 0
    chunks_failed: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    error: Optional[str] = None
    current_step: str = ""
    steps_done: list = field(default_factory=list)
    target_ddl: str = ""   # CREATE TABLE DDL applied to target — surfaced for project artifact export
    merkle_match: Optional[bool] = None   # v1.1 — True=roots match, False=mismatch, None=not run
    indexes_created: int = 0              # document-target: indexes built from source keys
    target_row_count: Optional[int] = None   # document-target: docs counted in target after load
    count_match: Optional[bool] = None    # document-target: target count == rows loaded
    source_row_count: Optional[int] = None   # counted after the load, for verification
    #: True when source and target counts were compared and agreed; False when
    #: the comparison could not run. None means it was never attempted. An
    #: unverified load is not a verified one, so False is not a pass.
    count_verified: Optional[bool] = None

    @property
    def elapsed_sec(self) -> float:
        end = self.finished_at or time.time()
        return end - self.started_at

    @property
    def throughput_rows_per_sec(self) -> float:
        if self.elapsed_sec == 0:
            return 0
        return self.rows_loaded / self.elapsed_sec

    @property
    def progress_pct(self) -> float:
        if self.chunks_total == 0:
            return 0
        return round(self.chunks_done / self.chunks_total * 100, 1)

    @property
    def status(self) -> str:
        if self.error:
            return "failed"
        if self.finished_at:
            return "done"
        return "running"


class FlashMigrationEngine:
    """
    Orchestrates a full Flash Migration:
    1. Schema introspection on source
    2. DDL conversion and target table creation
    3. Table partitioning
    4. Parallel extract + parallel load (pipelined)
    5. Checkpoint management
    6. Optional: data validation
    """

    def __init__(self, config: MigrationConfig):
        self.cfg = config
        self.stats = MigrationStats(
            job_id=config.job_id,
            source_table=f"{config.source_schema}.{config.source_table}",
            target_table=f"{config.target_schema}.{config.target_table}",
        )
        self._progress_cb: Optional[Callable] = None
        self._resource_monitor = ResourceMonitor(interval_sec=2.0)
        self._auto_scaler = AutoScaler()
        self._auto_scaling_enabled = True

    def on_progress(self, callback: Callable[[MigrationStats], None]) -> None:
        """Register a callback to receive live progress updates."""
        self._progress_cb = callback

    def _emit_progress(self) -> None:
        if self._progress_cb:
            try:
                self._progress_cb(self.stats)
            except Exception:
                pass

    @property
    def resource_monitor(self) -> ResourceMonitor:
        return self._resource_monitor

    # ────────────────────────────────────────────────
    # Main entry point
    # ────────────────────────────────────────────────
    def run(self) -> MigrationStats:
        """
        Execute the full Flash Migration pipeline (6 steps).
        Returns MigrationStats on completion.
        """
        from schema.metadata_migrator import MetadataMigrator
        ConnectionConfig = (
            __import__("connectors.base", fromlist=["ConnectionConfig"])
            .ConnectionConfig
        )

        cfg = self.cfg
        logger.info(f"[{cfg.job_id}] Flash Migration started: "
                    f"{cfg.source_schema}.{cfg.source_table} → "
                    f"{cfg.target_schema}.{cfg.target_table}")

        try:
            self._resource_monitor.start()

            # ── Step 1/6: Full schema introspection ───────────────────
            self.stats.current_step = "Step 1/6: Schema introspection"
            logger.info(f"[{cfg.job_id}] {self.stats.current_step}")
            self._emit_progress()

            src_conn = cfg.source_connector_cls(
                ConnectionConfig(**cfg.source_config)
            )
            src_conn.connect()
            full_meta = src_conn.get_full_table_meta(cfg.source_schema, cfg.source_table)
            self.stats.total_rows = full_meta.row_count
            logger.info(
                f"[{cfg.job_id}] Source: {full_meta.row_count:,} rows, "
                f"{full_meta.size_bytes / 1024**3:.2f} GB, "
                f"{len(full_meta.columns)} columns, "
                f"{len(full_meta.indexes)} indexes, "
                f"{len(full_meta.foreign_keys)} FKs, "
                f"{len(full_meta.sequences)} sequences, "
                f"{len(full_meta.triggers)} triggers"
            )
            # A table with no readable columns is not migratable, and every
            # step after this one treats the empty list as "nothing to do"
            # rather than as a failure: the target DDL became a legal
            # zero-column PostgreSQL table, `COPY ... () FROM STDIN` failed
            # once per chunk with a bare syntax error, and only the row-count
            # check at the very end noticed that 4,217 rows had not moved.
            # Fail here, where the cause is still visible.
            # From here on, use the names the source actually stores, not the
            # ones the caller typed. Introspection resolves case (Oracle keeps
            # a quoted identifier verbatim); every later step builds SQL from
            # these, so leaving the typed spelling in place meant metadata was
            # read for one name and rows were selected from another.
            if full_meta.schema and full_meta.name:
                cfg.source_schema, cfg.source_table = full_meta.schema, full_meta.name

            if not full_meta.columns:
                raise RuntimeError(
                    f"{cfg.source_schema}.{cfg.source_table}: no columns found "
                    f"on the source. Oracle stores a quoted identifier exactly "
                    f"as written, so check the name's case; a table whose every "
                    f"column is SET UNUSED reads the same way."
                )

            self.stats.steps_done.append("introspection")
            self._emit_progress()

            # ── Auto-tune performance for large tables ────────────────────
            _tuned_workers, _tuned_batch = self._auto_tune(full_meta)
            # Only override if the caller left defaults (64 workers / 10 000 batch)
            # so that explicit user settings in the Performance tab are respected.
            if cfg.num_workers == 64:
                cfg.num_workers = _tuned_workers
            if cfg.batch_size == 10_000:
                cfg.batch_size = _tuned_batch

            # ── LOB guard ─────────────────────────────────────────────────
            # Tables with LOB columns (CLOB/NCLOB/BLOB/LONG/XMLType/BFILE)
            # carry the full payload of every LOB in each fetched row. The
            # Oracle reader sizes its fetch buffer by the batch size, so a
            # large auto-tuned batch (tens of thousands) × several LOBs blows
            # up memory and stalls the workers. Cap the batch/worker count hard
            # and pin them (disable auto-scaling) when LOBs are present.
            if _columns_have_lob(full_meta.columns):
                _capped_batch = min(cfg.batch_size, 500)
                _capped_workers = min(cfg.num_workers, 4)
                if (_capped_batch, _capped_workers) != (cfg.batch_size, cfg.num_workers):
                    logger.info(
                        f"[{cfg.job_id}] LOB columns detected — capping batch "
                        f"{cfg.batch_size:,}→{_capped_batch:,}, workers "
                        f"{cfg.num_workers}→{_capped_workers} to bound fetch memory"
                    )
                cfg.batch_size = _capped_batch
                cfg.num_workers = _capped_workers
                self._auto_scaling_enabled = False   # keep the small LOB batch stable

            logger.info(
                f"[{cfg.job_id}] Performance: {cfg.num_workers} workers, "
                f"{cfg.batch_size:,} rows/batch"
                + (
                    f"  (auto-tuned for {full_meta.size_bytes / 1024**3:.1f} GB)"
                    if full_meta.size_bytes else ""
                )
            )

            # ── Step 2/6: Pre-data objects (sequences, CREATE TABLE) ──
            self.stats.current_step = "Step 2/6: Creating table DDL..."
            logger.info(f"[{cfg.job_id}] {self.stats.current_step}")
            self._emit_progress()

            type_mapper = TypeMapper(cfg.source_db_type, cfg.target_db_type)

            tgt_conn = cfg.target_connector_cls(
                ConnectionConfig(**cfg.target_config)
            )
            tgt_conn.connect()

            # Auto-create target schema if it doesn't exist.
            # Each database has different syntax; Oracle schemas are user accounts
            # and cannot be created with CREATE SCHEMA — they must already exist.
            _tgt_db = db_family(cfg.target_db_type)
            try:
                if _tgt_db == "postgres":
                    tgt_conn.fetchall(
                        f'CREATE SCHEMA IF NOT EXISTS "{cfg.target_schema}"'
                    )
                elif _tgt_db in ("mysql", "mariadb"):
                    tgt_conn.fetchall(
                        f"CREATE DATABASE IF NOT EXISTS `{cfg.target_schema}`"
                    )
                elif _tgt_db == "mssql":
                    tgt_conn.fetchall(
                        f"IF SCHEMA_ID('{cfg.target_schema}') IS NULL "
                        f"EXEC('CREATE SCHEMA [{cfg.target_schema}]')"
                    )
                # Oracle: schema == user account — must be pre-created by a DBA.
                # Snowflake / BigQuery / Redshift: use their own schema creation APIs.
                # For any other target, skip silently — assume schema exists.
            except Exception as _schema_err:
                # Tables run in parallel, and CREATE SCHEMA IF NOT EXISTS is not
                # race-safe in PostgreSQL: the loser gets a duplicate-key error.
                # The schema exists then, but the failed statement left this
                # connection's transaction aborted, and the table's CREATE that
                # followed failed with "current transaction is aborted" — a
                # random table lost per run. Roll back so the run continues.
                try:
                    if getattr(tgt_conn, "_conn", None) is not None:
                        tgt_conn._conn.rollback()
                except Exception:
                    pass
                logger.warning(
                    f"[{cfg.job_id}] Target schema creation skipped "
                    f"({_tgt_db}): {_schema_err}"
                )

            if _tgt_db == "postgres":
                _warn_non_utf8_target(tgt_conn, cfg.job_id)

            def _meta_progress(step, detail):
                self.stats.current_step = f"Step 2/6: {step}"
                self._emit_progress()

            _doc_target = is_document_target(cfg.target_db_type)

            if _doc_target:
                # Document target (MongoDB): no relational DDL — create the
                # collection (drop first if requested) and skip CREATE TABLE /
                # sequences entirely. Rows become typed documents in Step 4.
                self.stats.current_step = "Step 2/6: Creating collection..."
                self._emit_progress()
                tgt_conn.create_collection(
                    cfg.target_table,
                    drop_if_exists=cfg.drop_target_if_exists,
                )
                target_ddl = ""
                logger.info(
                    f"[{cfg.job_id}] Document target — collection "
                    f"'{cfg.target_table}' ready (relational DDL skipped)"
                )
            else:
                meta_migrator = MetadataMigrator(
                    source_conn=src_conn,
                    target_conn=tgt_conn,
                    source_db_type=cfg.source_db_type,
                    target_db_type=cfg.target_db_type,
                    progress_cb=_meta_progress,
                )

                target_ddl = meta_migrator.apply_pre_data(
                    full_meta=full_meta,
                    target_schema=cfg.target_schema,
                    target_table=cfg.target_table,
                    type_mapper=type_mapper,
                    drop_if_exists=cfg.drop_target_if_exists,
                )
            self.stats.target_ddl = target_ddl or ""

            # Build Arrow schema for in-memory transport.
            # src_columns — names as they exist in the source DB (e.g. Oracle UPPERCASE).
            # tgt_columns — names as they exist in the target table (PG lowercases).
            # The extractor must use src_columns in its SELECT; the loader must use
            # tgt_columns in its COPY/INSERT column list.
            #
            # Document targets (MongoDB) have no source→target SQL type map, so the
            # plain type_mapper would fall back to TEXT for EVERY column and the
            # Arrow batch would arrive all-strings — destroying type fidelity
            # (numbers, dates, BLOB→Binary). Derive the transport schema through
            # the well-tested source→postgres map instead, so NUMBER→int/numeric,
            # DATE→date, TIMESTAMP→timestamp, BLOB→binary, CLOB→text flow correctly
            # into typed documents.
            _schema_mapper = type_mapper
            if _doc_target:
                _schema_mapper = TypeMapper(cfg.source_db_type, "postgres")
            arrow_schema, src_columns = self._build_arrow_schema(
                full_meta, _schema_mapper, prefer_decimal=_doc_target
            )
            if db_family(cfg.target_db_type) == "postgres":
                tgt_columns = [c.lower() for c in src_columns]
            else:
                tgt_columns = list(src_columns)

            self.stats.steps_done.append("pre_data")
            self._emit_progress()

            tgt_conn.disconnect()

            if cfg.schema_only:
                # Metadata only: the table now exists with every column; no
                # rows are read or written. Post-data (keys, indexes, FKs,
                # triggers) is applied below or by the caller as usual.
                try:
                    src_conn.disconnect()
                except Exception:
                    pass
                if not cfg.skip_post_data:
                    self._apply_post_data_now(cfg, full_meta)
                self.stats.steps_done.append("schema_only")
                self.stats.current_step = "Done"
                self.stats.finished_at = time.time()
                logger.success(f"[{cfg.job_id}] Structure created, no data loaded: "
                               f"{cfg.target_schema}.{cfg.target_table}")
                return self.stats

            # ── Step 3/6: Partitioning ────────────────────────────────
            # Reuse the existing source connection instead of creating a new
            # one — avoids an extra Oracle connect() that can hang/timeout.
            self.stats.current_step = f"Step 3/6: Partitioning into {cfg.num_workers} chunks"
            logger.info(f"[{cfg.job_id}] {self.stats.current_step}")
            self._emit_progress()

            splitter = PartitionSplitter(
                connector=src_conn,
                num_workers=cfg.num_workers,
            )
            # Reconnect if the source was closed (shouldn't be, but safety)
            if not getattr(src_conn, '_conn', None):
                src_conn.connect()

            _src_db = cfg.source_db_type.lower()
            # Cloud DB types map to their engine type for partitioning
            _engine_type = _src_db.split("_")[-1] if "_" in _src_db else _src_db
            if _engine_type in ("pg", "postgres", "postgresql"):
                _engine_type = "postgres"
            elif _engine_type in ("mysql", "mariadb"):
                _engine_type = "mysql"

            if _engine_type == "oracle":
                partitions = splitter.split_oracle(cfg.source_table, cfg.source_schema)
            elif _engine_type == "postgres":
                partitions = splitter.split_postgres(cfg.source_table, cfg.source_schema)
            elif _engine_type == "mysql":
                partitions = splitter.split_mysql(cfg.source_table, cfg.source_schema)
            elif _engine_type in ("mssql", "sybase"):
                # MSSQL/Sybase use similar T-SQL syntax — PK range or offset
                partitions = splitter.split_postgres(cfg.source_table, cfg.source_schema)
            else:
                partitions = splitter.split_postgres(cfg.source_table, cfg.source_schema)

            # Apply transform WHERE filter to all partitions
            if cfg.where_clause:
                _filter = cfg.where_clause.strip()
                logger.info(f"[{cfg.job_id}] Transform filter: WHERE {_filter}")
                for p in partitions:
                    if p.where_clause:
                        p.where_clause = f"({p.where_clause}) AND ({_filter})"
                    else:
                        p.where_clause = _filter

            src_conn.disconnect()
            self.stats.chunks_total = len(partitions)
            logger.info(f"[{cfg.job_id}] {len(partitions)} partitions created")
            self.stats.steps_done.append("partitioning")
            self._emit_progress()

            # ── Step 4/6: Flash data migration ────────────────────────────
            # For Oracle → PostgreSQL use the FlashDirectPipe which streams
            # rows straight from Oracle into PG COPY without any Arrow/LZ4
            # round-trips (3–5× faster than the generic Arrow path).
            # All other source/target combos fall back to Arrow pipeline.
            # Use FlashDirectPipe for ANY source → PostgreSQL target.
            # The pipe streams rows via COPY FROM STDIN — fastest path.
            _use_direct_pipe = db_family(cfg.target_db_type) == "postgres"
            self.stats.current_step = (
                f"Step 4/6: Flash direct pipe  ({cfg.source_db_type} → PG)"
                if _use_direct_pipe else
                "Step 4/6: Flash data migration"
            )
            logger.info(
                f"[{cfg.job_id}] {self.stats.current_step}"
                + ("  [direct pipe — Arrow/LZ4 bypassed]" if _use_direct_pipe else
                   "  [Arrow pipeline]")
            )
            self._emit_progress()

            checkpoint = None
            _resuming = False
            if cfg.enable_checkpoint:
                # Keyed by table as well as job: one job migrates many tables
                # and a job-only key had them share a single record.
                cp_mgr = CheckpointManager(
                    cfg.job_id, f"{cfg.source_schema}.{cfg.source_table}"
                )
                checkpoint = cp_mgr.load()
                # A chunk id only identifies a set of rows together with the
                # chunk count it was planned under: Oracle partitions are
                # ORA_HASH(ROWID, N-1) = i, so chunk 0 of 4 and chunk 0 of 8
                # are different row sets. Resuming across a change in worker
                # count would skip some rows and copy others twice, so a
                # checkpoint planned at a different width is not resumable.
                if (checkpoint and checkpoint.total_chunks
                        and checkpoint.total_chunks != self.stats.chunks_total):
                    logger.warning(
                        f"[{cfg.job_id}] Checkpoint was planned as "
                        f"{checkpoint.total_chunks} chunk(s), this run plans "
                        f"{self.stats.chunks_total} — chunk ids are not "
                        f"comparable across widths. Starting this table fresh."
                    )
                    checkpoint = None
                if checkpoint and checkpoint.pending_chunks:
                    _resuming = True
                    logger.info(f"[{cfg.job_id}] Resuming from checkpoint — "
                                f"{len(checkpoint.done_chunks)} chunks already done")
                    partitions = [p for p in partitions
                                  if p.chunk_id in checkpoint.pending_chunks]
                else:
                    checkpoint = cp_mgr.create(
                        source_db=cfg.source_db_type,
                        target_db=cfg.target_db_type,
                        table_name=f"{cfg.source_schema}.{cfg.source_table}",
                        total_chunks=self.stats.chunks_total,
                        total_rows_estimated=self.stats.total_rows,
                    )

            # A load appends; it does not replace. Running the same migration
            # twice into a table that already holds rows therefore doubles
            # them, and every chunk succeeds while doing it — the same shape
            # of defect as the silent shortfall, in the other direction.
            # On a resume the target is non-empty by design, so this only
            # applies to a fresh run.
            if not _resuming:
                self._assert_target_empty(cfg)

            if _use_direct_pipe:
                # ── Direct pipe path (Oracle → PostgreSQL) ────────────────
                from .flash_pipe import FlashDirectPipe

                # Per-column COPY hints so the pipe formats PG array columns
                # ({..} literals) and json/jsonb (JSON text) correctly — a bare
                # Python list is ambiguous between the two without the type.
                _copy_hints = [
                    _copy_type_hint(getattr(c, "data_type", ""))
                    for c in full_meta.columns
                ]

                # Live per-batch progress: the pipe reports the running total of
                # rows written so the UI climbs smoothly instead of jumping only
                # when each partition commits (which made slow LOB tables look
                # frozen). Commit/markers stay per-partition, so resume is
                # unaffected. The committed total is reconciled after the loop.
                def _on_pipe_rows(total_written):
                    self.stats.rows_loaded    = total_written
                    self.stats.rows_extracted = total_written
                    self._emit_progress()

                pipe = FlashDirectPipe(
                    src_cls=cfg.source_connector_cls,
                    src_config=cfg.source_config,
                    tgt_cls=cfg.target_connector_cls,
                    tgt_config=cfg.target_config,
                    tgt_schema=cfg.target_schema,
                    tgt_table=cfg.target_table,
                    src_columns=src_columns,
                    tgt_columns=tgt_columns,
                    num_workers=cfg.num_workers,
                    batch_size=cfg.batch_size,
                    # Inline hashing is off: Step 5.5 verifies by reading both
                    # databases back, which is the only comparison that can fail.
                    enable_merkle=False,
                    column_types=_copy_hints,
                    job_id=cfg.job_id if cfg.enable_checkpoint else "",
                    is_resume=_resuming,
                    row_progress_cb=_on_pipe_rows,
                )

                def _pipe_progress(done, total):
                    self._emit_progress()

                # v1.1: accumulate Merkle roots produced inline during COPY.
                # Both source and target roots are now computed in the same loop
                # (dual inline hashing) — no separate SourceHashPipe pass needed.
                _source_roots: list = []
                _target_roots: list = []

                _committed_rows = 0
                for pipe_result in pipe.run(partitions, _pipe_progress):
                    if not pipe_result.error:
                        _committed_rows += pipe_result.rows_copied
                    if pipe_result.error:
                        self.stats.chunks_failed += 1
                        if checkpoint:
                            cp_mgr.mark_chunk_failed(
                                checkpoint, pipe_result.chunk_id, pipe_result.error
                            )
                        logger.error(
                            f"[{cfg.job_id}] Partition {pipe_result.chunk_id} "
                            f"failed: {pipe_result.error}"
                        )
                    else:
                        self.stats.chunks_done += 1
                        if checkpoint:
                            cp_mgr.mark_chunk_done(
                                checkpoint, pipe_result.chunk_id, pipe_result.rows_copied
                            )
                        if pipe_result.source_root is not None:
                            _source_roots.append(pipe_result.source_root)
                        if pipe_result.target_root is not None:
                            _target_roots.append(pipe_result.target_root)
                    self._emit_progress()

                    if self._auto_scaling_enabled and self.stats.chunks_done % 10 == 0:
                        snapshot = self._resource_monitor.current()
                        if snapshot.cpu_percent > 0:  # Only if monitoring is active
                            decision = self._auto_scaler.recommend(
                                snapshot, cfg.num_workers, cfg.batch_size,
                                self.stats.throughput_rows_per_sec
                            )
                            if decision.direction != "hold":
                                logger.info(
                                    f"[{cfg.job_id}] Auto-scale: {decision.reason} "
                                    f"(workers {cfg.num_workers}\u2192{decision.new_workers}, "
                                    f"batch {cfg.batch_size}\u2192{decision.new_batch})"
                                )
                                cfg.num_workers = decision.new_workers
                                cfg.batch_size = decision.new_batch

                # Reconcile to the committed total. The live counter tracks rows
                # WRITTEN; a rolled-back (failed) partition would otherwise leave
                # the displayed figure slightly high.
                self.stats.rows_loaded    = _committed_rows
                self.stats.rows_extracted = _committed_rows

            else:
                # ── Arrow pipeline (all other source/target combos) ────────
                extractor = ParallelExtractor(
                    connector_cls=cfg.source_connector_cls,
                    connector_config=cfg.source_config,
                    schema=arrow_schema,
                    columns=src_columns,
                    num_workers=cfg.num_workers,
                    batch_size=cfg.batch_size,
                )
                loader = ParallelLoader(
                    connector_cls=cfg.target_connector_cls,
                    connector_config=cfg.target_config,
                    target_schema=cfg.target_schema,
                    target_table=cfg.target_table,
                    columns=tgt_columns,
                    arrow_schema=arrow_schema,
                    num_workers=cfg.num_workers,
                    document_target=_doc_target,
                )

                def on_extract_progress(done, total, result):
                    self.stats.rows_extracted += result.rows_extracted
                    self._emit_progress()

                def on_load_progress(result):
                    self.stats.rows_loaded += result.rows_loaded
                    if result.error:
                        self.stats.chunks_failed += 1
                        if checkpoint:
                            cp_mgr.mark_chunk_failed(
                                checkpoint, result.chunk_id, result.error
                            )
                    else:
                        self.stats.chunks_done += 1
                        if checkpoint:
                            cp_mgr.mark_chunk_done(
                                checkpoint, result.chunk_id, result.rows_loaded
                            )
                    self._emit_progress()

                    if self._auto_scaling_enabled and self.stats.chunks_done % 10 == 0:
                        snapshot = self._resource_monitor.current()
                        if snapshot.cpu_percent > 0:  # Only if monitoring is active
                            decision = self._auto_scaler.recommend(
                                snapshot, cfg.num_workers, cfg.batch_size,
                                self.stats.throughput_rows_per_sec
                            )
                            if decision.direction != "hold":
                                logger.info(
                                    f"[{cfg.job_id}] Auto-scale: {decision.reason} "
                                    f"(workers {cfg.num_workers}\u2192{decision.new_workers}, "
                                    f"batch {cfg.batch_size}\u2192{decision.new_batch})"
                                )
                                cfg.num_workers = decision.new_workers
                                cfg.batch_size = decision.new_batch

                extract_stream = extractor.extract_all(partitions, on_extract_progress)
                for load_result in loader.load_stream(extract_stream, on_load_progress):
                    if load_result.error:
                        logger.error(
                            f"[{cfg.job_id}] Chunk {load_result.chunk_id} "
                            f"load failed: {load_result.error}"
                        )

            self.stats.steps_done.append("data_migration")

            # ── Step 5/6: Post-data objects (PKs, indexes, FKs, triggers) ──
            # Skipped when skip_post_data=True — the caller (MigrationWorker)
            # will apply post-data for ALL tables together after all data is
            # loaded, so FK constraints are never violated during bulk insert.
            if _doc_target:
                # Document target: no relational PK/FK/trigger DDL. Instead,
                # build MongoDB indexes from the source keys and validate the
                # loaded document count against the rows we moved.
                self.stats.current_step = "Step 5/6: Indexes + count validation (document target)"
                logger.info(f"[{cfg.job_id}] {self.stats.current_step}")
                self._emit_progress()

                from .mongo_index import apply_document_indexes, validate_document_count

                tgt_conn_doc = cfg.target_connector_cls(
                    ConnectionConfig(**cfg.target_config)
                )
                tgt_conn_doc.connect()
                try:
                    created = apply_document_indexes(
                        tgt_conn_doc, cfg.target_table, full_meta, logger=logger
                    )
                    self.stats.indexes_created = len(created)
                    logger.info(
                        f"[{cfg.job_id}] Document target — {len(created)} "
                        f"index(es) built from source keys "
                        f"(relational FK/trigger DDL skipped)."
                    )

                    report = validate_document_count(
                        tgt_conn_doc, cfg.target_table, self.stats.rows_loaded
                    )
                    self.stats.target_row_count = report["actual"]
                    self.stats.count_match = report["match"]
                    _vstr = "MATCH" if report["match"] else "MISMATCH"
                    logger.info(
                        f"[{cfg.job_id}] Count validation: {_vstr} — "
                        f"loaded {report['expected']:,}, "
                        f"collection has {report['actual']:,} "
                        f"(diff {report['difference']:+,})"
                    )
                finally:
                    tgt_conn_doc.disconnect()

                self.stats.steps_done.append("post_data_documents")
            elif cfg.skip_post_data:
                self.stats.current_step = "Step 5/6: Post-data deferred (bulk-load mode)"
                logger.info(
                    f"[{cfg.job_id}] Post-data deferred — "
                    "FKs/indexes/triggers will be applied after all tables are loaded."
                )
                self.stats.steps_done.append("post_data_deferred")
            else:
                self._apply_post_data_now(cfg, full_meta)

            # ── Step 5.5: content verification (--merkle) ────────────────
            # Reads the table back from BOTH databases and compares every row's
            # fingerprint (core.content_verify). The earlier "dual inline
            # hashing" computed the target side from the rows held in memory on
            # their way into PostgreSQL — the same rows as the source side — so
            # it could not fail whatever PostgreSQL stored.
            _verify_wanted = (cfg.enable_merkle and _use_direct_pipe
                              and db_family(cfg.source_db_type) == "oracle")
            if _verify_wanted and self.stats.chunks_failed:
                # A partial load is already a failure with its own cause.
                # Verifying it can only report a mismatch — or, as it did on a
                # corrupt-date table, crash on the same row and replace the real
                # error with its own.
                logger.warning(
                    f"[{cfg.job_id}] Content verification skipped: "
                    f"{self.stats.chunks_failed} chunk(s) failed to load.")
                _verify_wanted = False
            _vr = None
            if _verify_wanted:
                self.stats.current_step = "Step 5.5: content verification"
                self._emit_progress()
                from .content_verify import verify_table
                _vs = cfg.source_connector_cls(ConnectionConfig(**cfg.source_config))
                _vt = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config))
                try:
                    _vs.connect(); _vt.connect()
                    _vr = verify_table(_vs._conn, _vt._conn, cfg.source_schema,
                                       cfg.source_table, cfg.target_schema, cfg.target_table)
                except Exception as _ve:
                    # The load finished; the check of it could not. Say so
                    # plainly and keep going to the row count, rather than
                    # failing a completed migration on the verifier's error.
                    self.stats.merkle_match = False
                    logger.error(f"[{cfg.job_id}] Content verification could not run: {_ve}")
                    self.stats.current_step = "Step 5.5: verification could not run"
                    self._emit_progress()
                finally:
                    for _c in (_vs, _vt):
                        try:
                            _c.disconnect()
                        except Exception:
                            pass
            if _vr is not None:
                self.stats.merkle_match = _vr.match
                val_dir: Path = (cfg.merkle_validation_dir if cfg.merkle_validation_dir
                                 else Path(f"projects/{cfg.job_id}/05_validation"))
                val_dir.mkdir(parents=True, exist_ok=True)
                import json as _json
                (val_dir / "compare_report.json").write_text(
                    _json.dumps(_vr.to_dict(), indent=2, default=str), encoding="utf-8")
                logger.log("SUCCESS" if _vr.match else "WARNING",
                           f"[{cfg.job_id}] Content verification: {_vr.summary()}")
                self.stats.steps_done.append("content_verification")
                self.stats.current_step = ("Step 5.5: every row identical" if _vr.match
                                           else "Step 5.5: CONTENT MISMATCH")
                self._emit_progress()

            # ── Step 6/6: Row count verification ─────────────────────
            # Not optional, and no longer gated on cfg.enable_validation.
            # This ran only on request — the desktop UI passes
            # enable_validation=False — and reported a mismatch as a warning,
            # so a load that was short by two million rows finished green and
            # the shortfall was found days later by counting both sides by
            # hand. Two COUNT(*)s are cheap next to an undetected partial
            # migration.
            self.stats.current_step = "Step 6/6: Verifying row count"
            logger.info(f"[{cfg.job_id}] {self.stats.current_step}")
            self._emit_progress()
            self._verify_row_count(cfg)
            self.stats.steps_done.append("validation")

            # ── Planner statistics ────────────────────────────────────────
            # A freshly loaded PostgreSQL table has no statistics until
            # autovacuum gets to it, and the first queries after cutover are
            # planned blind (the most-cited cause of "slower than Oracle"
            # after a migration). ANALYZE samples at most 30,000 rows per
            # table, so it costs seconds even on large tables.
            if (not _doc_target and db_family(cfg.target_db_type) == "postgres"
                    and self.stats.rows_loaded and not self.stats.chunks_failed):
                self._analyze_target(cfg)

            # ── Finalize ──────────────────────────────────────────────
            # A partial load must not report success. Chunk failures were
            # counted and logged but nothing ever read the counter, so a table
            # whose chunks failed still finished as "DONE" with however many
            # rows happened to land — which is indistinguishable from a small
            # table and is only discovered by counting both sides by hand.
            if self.stats.chunks_failed:
                chunk_err = (
                    f"{self.stats.chunks_failed} of "
                    f"{self.stats.chunks_failed + self.stats.chunks_done} chunk(s) "
                    f"failed — {self.stats.rows_loaded:,} row(s) loaded, the rest "
                    f"were not copied. See the log for each chunk's error."
                )
                # Keep the verifier's evidence if it recorded any: the chunk
                # failure is the cause, the count mismatch is the extent.
                self.stats.error = (
                    f"{chunk_err} {self.stats.error}"
                    if self.stats.error else chunk_err
                )
                logger.error(f"[{cfg.job_id}] {self.stats.error}")

            # "Done" and "Migration complete" used to be unconditional, which
            # is how a short load came to be reported as a finished one. A run
            # that recorded an error is not complete, however many rows landed.
            self.stats.current_step = "Failed" if self.stats.error else "Done"
            self.stats.finished_at = time.time()
            if checkpoint and not self.stats.error:
                cp_mgr.mark_done(checkpoint)

            if self.stats.error:
                logger.error(
                    f"[{cfg.job_id}] Migration INCOMPLETE: "
                    f"{self.stats.rows_loaded:,} row(s) loaded in "
                    f"{self.stats.elapsed_sec:.1f}s — {self.stats.error}"
                )
            else:
                logger.success(
                    f"[{cfg.job_id}] Migration complete: "
                    f"{self.stats.rows_loaded:,} rows in "
                    f"{self.stats.elapsed_sec:.1f}s "
                    f"({self.stats.throughput_rows_per_sec:,.0f} rows/s)"
                )

        except Exception as e:
            import traceback as _tb
            self.stats.error = str(e)
            self.stats.finished_at = time.time()
            logger.error(
                f"[{cfg.job_id}] Migration failed: {e}\n"
                f"{_tb.format_exc()}"
            )
        finally:
            self._resource_monitor.stop()

        return self.stats

    def _analyze_target(self, cfg) -> None:
        """ANALYZE the loaded table. A failure is logged and never fails the
        migration: the data is in, and autovacuum will analyze it later."""
        from connectors.base import ConnectionConfig
        tgt = None
        try:
            tgt = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config))
            tgt.connect()
            last = None
            # same identifier forms as the row count (_count_rows)
            for fqn in (f'{cfg.target_schema}.{cfg.target_table}',
                        f'"{cfg.target_schema}"."{cfg.target_table}"'):
                try:
                    tgt.execute(f"ANALYZE {fqn}")
                    self.stats.steps_done.append("analyze")
                    logger.info(f"[{cfg.job_id}] Planner statistics gathered (ANALYZE {fqn})")
                    return
                except Exception as exc:
                    last = exc
            logger.warning(f"[{cfg.job_id}] ANALYZE skipped: {last}")
        except Exception as exc:
            logger.warning(f"[{cfg.job_id}] ANALYZE skipped: {exc}")
        finally:
            if tgt is not None:
                try:
                    tgt.disconnect()
                except Exception:
                    pass

    def _apply_post_data_now(self, cfg, full_meta) -> None:
        """Step 5: primary key, indexes, FKs, triggers and comments for this
        one table, applied immediately (the caller did not defer them)."""
        from connectors.base import ConnectionConfig
        from schema.metadata_migrator import MetadataMigrator

        self.stats.current_step = "Step 5/6: Applying post-data metadata..."
        logger.info(f"[{cfg.job_id}] {self.stats.current_step}")
        self._emit_progress()

        tgt_conn2 = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config))
        tgt_conn2.connect()

        def _post_progress(step, detail):
            self.stats.current_step = f"Step 5/6: {step}"
            self._emit_progress()

        try:
            meta_results = MetadataMigrator(
                source_conn=None,
                target_conn=tgt_conn2,
                source_db_type=cfg.source_db_type,
                target_db_type=cfg.target_db_type,
                progress_cb=_post_progress,
            ).apply_post_data(
                full_meta=full_meta,
                target_schema=cfg.target_schema,
                target_table=cfg.target_table,
            )
        finally:
            tgt_conn2.disconnect()

        logger.info(
            f"[{cfg.job_id}] Post-data metadata applied: "
            f"PK={meta_results['primary_key']}, "
            f"indexes={meta_results['indexes']}, "
            f"FKs={meta_results['foreign_keys']}, "
            f"triggers={meta_results['triggers']}, "
            f"comments={meta_results['comments']}"
        )
        for kind, name, err in meta_results.get("failed", []):
            if kind == "FK" and "does not exist" in (err or "") and "relation" in (err or ""):
                # The parent table is not on the target yet — normal when one
                # table is moved on its own. Not a defect of this load.
                logger.warning(
                    f"[{cfg.job_id}] Post-data FK {name} deferred: its parent table "
                    f"is not on the target yet ({err}). A whole-schema migration "
                    f"creates every FK after all tables load.")
            else:
                logger.error(f"[{cfg.job_id}] Post-data {kind} {name} not created: {err}")
        for note in meta_results.get("notes", []):
            logger.warning(f"[{cfg.job_id}] Post-data: {note}")
        self.stats.steps_done.append("post_data")

    def _assert_target_empty(self, cfg) -> None:
        """Refuse a fresh load into a target that already holds rows.

        The pipe appends, so a second run over the same target duplicates
        every row while each chunk reports success. Raises so the caller's
        handler records it and no data is written; a target that cannot be
        counted is not treated as non-empty, because failing to count must
        not block a legitimate first load.
        """
        tgt = None
        try:
            from connectors.base import ConnectionConfig
            tgt = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config))
            tgt.connect()
            existing = self._count_rows(
                tgt, cfg.target_schema, cfg.target_table,
                is_document_target(cfg.target_db_type),
            )
        except Exception as exc:
            # Most often the table does not exist yet, which is the normal
            # first-load case.
            logger.debug(f"[{cfg.job_id}] target emptiness check skipped: {exc}")
            return
        finally:
            try:
                if tgt is not None:
                    tgt.disconnect()
            except Exception:
                pass

        if existing:
            raise RuntimeError(
                f"{cfg.target_schema}.{cfg.target_table} already holds "
                f"{existing:,} row(s). A load appends rather than replaces, so "
                f"continuing would duplicate them. Truncate the target, drop it "
                f"(drop_target_if_exists / --drop-target), or migrate into an "
                f"empty schema. Use --resume to continue an interrupted run."
            )

    @staticmethod
    def _count_rows(conn, schema: str, table: str, is_document: bool) -> int:
        """Exact row count for one side of the comparison.

        Document stores have no SQL COUNT(*) — a relational count query is
        read as a collection name and returns 0, which reads as total data
        loss rather than as a count that could not be taken.

        The relational form is tried unquoted first, matching the identifier
        form the extractor itself used (see TablePartitioner.split_oracle),
        then quoted. Case matters to both engines in opposite directions:
        Oracle folds an unquoted name to upper case while PostgreSQL folds it
        to lower case, so a schema spelled 'eras' against Oracle's ERAS
        resolves only unquoted, and a mixed-case PostgreSQL table only
        quoted. Trying both keeps a name's case from turning a real shortfall
        into an "unverifiable" warning.
        """
        if is_document:
            return int(conn.count_documents(table))
        last = None
        for fqn in (f'{schema}.{table}', f'"{schema}"."{table}"'):
            try:
                row = conn.fetchone(f'SELECT COUNT(*) FROM {fqn}')
            except Exception as exc:          # unresolvable in this form
                last = exc
                continue
            if row is None:
                last = RuntimeError(f"COUNT(*) on {fqn} returned no row")
                continue
            return int(row[0])
        raise last if last else RuntimeError(f"could not count {schema}.{table}")

    def _verify_row_count(self, cfg) -> None:
        """Confirm the target holds as many rows as the source.

        Counting chunk failures is not sufficient on its own: a chunk can
        report success while covering fewer rows than it should, and a table
        can be skipped before any chunk is planned. Both land as a quiet
        shortfall. Comparing the two counts is the only check that catches
        every way a load can come up short, and it costs one COUNT(*) per
        side against a table we have just finished writing.

        A mismatch is an error, not a warning: this ran as a warning before
        and a load that was short by two million rows still finished green.
        A verification that cannot run is also not a pass — count_verified is
        True only when both sides were counted and agreed.
        """
        src = tgt = None
        try:
            from connectors.base import ConnectionConfig

            src = cfg.source_connector_cls(ConnectionConfig(**cfg.source_config))
            tgt = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config))
            src.connect()
            tgt.connect()

            src_n = self._count_rows(
                src, cfg.source_schema, cfg.source_table,
                is_document_target(cfg.source_db_type),
            )
            tgt_n = self._count_rows(
                tgt, cfg.target_schema, cfg.target_table,
                is_document_target(cfg.target_db_type),
            )
            self.stats.source_row_count = src_n
            self.stats.target_row_count = tgt_n

            if src_n != tgt_n:
                self.stats.count_verified = False
                if tgt_n > src_n:
                    why = (
                        "The target has more rows than the source, so it was "
                        "not empty before this load — the data is appended, "
                        "not replaced. Truncate the target, or migrate into "
                        "an empty schema."
                    )
                elif self.stats.chunks_failed:
                    # The chunk failures are the cause and are reported
                    # alongside; saying "no chunk reported an error" here
                    # contradicted the line before it.
                    why = "Do not treat the table as migrated."
                else:
                    why = (
                        "No chunk reported an error, so this is a silent "
                        "shortfall — do not treat the table as migrated."
                    )
                self.stats.error = (
                    f"row count mismatch: source has {src_n:,}, target has "
                    f"{tgt_n:,} ({tgt_n - src_n:+,}). {why}"
                )
                logger.error(f"[{cfg.job_id}] {self.stats.error}")
            else:
                self.stats.count_verified = True
                logger.success(
                    f"[{cfg.job_id}] Row count verified: {tgt_n:,} on both sides"
                )
        except Exception as exc:
            self.stats.count_verified = False
            logger.warning(
                f"[{cfg.job_id}] Could not verify the row count ({exc}). The load "
                f"is unverified — run 'validate-all' before relying on it."
            )
        finally:
            for conn in (src, tgt):
                try:
                    if conn is not None:
                        conn.disconnect()
                except Exception:
                    pass

    # ────────────────────────────────────────────────
    # Schema helpers
    # ────────────────────────────────────────────────

    _ARROW_TYPE_MAP = {
        "INTEGER": pa.int64(),
        "BIGINT": pa.int64(),
        "SMALLINT": pa.int32(),
        "NUMERIC": pa.float64(),
        "DOUBLE PRECISION": pa.float64(),
        "REAL": pa.float32(),
        "VARCHAR": pa.string(),
        "CHAR": pa.string(),
        "TEXT": pa.large_string(),
        "BYTEA": pa.binary(),
        "BOOLEAN": pa.bool_(),
        "DATE": pa.date32(),
        "TIMESTAMP": pa.timestamp("us"),
        "TIMESTAMPTZ": pa.timestamp("us", tz="UTC"),
        "JSONB": pa.large_string(),
        "UUID": pa.string(),
        "INTERVAL": pa.duration("us"),
    }

    # ────────────────────────────────────────────────
    # Performance auto-tuning for large tables
    # ────────────────────────────────────────────────
    @staticmethod
    def _auto_tune(full_meta) -> tuple[int, int]:
        """
        Return (num_workers, batch_size) scaled to the table's estimated size.

        WORKER COUNT RATIONALE
        ──────────────────────
        Each worker opens its own DB connection (source + target = 2 connections).
        Connection establishment takes ~300–800 ms on Oracle/PostgreSQL.
        For a small table (100 K rows) opening 16 connections costs ~5 s — more
        than the actual data transfer.  The sweet spot is:

          small tables  → few workers  (avoid connection-setup dominating)
          large tables  → many workers (saturate DB I/O with parallel reads)

        BATCH SIZE RATIONALE
        ─────────────────────
        Larger batches = fewer Oracle round-trips + larger Arrow IPC blocks +
        fewer PostgreSQL COPY calls.  20 K–500 K rows/batch is the target range.

          ┌─────────────────────┬─────────┬────────────┐
          │  Estimated size     │ Workers │  Batch     │
          ├─────────────────────┼─────────┼────────────┤
          │  ≥ 100 GB  / 1 B r  │   256   │  500 000   │
          │  ≥  10 GB  /100 M r │   128   │  200 000   │
          │  ≥   1 GB  / 10 M r │    64   │  100 000   │
          │  ≥ 100 MB  /  1 M r │    16   │   50 000   │
          │  ≥  10 MB  /500 K r │     8   │   30 000   │
          │  ≥   1 MB  /100 K r │     4   │   20 000   │
          │  ≥ 100 KB  / 10 K r │     2   │   10 000   │
          │  < 100 KB  (tiny)   │     1   │    5 000   │
          └─────────────────────┴─────────┴────────────┘

        When Oracle statistics are stale (NUM_ROWS = 0, size_bytes = 0) we fall
        back to 4 workers — safe for any table, avoids hammering the DB.
        """
        size_bytes = getattr(full_meta, "size_bytes", 0) or 0
        row_count  = getattr(full_meta, "row_count",  0) or 0
        size_gb    = size_bytes / (1024 ** 3)

        if size_gb >= 100 or row_count >= 1_000_000_000:
            return 256, 500_000
        elif size_gb >= 10 or row_count >= 100_000_000:
            return 128, 200_000
        elif size_gb >= 1 or row_count >= 10_000_000:
            return 64, 100_000
        elif size_gb >= 0.1 or row_count >= 1_000_000:
            return 16, 50_000
        elif size_gb >= 0.01 or row_count >= 500_000:
            return 8, 30_000
        elif size_gb >= 0.001 or row_count >= 100_000:
            return 4, 20_000
        elif row_count >= 10_000:
            return 2, 10_000
        elif row_count > 0:
            return 1, 5_000     # tiny table — single connection, no partitioning overhead
        else:
            # Stale/missing Oracle stats — safe middle ground
            return 4, 20_000

    def _build_arrow_schema(
        self,
        table_meta,
        type_mapper: TypeMapper,
        prefer_decimal: bool = False,
    ) -> tuple[pa.Schema, list[str]]:
        """
        Build Arrow schema and column name list from table metadata.
        Works with both TableMeta and FullTableMeta.
        Returns:
          - Arrow schema for in-memory transport
          - Column name list (in order)

        prefer_decimal: keep NUMERIC/DECIMAL columns as Arrow decimal128 (exact)
            instead of float64. Used for document targets (MongoDB) so a
            numeric(p,s)/NUMBER(p,s) salary or money column lands as a lossless
            BSON Decimal128 rather than a lossy double. Only applied when the
            precision is known and fits Decimal128 (1..38, scale 0..p); otherwise
            the existing float64 mapping is kept (no regression).
        """
        from .type_mapper import ColumnType

        arrow_fields = []
        col_names = []

        for col in table_meta.columns:
            src_type = ColumnType(
                name=col.data_type,
                precision=col.precision,
                scale=col.scale,
                nullable=col.nullable,
                length=col.length,
            )
            tgt_type = type_mapper.map(src_type)
            col_names.append(col.name)

            base = tgt_type.name.upper().split("(")[0].strip()
            arrow_type = self._ARROW_TYPE_MAP.get(base, pa.string())

            if prefer_decimal and base in ("NUMERIC", "DECIMAL"):
                p = tgt_type.precision if tgt_type.precision is not None else col.precision
                s = tgt_type.scale if tgt_type.scale is not None else col.scale
                s = s or 0
                if p is not None and 1 <= p <= 38 and 0 <= s <= p:
                    arrow_type = pa.decimal128(p, s)

            arrow_fields.append(pa.field(col.name, arrow_type, nullable=col.nullable))

        return pa.schema(arrow_fields), col_names

    def _build_schemas(
        self,
        table_meta,
        type_mapper: TypeMapper,
    ) -> tuple[pa.Schema, list[str], str]:
        """
        Legacy helper — kept for backward compatibility.
        Returns:
          - Arrow schema for in-memory transport
          - Column name list (in order)
          - Target CREATE TABLE DDL string
        """
        from .type_mapper import ColumnType

        arrow_schema, col_names = self._build_arrow_schema(table_meta, type_mapper)
        ddl_cols = []

        for col in table_meta.columns:
            src_type = ColumnType(
                name=col.data_type,
                precision=col.precision,
                scale=col.scale,
                nullable=col.nullable,
                length=col.length,
            )
            tgt_type = type_mapper.map(src_type)

            tgt_ddl_type = tgt_type.name
            if tgt_type.precision and tgt_type.scale and "NUMERIC" in tgt_ddl_type:
                tgt_ddl_type = f"NUMERIC({tgt_type.precision},{tgt_type.scale})"
            elif tgt_type.length and tgt_type.name in ("VARCHAR", "CHAR"):
                tgt_ddl_type = f"{tgt_type.name}({tgt_type.length})"

            null_str = "" if col.nullable else " NOT NULL"
            pk_str = " PRIMARY KEY" if col.is_primary_key else ""
            ddl_cols.append(f'  "{col.name}" {tgt_ddl_type}{null_str}{pk_str}')

        target_ddl = (
            f'CREATE TABLE IF NOT EXISTS '
            f'"{self.cfg.target_schema}"."{self.cfg.target_table}" (\n'
            + ",\n".join(ddl_cols)
            + "\n);"
        )

        return arrow_schema, col_names, target_ddl
