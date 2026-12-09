"""
MigrationScheduler — Cron + one-time job scheduler for DBMigratePro.
Lightweight scheduler using stdlib threading. No external dependencies.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from loguru import logger


# ── Job dataclass ────────────────────────────────────────────────────────────

@dataclass
class ScheduledJob:
    """Persistent record for a scheduled migration job."""
    id:           str
    name:         str
    project_path: str
    cron_expr:    Optional[str]      = None
    run_at:       Optional[str]      = None      # ISO-8601
    enabled:      bool               = True
    last_run:     Optional[str]      = None      # ISO-8601
    next_run:     Optional[str]      = None      # ISO-8601
    status:       str                = "idle"    # idle | running | completed | failed
    config:       Dict[str, Any]     = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> ScheduledJob:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


# ── Cron parser (simple 5-field: M H D Mon W) ───────────────────────────────

_WEEKDAY_MAP = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}


def _parse_cron_field(field_str: str, min_val: int, max_val: int) -> list[int]:
    """Parse a single cron field into a list of matching integers."""
    values: set[int] = set()
    for part in field_str.split(","):
        part = part.strip()
        if part == "*":
            values.update(range(min_val, max_val + 1))
        elif "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            start = min_val if base == "*" else int(base)
            values.update(range(start, max_val + 1, step))
        elif "-" in part:
            lo, hi = part.split("-", 1)
            values.update(range(int(lo), int(hi) + 1))
        else:
            values.add(int(part))
    return sorted(v for v in values if min_val <= v <= max_val)


def _parse_cron(expr: str, after: Optional[datetime] = None) -> Optional[datetime]:
    """
    Return the next datetime matching a 5-field cron expression
    (minute hour day-of-month month day-of-week).

    Searches up to 366 days ahead. Returns *None* if no match found.
    """
    parts = expr.strip().split()
    if len(parts) != 5:
        logger.warning("Invalid cron expression (need 5 fields): '{}'", expr)
        return None

    minutes  = _parse_cron_field(parts[0], 0, 59)
    hours    = _parse_cron_field(parts[1], 0, 23)
    days     = _parse_cron_field(parts[2], 1, 31)
    months   = _parse_cron_field(parts[3], 1, 12)
    weekdays = _parse_cron_field(parts[4], 0, 6)

    now = after or datetime.now(timezone.utc)
    candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)

    limit = now + timedelta(days=366)
    while candidate < limit:
        if (
            candidate.month in months
            and candidate.day in days
            and candidate.weekday() in [
                # Python: Mon=0..Sun=6 vs cron: Sun=0..Sat=6
                (d - 1) % 7 for d in weekdays
            ]
            and candidate.hour in hours
            and candidate.minute in minutes
        ):
            return candidate
        candidate += timedelta(minutes=1)

    return None


# ── MigrationScheduler ──────────────────────────────────────────────────────

class MigrationScheduler:
    """
    Background scheduler for recurring (cron) and one-time migration jobs.

    Jobs are persisted to a JSON file so they survive application restarts.
    The scheduler thread checks every 30 seconds whether any job is due.
    """

    CHECK_INTERVAL = 30  # seconds

    def __init__(self, scheduler_file: Optional[Path] = None) -> None:
        if scheduler_file is None:
            scheduler_file = Path.home() / "DBMigratePro" / "scheduler.json"
        self._path = Path(scheduler_file)
        self._jobs: Dict[str, ScheduledJob] = {}
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self.on_job_complete: Optional[Callable[[ScheduledJob], None]] = None
        self._execute_callback: Optional[Callable[[ScheduledJob], bool]] = None
        self._load()

    # ── Scheduling API ───────────────────────────────────────────────────────

    def schedule_cron(
        self,
        name: str,
        cron_expr: str,
        project_path: str,
        config: Optional[dict] = None,
    ) -> ScheduledJob:
        """Schedule a recurring job using a cron expression."""
        next_run = _parse_cron(cron_expr)
        job = ScheduledJob(
            id=uuid.uuid4().hex[:12],
            name=name,
            project_path=project_path,
            cron_expr=cron_expr,
            next_run=next_run.isoformat() if next_run else None,
            config=config or {},
        )
        with self._lock:
            self._jobs[job.id] = job
            self._save()
        logger.info("Cron job scheduled: {} ({})", name, cron_expr)
        return job

    def schedule_once(
        self,
        name: str,
        run_at: datetime,
        project_path: str,
        config: Optional[dict] = None,
    ) -> ScheduledJob:
        """Schedule a one-time job at a specific datetime."""
        job = ScheduledJob(
            id=uuid.uuid4().hex[:12],
            name=name,
            project_path=project_path,
            run_at=run_at.isoformat(),
            next_run=run_at.isoformat(),
            config=config or {},
        )
        with self._lock:
            self._jobs[job.id] = job
            self._save()
        logger.info("One-time job scheduled: {} at {}", name, run_at.isoformat())
        return job

    def list_jobs(self) -> List[ScheduledJob]:
        """Return all scheduled jobs."""
        with self._lock:
            return list(self._jobs.values())

    def cancel(self, job_id: str) -> None:
        """Remove a job permanently."""
        with self._lock:
            job = self._jobs.pop(job_id, None)
            if job is None:
                raise KeyError(f"Job not found: {job_id}")
            self._save()
        logger.info("Job cancelled: {} ({})", job.name, job_id)

    def enable(self, job_id: str) -> None:
        """Enable a disabled job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"Job not found: {job_id}")
            job.enabled = True
            self._save()

    def disable(self, job_id: str) -> None:
        """Disable a job without removing it."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(f"Job not found: {job_id}")
            job.enabled = False
            self._save()

    # ── Background thread ────────────────────────────────────────────────────

    def start(self) -> None:
        """Start the background scheduler thread."""
        if self._thread is not None and self._thread.is_alive():
            logger.debug("Scheduler already running")
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="MigrationScheduler"
        )
        self._thread.start()
        logger.info("Migration scheduler started (check every {}s)", self.CHECK_INTERVAL)

    def stop(self) -> None:
        """Stop the background scheduler thread gracefully."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None
        logger.info("Migration scheduler stopped")

    def _run_loop(self) -> None:
        """Main loop — checks jobs at regular intervals."""
        while not self._stop_event.is_set():
            try:
                self._check_jobs()
            except Exception as exc:
                logger.error("Scheduler check error: {}", exc)
            self._stop_event.wait(self.CHECK_INTERVAL)

    def _check_jobs(self) -> None:
        """Evaluate all enabled jobs and execute any that are due."""
        now = datetime.now(timezone.utc)
        with self._lock:
            due_jobs = []
            for job in self._jobs.values():
                if not job.enabled or job.status == "running":
                    continue
                if job.next_run is None:
                    continue
                try:
                    next_dt = datetime.fromisoformat(job.next_run)
                    if next_dt.tzinfo is None:
                        next_dt = next_dt.replace(tzinfo=timezone.utc)
                    if next_dt <= now:
                        due_jobs.append(job)
                except (ValueError, TypeError):
                    continue

        for job in due_jobs:
            self._execute_job(job)

    def _execute_job(self, job: ScheduledJob) -> None:
        """Execute a single job and update its state."""
        logger.info("Executing scheduled job: {} ({})", job.name, job.id)
        with self._lock:
            job.status = "running"
            job.last_run = datetime.now(timezone.utc).isoformat()
            self._save()

        success = False
        try:
            if self._execute_callback is not None:
                success = self._execute_callback(job)
            else:
                # Stub: no callback registered — mark as completed
                logger.warning("No execute callback registered for scheduler")
                success = True
        except Exception as exc:
            logger.error("Job {} failed: {}", job.id, exc)
            success = False

        with self._lock:
            job.status = "completed" if success else "failed"

            # Compute next_run for cron jobs; disable one-time jobs
            if job.cron_expr:
                nxt = _parse_cron(job.cron_expr)
                job.next_run = nxt.isoformat() if nxt else None
            else:
                # One-time job — disable after execution
                job.enabled = False
                job.next_run = None

            self._save()

        if self.on_job_complete is not None:
            try:
                self.on_job_complete(job)
            except Exception as exc:
                logger.error("on_job_complete callback error: {}", exc)

    # ── Persistence ──────────────────────────────────────────────────────────

    def _load(self) -> None:
        """Load jobs from the JSON file."""
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            for jd in raw.get("jobs", []):
                job = ScheduledJob.from_dict(jd)
                self._jobs[job.id] = job
            logger.debug("Loaded {} scheduled jobs from {}", len(self._jobs), self._path)
        except Exception as exc:
            logger.error("Failed to load scheduler state: {}", exc)

    def _save(self) -> None:
        """Persist jobs to the JSON file. Must be called under self._lock."""
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "jobs": [j.to_dict() for j in self._jobs.values()],
            }
            self._path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.error("Failed to save scheduler state: {}", exc)
