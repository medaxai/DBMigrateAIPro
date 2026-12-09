"""
Checkpoint & Resume system.
Saves migration progress every N rows so migrations can resume after failure
without restarting from scratch.
"""
import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from loguru import logger


CHECKPOINT_DIR = Path.home() / ".dbmigrate_pro" / "checkpoints"


@dataclass
class ChunkState:
    chunk_id: int
    status: str          # pending | running | done | failed
    rows_extracted: int = 0
    rows_loaded: int = 0
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    error: Optional[str] = None


@dataclass
class MigrationCheckpoint:
    job_id: str
    source_db: str
    target_db: str
    table_name: str
    total_chunks: int
    total_rows_estimated: int
    rows_loaded: int = 0
    status: str = "running"   # running | done | failed | paused
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    chunks: dict[int, ChunkState] = field(default_factory=dict)

    @property
    def progress_pct(self) -> float:
        if self.total_rows_estimated == 0:
            return 0.0
        return round(self.rows_loaded / self.total_rows_estimated * 100, 2)

    @property
    def pending_chunks(self) -> list[int]:
        # FIX #25: include "running" — means crashed mid-flight, must retry
        return [
            cid for cid, cs in self.chunks.items()
            if cs.status in ("pending", "failed", "running")
        ]

    @property
    def done_chunks(self) -> list[int]:
        return [cid for cid, cs in self.chunks.items() if cs.status == "done"]


class CheckpointManager:
    """Persists and loads migration checkpoints from disk (JSON).

    Keyed by job AND table. A job migrates many tables, so keying the file on
    job_id alone gave all of them one shared record: every table overwrote the
    previous one's chunk map, and each table then resumed against whichever
    table happened to have written last. A four-chunk table that loaded a
    one-chunk table's checkpoint had its partition list filtered down to the
    single chunk id that record knew about, copied a quarter of its rows and
    reported success. That is how AUDIT_LOG went 1,683,000 -> 420,641: it
    inherited CATEGORIES' one-chunk checkpoint under the same job id.
    """

    def __init__(self, job_id: str, table_name: str = ""):
        self.job_id = job_id
        self.table_name = table_name or ""
        CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
        self._path = CHECKPOINT_DIR / self._filename()

    @staticmethod
    def _slug(name: str) -> str:
        """A filesystem-safe form of a schema-qualified table name."""
        return re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:120]

    def _filename(self) -> str:
        if not self.table_name:
            return f"{self.job_id}.json"
        return f"{self.job_id}__{self._slug(self.table_name)}.json"

    def create(
        self,
        source_db: str,
        target_db: str,
        total_chunks: int,
        total_rows_estimated: int,
        table_name: str = "",
    ) -> MigrationCheckpoint:
        # Default to the table this manager is keyed on, so the name stored in
        # the record cannot drift from the name in the filename — a drift the
        # load() guard would (correctly) read as someone else's checkpoint.
        cp = MigrationCheckpoint(
            job_id=self.job_id,
            source_db=source_db,
            target_db=target_db,
            table_name=table_name or self.table_name,
            total_chunks=total_chunks,
            total_rows_estimated=total_rows_estimated,
            chunks={i: ChunkState(chunk_id=i, status="pending") for i in range(total_chunks)},
        )
        self._save(cp)
        return cp

    def load(self) -> Optional[MigrationCheckpoint]:
        if not self._path.exists():
            return None
        try:
            raw = json.loads(self._path.read_text())
        except (json.JSONDecodeError, ValueError):
            # A stale, empty, or partially-written checkpoint (e.g. left behind by
            # an interrupted prior run) must not crash this table's migration.
            # Treat an unreadable checkpoint as "no checkpoint" and start fresh.
            logger.warning(f"[checkpoint] ignoring unreadable checkpoint at {self._path}")
            return None
        chunks = {
            int(k): ChunkState(**v)
            for k, v in raw.pop("chunks", {}).items()
        }
        cp = MigrationCheckpoint(**raw, chunks=chunks)
        # Never resume one table against another table's chunk map, whatever
        # path the record was found at. The engine filters its partition list
        # by this record's chunk ids, so a mismatch here silently drops the
        # partitions the other table never had — rows that are then reported
        # as migrated. Belt and braces alongside the per-table filename:
        # legacy job-only checkpoints from before that change are still on
        # disk and must not be honoured for the wrong table.
        if self.table_name and cp.table_name and cp.table_name != self.table_name:
            logger.warning(
                f"[checkpoint] ignoring checkpoint at {self._path}: it belongs "
                f"to {cp.table_name}, not {self.table_name}"
            )
            return None
        return cp

    def mark_chunk_running(self, cp: MigrationCheckpoint, chunk_id: int) -> None:
        cp.chunks[chunk_id].status = "running"
        cp.chunks[chunk_id].started_at = time.time()
        self._save(cp)

    def mark_chunk_done(
        self, cp: MigrationCheckpoint, chunk_id: int, rows: int
    ) -> None:
        cp.chunks[chunk_id].status = "done"
        cp.chunks[chunk_id].rows_loaded = rows
        cp.chunks[chunk_id].finished_at = time.time()
        cp.rows_loaded += rows
        cp.updated_at = time.time()
        self._save(cp)

    def mark_chunk_failed(
        self, cp: MigrationCheckpoint, chunk_id: int, error: str
    ) -> None:
        cp.chunks[chunk_id].status = "failed"
        cp.chunks[chunk_id].error = error
        cp.updated_at = time.time()
        self._save(cp)

    def mark_done(self, cp: MigrationCheckpoint) -> None:
        cp.status = "done"
        cp.updated_at = time.time()
        self._save(cp)

    def _save(self, cp: MigrationCheckpoint) -> None:
        data = asdict(cp)
        self._path.write_text(json.dumps(data, indent=2))

    def delete(self) -> None:
        if self._path.exists():
            self._path.unlink()
