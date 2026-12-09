"""
ProjectManager — creates and manages a per-migration project workspace.

Every migration project gets its own isolated folder:

  projects/
  └── ORACLE_HR_to_POSTGRES_PUBLIC_2024-03-28_143022/
      ├── project.json             ← live status + full metadata
      ├── 01_assessment/
      │   ├── assessment_report.html
      │   └── assessment_data.json
      ├── 02_schema_ddl/
      │   ├── 00_rollback_drop_all.sql
      │   ├── 01_sequences.sql
      │   ├── 02_tables.sql
      │   ├── 03_views.sql
      │   ├── 04_materialized_views.sql
      │   ├── 05_indexes.sql
      │   ├── 06_constraints.sql
      │   ├── 07_synonyms.sql
      │   └── 08_grants.sql
      ├── 03_code_objects/
      │   ├── original/
      │   │   ├── procedures/    ← verbatim PL/SQL source
      │   │   ├── functions/
      │   │   ├── packages/
      │   │   ├── triggers/
      │   │   └── jobs/
      │   ├── converted/
      │   │   ├── procedures/    ← transpiled PL/pgSQL
      │   │   ├── functions/
      │   │   ├── packages/      ← flattened to prefixed PG functions
      │   │   ├── triggers/
      │   │   └── jobs/          ← pg_cron DDL or manual notes
      │   └── code_conversion_report.html
      ├── 04_data_migration/
      │   ├── migration.log
      │   └── comparison_report.html
      ├── 05_validation/
      │   └── validation_report.html
      └── 06_final_summary/
          └── final_report.html
"""
from __future__ import annotations

import json
import shutil
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any


@dataclass
class ProjectMeta:
    """Serialisable project descriptor — written to project.json."""
    project_id:      str
    name:            str
    created_at:      str
    source_db_type:  str
    source_host:     str
    source_schema:   str
    target_db_type:  str
    target_host:     str
    target_schema:   str
    status:          str = "CREATED"    # CREATED / ASSESSING / MIGRATING / DONE / FAILED
    tables_total:    int = 0
    tables_done:     int = 0
    tables_failed:   int = 0
    total_rows:      int = 0
    elapsed_sec:     float = 0.0
    phases_done:     list = field(default_factory=list)
    artifacts:       dict = field(default_factory=dict)   # label → relative path
    notes:           list = field(default_factory=list)


class ProjectManager:
    """
    Creates the project folder structure and provides helpers to save
    every artifact (DDL scripts, reports, logs, code files) in the
    correct sub-folder.

    Usage::

        pm = ProjectManager.create(
            source_db_type="oracle", source_host="db.corp.com", source_schema="HR",
            target_db_type="postgres", target_host="pg.corp.com", target_schema="public",
        )
        pm.save_text("02_schema_ddl/02_tables.sql", ddl_content)
        pm.save_artifact("assessment_report", "01_assessment/assessment_report.html", html)
        pm.update_status("MIGRATING")
    """

    ROOT = Path("projects")

    # Sub-directories created on project init
    _DIRS = [
        "01_assessment",
        "02_schema_ddl",
        "03_code_objects/original/procedures",
        "03_code_objects/original/functions",
        "03_code_objects/original/packages",
        "03_code_objects/original/triggers",
        "03_code_objects/original/jobs",
        "03_code_objects/converted/procedures",
        "03_code_objects/converted/functions",
        "03_code_objects/converted/packages",
        "03_code_objects/converted/triggers",
        "03_code_objects/converted/jobs",
        "04_data_migration",
        "05_validation",
        "06_final_summary",
    ]

    def __init__(self, project_dir: Path, meta: ProjectMeta):
        self.dir  = project_dir
        self.meta = meta

    # ── Factory ───────────────────────────────────────────────────────────

    @classmethod
    def create(
        cls,
        source_db_type: str, source_host: str, source_schema: str,
        target_db_type: str, target_host: str, target_schema: str,
        project_name: str | None = None,
        base_dir: str | Path | None = None,
    ) -> "ProjectManager":
        """
        Create a new migration project workspace.

        Parameters
        ----------
        project_name : str, optional
            Human-readable stream name (e.g. "school-db-migration").
            Auto-generated from source/target if not provided.
        base_dir : str | Path, optional
            Parent directory where the project folder is created.
            Defaults to ``projects/`` relative to CWD.
        """
        ts   = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        if project_name:
            # Sanitise: keep alphanums, dashes, underscores
            safe = "".join(c if c.isalnum() or c in "-_ " else "_" for c in project_name)
            safe = safe.strip().replace(" ", "_")
            name = f"{safe}_{ts}"
        else:
            name = (
                f"{source_db_type.upper()}_{source_schema}_to_"
                f"{target_db_type.upper()}_{target_schema}_{ts}"
            )
        pid = name

        root = Path(base_dir) if base_dir else cls.ROOT
        root.mkdir(parents=True, exist_ok=True)
        proj_dir = root / name
        proj_dir.mkdir(exist_ok=True)

        for sub in cls._DIRS:
            (proj_dir / sub).mkdir(parents=True, exist_ok=True)

        meta = ProjectMeta(
            project_id     = pid,
            name           = project_name or name,
            created_at     = datetime.now().isoformat(),
            source_db_type = source_db_type,
            source_host    = source_host,
            source_schema  = source_schema,
            target_db_type = target_db_type,
            target_host    = target_host,
            target_schema  = target_schema,
        )
        pm = cls(proj_dir, meta)
        pm._write_meta()
        pm.save_text("README.txt", cls._readme(meta))
        return pm

    @classmethod
    def load(cls, project_dir: str | Path) -> "ProjectManager":
        project_dir = Path(project_dir)
        meta_path   = project_dir / "project.json"
        with open(meta_path, encoding="utf-8") as f:
            data = json.load(f)
        meta = ProjectMeta(**data)
        return cls(project_dir, meta)

    @classmethod
    def list_projects(cls) -> list[dict]:
        """Return all known projects sorted newest-first."""
        cls.ROOT.mkdir(exist_ok=True)
        projects = []
        for d in sorted(cls.ROOT.iterdir(), reverse=True):
            meta_file = d / "project.json"
            if meta_file.exists():
                try:
                    with open(meta_file, encoding="utf-8") as f:
                        projects.append(json.load(f))
                except Exception:
                    pass
        return projects

    # ── Public helpers ────────────────────────────────────────────────────

    def path(self, relative: str) -> Path:
        return self.dir / relative

    def save_text(self, relative: str, content: str) -> Path:
        p = self.dir / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def save_artifact(self, label: str, relative: str, content: str) -> Path:
        p = self.save_text(relative, content)
        self.meta.artifacts[label] = relative
        self._write_meta()
        return p

    def append_log(self, relative: str, line: str) -> None:
        p = self.dir / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def update_status(self, status: str, **kwargs) -> None:
        self.meta.status = status
        for k, v in kwargs.items():
            if hasattr(self.meta, k):
                setattr(self.meta, k, v)
        self._write_meta()

    def mark_phase_done(self, phase: str) -> None:
        if phase not in self.meta.phases_done:
            self.meta.phases_done.append(phase)
        self._write_meta()

    def add_note(self, note: str) -> None:
        self.meta.notes.append({"ts": datetime.now().isoformat(), "text": note})
        self._write_meta()

    def open_folder(self) -> None:
        """Open the project folder in the OS file browser."""
        import subprocess, sys
        target = str(self.dir.resolve())
        if sys.platform == "win32":
            subprocess.Popen(["explorer", target])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", target])
        else:
            subprocess.Popen(["xdg-open", target])

    # ── Code-object helpers ───────────────────────────────────────────────

    @staticmethod
    def _code_folder(obj_type: str) -> str:
        """Folder for an object type: procedure → procedures, PACKAGE BODY →
        packages. Callers pass both singular and plural forms; appending an
        "s" to "packages" put every package in a "packagess" folder while the
        pre-created "packages" folder stayed empty."""
        t = " ".join(obj_type.lower().split())
        if t in ("package body", "package spec"):
            t = "package"
        return t if t.endswith("s") else t + "s"

    def save_original_code(self, obj_type: str, obj_name: str, source: str) -> Path:
        """Save verbatim source PL/SQL."""
        folder = self._code_folder(obj_type)   # procedure → procedures
        return self.save_text(
            f"03_code_objects/original/{folder}/{obj_name}.sql", source
        )

    def save_converted_code(
        self, obj_type: str, obj_name: str, converted: str,
        warnings: list[str] | None = None
    ) -> Path:
        folder = self._code_folder(obj_type)
        header = ""
        if warnings:
            header = "".join(f"-- WARNING: {w}\n" for w in warnings) + "\n"
        return self.save_text(
            f"03_code_objects/converted/{folder}/{obj_name}.pg.sql",
            header + converted,
        )

    # ── Internal ─────────────────────────────────────────────────────────

    def _write_meta(self) -> None:
        p = self.dir / "project.json"
        with open(p, "w", encoding="utf-8") as f:
            json.dump(asdict(self.meta), f, indent=2)

    @staticmethod
    def _readme(meta: ProjectMeta) -> str:
        return f"""DBMigrate Pro -- Migration Project
==================================
Project : {meta.name}
Created : {meta.created_at}
Source  : {meta.source_db_type.upper()}  {meta.source_host} / {meta.source_schema}
Target  : {meta.target_db_type.upper()}  {meta.target_host} / {meta.target_schema}

Folder structure
----------------
01_assessment/        Pre-migration analysis report
02_schema_ddl/        All DDL scripts (execute in order: 01 -> 08)
                      00_rollback_drop_all.sql  <- run this to undo everything
03_code_objects/
  original/           Verbatim PL/SQL extracted from source
  converted/          Transpiled PL/pgSQL ready to apply
04_data_migration/    Migration logs + row-count comparison
05_validation/        Post-migration validation reports
06_final_summary/     Executive summary for client handover

Generated by DBMigrate Pro
"""
