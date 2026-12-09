"""
AutoPilot — Self-Driving Migration Engine for DBMigratePro.

One method call drives the entire migration lifecycle:
  discover → assess → plan → pre-flight → migrate (with auto-fix) → validate → report

No external AI API. All intelligence is built-in.
"""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Any, Callable, Dict, List, Optional

from .smart_planner import SmartPlanner, MigrationPlan, TablePlan
from .issue_registry import IssueDetector, AutoFixer, MigrationIssue, Severity
from .intelligence import IntelligenceEngine, IntelligenceLevel, RootCauseChain


# ── Phases & status ───────────────────────────────────────────────────────────

class Phase(Enum):
    IDLE              = "IDLE"
    DISCOVERING       = "DISCOVERING"
    PLANNING          = "PLANNING"
    PRE_FLIGHT        = "PRE-FLIGHT"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    MIGRATING   = "MIGRATING"
    FIXING      = "FIXING"
    VALIDATING  = "VALIDATING"
    DONE        = "DONE"
    FAILED      = "FAILED"
    PAUSED      = "PAUSED"


class TableStatus(Enum):
    QUEUED    = "QUEUED"
    RUNNING   = "RUNNING"
    DONE      = "DONE"
    FAILED    = "FAILED"
    FIXED     = "FIXED"       # failed but auto-fixed and retried successfully
    SKIPPED   = "SKIPPED"


@dataclass
class TableResult:
    table_name:  str
    status:      TableStatus = TableStatus.QUEUED
    rows_done:   int = 0
    rows_total:  int = 0
    throughput:  float = 0.0      # rows/sec
    elapsed_sec: float = 0.0
    issues:      List[MigrationIssue] = field(default_factory=list)
    fixes_applied: int = 0
    error_msg:   str = ""


@dataclass
class AutoPilotStatus:
    """Real-time status snapshot — passed to UI callbacks."""
    phase:           Phase
    phase_label:     str
    progress_pct:    float           # 0–100
    current_table:   str
    tables_total:    int
    tables_done:     int
    tables_failed:   int
    rows_total:      int
    rows_done:       int
    throughput:      float           # rows/sec
    elapsed_sec:     float
    issues_detected: int
    issues_fixed:    int
    issues_critical: int
    table_results:   List[TableResult]
    log_lines:       List[str]
    plan:            Optional[MigrationPlan]
    eta_seconds:     float
    started_at:      Optional[datetime]
    finished_at:     Optional[datetime]
    # Enhanced AI fields
    intelligence_level: str = "BASIC"               # IntelligenceLevel.name
    root_causes:     list = field(default_factory=list)  # List[RootCauseChain]
    online_solutions: list = field(default_factory=list)  # List[SolutionResult]
    pending_approval: Optional[tuple] = None         # (MigrationIssue, FixResult) or None


# ── AutoPilot ─────────────────────────────────────────────────────────────────

class AutoPilot:
    """
    Self-driving, self-healing database migration engine.

    Usage:
        pilot = AutoPilot()
        pilot.on_status(my_callback)
        pilot.run(src_conn, tgt_conn, "HR", "public",
                  src_type="oracle", tgt_type="postgres")
    """

    MAX_RETRIES_PER_TABLE = 5

    def __init__(self, intelligence_level: IntelligenceLevel = IntelligenceLevel.BASIC):
        self._status_callbacks: List[Callable[[AutoPilotStatus], None]] = []
        self._log_lines: List[str] = []

        self._phase        = Phase.IDLE
        self._running      = False
        self._paused       = False
        self._stop_flag    = False

        self._plan: Optional[MigrationPlan] = None
        self._table_results: Dict[str, TableResult] = {}
        self._issues: List[MigrationIssue] = []
        self._config: Dict[str, Any] = {}

        self._started_at:  Optional[datetime] = None
        self._finished_at: Optional[datetime] = None

        self._detector = IssueDetector()
        self._fixer    = AutoFixer()

        self._rows_total = 0
        self._rows_done  = 0
        self._throughput = 0.0

        # Enhanced AI
        self._intelligence_level = intelligence_level
        self._intelligence = IntelligenceEngine(level=intelligence_level)
        self._root_causes: List[RootCauseChain] = []
        self._online_solutions: list = []
        self._pending_approval: Optional[tuple] = None

        # Approval callback — called at EXPERT level before applying a fix.
        # Signature: (issue: MigrationIssue, fix: FixResult) -> bool
        # Returns True to apply, False to skip.
        self._approval_callbacks: List[Callable] = []
        self._approval_event = threading.Event()
        self._approval_result: Optional[bool] = None

    # ── Public API ────────────────────────────────────────────────────────────

    def on_status(self, callback: Callable[[AutoPilotStatus], None]):
        """Register a callback invoked whenever status changes."""
        self._status_callbacks.append(callback)

    def on_approval(self, callback: Callable):
        """Register an approval callback for EXPERT level.

        The callback receives (issue: MigrationIssue, fix: FixResult)
        and should call respond_approval(True/False) to continue.
        """
        self._approval_callbacks.append(callback)

    def respond_approval(self, approved: bool):
        """Respond to a pending approval request (called from UI thread)."""
        self._approval_result = approved
        self._approval_event.set()

    def _request_approval(self, issue: MigrationIssue, fix_result) -> bool:
        """Block migration thread until user approves/rejects the fix."""
        if not self._approval_callbacks:
            return True  # No callback = auto-approve

        self._pending_approval = (issue, fix_result)
        self._set_phase(Phase.AWAITING_APPROVAL)
        self._emit_status()

        # Notify UI
        for cb in self._approval_callbacks:
            try:
                cb(issue, fix_result)
            except Exception:
                pass

        # Block until UI responds
        self._approval_event.clear()
        self._approval_event.wait()
        approved = self._approval_result or False
        self._pending_approval = None
        self._set_phase(Phase.FIXING)
        return approved

    def run(self, src_connector, tgt_connector,
            src_schema: str, tgt_schema: str,
            src_type: str, tgt_type: str,
            tables: Optional[List[str]] = None,
            validate: bool = True,
            workers: int = None,
            batch_size: int = None):
        """
        Start the full autonomous migration in the current thread.
        Call run_async() for background thread execution.
        """
        self._running   = True
        self._stop_flag = False
        self._paused    = False
        self._started_at = datetime.now()
        self._config = {
            "source_type":   src_type,
            "target_type":   tgt_type,
            "source_schema": src_schema,
            "target_schema": tgt_schema,
            "workers":       workers,
            "batch_size":    batch_size,
        }

        try:
            # ── Phase 1: DISCOVER ─────────────────────────────────────────
            self._set_phase(Phase.DISCOVERING)
            self._log("🔍 Discovering source schema…")
            plan = self._discover_and_plan(
                src_connector, src_type, tgt_type, src_schema, tgt_schema, tables
            )
            self._plan = plan
            self._rows_total = plan.total_rows

            for tp in plan.tables:
                self._table_results[tp.table_name] = TableResult(
                    table_name=tp.table_name,
                    rows_total=tp.estimated_rows
                )

            self._log(
                f"✅ Discovery complete: {plan.total_rows:,} rows across "
                f"{len(plan.tables)} tables ({plan.total_size_gb:.2f} GB)"
            )
            self._log(f"⚠️  Risk level: {plan.risk_level}")
            for w in plan.warnings[:5]:
                self._log(f"   ⚠ {w}")

            if self._stop_flag:
                return self._abort()

            # ── Phase 2: PRE-FLIGHT ───────────────────────────────────────
            self._set_phase(Phase.PRE_FLIGHT)
            self._log("🛫 Running pre-flight checks…")
            self._preflight(tgt_connector, tgt_schema, plan)

            if self._stop_flag:
                return self._abort()

            # ── Phase 2b: CREATE TARGET TABLES ────────────────────────────
            self._log("🏗 Creating target tables with proper type mapping…")
            self._create_target_tables(
                src_connector, tgt_connector,
                src_schema, tgt_schema, src_type, tgt_type, plan
            )

            if self._stop_flag:
                return self._abort()

            # ── Phase 3: MIGRATE ──────────────────────────────────────────
            self._set_phase(Phase.MIGRATING)
            self._log("🚀 Starting self-driving migration…")
            self._migrate_all(
                src_connector, tgt_connector,
                src_schema, tgt_schema,
                src_type, tgt_type,
                plan
            )

            if self._stop_flag:
                return self._abort()

            # ── Phase 4: VALIDATE ─────────────────────────────────────────
            if validate:
                self._set_phase(Phase.VALIDATING)
                self._log("✅ Running post-migration validation…")
                self._validate(src_connector, tgt_connector, src_schema, tgt_schema, plan)

            # ── Done ──────────────────────────────────────────────────────
            self._set_phase(Phase.DONE)
            self._finished_at = datetime.now()
            elapsed = (self._finished_at - self._started_at).total_seconds()
            done    = sum(1 for r in self._table_results.values() if r.status == TableStatus.DONE)
            fixed   = sum(1 for r in self._table_results.values() if r.status == TableStatus.FIXED)
            failed  = sum(1 for r in self._table_results.values() if r.status == TableStatus.FAILED)

            self._log("─" * 50)
            self._log(f"🏁 Migration Complete in {elapsed/60:.1f} minutes")
            self._log(f"   ✅ Tables migrated: {done + fixed}")
            self._log(f"   🔧 Auto-fixed:      {fixed}")
            self._log(f"   ❌ Failed:          {failed}")
            self._log(f"   🔨 Issues resolved: {sum(1 for i in self._issues if i.fixed)}")
            self._log(f"   📊 Rows migrated:   {self._rows_done:,}")
            self._emit_status()

            # ── Save final summary to project ─────────────────────
            pm = getattr(self, '_project', None)
            if pm:
                try:
                    import json as _json
                    summary = {
                        "timestamp": self._finished_at.isoformat(),
                        "elapsed_sec": elapsed,
                        "tables_done": done + fixed,
                        "tables_fixed": fixed,
                        "tables_failed": failed,
                        "rows_migrated": self._rows_done,
                        "issues_resolved": sum(1 for i in self._issues if i.fixed),
                    }
                    pm.save_text(
                        "06_final_summary/migration_summary.json",
                        _json.dumps(summary, indent=2, default=str),
                    )
                    # HTML report
                    html = (
                        "<!DOCTYPE html><html><head><title>Migration Summary</title>"
                        "<style>body{font-family:sans-serif;background:#0d1117;color:#c9d1d9;padding:40px}"
                        "h1{color:#2dff9f}table{border-collapse:collapse;width:400px}"
                        "td,th{padding:8px 16px;border:1px solid #30363d;text-align:left}"
                        "th{background:#161b22;color:#8b949e}"
                        "td.v{color:#3fb950;font-weight:bold;text-align:right}</style></head><body>"
                        f"<h1>Migration Summary</h1>"
                        f"<p>Completed in {elapsed/60:.1f} minutes</p>"
                        f"<table>"
                        f"<tr><td>Tables migrated</td><td class=v>{done+fixed}</td></tr>"
                        f"<tr><td>Auto-fixed</td><td class=v>{fixed}</td></tr>"
                        f"<tr><td>Failed</td><td class=v>{failed}</td></tr>"
                        f"<tr><td>Rows migrated</td><td class=v>{self._rows_done:,}</td></tr>"
                        f"<tr><td>Issues resolved</td><td class=v>{sum(1 for i in self._issues if i.fixed)}</td></tr>"
                        f"</table></body></html>"
                    )
                    pm.save_text("06_final_summary/final_report.html", html)

                    # Save migration log
                    log_text = "\n".join(getattr(self, '_log_lines', []))
                    if log_text:
                        pm.save_text("04_data_migration/migration.log", log_text)

                    self._log(f"   📁 Project saved: {pm.dir}")
                except Exception as _se:
                    self._log(f"   ⚠ Could not save summary: {_se}")

        except Exception as exc:
            self._set_phase(Phase.FAILED)
            self._log(f"❌ Fatal error: {exc}")
            self._log(traceback.format_exc())
            self._finished_at = datetime.now()
            self._emit_status()
        finally:
            self._running = False

    def run_async(self, *args, **kwargs) -> threading.Thread:
        """Start migration in a background thread. Returns the thread."""
        t = threading.Thread(target=self.run, args=args, kwargs=kwargs, daemon=True)
        t.start()
        return t

    def pause(self):
        self._paused = True
        self._log("⏸ Migration paused — will pause after current table")
        self._set_phase(Phase.PAUSED)

    def resume(self):
        self._paused = False
        self._set_phase(Phase.MIGRATING)
        self._log("▶ Migration resumed")

    def stop(self):
        self._stop_flag = True
        self._log("⏹ Stop requested — finishing current table then stopping")

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def current_plan(self) -> Optional[MigrationPlan]:
        return self._plan

    # ── Internal phases ───────────────────────────────────────────────────────

    def _discover_and_plan(self, src_conn, src_type, tgt_type,
                            src_schema, tgt_schema, tables) -> MigrationPlan:
        # Debug: list what Oracle sees
        self._log(f"  Source: {src_type}, schema='{src_schema}'")
        try:
            found = src_conn.list_tables(src_schema)
            self._log(f"  Tables found with schema '{src_schema}': {len(found)}")
            if not found:
                # Try uppercase (Oracle owners are uppercase)
                found_upper = src_conn.list_tables(src_schema.upper())
                self._log(f"  Tables found with schema '{src_schema.upper()}': {len(found_upper)}")
                if found_upper and not found:
                    self._log(f"  ⚠ Using uppercase schema: '{src_schema.upper()}'")
                    src_schema = src_schema.upper()
                if not found_upper:
                    # List available schemas
                    try:
                        schemas = src_conn.list_schemas() if hasattr(src_conn, 'list_schemas') else []
                        self._log(f"  Available schemas: {schemas[:10]}")
                    except Exception:
                        pass
        except Exception as e:
            self._log(f"  ⚠ list_tables failed: {e}")

        planner = SmartPlanner(
            source_connector=src_conn,
            source_db_type=src_type,
            target_db_type=tgt_type,
            source_schema=src_schema,
            target_schema=tgt_schema,
        )
        return planner.build_plan(
            tables=tables,
            progress_cb=lambda step, msg: self._log(f"  [{step}] {msg}")
        )

    def _preflight(self, tgt_conn, tgt_schema: str, plan: MigrationPlan):
        """Run pre-flight checks and auto-fix what we can."""
        # 1. Ensure target schema exists
        try:
            tgt_conn.fetchone(f"CREATE SCHEMA IF NOT EXISTS {tgt_schema}")
            self._log(f"  ✅ Schema '{tgt_schema}' ready on target")
        except Exception as e:
            self._log(f"  ⚠ Could not create schema: {e}")

        # 2. Foreign keys need no disabling: tables are created without them
        # and they are added after the load (post-migration step), which
        # checks every loaded row. The old SET session_replication_role here
        # affected only this one connection — not the loader's — and needs
        # superuser, so the "FK constraints disabled" it logged was not true.
        if any(tp.has_fk for tp in plan.tables):
            self._log("  ☑ Foreign keys and triggers are added after the data load")

        # 3. Log pre-checks
        for check in plan.pre_checks:
            self._log(f"  ☑ {check}")

    def _create_target_tables(self, src_conn, tgt_conn,
                              src_schema, tgt_schema, src_type, tgt_type,
                              plan: MigrationPlan):
        """Create target tables with properly mapped column types.

        Always drops and recreates to ensure correct types.
        """
        from core.type_mapper import TypeMapper, ColumnType
        from ai.session import get_session

        self._log(f"  TypeMapper: {src_type} → {tgt_type}")

        session = get_session()
        overrides = getattr(session, 'type_overrides', {})
        mapper = TypeMapper(src_type, tgt_type, overrides=overrides)

        if not mapper._map:
            self._log(f"  ❌ CRITICAL: TypeMapper has EMPTY map for ({src_type}, {tgt_type})!")
            self._log(f"     Available: {list(mapper._map.keys())[:5]}...")
            return

        ordered = plan.ordered_tables()
        created = 0
        all_table_ddls = []   # collect for saving to project

        for tp in ordered:
            table = tp.table_name
            try:
                # Always drop and recreate to ensure correct types
                drop_sql = f'DROP TABLE IF EXISTS "{tgt_schema}"."{table.lower()}" CASCADE'
                try:
                    tgt_conn.fetchall(drop_sql)
                    if hasattr(tgt_conn, '_conn'):
                        tgt_conn._conn.commit()
                except Exception:
                    pass

                # Get full source metadata
                full_meta = src_conn.get_full_table_meta(src_schema, table)

                # Build column DDL with proper type mapping
                col_defs = []
                for col in full_meta.columns:
                    src_ct = ColumnType(
                        name=col.data_type,
                        precision=getattr(col, 'precision', None),
                        scale=getattr(col, 'scale', None),
                        nullable=col.nullable,
                        length=getattr(col, 'length', None),
                    )
                    tgt_ct = mapper.map_with_context(src_ct, table_name=table, column_name=col.name)

                    # Build DDL type string
                    tgt_ddl_type = tgt_ct.name
                    _no_param = {
                        "SMALLINT", "INTEGER", "BIGINT", "TEXT", "BYTEA", "BOOLEAN",
                        "REAL", "DOUBLE PRECISION", "DATE", "JSONB", "UUID",
                        "TIMESTAMPTZ", "INTERVAL", "SERIAL", "BIGSERIAL",
                    }
                    if tgt_ddl_type.upper() in _no_param:
                        pass
                    elif tgt_ct.precision is not None and tgt_ct.scale is not None and tgt_ct.scale > 0:
                        tgt_ddl_type = f"{tgt_ct.name}({tgt_ct.precision},{tgt_ct.scale})"
                    elif tgt_ct.precision is not None and tgt_ct.name.upper() == "NUMERIC":
                        tgt_ddl_type = f"NUMERIC({tgt_ct.precision})"
                    elif tgt_ct.length and tgt_ct.name.upper() in ("VARCHAR", "CHAR", "VARCHAR2", "NVARCHAR"):
                        tgt_ddl_type = f"{tgt_ct.name}({tgt_ct.length})"
                    elif tgt_ct.name.upper() == "TIMESTAMP" and getattr(col, 'precision', None) is not None:
                        tgt_ddl_type = f"TIMESTAMP({col.precision})"

                    null_str = "" if col.nullable else " NOT NULL"
                    col_defs.append(f'  "{col.name.lower()}" {tgt_ddl_type}{null_str}')
                    self._log(f"    {col.name}: {col.data_type}({col.precision},{col.scale},{col.length}) → {tgt_ddl_type}")

                # Primary key constraint
                pk_cols = getattr(full_meta, 'primary_key', [])
                pk_clause = ""
                if pk_cols:
                    pk_list = ", ".join(f'"{c.lower()}"' for c in pk_cols)
                    pk_clause = f",\n  PRIMARY KEY ({pk_list})"

                ddl = (
                    f'CREATE TABLE "{tgt_schema}"."{table.lower()}" (\n'
                    + ",\n".join(col_defs)
                    + pk_clause
                    + "\n)"
                )

                self._log(f"  DDL: {ddl[:200]}...")
                tgt_conn.fetchall(ddl)
                if hasattr(tgt_conn, '_conn'):
                    tgt_conn._conn.commit()
                created += 1
                all_table_ddls.append(ddl + ";")
                self._log(f"  ✅ Created {tgt_schema}.{table.lower()}")

            except Exception as exc:
                import traceback
                self._log(f"  ❌ Failed to create {table}: {exc}")
                self._log(f"     {traceback.format_exc()[:300]}")

        self._log(f"  📊 {created}/{len(ordered)} tables created with proper types")

        # Save CREATE TABLE DDLs to project
        pm = getattr(self, '_project', None)
        if pm and all_table_ddls:
            try:
                import datetime
                hdr = (
                    f"-- CREATE TABLE DDLs\n"
                    f"-- Source: {src_type} / {src_schema}\n"
                    f"-- Target: {tgt_type} / {tgt_schema}\n"
                    f"-- Date: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n\n"
                )
                pm.save_text("02_schema_ddl/02_tables.sql", hdr + "\n\n".join(all_table_ddls) + "\n")
                self._log(f"  📁 Saved {len(all_table_ddls)} table DDLs to project")
            except Exception:
                pass

    def _migrate_all(self, src_conn, tgt_conn,
                     src_schema, tgt_schema, src_type, tgt_type,
                     plan: MigrationPlan):
        """Execute migration with PARALLEL table processing (Flash speed)."""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        ordered = plan.ordered_tables()
        total   = len(ordered)
        # Use client-configured parallel tables, default 4
        max_parallel = min(getattr(self, '_parallel_tables', 4) or 4, total)

        self._log(f"\n⚡ Flash parallel migration: {total} tables, {max_parallel} workers")

        def _run_one(idx, tp):
            """Migrate one table in a thread pool worker."""
            if self._stop_flag:
                return False
            while self._paused and not self._stop_flag:
                time.sleep(0.5)

            self._log(f"\n📦 [{idx+1}/{total}] Migrating {tp.table_name} "
                      f"({tp.estimated_rows:,} rows, {tp.size_mb:.1f} MB)")

            result = self._table_results[tp.table_name]
            result.status = TableStatus.RUNNING
            self._emit_status(current_table=tp.table_name)

            return self._migrate_table_with_autofix(
                src_conn, tgt_conn, src_schema, tgt_schema,
                src_type, tgt_type, tp, result
            )

        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            futures = {
                pool.submit(_run_one, idx, tp): tp
                for idx, tp in enumerate(ordered)
            }
            for future in as_completed(futures):
                tp = futures[future]
                try:
                    success = future.result()
                except Exception as exc:
                    success = False
                    self._log(f"  ❌ {tp.table_name} failed: {exc}")

                result = self._table_results[tp.table_name]
                if success:
                    self._rows_done += result.rows_done
                    self._emit_status(current_table=tp.table_name)

        # ══════════════════════════════════════════════════════════
        # Post-migration: apply PKs, indexes, FKs, triggers, sequences
        # ══════════════════════════════════════════════════════════
        self._log("\n🔧 Running post-migration steps…")
        self._apply_post_data_all(
            src_conn, tgt_conn, src_schema, tgt_schema, src_type, tgt_type, plan
        )

        # ══════════════════════════════════════════════════════════
        # Sequence synchronisation
        # ══════════════════════════════════════════════════════════
        if tgt_type.lower() == "postgres":
            self._sync_sequences_pg(tgt_conn, tgt_schema)

        # ══════════════════════════════════════════════════════════
        # Code object migration (Oracle/MySQL → PG)
        # ══════════════════════════════════════════════════════════
        if src_type.lower() in ("oracle", "mysql", "mariadb"):
            self._src_type = src_type
            self._migrate_code_objects_ap(
                src_conn, tgt_conn, src_schema, tgt_schema
            )

    def _apply_post_data_all(self, src_conn, tgt_conn,
                             src_schema, tgt_schema,
                             src_type, tgt_type, plan):
        """Apply PKs, indexes, FKs, triggers for all tables and save SQL artifacts."""
        try:
            import datetime
            from schema.metadata_migrator import MetadataMigrator
            migrator = MetadataMigrator(
                source_conn=src_conn, target_conn=tgt_conn,
                source_db_type=src_type, target_db_type=tgt_type,
            )
            pm = getattr(self, '_project', None)
            ok = 0; failed = 0
            totals = {"pk": 0, "idx": 0, "fk": 0, "trg": 0, "seq": 0, "cmt": 0}
            all_sql = {
                "sequences": [], "indexes": [], "primary_keys": [],
                "unique_constraints": [], "check_constraints": [],
                "foreign_keys": [], "triggers": [], "comments": [],
                "disable_triggers": [], "enable_triggers": [], "drop_table": [],
                "create_table": [],
            }

            # FKs go in a second pass, once every table has its keys: in the
            # same per-table pass an FK to a table later in the list failed.
            metas = []
            for tp in plan.tables:
                if self._stop_flag:
                    break
                tgt_tbl = tp.table_name.lower() if tgt_type.lower() == "postgres" else tp.table_name
                try:
                    full_meta = src_conn.get_full_table_meta(src_schema, tp.table_name)

                    # Apply to target DB
                    result = migrator.apply_post_data(full_meta, tgt_schema, tgt_tbl,
                                                      include_fks=False)
                    metas.append((tgt_tbl, full_meta))
                    ok += 1
                    totals["pk"]  += (1 if result.get("primary_key") else 0)
                    totals["idx"] += result.get("indexes", 0)
                    totals["fk"]  += result.get("foreign_keys", 0)
                    totals["trg"] += result.get("triggers", 0)
                    totals["cmt"] += result.get("comments", 0)
                    totals["seq"] += len(full_meta.sequences)

                    # Collect SQL for project files
                    sql_dict = migrator.collect_all_sql(full_meta, tgt_schema, tgt_tbl)
                    for key in all_sql:
                        if key in sql_dict:
                            all_sql[key].extend(sql_dict[key])

                    self._log(
                        f"  ☑ {tgt_tbl}: pk={1 if result.get('primary_key') else 0} "
                        f"idx={result.get('indexes',0)} fk={result.get('foreign_keys',0)} "
                        f"trg={result.get('triggers',0)} seq={len(full_meta.sequences)}"
                    )
                    for kind, name, err in result.get("failed", []):
                        failed += 1
                        self._log(f"  ❌ {tgt_tbl}: {kind} {name} not created — {err}")
                    for note in result.get("notes", []):
                        self._log(f"  ⚠ {tgt_tbl}: {note}")
                except Exception as e:
                    failed += 1
                    self._log(f"  ⚠ {tgt_tbl}: post-data error — {e}")

            for tgt_tbl, full_meta in metas:
                if self._stop_flag or not full_meta.foreign_keys:
                    continue
                fk_res = migrator.apply_foreign_keys(full_meta, tgt_schema, tgt_tbl)
                totals["fk"] += fk_res["foreign_keys"]
                self._log(f"  ☑ {tgt_tbl}: fk={fk_res['foreign_keys']}")
                for kind, name, err in fk_res["failed"]:
                    failed += 1
                    self._log(f"  ❌ {tgt_tbl}: {kind} {name} not created — {err}")

            self._log(
                f"  📊 Post-data: {totals['pk']} PKs, {totals['idx']} indexes, "
                f"{totals['fk']} FKs, {totals['trg']} triggers, "
                f"{totals['seq']} sequences — {ok} OK, {failed} warnings"
            )

            # ── Save SQL artifacts to project ─────────────────────
            if pm:
                ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                hdr = (
                    f"-- Generated by DBMigrate Pro (AutoPilot)\n"
                    f"-- Source: {src_type} / {src_schema}\n"
                    f"-- Target: {tgt_type} / {tgt_schema}\n"
                    f"-- Date: {ts}\n\n"
                )
                _files = {
                    "02_schema_ddl/01_sequences.sql":      all_sql["sequences"],
                    "02_schema_ddl/05_indexes.sql":        all_sql["indexes"],
                    "02_schema_ddl/06_constraints.sql":    (
                        all_sql["primary_keys"]
                        + all_sql["unique_constraints"]
                        + all_sql["check_constraints"]
                        + all_sql["foreign_keys"]
                    ),
                    "02_schema_ddl/07_triggers.sql":       all_sql["triggers"],
                    "02_schema_ddl/08_comments.sql":       all_sql["comments"],
                    "02_schema_ddl/disable_triggers.sql":  all_sql["disable_triggers"],
                    "02_schema_ddl/enable_triggers.sql":   all_sql["enable_triggers"],
                    "02_schema_ddl/00_rollback_drop_all.sql": all_sql["drop_table"],
                }
                saved = 0
                for fpath, sqls in _files.items():
                    if sqls:
                        try:
                            pm.save_text(fpath, hdr + "\n".join(sqls) + "\n")
                            saved += 1
                        except Exception:
                            pass
                self._log(f"  📁 Saved {saved} SQL artifact files to project")

        except Exception as e:
            self._log(f"  ❌ Post-data phase error: {e}")

    def _sync_sequences_pg(self, tgt_conn, tgt_schema):
        """Move every sequence clear of the loaded data.

        Delegates to core.sequence_reconcile, which finds sequences with no
        owning column (what an Oracle sequence normally becomes), resets an
        empty table's sequence so the next value is 1 rather than 2, and
        reports what it could not reconcile. The loop that used to live here
        did none of those and swallowed per-sequence errors, so a sequence
        left behind was invisible until a user hit a duplicate key.
        """
        raw = getattr(tgt_conn, "conn", None) or getattr(tgt_conn, "connection", None)
        if raw is not None:
            try:
                from core.sequence_reconcile import SequenceReconciler

                report = SequenceReconciler(raw, tgt_schema).run()
                done = len([r for r in report.results if not r.needs_attention])
                self._log(f"  🔢 Sequences reconciled: {done}/{len(report.results)}")
                for r in report.results:
                    if r.needs_attention:
                        self._log(f"  ⚠ {r.sequence}: {r.status.value} {r.error}".rstrip())
                pm = getattr(self, "_project", None)
                if pm:
                    try:
                        pm.save_text("02_schema_ddl/sync_sequences.txt", report.render())
                    except Exception:
                        pass
                return
            except Exception as exc:
                self._log(f"  ⚠ Sequence reconciler unavailable ({exc}); using fallback")

        try:
            seq_rows = tgt_conn.fetchall("""
                SELECT seq.relname, tab.relname, col.attname
                FROM pg_class seq
                JOIN pg_depend dep ON dep.objid = seq.oid
                  AND dep.classid = 'pg_class'::regclass AND dep.deptype = 'a'
                JOIN pg_class tab ON tab.oid = dep.refobjid
                  AND dep.refclassid = 'pg_class'::regclass
                JOIN pg_attribute col ON col.attrelid = tab.oid
                  AND col.attnum = dep.refobjsubid
                JOIN pg_namespace ns ON seq.relnamespace = ns.oid
                WHERE ns.nspname = %s AND seq.relkind = 'S'
            """, (tgt_schema,))
            synced = 0
            sync_sqls = []
            for seq_name, table_name, col_name in seq_rows:
                try:
                    val_row = tgt_conn.fetchone(
                        f'SELECT MAX("{col_name}") FROM "{tgt_schema}"."{table_name}"'
                    )
                    max_val = val_row[0] if val_row and val_row[0] else 1
                    tgt_conn.execute(
                        f"SELECT setval('{tgt_schema}.\"{seq_name}\"', %s, true)",
                        (int(max_val),)
                    )
                    synced += 1
                    sync_sqls.append(
                        f"-- {seq_name} for {table_name}.{col_name}\n"
                        f"SELECT setval('{tgt_schema}.\"{seq_name}\"', {int(max_val)}, true);"
                    )
                except Exception:
                    pass
            self._log(f"  🔢 Sequences synced: {synced}/{len(seq_rows)}")

            # Save to project
            pm = getattr(self, '_project', None)
            if pm and sync_sqls:
                try:
                    pm.save_text(
                        "02_schema_ddl/sync_sequences.sql",
                        "-- Sequence sync (setval to max ID)\n\n"
                        + "\n\n".join(sync_sqls) + "\n"
                    )
                except Exception:
                    pass
        except Exception as e:
            self._log(f"  ⚠ Sequence sync error: {e}")

    def _migrate_code_objects_ap(self, src_conn, tgt_conn, src_schema, tgt_schema):
        """Migrate procedures, functions, triggers, packages to PG and save to project."""
        try:
            src_type = getattr(self, '_src_type', 'oracle').lower()
            if src_type not in ("oracle", "mysql", "mariadb"):
                self._log(f"\n📝 Code migration from {src_type} not yet supported — skipped")
                return

            self._log("\n📝 Migrating code objects (procedures, functions, packages)…")
            pm = getattr(self, '_project', None)

            if src_type in ("mysql", "mariadb"):
                # MySQL/MariaDB: routines from INFORMATION_SCHEMA
                rows = []
                for rtype in ("PROCEDURE", "FUNCTION"):
                    r = src_conn.fetchall(
                        "SELECT ROUTINE_NAME, ROUTINE_TYPE, ROUTINE_DEFINITION "
                        "FROM INFORMATION_SCHEMA.ROUTINES "
                        "WHERE ROUTINE_SCHEMA=%s AND ROUTINE_TYPE=%s",
                        (src_schema, rtype),
                    )
                    for name, otype, body in r:
                        rows.append((name, otype, body or ""))
                # MySQL triggers
                tr = src_conn.fetchall(
                    "SELECT TRIGGER_NAME, 'TRIGGER', ACTION_STATEMENT "
                    "FROM INFORMATION_SCHEMA.TRIGGERS "
                    "WHERE TRIGGER_SCHEMA=%s",
                    (src_schema,),
                )
                rows.extend(tr)
            else:
                # Oracle: from all_source
                rows = src_conn.fetchall("""
                    SELECT name, type, text FROM all_source
                    WHERE owner = UPPER(:s)
                      AND type IN ('PROCEDURE','FUNCTION','TRIGGER','PACKAGE','PACKAGE BODY')
                    ORDER BY name, type, line
                """, {"s": src_schema})

            from collections import defaultdict
            src_map = defaultdict(list)
            for name, otype, text in rows:
                src_map[(name, otype)].append(text)

            objects = {(n, t): "".join(l) for (n, t), l in src_map.items()}
            standalone = {k: v for k, v in objects.items() if k[1] not in ("PACKAGE", "PACKAGE BODY")}
            packages = {}
            for (name, otype), src_text in objects.items():
                if otype in ("PACKAGE", "PACKAGE BODY"):
                    packages.setdefault(name, {})[otype] = src_text

            # Pick the right transpiler based on source DB
            if src_type in ("mysql", "mariadb"):
                from schema.mysql_transpiler import MySQLTranspiler
                transpiler = MySQLTranspiler()
            else:
                from schema.transpiler import PLSQLTranspiler
                transpiler = PLSQLTranspiler()
            ok = 0; failed = 0; skipped = 0; pkg_ok = 0

            for (name, otype), src_text in standalone.items():
                if self._stop_flag:
                    break
                # Save original
                if pm:
                    try:
                        pm.save_original_code(otype.lower(), name, src_text)
                    except Exception:
                        pass
                try:
                    result = transpiler.transpile(src_text)
                    if result.success and result.converted.strip():
                        tgt_conn.execute(result.converted)
                        ok += 1
                        self._log(f"  ✓ {name} ({otype})")
                        # Save converted
                        if pm:
                            try:
                                pm.save_converted_code(
                                    otype.lower(), name, result.converted,
                                    result.warnings if result.warnings else None,
                                )
                            except Exception:
                                pass
                    else:
                        skipped += 1
                        self._log(f"  ~ {name} ({otype}): needs manual review")
                except Exception as e:
                    failed += 1
                    self._log(f"  ✕ {name} ({otype}): {e}")

            # Packages
            if packages:
                try:
                    from schema.package_converter import PackageConverter
                    pkg_conv = PackageConverter()
                    for pkg_name, parts in packages.items():
                        if self._stop_flag:
                            break
                        spec = parts.get("PACKAGE", "")
                        body = parts.get("PACKAGE BODY", "")
                        # Save original
                        if pm:
                            try:
                                pm.save_original_code(
                                    "packages", pkg_name,
                                    f"-- PACKAGE SPEC\n{spec}\n\n-- PACKAGE BODY\n{body}"
                                )
                            except Exception:
                                pass
                        try:
                            result = pkg_conv.convert(
                                pkg_name, spec, body,
                                target_schema=tgt_schema,
                            )
                            converted = getattr(result, 'pg_sql', '') or ''
                            if not converted and hasattr(result, 'functions'):
                                converted = "\n\n".join(result.functions)
                            if converted.strip():
                                tgt_conn.execute(converted)
                                pkg_ok += 1
                                self._log(f"  ✓ PACKAGE {pkg_name} → PG functions")
                                if pm:
                                    try:
                                        pm.save_converted_code(
                                            "packages", pkg_name, converted,
                                            getattr(result, 'warnings', None),
                                        )
                                    except Exception:
                                        pass
                            else:
                                skipped += 1
                                self._log(f"  ~ PACKAGE {pkg_name}: needs manual review")
                        except Exception as e:
                            failed += 1
                            self._log(f"  ✕ PACKAGE {pkg_name}: {e}")
                except ImportError:
                    self._log("  ⚠ PackageConverter not available")

            self._log(
                f"  📝 Code objects: {ok} applied, {pkg_ok} packages, "
                f"{skipped} manual, {failed} failed"
            )
        except Exception as e:
            self._log(f"  ❌ Code migration error: {e}")

    def _migrate_table_with_autofix(self, src_conn, tgt_conn,
                                     src_schema, tgt_schema,
                                     src_type, tgt_type,
                                     tp: TablePlan,
                                     result: TableResult) -> bool:
        """
        Migrate one table. On failure, auto-detect the issue,
        apply a fix, and retry up to MAX_RETRIES_PER_TABLE times.
        """
        # Use client performance settings if provided, else auto-tune
        batch_override = getattr(self, '_batch_override', None)
        pipe_override = getattr(self, '_pipe_override', None)
        table_config = {
            **self._config,
            "batch_size": batch_override or tp.recommended_batch_size,
            "workers":    pipe_override or tp.recommended_workers,
        }
        retry = 0

        while retry <= self.MAX_RETRIES_PER_TABLE:
            try:
                rows = self._do_migrate_table(
                    src_conn, tgt_conn, src_schema, tgt_schema,
                    src_type, tgt_type, tp, table_config, result
                )
                result.rows_done = rows
                if result.fixes_applied > 0:
                    result.status = TableStatus.FIXED
                    self._log(f"  ✅ {tp.table_name}: {rows:,} rows (auto-fixed {result.fixes_applied} issue(s))")
                else:
                    result.status = TableStatus.DONE
                    self._log(f"  ✅ {tp.table_name}: {rows:,} rows")
                return True

            except Exception as exc:
                retry += 1
                issue = self._intelligence.detect(exc, table=tp.table_name)
                issue.retry_count = retry
                self._issues.append(issue)
                result.issues.append(issue)

                self._log(f"  ⚠ [{self._intelligence_level.name}] Issue detected: "
                          f"{issue.message} [{issue.issue_type.name}]")

                if issue.severity == Severity.CRITICAL and retry > 1:
                    result.status = TableStatus.FAILED
                    result.error_msg = issue.message
                    self._log(f"  ❌ {tp.table_name}: CRITICAL — {issue.message}")
                    return False

                # SMART+: root cause analysis on accumulated issues
                if (self._intelligence_level >= IntelligenceLevel.SMART
                        and len(self._issues) >= 2):
                    analysis = self._intelligence.analyze(
                        self._issues, table_config,
                        source_db=self._config.get("source_type", ""),
                        target_db=self._config.get("target_type", ""),
                    )
                    self._root_causes = analysis.root_causes
                    self._online_solutions = analysis.online_solutions
                    if analysis.root_causes:
                        for rc in analysis.root_causes:
                            self._log(f"  🧠 Root cause ({rc.confidence:.0%}): {rc.root_cause}")
                    self._emit_status()

                # Apply fix
                self._set_phase(Phase.FIXING)
                fix_result = self._fixer.fix(issue, table_config, tgt_conn, tgt_schema)

                if fix_result.success:
                    # EXPERT: ask user for approval before applying
                    if self._intelligence_level >= IntelligenceLevel.EXPERT:
                        self._log(f"  🔍 Suggested fix: {fix_result.description}")
                        approved = self._request_approval(issue, fix_result)
                        if not approved:
                            self._log(f"  ⏭ Fix skipped by user")
                            result.status = TableStatus.FAILED
                            result.error_msg = "Fix rejected by user"
                            return False

                    result.fixes_applied += 1
                    table_config.update(fix_result.config_changes)
                    self._log(f"  🔧 Auto-fix applied: {fix_result.description}")
                    if fix_result.retry:
                        self._set_phase(Phase.MIGRATING)
                        self._log(f"  🔄 Retrying {tp.table_name} (attempt {retry+1}/{self.MAX_RETRIES_PER_TABLE+1})…")
                        continue
                else:
                    # EXPERT: try online solutions
                    if (self._intelligence_level >= IntelligenceLevel.EXPERT
                            and self._online_solutions):
                        self._log(f"  🌐 {len(self._online_solutions)} online solution(s) found")
                        for sol in self._online_solutions[:3]:
                            self._log(f"     → {sol.title} ({sol.source_name})")
                    self._log(f"  ❌ Fix failed: {fix_result.description}")
                    result.status = TableStatus.FAILED
                    result.error_msg = issue.message
                    return False

        result.status = TableStatus.FAILED
        result.error_msg = f"Max retries ({self.MAX_RETRIES_PER_TABLE}) exceeded"
        self._log(f"  ❌ {tp.table_name}: giving up after {self.MAX_RETRIES_PER_TABLE} retries")
        return False

    def _do_migrate_table(self, src_conn, tgt_conn,
                           src_schema, tgt_schema,
                           src_type, tgt_type,
                           tp: TablePlan, config: dict,
                           result: TableResult) -> int:
        """
        Migrate one table using FlashMigrationEngine (fast path) with
        fallback to direct cursor-based migration.
        """
        batch_size = config.get("batch_size", tp.recommended_batch_size)
        workers    = config.get("workers", tp.recommended_workers)

        # Try the fast FlashMigrationEngine path first
        try:
            from core.engine import FlashMigrationEngine, MigrationConfig
            from connectors import get_connector

            src_cls = get_connector(src_type)
            tgt_cls = get_connector(tgt_type)

            mc = MigrationConfig(
                source_connector_cls=src_cls,
                source_config={
                    "host": src_conn.config.host,
                    "port": src_conn.config.port,
                    "database": src_conn.config.database,
                    "username": src_conn.config.username,
                    "password": src_conn.config.password,
                    "schema": src_schema,
                },
                source_schema=src_schema,
                source_table=tp.table_name,
                target_connector_cls=tgt_cls,
                target_config={
                    "host": tgt_conn.config.host,
                    "port": tgt_conn.config.port,
                    "database": tgt_conn.config.database,
                    "username": tgt_conn.config.username,
                    "password": tgt_conn.config.password,
                    "schema": tgt_schema,
                },
                target_schema=tgt_schema,
                target_table=tp.table_name.lower(),
                num_workers=workers,
                batch_size=batch_size,
                source_db_type=src_type,
                target_db_type=tgt_type,
                skip_post_data=True,
                drop_target_if_exists=False,
            )

            t0 = time.time()
            engine = FlashMigrationEngine(mc)

            def on_progress(stats):
                result.rows_done  = getattr(stats, "rows_loaded", 0) or 0
                result.throughput = getattr(stats, "throughput_rows_per_sec", 0) or 0
                result.elapsed_sec = time.time() - t0
                self._emit_status(current_table=tp.table_name)

            engine.on_progress(on_progress)
            engine.run()
            result.elapsed_sec = time.time() - t0
            self._log(f"    ⚡ FlashEngine: {result.rows_done:,} rows in {result.elapsed_sec:.1f}s")
            return result.rows_done or tp.estimated_rows

        except Exception as e:
            self._log(f"    ⚠ FlashEngine failed ({e}), using direct migration…")

        # Fallback to direct cursor-based migration
        return self._direct_migrate_table(
            src_conn, tgt_conn, src_schema, tgt_schema,
            tp, batch_size, result
        )

    def _direct_migrate_table(self, src_conn, tgt_conn,
                               src_schema, tgt_schema,
                               tp: TablePlan, batch_size: int,
                               result: TableResult) -> int:
        """
        Direct migration: SELECT from source → INSERT to target in small batches.
        Target table must already exist (created in _create_target_tables).
        """
        self._log(f"    Extracting {tp.table_name}…")

        # Get column names via cursor.description (avoids ALL_TAB_COLUMNS)
        try:
            with src_conn._conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {tp.table_name} WHERE ROWNUM = 0")
                col_names = [desc[0] for desc in cur.description]
        except Exception as e:
            self._log(f"    ❌ Cannot get columns: {e}")
            return 0

        self._log(f"    Columns: {len(col_names)}")

        # Use small batch (500 rows) for reliability — avoids memory issues
        fetch_size = min(batch_size, 500)

        t0 = time.time()
        total_rows = 0
        errors = 0

        # Simple cursor-based fetch — no stream_rows, no prefetch tricks
        try:
            col_list_src = ", ".join(f'"{c}"' for c in col_names)
            sql = f"SELECT {col_list_src} FROM {tp.table_name}"

            with src_conn._conn.cursor() as cur:
                cur.arraysize = fetch_size
                cur.execute(sql)

                while True:
                    rows = cur.fetchmany(fetch_size)
                    if not rows:
                        break
                    err = self._flush_batch(tgt_conn, tgt_schema, tp.table_name, col_names, rows)
                    errors += err
                    total_rows += len(rows)
                    result.rows_done   = total_rows
                    result.throughput  = total_rows / max(0.1, time.time() - t0)
                    result.elapsed_sec = time.time() - t0
                    self._emit_status(current_table=tp.table_name)

                    if total_rows % 5000 < fetch_size:
                        self._log(f"    {tp.table_name}: {total_rows:,} rows…")

        except Exception as e:
            self._log(f"    ⚠ Extract error: {e}")

        self._log(f"    {tp.table_name}: {total_rows:,} rows ({errors} errors)")
        return total_rows

    def _flush_batch(self, tgt_conn, schema, table, columns, rows) -> int:
        """Insert rows to target PostgreSQL. Returns error count."""
        if not rows:
            return 0

        col_list = ", ".join(f'"{c.lower()}"' for c in columns)
        tgt_table = f'"{schema}"."{table.lower()}"'
        errors = 0

        # Build multi-row INSERT: INSERT INTO t (cols) VALUES (...), (...), (...)
        # Much faster than one INSERT per row
        all_val_groups = []
        for row in rows:
            vals = []
            for v in row:
                if v is None:
                    vals.append("NULL")
                elif isinstance(v, (int, float)):
                    vals.append(str(v))
                elif isinstance(v, bytes):
                    vals.append(f"'\\x{v.hex()}'")
                elif isinstance(v, datetime):
                    vals.append(f"'{v.isoformat()}'")
                else:
                    s = str(v).replace("'", "''")
                    vals.append(f"'{s}'")
            all_val_groups.append(f"({', '.join(vals)})")

        # Execute in chunks of 100 rows per INSERT statement
        chunk_size = 100
        for i in range(0, len(all_val_groups), chunk_size):
            chunk = all_val_groups[i:i + chunk_size]
            sql = f"INSERT INTO {tgt_table} ({col_list}) VALUES {', '.join(chunk)}"
            try:
                tgt_conn.fetchall(sql)
            except Exception as e:
                errors += len(chunk)
                if errors <= 3:
                    self._log(f"    ⚠ INSERT error: {str(e)[:150]}")

        try:
            if hasattr(tgt_conn, '_conn') and tgt_conn._conn:
                tgt_conn._conn.commit()
        except Exception:
            pass

        return errors

    def _validate(self, src_conn, tgt_conn, src_schema, tgt_schema, plan: MigrationPlan):
        """Post-migration row count validation."""
        passed = 0
        failed = 0
        for tp in plan.tables:
            try:
                src_ct = src_conn.fetchone(
                    f"SELECT COUNT(*) FROM {src_schema}.{tp.table_name}"
                )[0]
                tgt_ct = tgt_conn.fetchone(
                    f"SELECT COUNT(*) FROM {tgt_schema}.{tp.table_name}"
                )[0]
                if src_ct == tgt_ct:
                    self._log(f"  ✅ {tp.table_name}: {src_ct:,} rows ✓")
                    passed += 1
                else:
                    self._log(f"  ⚠ {tp.table_name}: source={src_ct:,} target={tgt_ct:,} MISMATCH")
                    failed += 1
            except Exception as e:
                self._log(f"  ⚠ {tp.table_name}: validation error — {e}")

        self._log(f"\n  Validation: {passed} passed, {failed} mismatches")

    # ── Status / logging ──────────────────────────────────────────────────────

    def _set_phase(self, phase: Phase):
        self._phase = phase
        self._emit_status()

    def _log(self, message: str):
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        self._log_lines.append(line)
        if len(self._log_lines) > 500:
            self._log_lines = self._log_lines[-400:]
        self._emit_status()

    def _emit_status(self, current_table: str = ""):
        elapsed = 0.0
        if self._started_at:
            elapsed = (datetime.now() - self._started_at).total_seconds()

        plan = self._plan
        total = len(plan.tables) if plan else 0
        done  = sum(1 for r in self._table_results.values()
                    if r.status in (TableStatus.DONE, TableStatus.FIXED))
        failed = sum(1 for r in self._table_results.values()
                     if r.status == TableStatus.FAILED)

        pct = (done / total * 100) if total > 0 else 0.0

        issues_fixed    = sum(1 for i in self._issues if i.fixed)
        issues_critical = sum(1 for i in self._issues if i.severity == Severity.CRITICAL)

        throughput = sum(
            r.throughput for r in self._table_results.values()
            if r.status == TableStatus.RUNNING
        )

        # ETA
        rows_remaining = max(0, self._rows_total - self._rows_done)
        eta = (rows_remaining / throughput) if throughput > 0 else 0.0

        phase_labels = {
            Phase.IDLE:              "Idle",
            Phase.DISCOVERING:       "Discovering schema…",
            Phase.PLANNING:          "Building migration plan…",
            Phase.PRE_FLIGHT:        "Running pre-flight checks…",
            Phase.AWAITING_APPROVAL: "Awaiting approval…",
            Phase.MIGRATING:         "Migrating data…",
            Phase.FIXING:            "Auto-fixing issue…",
            Phase.VALIDATING:        "Validating migration…",
            Phase.DONE:              "Migration Complete ✅",
            Phase.FAILED:            "Migration Failed ❌",
            Phase.PAUSED:            "Paused ⏸",
        }

        status = AutoPilotStatus(
            phase=self._phase,
            phase_label=phase_labels.get(self._phase, str(self._phase)),
            progress_pct=pct,
            current_table=current_table,
            tables_total=total,
            tables_done=done,
            tables_failed=failed,
            rows_total=self._rows_total,
            rows_done=self._rows_done,
            throughput=throughput,
            elapsed_sec=elapsed,
            issues_detected=len(self._issues),
            issues_fixed=issues_fixed,
            issues_critical=issues_critical,
            table_results=list(self._table_results.values()),
            log_lines=list(self._log_lines),
            plan=self._plan,
            eta_seconds=eta,
            started_at=self._started_at,
            finished_at=self._finished_at,
            intelligence_level=self._intelligence_level.name,
            root_causes=list(self._root_causes),
            online_solutions=list(self._online_solutions),
            pending_approval=self._pending_approval,
        )

        for cb in self._status_callbacks:
            try:
                cb(status)
            except Exception:
                pass

    def _abort(self):
        self._set_phase(Phase.FAILED)
        self._finished_at = datetime.now()
        self._log("⏹ Migration stopped by user.")
        self._emit_status()
