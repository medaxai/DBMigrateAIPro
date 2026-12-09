"""
Monitoring Panel — Logs, Errors, Metrics & Diagnostics.

Sections:
  1. Live Metrics (throughput, lag, DML counters)
  2. Process Log (filterable, scrollable)
  3. Error Details (expandable)
  4. Validation Results
  5. System Resources
"""
from __future__ import annotations

import time

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QFont, QTextCursor
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QFrame, QTextEdit, QTabWidget,
    QTableWidget, QTableWidgetItem, QComboBox,
)

_S = "QGroupBox {{ background:#0a0e17; border:1px solid {bc}; border-radius:8px; margin-top:12px; padding-top:20px; }} QGroupBox::title {{ color:{tc}; font-size:14px; font-weight:bold; subcontrol-origin:margin; left:12px; padding:0 6px; }}"
_BTN_SMALL = "QPushButton { background:#1a1a2e; border:1px solid #30363d; color:#58a6ff; font-size:12px; border-radius:6px; padding:6px 12px; } QPushButton:hover { background:#252540; border-color:#58a6ff; }"


class MonitoringPanel(QWidget):
    """Floating monitoring dashboard with live metrics."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._errors: list[str] = []
        self._start_time: float | None = None
        self._total_events = 0
        self._total_errors = 0
        self._inserts = 0
        self._updates = 0
        self._deletes = 0
        self._ddl = 0
        self._build_ui()

        self._tick = QTimer(self)
        self._tick.timeout.connect(self._on_tick)
        self._tick.start(1000)

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        # Title bar
        title_bar = QWidget()
        title_bar.setStyleSheet("background:#080b11; border-bottom:1px solid #1e2535;")
        tl = QHBoxLayout(title_bar)
        tl.setContentsMargins(16, 10, 16, 10)
        title = QLabel("Monitoring Dashboard")
        title.setStyleSheet("color:#58a6ff; font-size:20px; font-weight:bold;")
        tl.addWidget(title)
        tl.addStretch()
        self._status_badge = QLabel("IDLE")
        self._status_badge.setStyleSheet("color:#6b7591; font-size:14px; font-weight:bold; background:#0d1018; border:1px solid #1e2535; border-radius:6px; padding:4px 12px;")
        tl.addWidget(self._status_badge)
        root.addWidget(title_bar)

        self._tabs = QTabWidget()
        self._tabs.setStyleSheet(
            "QTabBar::tab { padding:8px 16px; font-size:13px; font-weight:bold; color:#6b7591; background:#0d1018; border:1px solid #1e2535; border-bottom:none; border-top-left-radius:6px; border-top-right-radius:6px; margin-right:2px; }"
            "QTabBar::tab:selected { color:#f97316; background:#0a0e17; border-bottom:2px solid #f97316; }"
            "QTabBar::tab:hover { color:#c9d1d9; background:#161b22; }"
            "QTabWidget::pane { border:1px solid #1e2535; background:#0d1018; }"
        )
        self._tabs.addTab(self._build_metrics_tab(), "Live Metrics")
        self._tabs.addTab(self._build_log_tab(), "Process Log")
        self._tabs.addTab(self._build_errors_tab(), "Error Details")
        self._tabs.addTab(self._build_validation_tab(), "Validation")
        self._tabs.addTab(self._build_resources_tab(), "System Resources")
        root.addWidget(self._tabs)

    def _build_metrics_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(12)
        lay.setContentsMargins(16, 16, 16, 16)
        kpi = QHBoxLayout(); kpi.setSpacing(10)
        self.m_throughput = self._big_metric("--", "Throughput (rows/s)", "#f97316", kpi)
        self.m_lag = self._big_metric("--", "CDC Lag", "#e3b341", kpi)
        self.m_total = self._big_metric("0", "Total Events", "#8b949e", kpi)
        self.m_errors = self._big_metric("0", "Errors", "#f85149", kpi)
        lay.addLayout(kpi)
        dml = QHBoxLayout(); dml.setSpacing(10)
        self.m_inserts = self._big_metric("0", "INSERT", "#3fb950", dml)
        self.m_updates = self._big_metric("0", "UPDATE", "#e3b341", dml)
        self.m_deletes = self._big_metric("0", "DELETE", "#f85149", dml)
        self.m_ddl = self._big_metric("0", "DDL", "#8b949e", dml)
        lay.addLayout(dml)
        self.m_uptime = QLabel("Uptime: --")
        self.m_uptime.setStyleSheet("color:#4a5568; font-size:13px; padding:6px;")
        self.m_uptime.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.m_uptime)
        lay.addStretch()
        return w

    def _build_log_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(6); lay.setContentsMargins(12, 12, 12, 12)
        fbar = QHBoxLayout()
        fbar.addWidget(QLabel("Level:"))
        self._log_filter = QComboBox()
        self._log_filter.addItems(["ALL", "INFO", "WARNING", "ERROR"])
        self._log_filter.setFixedWidth(120)
        fbar.addWidget(self._log_filter); fbar.addStretch()
        clear_btn = QPushButton("Clear Log"); clear_btn.setStyleSheet(_BTN_SMALL)
        clear_btn.clicked.connect(lambda: self._log_view.clear())
        fbar.addWidget(clear_btn)
        lay.addLayout(fbar)
        self._log_view = QTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setFont(QFont("Consolas", 11))
        self._log_view.setStyleSheet("QTextEdit { background:#04050a; color:#6ebc7a; border:1px solid #1e2535; border-radius:6px; padding:8px; }")
        lay.addWidget(self._log_view)
        return w

    def _build_errors_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(6); lay.setContentsMargins(12, 12, 12, 12)
        self._error_table = QTableWidget(0, 5)
        self._error_table.setHorizontalHeaderLabels(["Time", "Table", "Operation", "Error", "Details"])
        self._error_table.horizontalHeader().setStretchLastSection(True)
        self._error_table.setAlternatingRowColors(True)
        self._error_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._error_table.setStyleSheet(
            "QTableWidget { background:#07090f; color:#e06c75; gridline-color:#1e2535; font-size:12px; }"
            "QHeaderView::section { background:#0d1018; color:#6b7591; padding:6px; border:none; font-size:12px; }"
        )
        self._error_table.cellClicked.connect(self._on_error_row_clicked)
        lay.addWidget(self._error_table)
        self._error_detail = QTextEdit()
        self._error_detail.setReadOnly(True)
        self._error_detail.setFont(QFont("Consolas", 11))
        self._error_detail.setFixedHeight(150)
        self._error_detail.setPlaceholderText("Click an error row to see full details here...")
        self._error_detail.setStyleSheet("QTextEdit { background:#0d0508; color:#f85149; border:1px solid #3d1418; border-radius:6px; padding:8px; }")
        lay.addWidget(self._error_detail)
        return w

    def _on_error_row_clicked(self, row, _col):
        if 0 <= row < len(self._errors):
            self._error_detail.setPlainText(self._errors[row])

    def _build_validation_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(6); lay.setContentsMargins(12, 12, 12, 12)
        self._val_table = QTableWidget(0, 5)
        self._val_table.setHorizontalHeaderLabels(["Table", "Source Rows", "Target Rows", "Diff", "Status"])
        self._val_table.horizontalHeader().setStretchLastSection(True)
        self._val_table.setAlternatingRowColors(True)
        self._val_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._val_table.setStyleSheet(
            "QTableWidget { background:#07090f; color:#8e9ab5; gridline-color:#1e2535; font-size:12px; }"
            "QHeaderView::section { background:#0d1018; color:#6b7591; padding:6px; border:none; font-size:12px; }"
        )
        lay.addWidget(self._val_table)
        self._val_summary = QLabel("No validation results yet.")
        self._val_summary.setStyleSheet("color:#6b7591; font-size:13px; padding:10px;")
        self._val_summary.setWordWrap(True)
        self._val_summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._val_summary)
        return w

    def _build_resources_tab(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(12); lay.setContentsMargins(16, 16, 16, 16)
        res = QHBoxLayout(); res.setSpacing(10)
        self.r_cpu = self._big_metric("--", "CPU %", "#f97316", res)
        self.r_mem = self._big_metric("--", "Memory %", "#e3b341", res)
        self.r_net = self._big_metric("--", "Network MB/s", "#3fb950", res)
        self.r_disk = self._big_metric("--", "Disk I/O", "#d2a8ff", res)
        lay.addLayout(res)
        g = QGroupBox("CONNECTION STATUS")
        g.setStyleSheet(_S.format(bc="#1e2535", tc="#8b949e"))
        gl = QVBoxLayout(g)
        self.r_src_conn = QLabel("Source: Not connected")
        self.r_src_conn.setStyleSheet("color:#6b7591; font-size:13px; padding:4px;")
        gl.addWidget(self.r_src_conn)
        self.r_tgt_conn = QLabel("Target: Not connected")
        self.r_tgt_conn.setStyleSheet("color:#6b7591; font-size:13px; padding:4px;")
        gl.addWidget(self.r_tgt_conn)
        self.r_cdc_conn = QLabel("CDC: Not running")
        self.r_cdc_conn.setStyleSheet("color:#6b7591; font-size:13px; padding:4px;")
        gl.addWidget(self.r_cdc_conn)
        lay.addWidget(g)
        lay.addStretch()
        return w

    def _big_metric(self, value, label, color, parent):
        frame = QFrame()
        frame.setStyleSheet("QFrame { background:#080e1a; border:1px solid #1e2535; border-radius:8px; }")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(10, 8, 10, 8)
        val = QLabel(value)
        val.setStyleSheet(f"color:{color}; font-size:22px; font-weight:bold;")
        val.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl = QLabel(label)
        lbl.setStyleSheet("color:#4a5568; font-size:11px; font-weight:600;")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        fl.addWidget(val); fl.addWidget(lbl)
        parent.addWidget(frame)
        return val

    def _on_tick(self):
        if self._start_time is not None:
            elapsed = int(time.time() - self._start_time)
            h, rem = divmod(elapsed, 3600)
            m, s = divmod(rem, 60)
            self.m_uptime.setText(f"Uptime: {h:02d}:{m:02d}:{s:02d}")
        try:
            import psutil
            self.r_cpu.setText(f"{psutil.cpu_percent():.0f}%")
            self.r_mem.setText(f"{psutil.virtual_memory().percent:.0f}%")
        except Exception:
            pass

    # ── Public API ──────────────────────────────────
    def set_log_content(self, html):
        self._log_view.setHtml(html)

    def append_log(self, line):
        self._log_view.append(line)
        sb = self._log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def set_status(self, text, color="#6b7591"):
        self._status_badge.setText(text)
        self._status_badge.setStyleSheet(
            f"color:{color}; font-size:14px; font-weight:bold; "
            f"background:#0d1018; border:1px solid {color}44; "
            f"border-radius:6px; padding:4px 12px;"
        )

    def start_session(self):
        self._start_time = time.time()
        self._total_events = 0; self._total_errors = 0
        self._inserts = self._updates = self._deletes = self._ddl = 0
        self.set_status("RUNNING", "#3fb950")

    def stop_session(self):
        self._start_time = None
        self.set_status("STOPPED", "#f85149")

    def update_cdc_status(self, events_per_sec, lag_ms, table):
        self.m_throughput.setText(f"{events_per_sec:.1f}")
        self.m_lag.setText(f"{lag_ms} ms" if lag_ms < 1000 else f"{lag_ms/1000:.1f} s")

    def set_connections(self, source="", target="", cdc=""):
        if source: self.r_src_conn.setText(f"Source: {source}"); self.r_src_conn.setStyleSheet("color:#3fb950; font-size:13px; padding:4px;")
        if target: self.r_tgt_conn.setText(f"Target: {target}"); self.r_tgt_conn.setStyleSheet("color:#3fb950; font-size:13px; padding:4px;")
        if cdc: self.r_cdc_conn.setText(f"CDC: {cdc}"); self.r_cdc_conn.setStyleSheet("color:#e3b341; font-size:13px; padding:4px;")

    def add_error(self, time_str, table, operation, error, details=""):
        row = self._error_table.rowCount()
        self._error_table.insertRow(row)
        for col, val in enumerate([time_str, table, operation, error, details[:80]]):
            self._error_table.setItem(row, col, QTableWidgetItem(val))
        self._errors.append(details or error)

    def update_migration_progress(self, rows_migrated, rows_per_sec):
        self.m_throughput.setText(f"{rows_per_sec:.0f}")
        self._total_events = rows_migrated
        self.m_total.setText(f"{rows_migrated:,}")
