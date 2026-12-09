"""
TaskManager — Per-project task tracking for DBMigratePro.
Stores tasks as JSON in the project directory.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger


# ── Enums ────────────────────────────────────────────────────────────────────

class TaskStatus(Enum):
    TODO        = "todo"
    IN_PROGRESS = "in_progress"
    DONE        = "done"
    BLOCKED     = "blocked"


class TaskPriority(Enum):
    LOW      = "low"
    MEDIUM   = "medium"
    HIGH     = "high"
    CRITICAL = "critical"


# ── Task dataclass ───────────────────────────────────────────────────────────

@dataclass
class Task:
    """A single trackable task within a migration project."""
    id:            str
    title:         str
    description:   str            = ""
    status:        TaskStatus     = TaskStatus.TODO
    priority:      TaskPriority   = TaskPriority.MEDIUM
    created_at:    str            = ""
    updated_at:    str            = ""
    due_date:      Optional[str]  = None
    assigned_to:   Optional[str]  = None
    source:        str            = "manual"       # "manual" | "plan" | "advisor"
    related_table: Optional[str]  = None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"]   = self.status.value
        d["priority"] = self.priority.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> Task:
        d = dict(d)  # shallow copy
        d["status"]   = TaskStatus(d.get("status", "todo"))
        d["priority"] = TaskPriority(d.get("priority", "medium"))
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


# ── TaskManager ──────────────────────────────────────────────────────────────

class TaskManager:
    """
    CRUD manager for project tasks with JSON file persistence.

    Usage::

        tm = TaskManager(Path("~/DBMigratePro/projects/myproject/tasks.json"))
        task = tm.add("Migrate users table", priority=TaskPriority.HIGH)
        tm.complete(task.id)
    """

    def __init__(self, tasks_file: Path) -> None:
        self._path = Path(tasks_file)
        self._tasks: Dict[str, Task] = {}
        self._load()

    # ── CRUD ─────────────────────────────────────────────────────────────────

    def add(
        self,
        title: str,
        description: str = "",
        priority: TaskPriority = TaskPriority.MEDIUM,
        source: str = "manual",
        related_table: str = "",
    ) -> Task:
        """Create a new task and persist it."""
        now = datetime.now(timezone.utc).isoformat()
        task = Task(
            id=uuid.uuid4().hex[:12],
            title=title,
            description=description,
            priority=priority,
            source=source,
            related_table=related_table or None,
            created_at=now,
            updated_at=now,
        )
        self._tasks[task.id] = task
        self._save()
        logger.debug("Task added: {} ({})", task.title, task.id)
        return task

    def update(self, task_id: str, **kwargs: Any) -> Task:
        """Update one or more fields on an existing task."""
        task = self._tasks.get(task_id)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")

        for key, value in kwargs.items():
            if not hasattr(task, key):
                raise AttributeError(f"Task has no field '{key}'")
            setattr(task, key, value)

        task.updated_at = datetime.now(timezone.utc).isoformat()
        self._save()
        logger.debug("Task updated: {} ({})", task.title, task.id)
        return task

    def complete(self, task_id: str) -> Task:
        """Mark a task as done."""
        return self.update(task_id, status=TaskStatus.DONE)

    def delete(self, task_id: str) -> None:
        """Remove a task permanently."""
        task = self._tasks.pop(task_id, None)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")
        self._save()
        logger.debug("Task deleted: {} ({})", task.title, task_id)

    def list(
        self,
        status: Optional[TaskStatus] = None,
        priority: Optional[TaskPriority] = None,
    ) -> List[Task]:
        """Return tasks filtered by status and/or priority."""
        tasks = list(self._tasks.values())
        if status is not None:
            tasks = [t for t in tasks if t.status == status]
        if priority is not None:
            tasks = [t for t in tasks if t.priority == priority]
        # Sort: CRITICAL first, then by created_at descending
        _prio_order = {
            TaskPriority.CRITICAL: 0,
            TaskPriority.HIGH: 1,
            TaskPriority.MEDIUM: 2,
            TaskPriority.LOW: 3,
        }
        tasks.sort(key=lambda t: (_prio_order.get(t.priority, 9), t.created_at))
        return tasks

    # ── Bulk generators ──────────────────────────────────────────────────────

    def from_plan(self, plan: Any) -> List[Task]:
        """Auto-generate tasks from a MigrationPlan (ai.smart_planner)."""
        created: List[Task] = []

        # One task per phase
        for idx, phase_tables in enumerate(getattr(plan, "phases", []), start=1):
            tables_str = ", ".join(phase_tables) if phase_tables else "n/a"
            task = self.add(
                title=f"Phase {idx}: migrate {tables_str}",
                description=f"Run migration for tables: {tables_str}",
                priority=TaskPriority.HIGH,
                source="plan",
            )
            created.append(task)

        # Pre-checks
        for check in getattr(plan, "pre_checks", []):
            task = self.add(
                title=f"Pre-check: {check}",
                priority=TaskPriority.CRITICAL,
                source="plan",
            )
            created.append(task)

        # Post-steps
        for step in getattr(plan, "post_steps", []):
            task = self.add(
                title=f"Post-step: {step}",
                priority=TaskPriority.MEDIUM,
                source="plan",
            )
            created.append(task)

        logger.info("Generated {} tasks from migration plan", len(created))
        return created

    def from_advisories(self, advisories: list) -> List[Task]:
        """Auto-generate tasks from schema advisor issues (list of dicts/objects)."""
        created: List[Task] = []

        for advisory in advisories:
            # Support both dicts and dataclass-like objects
            if isinstance(advisory, dict):
                title = advisory.get("title", advisory.get("message", "Advisory"))
                desc  = advisory.get("recommendation", advisory.get("description", ""))
                sev   = advisory.get("severity", "medium").lower()
                table = advisory.get("table", advisory.get("related_table", ""))
            else:
                title = getattr(advisory, "title", getattr(advisory, "message", "Advisory"))
                desc  = getattr(advisory, "recommendation", getattr(advisory, "description", ""))
                sev   = getattr(advisory, "severity", "medium")
                if isinstance(sev, Enum):
                    sev = sev.value
                sev = sev.lower()
                table = getattr(advisory, "table", getattr(advisory, "related_table", ""))

            priority_map = {
                "critical": TaskPriority.CRITICAL,
                "high":     TaskPriority.HIGH,
                "medium":   TaskPriority.MEDIUM,
                "low":      TaskPriority.LOW,
                "info":     TaskPriority.LOW,
            }
            task = self.add(
                title=title,
                description=desc,
                priority=priority_map.get(sev, TaskPriority.MEDIUM),
                source="advisor",
                related_table=table or "",
            )
            created.append(task)

        logger.info("Generated {} tasks from advisories", len(created))
        return created

    # ── Persistence ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        """Load tasks from JSON file."""
        if not self._path.exists():
            self._tasks = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._tasks = {
                t["id"]: Task.from_dict(t) for t in raw.get("tasks", [])
            }
            logger.debug("Loaded {} tasks from {}", len(self._tasks), self._path)
        except Exception as exc:
            logger.error("Failed to load tasks from {}: {}", self._path, exc)
            self._tasks = {}

    def _save(self) -> None:
        """Persist tasks to JSON file."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "tasks": [t.to_dict() for t in self._tasks.values()],
            }
            self._path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.error("Failed to save tasks to {}: {}", self._path, exc)
