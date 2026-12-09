"""
Live CDC metrics collector.

The `cdc` process fills a single CDCMetrics instance from real events and writes
a JSON snapshot (default ~/.dbmigrate_pro/cdc_status.json) every couple of
seconds. The API server reads that file and serves it to the web dashboard —
so the dashboard reflects a genuinely running CDC, with no coupling between the
two processes beyond the snapshot file.

Everything here is derived from real activity:
  * per-table insert/update/delete counts (applied)
  * source-captured vs target-applied totals (and the lag between them)
  * a rolling throughput history for the charts
  * the captured source SCN and the durably-applied checkpoint SCN
  * a ring buffer of recent monitoring-log lines
Nothing is fabricated; panels with no data report zero/empty.
"""
from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


def default_status_path() -> Path:
    return Path.home() / ".dbmigrate_pro" / "cdc_status.json"


#: The writer rewrites the snapshot every 2 seconds, so anything older than
#: this means the process that was publishing it is gone. Generous enough to
#: survive a slow write or a loaded machine without flapping.
SNAPSHOT_STALE_AFTER = 30.0


def annotate_staleness(data: dict, *, now: Optional[datetime] = None,
                       stale_after: float = SNAPSHOT_STALE_AFTER) -> dict:
    """Mark a snapshot whose writer has stopped publishing.

    The file holds whatever status the run last wrote. A process that is
    killed, crashes, or is closed with the window never gets to write
    "STOPPED", so its final snapshot says RUNNING and says it forever: a
    dashboard read it five hours after the stream had ended and reported CDC
    as live, while a table sat there not replicating and nothing in the UI
    disagreed.

    A snapshot is a claim about a moment, so its age is part of its meaning.
    Returns a copy with ``snapshot_age_seconds`` added, and the status
    changed to ``STALE`` when a run claiming to be live has stopped writing.
    An already-terminal status is left alone — "STOPPED" five hours ago is
    still true.
    """
    out = dict(data or {})
    ts = out.get("generated_at")
    age: Optional[float] = None
    if ts:
        try:
            written = datetime.fromisoformat(str(ts))
            if written.tzinfo is None:
                written = written.replace(tzinfo=timezone.utc)
            age = max(0.0, ((now or _now()) - written).total_seconds())
        except (TypeError, ValueError):
            age = None
    out["snapshot_age_seconds"] = round(age, 1) if age is not None else None

    live = {"STARTING", "RUNNING", "PAUSED"}
    if age is not None and age > stale_after and str(out.get("status")) in live:
        out["stale_status"] = out.get("status")
        out["status"] = "STALE"
        out["stale_reason"] = (
            f"no snapshot for {age:.0f}s — the CDC process that was writing "
            f"this is no longer running. Nothing is being replicated."
        )
    return out


def _now() -> datetime:
    return datetime.now(timezone.utc)


class CDCMetrics:
    """Thread-safe collector for one CDC run."""

    def __init__(self, throughput_window: int = 40, log_window: int = 50):
        self._lock = threading.RLock()
        self._start = _now()
        self.status = "STARTING"          # STARTING | RUNNING | PAUSED | STOPPED | ERROR
        self.project = ""
        self.source = {}                  # {type, host, detail}
        self.target = {}
        self.tables_tracked: list[str] = []
        #: Latest cdc.retention_guard assessment, or None when not applicable.
        self.retention: Optional[dict] = None
        self.initial_load: dict = {}      # filled from the migrate summary if present

        # Applied (target) counters
        self.applied_total = 0
        self.applied_ins = 0
        self.applied_upd = 0
        self.applied_del = 0
        # Captured (source) counter — events read from the log before apply
        self.captured_total = 0

        # SCNs
        self.captured_scn = 0             # newest source SCN mined
        self.applied_scn = 0              # durable checkpoint SCN
        self.last_event_ts: Optional[datetime] = None   # source commit time of last applied change

        # Transactions
        self.txns_applied = 0
        self.failed_txns = 0
        self.error_count = 0
        self.last_checkpoint_ts: Optional[datetime] = None

        # Per-table: name -> {insert, update, delete}
        self._tables: dict[str, dict] = {}

        # Rolling throughput history: list of {t, src, tgt, src_ps, tgt_ps}
        self._tput = deque(maxlen=throughput_window)
        self._last_sample_ts: Optional[datetime] = None
        self._last_sample_captured = 0
        self._last_sample_applied = 0

        # Monitoring log ring buffer
        self._log = deque(maxlen=log_window)

    # ── configuration ─────────────────────────────────────────────────────────

    def configure(self, project, source, target, tables):
        with self._lock:
            self.project = project or ""
            self.source = source or {}
            self.target = target or {}
            self.tables_tracked = list(tables or [])

    def set_initial_load(self, data: dict):
        with self._lock:
            self.initial_load = dict(data or {})

    def set_status(self, status: str):
        with self._lock:
            self.status = status

    # ── recording ───────────────────────────────────────────────────────────────

    def record_captured(self, scn: int):
        with self._lock:
            self.captured_total += 1
            if scn and scn > self.captured_scn:
                self.captured_scn = scn

    def record_applied(self, table: str, op: str, source_ts: Optional[datetime] = None):
        with self._lock:
            self.applied_total += 1
            op = (op or "").upper()
            t = self._tables.setdefault(table, {"insert": 0, "update": 0, "delete": 0})
            if op == "INSERT":
                self.applied_ins += 1
                t["insert"] += 1
            elif op == "UPDATE":
                self.applied_upd += 1
                t["update"] += 1
            elif op == "DELETE":
                self.applied_del += 1
                t["delete"] += 1
            if source_ts is not None:
                self.last_event_ts = source_ts if source_ts.tzinfo else source_ts.replace(tzinfo=timezone.utc)

    def record_txn_committed(self, commit_scn: int):
        with self._lock:
            self.txns_applied += 1
            if commit_scn and commit_scn > self.applied_scn:
                self.applied_scn = commit_scn
            self.last_checkpoint_ts = _now()

    def record_error(self, msg: str):
        with self._lock:
            self.error_count += 1
            self.log("ERROR", msg)

    def record_failed_txn(self):
        with self._lock:
            self.failed_txns += 1

    def log(self, level: str, msg: str):
        with self._lock:
            self._log.append({"time": _now().isoformat(), "level": level.upper(), "message": msg})

    # ── periodic sampling ─────────────────────────────────────────────────────

    def sample(self):
        """Take a throughput sample from the deltas since the last sample."""
        with self._lock:
            now = _now()
            if self._last_sample_ts is not None:
                dt = max(0.001, (now - self._last_sample_ts).total_seconds())
                src_ps = (self.captured_total - self._last_sample_captured) / dt
                tgt_ps = (self.applied_total - self._last_sample_applied) / dt
                self._tput.append({
                    "t": now.isoformat(),
                    "src": self.captured_total,
                    "tgt": self.applied_total,
                    "src_ps": round(src_ps, 2),
                    "tgt_ps": round(tgt_ps, 2),
                })
            self._last_sample_ts = now
            self._last_sample_captured = self.captured_total
            self._last_sample_applied = self.applied_total

    def _lag_seconds(self) -> float:
        # "Behind source": time since the last applied change's source commit,
        # but only while there is still uncaptured/unapplied work; 0 when caught up.
        if self.last_event_ts is None:
            return 0.0
        if self.applied_total >= self.captured_total:
            return 0.0
        return round(max(0.0, (_now() - self.last_event_ts).total_seconds()), 2)

    # ── snapshot / persistence ──────────────────────────────────────────────────

    def per_table(self) -> dict:
        """Every captured table's applied counts, not just the busiest ten.

        ``snapshot()['top_tables']`` is for the dashboard's leaderboard. A
        reconciliation needs the whole set, including the tables that saw no
        changes — a table with zero applied rows is a finding, not an absence.
        """
        with self._lock:
            return {name: dict(counts) for name, counts in self._tables.items()}

    #: Shared with the migration summary so one run reads as one report.
    _BRK = "  {name:<28}{ins:>12}{upd:>12}{dele:>12}{total:>14}"

    def render_breakdown(self) -> str:
        """Per-table applied counts, in the migration summary's layout."""
        tables = self.per_table()
        if not tables:
            return "  No changes applied yet."
        lines = [
            "  PER-TABLE CHANGES APPLIED",
            self._BRK.format(name="TABLE", ins="INSERT", upd="UPDATE",
                             dele="DELETE", total="NET ROWS"),
            "  " + "─" * 78,
        ]
        t_i = t_u = t_d = 0
        for name in sorted(tables):
            c = tables[name]
            i, u, d = c.get("insert", 0), c.get("update", 0), c.get("delete", 0)
            t_i, t_u, t_d = t_i + i, t_u + u, t_d + d
            # An update does not change the row count; only inserts and
            # deletes move it, so the net is i - d.
            lines.append(self._BRK.format(
                name=name[:28], ins=f"{i:,}", upd=f"{u:,}",
                dele=f"{d:,}", total=f"{i - d:+,}"))
        lines.append("  " + "─" * 78)
        lines.append(self._BRK.format(
            name=f"{len(tables)} table(s)", ins=f"{t_i:,}", upd=f"{t_u:,}",
            dele=f"{t_d:,}", total=f"{t_i - t_d:+,}"))
        return "\n".join(lines)

    def snapshot(self) -> dict:
        with self._lock:
            runtime = (_now() - self._start).total_seconds()
            top = sorted(
                (
                    {
                        "table": name,
                        "insert": c["insert"], "update": c["update"], "delete": c["delete"],
                        "total": c["insert"] + c["update"] + c["delete"],
                    }
                    for name, c in self._tables.items()
                ),
                key=lambda r: r["total"], reverse=True,
            )
            total_changes = max(1, self.applied_ins + self.applied_upd + self.applied_del)
            return {
                "generated_at": _now().isoformat(),
                "project": self.project,
                "source": self.source,
                "target": self.target,
                "tables_tracked": self.tables_tracked,
                "status": self.status,
                "started_at": self._start.isoformat(),
                "runtime_seconds": round(runtime, 1),
                "initial_load": self.initial_load,
                "captured_total": self.captured_total,
                "applied_total": self.applied_total,
                "lag_seconds": self._lag_seconds(),
                # Lag against remaining archive retention — the number that
                # says whether this stream is still recoverable. None when
                # the source is not Oracle or the view is not readable.
                "retention": self.retention,
                "dml_by_type": {
                    "insert": self.applied_ins,
                    "update": self.applied_upd,
                    "delete": self.applied_del,
                    "insert_pct": round(100 * self.applied_ins / total_changes, 1),
                    "update_pct": round(100 * self.applied_upd / total_changes, 1),
                    "delete_pct": round(100 * self.applied_del / total_changes, 1),
                },
                "top_tables": top[:10],
                # The full set, for reconciliation. A table with zero applied
                # rows is a finding, and the top-ten view hides it.
                "per_table": {n: dict(c) for n, c in self._tables.items()},
                "all_tables": top,
                "summary": {
                    "captured_scn": self.captured_scn,
                    "applied_scn": self.applied_scn,
                    "txns_applied": self.txns_applied,
                    "failed_txns": self.failed_txns,
                    "error_count": self.error_count,
                    "checkpoint_time": self.last_checkpoint_ts.isoformat() if self.last_checkpoint_ts else None,
                },
                "throughput": list(self._tput),
                "log": list(self._log),
            }

    def write(self, path: Optional[Path] = None):
        path = path or default_status_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        data = json.dumps(self.snapshot(), indent=2)
        tmp.write_text(data, encoding="utf-8")
        tmp.replace(path)   # atomic on the same filesystem
