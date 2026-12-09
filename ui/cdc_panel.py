"""
CDC Panel — full Change Data Capture management widget.

Tabs
────
  Prerequisites  Check Oracle supplemental logging, LogMiner privileges,
                 per-table logging status.  One-click auto-fix button.
  Configuration  Poll interval, start SCN, tables in scope.
  Live Metrics   Events/s, replication lag, per-table INSERT/UPDATE/DELETE
                 counts, current SCN, last event time.
  Event Log      Scrollable live feed of the 500 most-recent CDC events.

Status bar (always visible)
────────────────────────────
  ● STOPPED | ● RUNNING | ● ERROR
  ▶ Start   ■ Stop   ⏸ Pause/Resume

Public API (called from MainWindow)
────────────────────────────────────
  set_context(src_node, tgt_node, tables)   — provide CDC context
  update_status(ev_ps, lag_ms, table)       — live tick from CDCWorker
  show_error(msg)                            — CDCWorker error
  show_stopped()                             — CDCWorker cleanly stopped

Signals emitted to MainWindow
──────────────────────────────
  start_cdc_requested          — user clicked ▶ Start
  stop_cdc_requested           — user clicked ■ Stop
  pause_cdc_requested          — user clicked ⏸ Pause / ▶ Resume
  prereqs_fix_requested(tables)— user clicked ⚡ Enable Supplemental Logging
"""
from __future__ import annotations

import time
from collections import defaultdict, deque
from datetime import datetime

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QFont, QTextCursor
from PyQt6.QtWidgets import (
    QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QSpinBox, QSplitter,
    QTabWidget, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout, QWidget,
)


# ─────────────────────────────────────────────────────────────────────────────
# Background thread: Oracle prerequisite checker
# ─────────────────────────────────────────────────────────────────────────────

class _PrereqCheckerThread(QThread):
    """
    Checks Oracle CDC prerequisites in a background thread.

    Emits result(report_lines, all_ok) where report_lines is a list of
    (status_char, message) tuples:
        status_char  "✓" | "✗" | "⚠" | "…"
    """
    result = pyqtSignal(list, bool)   # [(status, message), ...], all_ok

    def __init__(self, oracle_config: dict, schema: str, tables: list[str]):
        super().__init__()
        self._cfg    = oracle_config
        self._schema = schema.upper() if schema else ""
        self._tables = [t.upper() for t in tables]

    def run(self):
        items: list[tuple[str, str]] = []
        all_ok = True

        try:
            import oracledb
            conn = oracledb.connect(
                user=self._cfg.get("user", self._cfg.get("username", "")),
                password=self._cfg.get("password", ""),
                host=self._cfg.get("host", "localhost"),
                port=int(self._cfg.get("port", 1521)),
                service_name=self._cfg.get("service", self._cfg.get("database", "")),
            )
            cur = conn.cursor()

            # The shared readiness engine is the authority. This panel used to
            # run its own narrower set, so the same source could pass here and
            # fail on the CLI — and the checks it was missing (ARCHIVELOG mode,
            # row-key coverage, unstreamable column types, archive retention)
            # are precisely the ones whose absence loses data silently.
            try:
                from cdc.preflight import CDCPreflight, Level

                fq = [f"{self._schema}.{t}" if self._schema and "." not in t else t
                      for t in self._tables]
                report = CDCPreflight(conn, fq).run()
                icon = {Level.OK: "✓", Level.WARN: "⚠", Level.BLOCKER: "✗"}
                for check in report.checks:
                    items.append((icon[check.level], f"{check.name}: {check.detail}"))
                    if check.remedy and check.level is not Level.OK:
                        for line in check.remedy.splitlines():
                            items.append(("…", f"    {line}"))
                conn.close()
                self.result.emit(items, report.ok)
                return
            except Exception as exc:
                items.append(("⚠", f"Shared preflight unavailable ({exc}); "
                                   f"falling back to the panel's own checks"))

            # ── 1. Oracle version ───────────────────────────────────────────
            cur.execute("SELECT BANNER FROM V$VERSION WHERE ROWNUM=1")
            row = cur.fetchone()
            ver = row[0] if row else "unknown"
            items.append(("✓", f"Oracle: {ver.strip()}"))

            # ── 2. Database-level supplemental logging ──────────────────────
            cur.execute(
                "SELECT SUPPLEMENTAL_LOG_DATA_MIN, SUPPLEMENTAL_LOG_DATA_ALL "
                "FROM V$DATABASE"
            )
            row = cur.fetchone()
            if row:
                min_log, all_log = row
                if min_log == "YES":
                    items.append(("✓", "Minimal supplemental logging: ENABLED"))
                else:
                    items.append(("✗", "Minimal supplemental logging: DISABLED  "
                                       "(run: ALTER DATABASE ADD SUPPLEMENTAL LOG DATA)"))
                    all_ok = False

                if all_log == "YES":
                    items.append(("✓", "ALL columns supplemental logging: ENABLED (DB-wide)"))
                else:
                    items.append(("⚠", "ALL columns supplemental logging: not set DB-wide "
                                        "(per-table logging must cover all tracked tables)"))
            else:
                items.append(("⚠", "Could not read V$DATABASE — check SELECT privilege"))

            # ── 3. LogMiner privileges ──────────────────────────────────────
            needed = {
                "EXECUTE ANY PROCEDURE",
                "SELECT ANY TRANSACTION",
                "LOGMINING",
            }
            cur.execute(
                "SELECT PRIVILEGE FROM SESSION_PRIVS "
                "WHERE PRIVILEGE IN ('EXECUTE ANY PROCEDURE','SELECT ANY TRANSACTION','LOGMINING')"
            )
            have = {r[0] for r in cur.fetchall()}

            # Also try system-level grant view
            try:
                cur.execute(
                    "SELECT PRIVILEGE FROM DBA_SYS_PRIVS "
                    "WHERE GRANTEE = USER AND PRIVILEGE IN "
                    "('EXECUTE ANY PROCEDURE','SELECT ANY TRANSACTION','LOGMINING')"
                )
                have.update(r[0] for r in cur.fetchall())
            except Exception:
                pass

            for priv in sorted(needed):
                if priv in have:
                    items.append(("✓", f"Privilege {priv}: GRANTED"))
                else:
                    items.append(("✗", f"Privilege {priv}: MISSING  "
                                       f"(run: GRANT {priv} TO {self._cfg.get('user', self._cfg.get('username', 'USER')).upper()})"))
                    all_ok = False

            # ── 4. LogMiner package availability ───────────────────────────
            cur.execute(
                "SELECT COUNT(*) FROM ALL_OBJECTS "
                "WHERE OBJECT_NAME='DBMS_LOGMNR' AND OBJECT_TYPE='PACKAGE'"
            )
            row = cur.fetchone()
            if row and row[0] > 0:
                items.append(("✓", "DBMS_LOGMNR package: available"))
            else:
                items.append(("✗", "DBMS_LOGMNR package: not found — "
                                    "LogMiner may not be installed"))
                all_ok = False

            # ── 5. Per-table supplemental logging ──────────────────────────
            if self._tables:
                items.append(("…", f"Checking {len(self._tables)} table(s) for supplemental logging…"))
                for tbl in self._tables:
                    try:
                        cur.execute(
                            "SELECT COUNT(*) FROM ALL_LOG_GROUPS "
                            "WHERE OWNER = :owner AND TABLE_NAME = :tbl "
                            "AND LOG_GROUP_TYPE IN ('ALL COLUMN LOGGING','USER LOG GROUP')",
                            owner=self._schema, tbl=tbl,
                        )
                        row = cur.fetchone()
                        cnt = row[0] if row else 0
                        if cnt > 0:
                            items.append(("✓", f"  {self._schema}.{tbl}: supplemental logging OK"))
                        else:
                            items.append(("✗", f"  {self._schema}.{tbl}: no supplemental log group — "
                                               f"run: ALTER TABLE {self._schema}.{tbl} "
                                               f"ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS"))
                            all_ok = False
                    except Exception as exc:
                        items.append(("⚠", f"  {self._schema}.{tbl}: check failed ({exc})"))

            # ── 6. Current SCN ─────────────────────────────────────────────
            cur.execute("SELECT CURRENT_SCN FROM V$DATABASE")
            row = cur.fetchone()
            if row:
                items.append(("✓", f"Current SCN: {row[0]:,}"))

            conn.close()

        except ImportError:
            items.append(("✗", "oracledb not installed — run: pip install oracledb"))
            all_ok = False
        except Exception as exc:
            items.append(("✗", f"Connection failed: {exc}"))
            all_ok = False

        self.result.emit(items, all_ok)


# ─────────────────────────────────────────────────────────────────────────────
# Main widget
# ─────────────────────────────────────────────────────────────────────────────

class CDCPanel(QWidget):
    """Full CDC management pane — intended as a tab in the right panel."""

    start_cdc_requested   = pyqtSignal()
    stop_cdc_requested    = pyqtSignal()
    pause_cdc_requested   = pyqtSignal()
    prereqs_fix_requested = pyqtSignal(list)   # list of fully-qualified table names

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def __init__(self, parent=None):
        super().__init__(parent)
        self._src_node  = None
        self._tgt_node  = None
        self._tables    : list[str] = []
        self._schema    : str = ""
        self._state     : str = "stopped"   # stopped | running | paused | error
        self._paused    : bool = False
        self._checker   : _PrereqCheckerThread | None = None

        # Metrics tracking
        self._table_stats: dict[str, dict] = defaultdict(
            lambda: {"INSERT": 0, "UPDATE": 0, "DELETE": 0, "last_event": "—"}
        )
        self._event_log   : deque[str] = deque(maxlen=500)
        self._total_events: int = 0
        self._start_time  : float | None = None
        self._current_scn : str = "—"

        self._build_ui()

    # ── public API ────────────────────────────────────────────────────────────

    def set_context(self, src_node, tgt_node, tables: list[str]) -> None:
        """Called from main_window when CDC context becomes known."""
        self._src_node = src_node
        self._tgt_node = tgt_node
        self._tables   = tables
        self._schema   = getattr(src_node, "schema", "") or getattr(
            src_node, "config", {}
        ).get("schema", "")

        # Update config tab table list
        self._cfg_tables_edit.setPlainText("\n".join(tables))

        # Update src / tgt labels
        src_type = getattr(src_node, "db_type", "?").upper()
        tgt_type = getattr(tgt_node, "db_type", "?").upper() if tgt_node else "?"
        self._ctx_label.setText(f"📡  {src_type}  →  {tgt_type}   "
                                f"({len(tables)} table(s))")

    def update_status(self, ev_ps: float, lag_ms: int, table: str) -> None:
        """Live tick from CDCWorker — called every second while running."""
        self._total_events += max(0, int(ev_ps))
        self._set_state("running")

        # Metrics bar
        self._metric_evps.setText(f"{ev_ps:,.1f}")
        lag_txt = f"{lag_ms:,} ms" if lag_ms >= 0 else "—"
        self._metric_lag.setText(lag_txt)
        self._metric_total.setText(f"{self._total_events:,}")

        # Running time
        if self._start_time:
            elapsed = int(time.time() - self._start_time)
            h, m = divmod(elapsed, 3600)
            m, s = divmod(m, 60)
            self._metric_uptime.setText(f"{h:02d}:{m:02d}:{s:02d}")

        # Per-table stats row — we get current table from signal
        if table:
            tbl_key = table.split(".")[-1] if "." in table else table
            now_str = datetime.now().strftime("%H:%M:%S")
            self._table_stats[tbl_key]["last_event"] = now_str
            self._refresh_table_stats_view()

        # Log ticker — only interesting events to Event Log
        if table and ev_ps > 0:
            self._append_event_log(
                f"{datetime.now().strftime('%H:%M:%S')}  "
                f"[{table}]  {ev_ps:,.1f} ev/s  lag={lag_txt}"
            )

        # Process log — phase transitions and bulk load progress
        if table and ("BULK" in table or "SCN" in table or "complete" in table.lower()
                      or "starting" in table.lower()):
            self.append_process_log(table)

    def update_stats(self, stats: dict) -> None:
        """Exact aggregated stats from CDCWorker.cdc_stats — the complete sync
        flow snapshot: total applied, per-operation breakdown, and net delta."""
        total   = int(stats.get("total", 0))
        inserts = int(stats.get("inserts", 0))
        updates = int(stats.get("updates", 0))
        deletes = int(stats.get("deletes", 0))
        errors  = int(stats.get("errors", 0))
        lag_ms  = int(stats.get("lag_ms", -1))

        # Exact total from the engine supersedes the per-tick estimate.
        self._total_events = total
        self._metric_total.setText(f"{total:,}")
        self._metric_ins.setText(f"{inserts:,}")
        self._metric_upd.setText(f"{updates:,}")
        self._metric_del.setText(f"{deletes:,}")
        self._metric_diff.setText(f"{inserts - deletes:+,}")

        lag_txt = f"{lag_ms:,} ms" if lag_ms >= 0 else "—"
        caught_up = "caught up" if lag_ms == 0 else (f"behind {lag_txt}" if lag_ms > 0 else "streaming")
        err_txt = f" · {errors:,} errors" if errors else ""
        self._sync_status.setText(
            f"Sync status: {caught_up} — {total:,} applied "
            f"({inserts:,} ins · {updates:,} upd · {deletes:,} del){err_txt}"
        )

    def show_error(self, msg: str) -> None:
        """Called when CDCWorker emits cdc_error."""
        self._set_state("error")
        self._append_event_log(f"❌ ERROR: {msg}")
        self.append_process_log(f"ERROR: {msg}")
        # Auto-switch to Process Log tab so user sees the error
        self._tabs.setCurrentIndex(3)

    def show_stopped(self) -> None:
        """Called when CDCWorker emits cdc_stopped."""
        self._set_state("stopped")
        self._paused = False
        self._pause_btn.setText("⏸  Pause")
        self._append_event_log("■ CDC pipeline stopped.")
        self.append_process_log("■ CDC pipeline stopped.")

    def notify_event(self, operation: str, table: str) -> None:
        """
        Called for each processed CDC event (optional — only if main_window
        has access to individual events).  Updates per-table counters.
        """
        tbl_key = table.split(".")[-1] if "." in table else table
        op = operation.upper()
        if op in self._table_stats[tbl_key]:
            self._table_stats[tbl_key][op] += 1
        self._table_stats[tbl_key]["last_event"] = datetime.now().strftime("%H:%M:%S")
        self._refresh_table_stats_view()

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(6)
        root.setContentsMargins(6, 6, 6, 6)

        # ── Context label ──────────────────────────────────────────────────
        self._ctx_label = QLabel("📡  No CDC context set")
        self._ctx_label.setStyleSheet("color:#6b7591; font-size:10px;")
        root.addWidget(self._ctx_label)

        # ── Status + control row ───────────────────────────────────────────
        ctrl = QFrame()
        ctrl.setStyleSheet(
            "QFrame { background:#0d1018; border:1px solid #1e2535; border-radius:8px; }"
        )
        ctrl_lay = QHBoxLayout(ctrl)
        ctrl_lay.setContentsMargins(10, 6, 10, 6)

        self._status_dot   = QLabel("●")
        self._status_dot.setStyleSheet("color:#555; font-size:16px;")
        self._status_text  = QLabel("STOPPED")
        self._status_text.setStyleSheet("color:#555; font-weight:bold; font-size:11px;")

        self._start_btn = QPushButton("▶  Start")
        self._start_btn.setObjectName("flash_btn")
        self._start_btn.setFixedWidth(90)
        self._start_btn.clicked.connect(self._on_start)

        self._stop_btn = QPushButton("■  Stop")
        self._stop_btn.setFixedWidth(80)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)

        self._pause_btn = QPushButton("⏸  Pause")
        self._pause_btn.setFixedWidth(90)
        self._pause_btn.setEnabled(False)
        self._pause_btn.clicked.connect(self._on_pause)

        # Opens the live web CDC dashboard (starts the API server if needed).
        self._dash_btn = QPushButton("📊  Dashboard")
        self._dash_btn.setFixedWidth(120)
        self._dash_btn.setToolTip("Open the live CDC monitoring dashboard in your browser")
        self._dash_btn.clicked.connect(self._on_open_dashboard)

        ctrl_lay.addWidget(self._status_dot)
        ctrl_lay.addWidget(self._status_text)
        ctrl_lay.addStretch()
        ctrl_lay.addWidget(self._dash_btn)
        ctrl_lay.addWidget(self._pause_btn)
        ctrl_lay.addWidget(self._stop_btn)
        ctrl_lay.addWidget(self._start_btn)
        root.addWidget(ctrl)

        # ── Sub-tabs ───────────────────────────────────────────────────────
        self._tabs = QTabWidget()
        self._tabs.setStyleSheet("""
            QTabBar::tab { padding: 5px 12px; font-size: 10px; }
        """)
        self._tabs.addTab(self._build_prereqs_tab(),  "Prerequisites")
        self._tabs.addTab(self._build_config_tab(),   "Configuration")
        self._tabs.addTab(self._build_metrics_tab(),  "Live Metrics")
        self._tabs.addTab(self._build_process_log_tab(), "Process Log")
        self._tabs.addTab(self._build_log_tab(),      "Event Log")
        root.addWidget(self._tabs)

    # ── Prerequisites tab ─────────────────────────────────────────────────────

    # ── Web dashboard launcher ────────────────────────────────────────────────
    DASH_PORT = 8000

    def _dashboard_url(self) -> str:
        return f"http://127.0.0.1:{self.DASH_PORT}/cdc"

    def _api_server_up(self) -> bool:
        import urllib.request
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{self.DASH_PORT}/health", timeout=1.5)
            return True
        except Exception:
            return False

    def _on_open_dashboard(self):
        """Open the live web CDC dashboard, starting the API server if needed."""
        import webbrowser
        if self._api_server_up():
            webbrowser.open(self._dashboard_url())
            return
        try:
            import subprocess, sys, os
            from pathlib import Path
            repo = Path(__file__).resolve().parent.parent
            flags = 0
            if os.name == "nt":
                flags = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                         | getattr(subprocess, "DETACHED_PROCESS", 0))
            self._dash_proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "api.server:app",
                 "--host", "127.0.0.1", "--port", str(self.DASH_PORT),
                 "--log-level", "warning"],
                cwd=str(repo),
                creationflags=flags,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "CDC Dashboard",
                                f"Could not start the API server:\n{e}\n\n"
                                f"Run it manually:\n  uvicorn api.server:app --port {self.DASH_PORT}")
            return
        self._dash_tries = 0
        self._dash_btn.setEnabled(False)
        self._dash_btn.setText("⏳  Starting…")
        QTimer.singleShot(700, self._await_dashboard_start)

    def _await_dashboard_start(self):
        import webbrowser
        self._dash_tries = getattr(self, "_dash_tries", 0) + 1
        if self._api_server_up():
            webbrowser.open(self._dashboard_url())
            self._dash_btn.setEnabled(True)
            self._dash_btn.setText("📊  Dashboard")
            return
        if self._dash_tries > 12:   # ~8s
            self._dash_btn.setEnabled(True)
            self._dash_btn.setText("📊  Dashboard")
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "CDC Dashboard",
                                f"The API server didn't come up on port {self.DASH_PORT}.\n"
                                f"Run it manually:\n  uvicorn api.server:app --port {self.DASH_PORT}")
            return
        QTimer.singleShot(700, self._await_dashboard_start)

    def _build_prereqs_tab(self) -> QWidget:
        w   = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        # Action buttons
        btn_row = QHBoxLayout()
        self._check_btn = QPushButton("🔍  Check Prerequisites")
        self._check_btn.clicked.connect(self._on_check_prereqs)
        self._fix_btn   = QPushButton("⚡  Enable Supplemental Logging")
        self._fix_btn.setEnabled(False)
        self._fix_btn.clicked.connect(self._on_fix_prereqs)
        btn_row.addWidget(self._check_btn)
        btn_row.addWidget(self._fix_btn)
        btn_row.addStretch()
        lay.addLayout(btn_row)

        # Status indicator
        self._prereq_status = QLabel("Click ✔ Check Prerequisites to verify your Oracle setup.")
        self._prereq_status.setStyleSheet("color:#6b7591; font-size:10px;")
        self._prereq_status.setWordWrap(True)
        lay.addWidget(self._prereq_status)

        # Results box
        self._prereq_output = QTextEdit()
        self._prereq_output.setReadOnly(True)
        self._prereq_output.setFont(QFont("Consolas", 10))
        self._prereq_output.setPlaceholderText("Prerequisite check results will appear here…")
        lay.addWidget(self._prereq_output)

        # Help tip
        tip = QLabel(
            "Oracle CDC requires:\n"
            "  • Supplemental logging enabled on each tracked table\n"
            "  • EXECUTE ANY PROCEDURE + SELECT ANY TRANSACTION + LOGMINING privs\n"
            "  • Oracle 11g+ with LogMiner installed"
        )
        tip.setStyleSheet("color:#4a5568; font-size:9px;")
        tip.setWordWrap(True)
        lay.addWidget(tip)

        return w

    # ── Configuration tab ─────────────────────────────────────────────────────

    def _build_config_tab(self) -> QWidget:
        w   = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(8)

        # ── Poll interval ──────────────────────────────────────────────────
        poll_row = QHBoxLayout()
        poll_row.addWidget(QLabel("Poll interval (s):"))
        self._poll_spin = QSpinBox()
        self._poll_spin.setRange(1, 300)
        self._poll_spin.setValue(5)
        self._poll_spin.setFixedWidth(70)
        poll_row.addWidget(self._poll_spin)
        poll_row.addStretch()
        lay.addLayout(poll_row)

        # ── Batch size ─────────────────────────────────────────────────────
        batch_row = QHBoxLayout()
        batch_row.addWidget(QLabel("Batch size (rows/poll):"))
        self._batch_spin = QSpinBox()
        self._batch_spin.setRange(100, 100_000)
        self._batch_spin.setValue(1000)
        self._batch_spin.setSingleStep(500)
        self._batch_spin.setFixedWidth(90)
        batch_row.addWidget(self._batch_spin)
        batch_row.addStretch()
        lay.addLayout(batch_row)

        # ── Start SCN ─────────────────────────────────────────────────────
        scn_row = QHBoxLayout()
        scn_row.addWidget(QLabel("Start SCN:"))
        self._scn_edit = QLineEdit()
        self._scn_edit.setPlaceholderText("Leave blank to start from current SCN")
        self._scn_edit.setFixedWidth(160)
        scn_row.addWidget(self._scn_edit)
        scn_row.addStretch()
        lay.addLayout(scn_row)

        # ── Tables in scope ────────────────────────────────────────────────
        lay.addWidget(QLabel("Tables in scope (one per line):"))
        self._cfg_tables_edit = QTextEdit()
        self._cfg_tables_edit.setFont(QFont("Consolas", 10))
        self._cfg_tables_edit.setPlaceholderText(
            "SCHEMA.TABLE_NAME\nSCHEMA.OTHER_TABLE"
        )
        self._cfg_tables_edit.setFixedHeight(120)
        lay.addWidget(self._cfg_tables_edit)

        # ── Apply hint ─────────────────────────────────────────────────────
        hint = QLabel(
            "Changes take effect the next time CDC is started.\n"
            "SCN is auto-detected from the source DB when left blank."
        )
        hint.setStyleSheet("color:#4a5568; font-size:9px;")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        lay.addStretch()

        return w

    # ── Live Metrics tab ──────────────────────────────────────────────────────

    def _build_metrics_tab(self) -> QWidget:
        w   = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        # ── KPI tiles ─────────────────────────────────────────────────────
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(6)

        def _tile(label: str) -> tuple[QLabel, QWidget]:
            tile = QFrame()
            tile.setStyleSheet(
                "QFrame { background:#0d1018; border:1px solid #1e2535; border-radius:8px; }"
            )
            tlay = QVBoxLayout(tile)
            tlay.setContentsMargins(8, 6, 8, 6)
            val = QLabel("—")
            val.setAlignment(Qt.AlignmentFlag.AlignCenter)
            val.setStyleSheet("color:#f97316; font-size:16px; font-weight:bold;")
            lbl = QLabel(label)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            lbl.setStyleSheet("color:#6b7591; font-size:9px;")
            tlay.addWidget(val)
            tlay.addWidget(lbl)
            return val, tile

        self._metric_evps,   tile1 = _tile("Events / sec")
        self._metric_lag,    tile2 = _tile("Lag")
        self._metric_total,  tile3 = _tile("Total Events")
        self._metric_uptime, tile4 = _tile("Uptime")

        kpi_row.addWidget(tile1)
        kpi_row.addWidget(tile2)
        kpi_row.addWidget(tile3)
        kpi_row.addWidget(tile4)
        lay.addLayout(kpi_row)

        # ── Second KPI row: applied DML breakdown + source/target difference ──
        kpi_row2 = QHBoxLayout()
        kpi_row2.setSpacing(6)
        self._metric_ins,  tileI = _tile("Inserted")
        self._metric_upd,  tileU = _tile("Updated")
        self._metric_del,  tileD = _tile("Deleted")
        self._metric_diff, tileF = _tile("Net Δ (ins − del)")
        for tl in (tileI, tileU, tileD, tileF):
            kpi_row2.addWidget(tl)
        lay.addLayout(kpi_row2)

        # ── Complete flow sync status line ────────────────────────────────────
        self._sync_status = QLabel("Sync status: idle")
        self._sync_status.setStyleSheet(
            "color:#8e9ab5; font-size:11px; padding:4px 2px;"
        )
        lay.addWidget(self._sync_status)

        # ── Per-table stats ────────────────────────────────────────────────
        lay.addWidget(QLabel("Per-table event counts:"))
        self._stats_table = QTableWidget(0, 5)
        self._stats_table.setHorizontalHeaderLabels(
            ["Table", "INSERT", "UPDATE", "DELETE", "Last Event"]
        )
        self._stats_table.horizontalHeader().setStretchLastSection(True)
        self._stats_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self._stats_table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection
        )
        self._stats_table.setAlternatingRowColors(True)
        self._stats_table.setStyleSheet("""
            QTableWidget { background:#07090f; color:#8e9ab5; gridline-color:#1e2535; }
            QHeaderView::section { background:#0d1018; color:#6b7591; padding:4px; border:none; }
        """)
        lay.addWidget(self._stats_table)

        # ── Refresh + Reset buttons ───────────────────────────────────────
        btn_row = QHBoxLayout()
        refresh_btn = QPushButton("⟳  Refresh")
        refresh_btn.setFixedWidth(100)
        refresh_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid #1a56db55; "
            "color:#f97316; font-size:10px; border-radius:4px; }"
            "QPushButton:hover { background:#0f2c52; border-color:#f97316; }"
        )
        refresh_btn.setToolTip("Force refresh live metrics display")
        refresh_btn.clicked.connect(self._force_refresh)
        btn_row.addWidget(refresh_btn)
        btn_row.addStretch()
        reset_btn = QPushButton("↺  Reset counters")
        reset_btn.setFixedWidth(140)
        reset_btn.clicked.connect(self._reset_stats)
        btn_row.addWidget(reset_btn)
        lay.addLayout(btn_row)

        return w

    # ── Event Log tab ─────────────────────────────────────────────────────────

    def _build_process_log_tab(self) -> QWidget:
        """Process log showing CDC lifecycle: bulk load progress, phase transitions, errors."""
        w   = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)

        toolbar = QHBoxLayout()
        lbl = QLabel("CDC process log — bulk load, phase transitions, errors")
        lbl.setStyleSheet("color:#6b7591; font-size:10px;")
        clear_btn = QPushButton("Clear")
        clear_btn.setFixedWidth(70)
        clear_btn.clicked.connect(lambda: self._process_log_box.clear())
        toolbar.addWidget(lbl)
        toolbar.addStretch()
        toolbar.addWidget(clear_btn)
        lay.addLayout(toolbar)

        self._process_log_box = QTextEdit()
        self._process_log_box.setReadOnly(True)
        self._process_log_box.setFont(QFont("Consolas", 9))
        self._process_log_box.setStyleSheet(
            "QTextEdit { background:#04050a; color:#c9d1d9; border:1px solid #1e2535; }"
        )
        lay.addWidget(self._process_log_box)

        return w

    def append_process_log(self, message: str) -> None:
        """Append a line to the Process Log tab (called from MainWindow)."""
        if not hasattr(self, '_process_log_box'):
            return
        ts = datetime.now().strftime("%H:%M:%S")
        # Color-code by prefix
        if "ERROR" in message or "error" in message.lower():
            color = "#ff4d6a"
        elif "complete" in message.lower() or "OK" in message:
            color = "#6ebc7a"
        elif "BULK" in message or "Phase" in message:
            color = "#f97316"
        elif "WARN" in message:
            color = "#ffd000"
        else:
            color = "#c9d1d9"

        html = f'<span style="color:#555">{ts}</span>  <span style="color:{color}">{message}</span>'
        self._process_log_box.append(html)

        # Auto-scroll
        from PyQt6.QtGui import QTextCursor
        self._process_log_box.moveCursor(QTextCursor.MoveOperation.End)

    def _build_log_tab(self) -> QWidget:
        w   = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)

        toolbar = QHBoxLayout()
        lbl = QLabel("Live event feed (last 500)")
        lbl.setStyleSheet("color:#6b7591; font-size:10px;")
        clear_btn = QPushButton("⌫  Clear")
        clear_btn.setFixedWidth(80)
        clear_btn.clicked.connect(self._clear_event_log)
        toolbar.addWidget(lbl)
        toolbar.addStretch()
        toolbar.addWidget(clear_btn)
        lay.addLayout(toolbar)

        self._event_log_box = QTextEdit()
        self._event_log_box.setReadOnly(True)
        self._event_log_box.setFont(QFont("Consolas", 9))
        self._event_log_box.setStyleSheet(
            "QTextEdit { background:#04050a; color:#6ebc7a; border:1px solid #1e2535; }"
        )
        lay.addWidget(self._event_log_box)

        return w

    # ── Button handlers ───────────────────────────────────────────────────────

    def _on_start(self):
        self._start_time = time.time()
        self._total_events = 0
        self._set_state("running")
        self.start_cdc_requested.emit()
        msg = (
            f"▶ CDC pipeline starting…  "
            f"poll={self._poll_spin.value()}s  "
            f"batch={self._batch_spin.value():,}"
        )
        self._append_event_log(msg)
        self.append_process_log(msg)
        # Switch to Process Log automatically so user sees progress
        self._tabs.setCurrentIndex(3)

    def _on_stop(self):
        self.stop_cdc_requested.emit()
        self._set_state("stopped")
        self.append_process_log("■ CDC pipeline stopped by user.")

    def _on_pause(self):
        self._paused = not self._paused
        if self._paused:
            self._pause_btn.setText("▶  Resume")
        else:
            self._pause_btn.setText("⏸  Pause")
        self.pause_cdc_requested.emit()

    # ── Prerequisites handlers ────────────────────────────────────────────────

    def _on_check_prereqs(self):
        if self._src_node is None:
            self._prereq_output.setPlainText(
                "⚠ No source database connected.\n"
                "Set up a migration canvas with a source node first."
            )
            return

        src_type = getattr(self._src_node, "db_type", "").lower()
        if src_type != "oracle":
            self._prereq_output.setPlainText(
                f"ℹ Prerequisite checker currently supports Oracle sources only.\n"
                f"Source type: {src_type.upper()}\n\n"
                f"For MySQL CDC, ensure:\n"
                f"  • binlog_format = ROW  (set in my.cnf)\n"
                f"  • REPLICATION SLAVE privilege granted to the CDC user\n"
                f"  • REPLICATION CLIENT privilege granted to the CDC user"
            )
            return

        self._check_btn.setEnabled(False)
        self._check_btn.setText("🔍  Checking…")
        self._prereq_output.clear()
        self._prereq_status.setText("Running prerequisite checks…")

        cfg    = getattr(self._src_node, "config", {})
        schema = self._schema
        tables = [t.split(".")[-1] for t in self._tables]

        if self._checker and self._checker.isRunning():
            self._checker.terminate()

        self._checker = _PrereqCheckerThread(cfg, schema, tables)
        self._checker.result.connect(self._on_prereq_result)
        self._checker.start()

    @pyqtSlot(list, bool)
    def _on_prereq_result(self, items: list, all_ok: bool):
        self._check_btn.setEnabled(True)
        self._check_btn.setText("🔍  Check Prerequisites")

        lines = []
        need_fix = False
        for status, msg in items:
            color = {"✓": "#6ebc7a", "✗": "#e06c75", "⚠": "#e5c07b", "…": "#8e9ab5"}.get(
                status, "#8e9ab5"
            )
            lines.append(
                f'<span style="color:{color};">{status}&nbsp;&nbsp;{msg}</span>'
            )
            if status == "✗":
                need_fix = True

        self._prereq_output.setHtml("<br>".join(lines))

        if all_ok:
            self._prereq_status.setText("✅ All checks passed — CDC is ready to start.")
            self._prereq_status.setStyleSheet("color:#6ebc7a; font-size:10px; font-weight:bold;")
        else:
            self._prereq_status.setText(
                "⚠ Some checks failed.  Fix the issues above, then click "
                "⚡ Enable Supplemental Logging if tables are missing it."
            )
            self._prereq_status.setStyleSheet("color:#e5c07b; font-size:10px;")

        self._fix_btn.setEnabled(need_fix)

    def _on_fix_prereqs(self):
        """Emit signal to main_window to run ALTER TABLE statements."""
        tables = self._tables or self._cfg_tables_edit.toPlainText().splitlines()
        tables = [t.strip() for t in tables if t.strip()]
        if tables:
            self.prereqs_fix_requested.emit(tables)
            self._append_event_log(
                f"⚡ Requested supplemental logging on {len(tables)} table(s)."
            )

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _set_state(self, state: str) -> None:
        self._state = state
        colors = {
            "stopped": ("#555555", "#888888", "STOPPED"),
            "running": ("#f97316", "#f97316", "RUNNING"),
            "paused" : ("#e5c07b", "#e5c07b", "PAUSED"),
            "error"  : ("#e06c75", "#e06c75", "ERROR"),
        }
        dot_color, txt_color, label = colors.get(state, colors["stopped"])
        self._status_dot.setStyleSheet(f"color:{dot_color}; font-size:16px;")
        self._status_text.setStyleSheet(
            f"color:{txt_color}; font-weight:bold; font-size:11px;"
        )
        self._status_text.setText(label)

        is_running = state in ("running", "paused")
        self._start_btn.setEnabled(not is_running)
        self._stop_btn.setEnabled(is_running)
        self._pause_btn.setEnabled(is_running)

    def _refresh_table_stats_view(self):
        self._stats_table.setRowCount(0)
        for tbl, stats in sorted(self._table_stats.items()):
            row = self._stats_table.rowCount()
            self._stats_table.insertRow(row)
            self._stats_table.setItem(row, 0, QTableWidgetItem(tbl))
            self._stats_table.setItem(row, 1, QTableWidgetItem(str(stats["INSERT"])))
            self._stats_table.setItem(row, 2, QTableWidgetItem(str(stats["UPDATE"])))
            self._stats_table.setItem(row, 3, QTableWidgetItem(str(stats["DELETE"])))
            self._stats_table.setItem(row, 4, QTableWidgetItem(stats["last_event"]))

            # Colour-code non-zero counts
            for col_idx in range(1, 4):
                item = self._stats_table.item(row, col_idx)
                val  = int(item.text())
                if val > 0:
                    item.setForeground(
                        __import__("PyQt6.QtGui", fromlist=["QColor"]).QColor("#f97316")
                    )

    def _force_refresh(self):
        """Force refresh the live metrics display."""
        from datetime import datetime
        self._append_event_log(f"⟳ Manual refresh at {datetime.now():%H:%M:%S}")
        # Re-render current stats
        self._metric_evps.setText(f"{getattr(self, '_last_evps', 0):.1f}")
        self._metric_lag.setText(f"{getattr(self, '_last_lag', 0)} ms")
        self._metric_total.setText(f"{self._total_events:,}")
        # Update uptime
        if hasattr(self, '_start_time') and self._start_time:
            import time
            elapsed = time.time() - self._start_time
            m, s = divmod(int(elapsed), 60)
            h, m = divmod(m, 60)
            self._metric_uptime.setText(f"{h}h {m}m {s}s")

    def _reset_stats(self):
        self._table_stats.clear()
        self._total_events = 0
        self._stats_table.setRowCount(0)
        self._metric_total.setText("0")
        self._append_event_log("↺ Counters reset.")

    def _append_event_log(self, line: str):
        self._event_log.append(line)
        self._event_log_box.append(line)
        # Auto-scroll
        sb = self._event_log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _clear_event_log(self):
        self._event_log.clear()
        self._event_log_box.clear()

    # ── Config accessors (called by MainWindow when building CDCWorker) ────────

    def get_poll_interval(self) -> float:
        return float(self._poll_spin.value())

    def get_batch_size(self) -> int:
        return self._batch_spin.value()

    def get_start_scn(self) -> int | None:
        txt = self._scn_edit.text().strip()
        if txt.isdigit():
            return int(txt)
        return None

    def get_tables(self) -> list[str]:
        """Return table list from config tab (overrides object-browser selection if edited)."""
        lines = self._cfg_tables_edit.toPlainText().splitlines()
        return [l.strip() for l in lines if l.strip()]
