"""
Migration History & Versioning System.

Tracks every migration run with full metadata in a local SQLite database
(migration_history.db by default).  Provides query, export, and rollback-marker
capabilities so the UI and CLI can inspect and audit migration activity.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional

from loguru import logger


# ── Dataclasses ────────────────────────────────────────────────────────────

@dataclass
class MigrationRun:
    """Full record of a single migration run."""
    id: str                        # UUID
    source_db_type: str
    source_host: str
    source_schema: str
    target_db_type: str
    target_host: str
    target_schema: str
    tables: list                   # list[str]
    status: str                    # 'running' | 'completed' | 'failed' | 'rolled_back'
    started_at: datetime
    completed_at: Optional[datetime]
    total_rows: int
    migrated_rows: int
    failed_rows: int
    duration_seconds: float
    throughput_mbps: float
    errors: list                   # list[str]
    checksum: str
    can_rollback: bool
    rollback_data_path: Optional[str]
    config: dict                   # full migration config snapshot

    def to_dict(self) -> dict:
        d = asdict(self)
        d["started_at"]   = self.started_at.isoformat()
        d["completed_at"] = self.completed_at.isoformat() if self.completed_at else None
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, default=str)


# ── DB schema SQL ──────────────────────────────────────────────────────────

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS migration_runs (
    id                  TEXT    PRIMARY KEY,
    source_db_type      TEXT    NOT NULL,
    source_host         TEXT    NOT NULL,
    source_schema       TEXT    NOT NULL,
    target_db_type      TEXT    NOT NULL,
    target_host         TEXT    NOT NULL,
    target_schema       TEXT    NOT NULL,
    tables_json         TEXT    NOT NULL DEFAULT '[]',
    status              TEXT    NOT NULL DEFAULT 'running',
    started_at          TEXT    NOT NULL,
    completed_at        TEXT,
    total_rows          INTEGER NOT NULL DEFAULT 0,
    migrated_rows       INTEGER NOT NULL DEFAULT 0,
    failed_rows         INTEGER NOT NULL DEFAULT 0,
    duration_seconds    REAL    NOT NULL DEFAULT 0,
    throughput_mbps     REAL    NOT NULL DEFAULT 0,
    errors_json         TEXT    NOT NULL DEFAULT '[]',
    checksum            TEXT    NOT NULL DEFAULT '',
    can_rollback        INTEGER NOT NULL DEFAULT 0,
    rollback_data_path  TEXT,
    config_json         TEXT    NOT NULL DEFAULT '{}'
);
"""

_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_migration_runs_status
    ON migration_runs (status);
CREATE INDEX IF NOT EXISTS idx_migration_runs_started_at
    ON migration_runs (started_at DESC);
"""


# ── MigrationHistory ───────────────────────────────────────────────────────

class MigrationHistory:
    """
    Persistent migration history stored in SQLite.

    All timestamps are stored as ISO-8601 strings (UTC) and returned as
    aware datetime objects with tzinfo=None (naïve, local time convention
    of the machine that ran the migration).
    """

    def __init__(self, db_path: str = "migration_history.db"):
        """
        Parameters
        ----------
        db_path : str
            Path to the SQLite database file.  Relative paths are resolved
            from the current working directory at import time.
        """
        self._db_path = db_path
        self._ensure_schema()
        logger.debug(f"MigrationHistory using DB at {db_path!r}")

    # ── Schema bootstrapping ────────────────────────────────────────────────

    def _ensure_schema(self) -> None:
        """Create tables and indexes if they don't exist yet."""
        with self._connect() as conn:
            conn.executescript(_CREATE_TABLE_SQL + _CREATE_INDEX_SQL)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # ── Write operations ────────────────────────────────────────────────────

    def record_start(self, config: dict) -> str:
        """
        Record the start of a new migration run.

        Parameters
        ----------
        config : dict
            Full migration configuration.  Expected keys (all optional —
            defaults used if missing):
              source_db_type, source_host, source_schema,
              target_db_type, target_host, target_schema,
              tables (list[str]).

        Returns
        -------
        str
            The generated UUID run_id.
        """
        run_id = str(uuid.uuid4())
        now    = datetime.now().isoformat()

        row = {
            "id":                 run_id,
            "source_db_type":     config.get("source_db_type", "unknown"),
            "source_host":        config.get("source_host", ""),
            "source_schema":      config.get("source_schema", ""),
            "target_db_type":     config.get("target_db_type", "unknown"),
            "target_host":        config.get("target_host", ""),
            "target_schema":      config.get("target_schema", ""),
            "tables_json":        json.dumps(config.get("tables", [])),
            "status":             "running",
            "started_at":         now,
            "completed_at":       None,
            "total_rows":         0,
            "migrated_rows":      0,
            "failed_rows":        0,
            "duration_seconds":   0.0,
            "throughput_mbps":    0.0,
            "errors_json":        "[]",
            "checksum":           "",
            "can_rollback":       0,
            "rollback_data_path": config.get("rollback_data_path"),
            "config_json":        json.dumps(config, default=str),
        }

        sql = (
            "INSERT INTO migration_runs ("
            + ", ".join(row.keys())
            + ") VALUES ("
            + ", ".join(f":{k}" for k in row.keys())
            + ")"
        )

        with self._connect() as conn:
            conn.execute(sql, row)

        logger.info(f"Migration run started: id={run_id}  config={config.get('source_schema')} → {config.get('target_schema')}")
        return run_id

    def record_progress(
        self,
        run_id: str,
        rows_done: int,
        throughput: float,
    ) -> None:
        """
        Update row progress and throughput for an in-progress run.

        Parameters
        ----------
        run_id : str
        rows_done : int
            Cumulative rows migrated so far.
        throughput : float
            Current throughput in MB/s.
        """
        sql = (
            "UPDATE migration_runs "
            "SET migrated_rows = :rows, throughput_mbps = :tp "
            "WHERE id = :id"
        )
        with self._connect() as conn:
            conn.execute(sql, {"rows": rows_done, "tp": throughput, "id": run_id})

    def record_completion(self, run_id: str, stats: dict) -> None:
        """
        Mark a run as completed with final statistics.

        Parameters
        ----------
        run_id : str
        stats : dict
            Expected keys (all optional):
              total_rows, migrated_rows, failed_rows,
              duration_seconds, throughput_mbps, checksum,
              can_rollback, rollback_data_path
        """
        now = datetime.now().isoformat()
        sql = """
            UPDATE migration_runs
            SET status              = 'completed',
                completed_at        = :completed_at,
                total_rows          = :total_rows,
                migrated_rows       = :migrated_rows,
                failed_rows         = :failed_rows,
                duration_seconds    = :duration_seconds,
                throughput_mbps     = :throughput_mbps,
                checksum            = :checksum,
                can_rollback        = :can_rollback,
                rollback_data_path  = :rollback_data_path
            WHERE id = :id
        """
        params = {
            "id":                 run_id,
            "completed_at":       now,
            "total_rows":         stats.get("total_rows", 0),
            "migrated_rows":      stats.get("migrated_rows", 0),
            "failed_rows":        stats.get("failed_rows", 0),
            "duration_seconds":   stats.get("duration_seconds", 0.0),
            "throughput_mbps":    stats.get("throughput_mbps", 0.0),
            "checksum":           stats.get("checksum", ""),
            "can_rollback":       1 if stats.get("can_rollback", False) else 0,
            "rollback_data_path": stats.get("rollback_data_path"),
        }
        with self._connect() as conn:
            conn.execute(sql, params)
        logger.success(f"Migration run completed: id={run_id}  rows={stats.get('migrated_rows', 0):,}")

    def record_failure(self, run_id: str, error: str) -> None:
        """
        Mark a run as failed and append the error message.

        Parameters
        ----------
        run_id : str
        error : str
            Error description to append to the errors list.
        """
        # Fetch existing errors
        run = self.get_run(run_id)
        existing_errors = run.errors if run else []
        existing_errors.append(error)

        now = datetime.now().isoformat()
        sql = """
            UPDATE migration_runs
            SET status       = 'failed',
                completed_at = :completed_at,
                errors_json  = :errors_json
            WHERE id = :id
        """
        with self._connect() as conn:
            conn.execute(sql, {
                "id":           run_id,
                "completed_at": now,
                "errors_json":  json.dumps(existing_errors),
            })
        logger.error(f"Migration run failed: id={run_id}  error={error[:200]}")

    def mark_rolled_back(self, run_id: str) -> None:
        """Mark a run as rolled back."""
        now = datetime.now().isoformat()
        sql = (
            "UPDATE migration_runs "
            "SET status = 'rolled_back', completed_at = :now "
            "WHERE id = :id"
        )
        with self._connect() as conn:
            conn.execute(sql, {"id": run_id, "now": now})
        logger.info(f"Migration run rolled back: id={run_id}")

    # ── Read operations ─────────────────────────────────────────────────────

    def get_run(self, run_id: str) -> Optional[MigrationRun]:
        """
        Fetch a single run by ID.

        Returns None if not found.
        """
        sql = "SELECT * FROM migration_runs WHERE id = ?"
        with self._connect() as conn:
            row = conn.execute(sql, (run_id,)).fetchone()
        if not row:
            return None
        return self._row_to_run(row)

    def get_recent(self, limit: int = 20) -> list[MigrationRun]:
        """
        Return the most recent runs, newest first.

        Parameters
        ----------
        limit : int
            Maximum number of runs to return (default 20).
        """
        sql = (
            "SELECT * FROM migration_runs "
            "ORDER BY started_at DESC "
            "LIMIT ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [self._row_to_run(r) for r in rows]

    def get_by_status(self, status: str) -> list[MigrationRun]:
        """
        Return all runs with a given status.

        Parameters
        ----------
        status : str
            One of 'running', 'completed', 'failed', 'rolled_back'.
        """
        sql = (
            "SELECT * FROM migration_runs "
            "WHERE status = ? "
            "ORDER BY started_at DESC"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (status,)).fetchall()
        return [self._row_to_run(r) for r in rows]

    def get_by_table(self, table_name: str) -> list[MigrationRun]:
        """
        Return all runs that included a specific table name.

        Uses JSON LIKE matching (SQLite does not have JSON_CONTAINS).

        Parameters
        ----------
        table_name : str
            Exact table name to search for.
        """
        pattern = f'%"{table_name}"%'
        sql = (
            "SELECT * FROM migration_runs "
            "WHERE tables_json LIKE ? "
            "ORDER BY started_at DESC"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (pattern,)).fetchall()
        # Double-check exact match (to avoid 'orders' matching 'customer_orders')
        results = []
        for row in rows:
            tables = json.loads(row["tables_json"] or "[]")
            if table_name in tables:
                results.append(self._row_to_run(row))
        return results

    def get_by_date_range(
        self,
        start: datetime,
        end: datetime,
    ) -> list[MigrationRun]:
        """Return runs whose started_at falls within [start, end]."""
        sql = (
            "SELECT * FROM migration_runs "
            "WHERE started_at >= ? AND started_at <= ? "
            "ORDER BY started_at DESC"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (start.isoformat(), end.isoformat())).fetchall()
        return [self._row_to_run(r) for r in rows]

    # ── Aggregate stats ─────────────────────────────────────────────────────

    def summary_stats(self) -> dict:
        """
        Compute aggregate statistics across all runs.

        Returns
        -------
        dict with keys:
          total_runs, completed, failed, running, rolled_back,
          success_rate_pct, total_rows_migrated, avg_throughput_mbps,
          avg_duration_seconds, rollbackable_runs
        """
        sql = """
            SELECT
                COUNT(*)                            AS total_runs,
                SUM(status = 'completed')           AS completed,
                SUM(status = 'failed')              AS failed,
                SUM(status = 'running')             AS running,
                SUM(status = 'rolled_back')         AS rolled_back,
                SUM(migrated_rows)                  AS total_rows_migrated,
                AVG(CASE WHEN throughput_mbps > 0
                    THEN throughput_mbps END)        AS avg_throughput_mbps,
                AVG(CASE WHEN duration_seconds > 0
                    THEN duration_seconds END)       AS avg_duration_seconds,
                SUM(can_rollback)                   AS rollbackable_runs
            FROM migration_runs
        """
        with self._connect() as conn:
            row = conn.execute(sql).fetchone()

        total     = row["total_runs"] or 0
        completed = row["completed"] or 0
        success_rate = round(completed / total * 100, 1) if total > 0 else 0.0

        return {
            "total_runs":           total,
            "completed":            completed,
            "failed":               row["failed"] or 0,
            "running":              row["running"] or 0,
            "rolled_back":          row["rolled_back"] or 0,
            "success_rate_pct":     success_rate,
            "total_rows_migrated":  row["total_rows_migrated"] or 0,
            "avg_throughput_mbps":  round(row["avg_throughput_mbps"] or 0.0, 3),
            "avg_duration_seconds": round(row["avg_duration_seconds"] or 0.0, 2),
            "rollbackable_runs":    row["rollbackable_runs"] or 0,
        }

    # ── Export ──────────────────────────────────────────────────────────────

    def export_csv(self, path: str) -> None:
        """
        Export all migration runs to a CSV file.

        Parameters
        ----------
        path : str
            Output file path (created or overwritten).
        """
        runs = self.get_recent(limit=100_000)
        if not runs:
            logger.warning("No migration runs to export.")
            return

        fieldnames = [
            "id", "source_db_type", "source_host", "source_schema",
            "target_db_type", "target_host", "target_schema",
            "tables", "status", "started_at", "completed_at",
            "total_rows", "migrated_rows", "failed_rows",
            "duration_seconds", "throughput_mbps",
            "errors", "checksum", "can_rollback",
        ]

        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for run in runs:
                row = run.to_dict()
                row["tables"] = "|".join(run.tables)
                row["errors"] = "|".join(run.errors)
                writer.writerow(row)

        logger.info(f"Exported {len(runs)} migration runs to CSV: {path}")

    def export_json(self, path: str) -> None:
        """
        Export all migration runs to a JSON file.

        Parameters
        ----------
        path : str
            Output file path (created or overwritten).
        """
        runs = self.get_recent(limit=100_000)
        payload = {
            "exported_at": datetime.now().isoformat(),
            "total_runs":  len(runs),
            "runs":        [r.to_dict() for r in runs],
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)
        logger.info(f"Exported {len(runs)} migration runs to JSON: {path}")

    # ── Internal helpers ────────────────────────────────────────────────────

    def _row_to_run(self, row: sqlite3.Row) -> MigrationRun:
        """Convert a SQLite Row to a MigrationRun dataclass."""
        def _parse_dt(val) -> Optional[datetime]:
            if not val:
                return None
            try:
                return datetime.fromisoformat(val)
            except (ValueError, TypeError):
                return None

        return MigrationRun(
            id=row["id"],
            source_db_type=row["source_db_type"],
            source_host=row["source_host"],
            source_schema=row["source_schema"],
            target_db_type=row["target_db_type"],
            target_host=row["target_host"],
            target_schema=row["target_schema"],
            tables=json.loads(row["tables_json"] or "[]"),
            status=row["status"],
            started_at=_parse_dt(row["started_at"]) or datetime.now(),
            completed_at=_parse_dt(row["completed_at"]),
            total_rows=row["total_rows"] or 0,
            migrated_rows=row["migrated_rows"] or 0,
            failed_rows=row["failed_rows"] or 0,
            duration_seconds=row["duration_seconds"] or 0.0,
            throughput_mbps=row["throughput_mbps"] or 0.0,
            errors=json.loads(row["errors_json"] or "[]"),
            checksum=row["checksum"] or "",
            can_rollback=bool(row["can_rollback"]),
            rollback_data_path=row["rollback_data_path"],
            config=json.loads(row["config_json"] or "{}"),
        )
