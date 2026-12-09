"""
ProjectStore — Project directory lifecycle management for DBMigratePro.

Projects root: ~/DBMigratePro/projects/ (configurable)
Each project gets its own directory with config, logs, checkpoints, reports.
"""
from __future__ import annotations

import json
import shutil
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger


# ── Status constants ─────────────────────────────────────────────────────────

STATUS_CREATED   = "CREATED"
STATUS_ASSESSING = "ASSESSING"
STATUS_MIGRATING = "MIGRATING"
STATUS_DONE      = "DONE"
STATUS_FAILED    = "FAILED"

_VALID_STATUSES = {STATUS_CREATED, STATUS_ASSESSING, STATUS_MIGRATING,
                   STATUS_DONE, STATUS_FAILED}


# ── Project metadata dataclass ───────────────────────────────────────────────

@dataclass
class ProjectMeta:
    """Serialisable project descriptor — written to project.json."""

    name:                str
    project_id:          str                = ""
    created_at:          str                = ""
    source_db_type:      str                = ""
    target_db_type:      str                = ""
    source_host:         str                = ""
    target_host:         str                = ""
    source_schema:       str                = ""
    target_schema:       str                = ""
    status:              str                = STATUS_CREATED
    description:         str                = ""
    notification_config: Dict               = field(default_factory=dict)
    last_opened:         str                = ""

    def __post_init__(self):
        if not self.project_id:
            self.project_id = uuid.uuid4().hex[:12]
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).isoformat()
        if not self.last_opened:
            self.last_opened = self.created_at


# ── Sub-directories created for every project ────────────────────────────────

_PROJECT_DIRS = [
    "schema",
    "logs",
    "checkpoints",
    "reports",
]

_PROJECT_FILES = {
    "project.json":        {},
    "connections.json":    {},
    "type_overrides.json": {},
    "tasks.json":          [],
}


# ── ProjectStore ─────────────────────────────────────────────────────────────

class ProjectStore:
    """
    Manages the projects root directory and provides CRUD helpers for
    individual migration projects.

    Usage::

        store = ProjectStore()                      # ~/DBMigratePro/projects/
        meta  = store.create("my-migration", "oracle", "postgres")
        meta  = store.open("my-migration")
        store.save(meta)
        projects = store.list_projects()
    """

    def __init__(self, projects_root: Optional[str | Path] = None):
        if projects_root is None:
            self._root = Path.home() / "DBMigratePro" / "projects"
        else:
            self._root = Path(projects_root)
        self._root.mkdir(parents=True, exist_ok=True)
        logger.debug("ProjectStore root: {}", self._root)

    # ── Properties ───────────────────────────────────────────────────────

    @property
    def root(self) -> Path:
        return self._root

    # ── Create ───────────────────────────────────────────────────────────

    def create(
        self,
        name: str,
        source_db_type: str,
        target_db_type: str,
        description: str = "",
    ) -> ProjectMeta:
        """Create a new project directory with scaffolded files."""
        name = _sanitise_name(name)
        proj_dir = self._root / name

        if proj_dir.exists():
            raise FileExistsError(f"Project '{name}' already exists at {proj_dir}")

        # Build directory tree
        proj_dir.mkdir(parents=True)
        for sub in _PROJECT_DIRS:
            (proj_dir / sub).mkdir(parents=True, exist_ok=True)
        logger.info("Created project directory: {}", proj_dir)

        # Seed stub files
        for fname, default in _PROJECT_FILES.items():
            fp = proj_dir / fname
            if not fp.exists():
                fp.write_text(
                    json.dumps(default, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )

        # Build and persist meta
        meta = ProjectMeta(
            name=name,
            source_db_type=source_db_type.lower(),
            target_db_type=target_db_type.lower(),
            description=description,
        )
        self._write_project_json(proj_dir, meta)
        logger.info("Project created: {} ({})", name, meta.project_id)
        return meta

    # ── Open / Load ──────────────────────────────────────────────────────

    def open(self, name_or_path: str | Path) -> ProjectMeta:
        """
        Load a project by name (relative to root) or by absolute path.
        Updates last_opened timestamp.
        """
        proj_dir = self._resolve_dir(name_or_path)
        meta = self._read_project_json(proj_dir)
        meta.last_opened = datetime.now(timezone.utc).isoformat()
        self._write_project_json(proj_dir, meta)
        logger.debug("Opened project: {}", meta.name)
        return meta

    # ── Save ─────────────────────────────────────────────────────────────

    def save(self, meta: ProjectMeta) -> None:
        """Persist current ProjectMeta to project.json."""
        proj_dir = self._root / meta.name
        if not proj_dir.is_dir():
            raise FileNotFoundError(f"Project directory not found: {proj_dir}")
        self._write_project_json(proj_dir, meta)
        logger.debug("Saved project meta: {}", meta.name)

    # ── List ─────────────────────────────────────────────────────────────

    def list_projects(self) -> List[ProjectMeta]:
        """Scan root and return all valid projects sorted by last_opened (newest first)."""
        projects: List[ProjectMeta] = []
        if not self._root.is_dir():
            return projects

        for child in self._root.iterdir():
            pj = child / "project.json"
            if child.is_dir() and pj.is_file():
                try:
                    meta = self._read_project_json(child)
                    projects.append(meta)
                except Exception as exc:
                    logger.warning("Skipping invalid project {}: {}", child.name, exc)

        projects.sort(key=lambda m: m.last_opened or "", reverse=True)
        return projects

    # ── Delete ───────────────────────────────────────────────────────────

    def delete(self, name: str) -> None:
        """Remove a project directory entirely."""
        proj_dir = self._root / name
        if not proj_dir.is_dir():
            raise FileNotFoundError(f"Project not found: {name}")
        shutil.rmtree(proj_dir)
        logger.info("Deleted project: {}", name)

    # ── Path helper ──────────────────────────────────────────────────────

    def get_project_path(self, name: str) -> Path:
        """Return the Path for a named project (does not check existence)."""
        return self._root / name

    # ── Type overrides ───────────────────────────────────────────────────

    def load_type_overrides(self, name: str) -> dict:
        return self._load_json_file(name, "type_overrides.json", default={})

    def save_type_overrides(self, name: str, overrides: dict) -> None:
        self._save_json_file(name, "type_overrides.json", overrides)

    # ── Connections ──────────────────────────────────────────────────────

    def load_connections(self, name: str) -> dict:
        return self._load_json_file(name, "connections.json", default={})

    def save_connections(self, name: str, connections: dict) -> None:
        self._save_json_file(name, "connections.json", connections)

    # ── Tasks ────────────────────────────────────────────────────────────

    def load_tasks(self, name: str) -> list:
        return self._load_json_file(name, "tasks.json", default=[])

    def save_tasks(self, name: str, tasks: list) -> None:
        self._save_json_file(name, "tasks.json", tasks)

    # ── Private helpers ──────────────────────────────────────────────────

    def _resolve_dir(self, name_or_path: str | Path) -> Path:
        p = Path(name_or_path)
        if p.is_absolute() and p.is_dir():
            return p
        candidate = self._root / str(name_or_path)
        if candidate.is_dir():
            return candidate
        raise FileNotFoundError(
            f"Cannot resolve project directory: {name_or_path}"
        )

    @staticmethod
    def _read_project_json(proj_dir: Path) -> ProjectMeta:
        pj = proj_dir / "project.json"
        data = json.loads(pj.read_text(encoding="utf-8"))
        # Ensure name field matches directory name if missing
        if not data.get("name"):
            data["name"] = proj_dir.name
        # Filter to only known fields
        known = {f.name for f in ProjectMeta.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in known}
        return ProjectMeta(**filtered)

    @staticmethod
    def _write_project_json(proj_dir: Path, meta: ProjectMeta) -> None:
        pj = proj_dir / "project.json"
        pj.write_text(
            json.dumps(asdict(meta), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def _load_json_file(self, name: str, filename: str, default=None):
        fp = self._root / name / filename
        if not fp.is_file():
            return default if default is not None else {}
        try:
            return json.loads(fp.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load {}/{}: {}", name, filename, exc)
            return default if default is not None else {}

    def _save_json_file(self, name: str, filename: str, data) -> None:
        fp = self._root / name / filename
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(
            json.dumps(data, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )


# ── Utility ──────────────────────────────────────────────────────────────────

def _sanitise_name(raw: str) -> str:
    """
    Clean a user-supplied project name: strip whitespace, replace spaces
    with underscores, remove characters unsafe for directory names.
    """
    cleaned = raw.strip().replace(" ", "_")
    safe = "".join(
        c for c in cleaned
        if c.isalnum() or c in ("_", "-", ".")
    )
    if not safe:
        safe = f"project_{uuid.uuid4().hex[:8]}"
    return safe
