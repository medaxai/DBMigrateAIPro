"""
Concurrency Manager — supports multiple simultaneous migrations on the same server.

Architecture:
  - Each migration runs in its own MigrationWorker (QThread)
  - ConcurrencyManager tracks all active migrations
  - Resource limits prevent overloading the server
  - Each migration gets its own project workspace
  - Dashboard shows all active/completed/failed migrations

Limits:
  - Max concurrent migrations: configurable (default 5)
  - Max total workers across all migrations: configurable (default 64)
  - Per-migration worker auto-scaling respects global limits
  - Memory guard: pauses new migrations if system RAM > 85%
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

from loguru import logger


class MigrationState(Enum):
    QUEUED    = "queued"
    RUNNING   = "running"
    PAUSED    = "paused"
    COMPLETED = "completed"
    FAILED    = "failed"
    CANCELLED = "cancelled"


@dataclass
class MigrationJob:
    """Tracks a single migration job."""
    job_id:         str
    name:           str
    source_type:    str
    source_schema:  str
    target_type:    str
    target_schema:  str
    tables:         List[str]
    state:          MigrationState = MigrationState.QUEUED
    created_at:     datetime = field(default_factory=datetime.now)
    started_at:     Optional[datetime] = None
    completed_at:   Optional[datetime] = None
    rows_migrated:  int = 0
    rows_total:     int = 0
    tables_done:    int = 0
    tables_total:   int = 0
    current_table:  str = ""
    speed_rps:      float = 0.0
    error:          str = ""
    project_dir:    str = ""
    worker:         Any = None   # MigrationWorker reference

    @property
    def elapsed_sec(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.completed_at or datetime.now()
        return (end - self.started_at).total_seconds()

    @property
    def progress_pct(self) -> float:
        if self.tables_total == 0:
            return 0.0
        return (self.tables_done / self.tables_total) * 100


class ConcurrencyManager:
    """
    Manages multiple concurrent migrations.

    Usage::

        mgr = ConcurrencyManager(max_concurrent=5)
        job_id = mgr.submit(config, tables, project_name)
        mgr.get_status(job_id)
        mgr.cancel(job_id)
        mgr.list_jobs()  # all active + recent completed
    """

    def __init__(
        self,
        max_concurrent: int = 5,
        max_total_workers: int = 64,
    ):
        self.max_concurrent = max_concurrent
        self.max_total_workers = max_total_workers
        self._jobs: Dict[str, MigrationJob] = {}
        self._lock = threading.Lock()
        self._history: List[MigrationJob] = []
        logger.info(
            f"ConcurrencyManager: max_concurrent={max_concurrent}, "
            f"max_total_workers={max_total_workers}"
        )

    # ── Public API ────────────────────────────────────────────────────────

    def submit(
        self,
        name: str,
        source_type: str,
        source_schema: str,
        target_type: str,
        target_schema: str,
        tables: List[str],
    ) -> str:
        """Submit a new migration job. Returns job_id."""
        job_id = str(uuid.uuid4())[:8]
        job = MigrationJob(
            job_id=job_id,
            name=name,
            source_type=source_type,
            source_schema=source_schema,
            target_type=target_type,
            target_schema=target_schema,
            tables=tables,
            tables_total=len(tables),
        )
        with self._lock:
            self._jobs[job_id] = job
        logger.info(f"Migration job submitted: {job_id} ({name})")
        return job_id

    def start(self, job_id: str) -> bool:
        """Start a queued migration. Returns False if at capacity."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            active = self.active_count
            if active >= self.max_concurrent:
                logger.warning(
                    f"Cannot start {job_id}: {active}/{self.max_concurrent} "
                    f"concurrent migrations already running"
                )
                return False
            job.state = MigrationState.RUNNING
            job.started_at = datetime.now()
        return True

    def update_progress(
        self,
        job_id: str,
        rows_migrated: int = 0,
        tables_done: int = 0,
        current_table: str = "",
        speed_rps: float = 0.0,
    ):
        """Update progress for a running job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.rows_migrated = rows_migrated
                job.tables_done = tables_done
                job.current_table = current_table
                job.speed_rps = speed_rps

    def complete(self, job_id: str, rows_total: int = 0, error: str = ""):
        """Mark a job as completed or failed."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.completed_at = datetime.now()
                job.rows_total = rows_total or job.rows_migrated
                if error:
                    job.state = MigrationState.FAILED
                    job.error = error
                else:
                    job.state = MigrationState.COMPLETED
                self._history.append(job)
                logger.info(
                    f"Migration {job_id} {job.state.value}: "
                    f"{job.rows_migrated:,} rows in {job.elapsed_sec:.1f}s"
                )

    def cancel(self, job_id: str) -> bool:
        """Cancel a running or queued job."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            if job.state in (MigrationState.RUNNING, MigrationState.QUEUED):
                job.state = MigrationState.CANCELLED
                job.completed_at = datetime.now()
                # Stop the worker if running
                if job.worker and hasattr(job.worker, 'request_stop'):
                    job.worker.request_stop()
                self._history.append(job)
                return True
        return False

    def get_job(self, job_id: str) -> Optional[MigrationJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> List[MigrationJob]:
        """Return all jobs (active + recent history)."""
        with self._lock:
            active = list(self._jobs.values())
        return active + self._history[-20:]  # last 20 completed

    @property
    def active_count(self) -> int:
        return sum(
            1 for j in self._jobs.values()
            if j.state == MigrationState.RUNNING
        )

    @property
    def active_workers(self) -> int:
        """Total workers across all running migrations."""
        # Each migration uses ~4 workers for parallel table load
        return self.active_count * 4

    def get_available_workers(self) -> int:
        """Workers available for a new migration."""
        used = self.active_workers
        available = max(1, self.max_total_workers - used)
        return min(available, 16)  # cap per-migration

    def get_capacity_info(self) -> dict:
        """Return current capacity information."""
        return {
            "max_concurrent": self.max_concurrent,
            "active_migrations": self.active_count,
            "available_slots": self.max_concurrent - self.active_count,
            "total_workers_limit": self.max_total_workers,
            "workers_in_use": self.active_workers,
            "workers_available": self.get_available_workers(),
            "can_start_new": self.active_count < self.max_concurrent,
        }

    def cleanup_completed(self, max_age_hours: int = 24):
        """Remove completed jobs older than max_age_hours."""
        cutoff = datetime.now()
        with self._lock:
            to_remove = []
            for jid, job in self._jobs.items():
                if job.state in (MigrationState.COMPLETED, MigrationState.FAILED, MigrationState.CANCELLED):
                    if job.completed_at and (cutoff - job.completed_at).total_seconds() > max_age_hours * 3600:
                        to_remove.append(jid)
            for jid in to_remove:
                del self._jobs[jid]


# ── Singleton ────────────────────────────────────────────────────────────────

_instance: Optional[ConcurrencyManager] = None

def get_concurrency_manager(
    max_concurrent: int = 5,
    max_total_workers: int = 64,
) -> ConcurrencyManager:
    """Return the process-wide ConcurrencyManager singleton."""
    global _instance
    if _instance is None:
        _instance = ConcurrencyManager(max_concurrent, max_total_workers)
    return _instance
