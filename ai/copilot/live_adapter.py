"""
LiveEngineAdapter — wires the Copilot tools to the REAL migration engine.

Implements the :class:`~ai.copilot.tools.EngineAdapter` protocol against the
actual components:

  * discover_schema        → source connector ``list_tables`` / metadata
  * assess_table           → table metadata + TypeMapper (flags tricky types)
  * propose_migration_plan → ``ai.smart_planner.SmartPlanner.build_plan``
  * execute_migration      → ``core.engine.FlashMigrationEngine`` per table
  * read_validation_report → ``<project>/05_validation/compare_report.json``
  * cancel_run             → best-effort cancel of the in-flight engine

Heavy/external dependencies (connectors, planner, engine) are **injected**, so
the adapter is unit-testable with fakes and never requires a live database to
import or to exercise its logic. In production, the GUI/CLI constructs it with
live connectors; here the defaults point at the real classes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, List, Optional

from loguru import logger


class LiveEngineAdapter:
    def __init__(
        self,
        *,
        source_connector: Any = None,
        target_connector: Any = None,
        source_db_type: str = "oracle",
        target_db_type: str = "postgres",
        source_schema: str = "",
        target_schema: str = "",
        source_connector_cls: Optional[type] = None,
        target_connector_cls: Optional[type] = None,
        source_config: Optional[dict] = None,
        target_config: Optional[dict] = None,
        project_dir: Optional[str] = None,
        enable_merkle: bool = True,
        planner_factory: Optional[Callable[..., Any]] = None,
        engine_factory: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self.source_connector = source_connector
        self.target_connector = target_connector
        self.source_db_type = source_db_type
        self.target_db_type = target_db_type
        self.source_schema = source_schema
        self.target_schema = target_schema or source_schema
        self.source_connector_cls = source_connector_cls
        self.target_connector_cls = target_connector_cls
        self.source_config = source_config or {}
        self.target_config = target_config or {}
        self.project_dir = project_dir
        self.enable_merkle = enable_merkle
        self._planner_factory = planner_factory
        self._engine_factory = engine_factory
        self._current_engine = None
        self._cancel_requested = False

    # ── helpers ───────────────────────────────────────────────────────────
    def _require_source(self):
        if self.source_connector is None:
            raise RuntimeError("no source database connected")
        return self.source_connector

    def _resolve_planner(self, **kwargs):
        if self._planner_factory is not None:
            return self._planner_factory(**kwargs)
        from ai.smart_planner import SmartPlanner
        return SmartPlanner(**kwargs)

    def _resolve_engine(self, config):
        if self._engine_factory is not None:
            return self._engine_factory(config)
        from core.engine import FlashMigrationEngine
        return FlashMigrationEngine(config)

    # ── EngineAdapter surface ───────────────────────────────────────────────
    def discover_schema(self, schema: str = "") -> str:
        conn = self._require_source()
        schema = schema or self.source_schema
        tables = list(conn.list_tables(schema))
        shown = ", ".join(tables[:20]) + ("…" if len(tables) > 20 else "")
        return f"Schema '{schema or 'default'}': {len(tables)} table(s). {shown}"

    def assess_table(self, schema: str, table: str) -> str:
        conn = self._require_source()
        schema = schema or self.source_schema
        meta = conn.get_full_table_meta(schema, table)
        columns = getattr(meta, "columns", []) or []
        row_count = getattr(meta, "row_count", None)

        flagged: List[str] = []
        for col in columns:
            name = getattr(col, "name", "") or (col.get("name") if isinstance(col, dict) else "")
            dtype = getattr(col, "data_type", "") or (col.get("data_type") if isinstance(col, dict) else "")
            note = _flag_type(str(dtype).upper())
            if note:
                flagged.append(f"{name} ({dtype}): {note}")

        total = len(columns)
        auto = total - len(flagged)
        pct = round(100.0 * auto / total, 1) if total else 100.0
        lines = [
            f"Assessment of {schema}.{table}:",
            f"  rows: {row_count:,}" if isinstance(row_count, int) else "  rows: (unknown)",
            f"  columns: {total} — ~{pct}% map mechanically, {len(flagged)} need review",
        ]
        for f in flagged[:10]:
            lines.append(f"    - {f}")
        return "\n".join(lines)

    def propose_migration_plan(self, tables: List[str]) -> str:
        self._require_source()
        planner = self._resolve_planner(
            source_connector=self.source_connector,
            source_db_type=self.source_db_type,
            target_db_type=self.target_db_type,
            source_schema=self.source_schema,
            target_schema=self.target_schema,
        )
        plan = planner.build_plan(tables or None)
        lines = [
            f"Migration plan ({plan.source_db_type} → {plan.target_db_type}):",
            f"  tables: {len(plan.tables)} | rows: {plan.total_rows:,} | size: {plan.total_size_gb} GB",
            f"  risk: {plan.risk_level} | est: {plan.estimated_minutes:.1f} min | workers: {plan.total_workers}",
        ]
        for i, phase in enumerate(plan.phases, 1):
            lines.append(f"  phase {i}: {', '.join(phase)}")
        if plan.pre_checks:
            lines.append("  pre-checks: " + "; ".join(plan.pre_checks[:5]))
        return "\n".join(lines)

    def execute_migration(self, tables: List[str]) -> str:
        self._require_source()
        if self.target_connector_cls is None or self.source_connector_cls is None:
            raise RuntimeError("source/target connector classes not configured for execution")
        self._cancel_requested = False

        from core.engine import MigrationConfig

        results: List[str] = []
        total_rows = 0
        merkle_all_ok: Optional[bool] = None

        for table in tables:
            if self._cancel_requested:
                results.append("(cancelled before remaining tables)")
                break
            config = MigrationConfig(
                source_connector_cls=self.source_connector_cls,
                source_config=self.source_config,
                source_schema=self.source_schema,
                source_table=table,
                target_connector_cls=self.target_connector_cls,
                target_config=self.target_config,
                target_schema=self.target_schema,
                target_table=table,
                source_db_type=self.source_db_type,
                target_db_type=self.target_db_type,
                enable_merkle=self.enable_merkle,
            )
            engine = self._resolve_engine(config)
            self._current_engine = engine
            stats = engine.run()
            rows = getattr(stats, "rows_loaded", 0) or 0
            total_rows += rows
            merkle = getattr(stats, "merkle_match", None)
            if merkle is not None:
                merkle_all_ok = merkle if merkle_all_ok is None else (merkle_all_ok and merkle)
            err = getattr(stats, "error", None)
            results.append(f"{table}: {rows:,} rows" + (f" — ERROR: {err}" if err else ""))

        self._current_engine = None

        # Always end with an unambiguous data-integrity verdict — never let a
        # migration read as "done" without a clear verified / mismatch / not-
        # verified status, plus the saved cryptographic proof artifact.
        evidence = self._validation_report_path()
        proof_line = ""
        if evidence is not None and evidence.exists():
            proof_line = f"\nProof: {evidence}"

        if merkle_all_ok is True:
            verdict = (
                f"✓ VERIFIED — cryptographic proof: every partition matches across "
                f"{len(results)} table(s). Safe to cut over."
            )
        elif merkle_all_ok is False:
            verdict = (
                "✗ DATA MISMATCH — validation found divergent partitions. "
                "DO NOT cut over; open the proof and review the divergent rows."
            )
        else:
            verdict = (
                "⚠ NOT VERIFIED — validation did not run, so data correctness is "
                "unproven. Do not treat this migration as trustworthy until verified."
            )

        body = "\n".join(f"  {r}" for r in results)
        return (
            f"Migrated {len(results)} table(s), {total_rows:,} rows total.\n"
            f"{verdict}{proof_line}\n{body}"
        )

    def read_validation_report(self) -> str:
        path = self._validation_report_path()
        if path is None or not path.exists():
            return "No validation report found yet. Run a migration with validation enabled first."
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            return f"Validation report present but unreadable: {exc}"
        # Tolerant of report shape, but always resolve to a clear verdict.
        partitions = data.get("partitions") or data.get("tables") or []
        mismatches = [p for p in partitions if isinstance(p, dict) and not p.get("match", True)]
        status = data.get("status") or data.get("result")

        ok: Optional[bool]
        if partitions:
            ok = len(mismatches) == 0
        elif status is not None:
            ok = str(status).strip().lower() in ("pass", "passed", "ok", "match", "verified", "true")
        else:
            ok = None

        total = len(partitions)
        if ok is True:
            scope = f"all {total} partitions match" if total else "report shows a pass"
            return f"✓ VERIFIED — {scope}. Proof: {path}"
        if ok is False:
            detail = f"{len(mismatches)} partition(s) diverged" if partitions else f"status={status}"
            return f"✗ DATA MISMATCH — {detail}. DO NOT cut over. Proof: {path}"
        return f"⚠ Validation report present but has no clear verdict field. Proof: {path}"

    def sync_to_github(self, message: str = "") -> str:
        if not self.project_dir:
            raise RuntimeError("no project directory configured for git sync")
        from integrations.git_sync import export_project

        res = export_project(self.project_dir, message=message or None)
        if res.error:
            raise RuntimeError(res.error)
        if not res.committed:
            return f"Nothing to version — {res.message}."
        return (
            f"Versioned {res.files_committed} migration artifact(s) in Git "
            f"(commit {res.commit_hash}, branch {res.branch}; bulk data excluded). "
            f"Ready to push/PR."
        )

    def _project_key(self) -> str:
        """Stable tag for the open project: folder name plus a hash of its
        resolved path, so two projects that share a name never share chunks.
        "" when no project is open."""
        project_dir = getattr(self, "project_dir", None)
        if not project_dir:
            return ""
        import hashlib
        root = Path(project_dir).resolve()
        digest = hashlib.sha1(str(root).lower().encode("utf-8")).hexdigest()[:8]
        return f"{root.name}-{digest}"

    def query_kb(self, query: str) -> str:
        from .kb import Scope
        key = self._project_key()
        kb = getattr(self, "_kb", None)
        if kb is None or getattr(self, "_kb_project", key) != key:
            from .kb import KnowledgeBase, default_store, gather_default_corpus
            docs = gather_default_corpus() + self._project_documents()
            kb = KnowledgeBase(store=default_store())
            kb.index(docs)          # only new or changed documents are embedded
            self._kb, self._kb_project = kb, key
        # The same coverage gate as every other adapter: this path used to
        # return any best-effort hit, so an off-topic question in the desktop
        # app got migration passages back as evidence. Scoped to this
        # project: another project's reports and code are never evidence here.
        return kb.evidence_context(query, k=5, scope=Scope(project=key) if key else None)

    def diagnose_cdc(self) -> str:
        """Read-only CDC diagnosis from the live status the CDC process
        publishes — the same file the dashboard serves. Rules only: the
        Copilot's own model explains the result, citing its evidence ids."""
        from ai.cdc_diagnostics import diagnose_status_file
        return diagnose_status_file()

    #: Ceiling on SQL files indexed per project. Each is embedded once and
    #: then only when it changes, but a first index of a huge estate should
    #: not stall the first question.
    MAX_PROJECT_SQL_FILES = 2000

    def _project_documents(self):
        """The project-dynamic corpus (design §8), tagged with the project:
        its assessment and gap report, and its SQL — generated DDL, original
        code objects and converted ones, each cut at object boundaries and
        tagged with the dialect it is written in."""
        from .kb import Document
        docs = []
        if not self.project_dir:
            return docs
        root = Path(self.project_dir)
        key = self._project_key()

        def add(path: Path, title: str, kind: str, db: str = "") -> None:
            rel = path.relative_to(root).as_posix()
            try:
                docs.append(Document(
                    doc_id=f"project:{key}:{rel}",
                    source="project",
                    title=title,
                    text=path.read_text(encoding="utf-8", errors="replace"),
                    kind=kind,
                    project=key,
                    db_version=db,
                ))
            except OSError as exc:  # pragma: no cover
                logger.debug(f"[kb] could not read project doc {path}: {exc}")

        for rel, label in (
            ("01_assessment/assessment_report.md", "This project — assessment"),
            ("01_assessment/gap_report.md", "This project — gap report"),
        ):
            if (root / rel).is_file():
                add(root / rel, label, "markdown")

        src_db = (getattr(self, "source_db_type", "") or "").lower()
        tgt_db = (getattr(self, "target_db_type", "") or "").lower()
        sql = ([(p, tgt_db) for p in sorted((root / "02_schema_ddl").glob("*.sql"))]
               + [(p, src_db) for p in sorted((root / "03_code_objects" / "original").rglob("*.sql"))]
               + [(p, tgt_db) for p in sorted((root / "03_code_objects" / "converted").rglob("*.sql"))])
        if len(sql) > self.MAX_PROJECT_SQL_FILES:
            logger.warning(f"[kb] project has {len(sql)} SQL files; indexing the first "
                           f"{self.MAX_PROJECT_SQL_FILES}")
            sql = sql[:self.MAX_PROJECT_SQL_FILES]
        for path, db in sql:
            add(path, f"This project — {path.relative_to(root).as_posix()}", "sql", db)
        return docs

    def cancel_run(self) -> str:
        self._cancel_requested = True
        engine = self._current_engine
        if engine is not None and hasattr(engine, "cancel"):
            try:
                engine.cancel()
                return "Cancel signalled to the running migration."
            except Exception as exc:  # pragma: no cover
                logger.error(f"[Copilot] cancel failed: {exc}")
                return f"Cancel requested but engine raised: {exc}"
        return "Cancel requested; will stop before the next table (no active run to interrupt)."

    # ── internals ─────────────────────────────────────────────────────────
    def _validation_report_path(self) -> Optional[Path]:
        if not self.project_dir:
            return None
        return Path(self.project_dir) / "05_validation" / "compare_report.json"


def _flag_type(dtype: str) -> str:
    """Return a review note for an Oracle type that needs care, else ''."""
    if "XMLTYPE" in dtype:
        return "map to XML/JSONB and review queries"
    if dtype.startswith("LONG"):
        return "deprecated Oracle type → map to TEXT/BYTEA"
    if dtype.startswith("DATE"):
        return "Oracle DATE carries time → map to TIMESTAMP"
    if "TIMESTAMP" in dtype and "TIME ZONE" in dtype:
        return "preserve timezone semantics (TIMESTAMPTZ)"
    if dtype.startswith("NUMBER") and "," not in dtype and "(" not in dtype:
        return "unscaled NUMBER → NUMERIC; consider INTEGER/BIGINT for keys"
    if "RAW" in dtype:
        return "map to BYTEA"
    return ""
