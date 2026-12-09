"""
MigrationPanel — compact per-table status strip.

One row per table, fits below the canvas:

  ● EMPLOYEES        ████████████░░  1.2M / 5.0M   87K/s   0:14   RUNNING
  ● DEPARTMENTS      ████████████    42 / 42         —      0:01   DONE
  ● TRANSACTIONS     ░░░░░░░░░░░░    —               —      —      QUEUED
  ● SALARY_HISTORY   ░░░░░░░░░░░░    ⚠ ORA-12345: …         —      FAILED  [detail]

Click any FAILED row to see the full error detail.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QCursor
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout,
    QLabel, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QTextEdit,
    QVBoxLayout, QWidget,
)

# ── Merkle verification palette ────────────────────────────────────────────────
_MERKLE_MATCH    = "#2dba6e"   # green  — partition matched
_MERKLE_MISMATCH = "#e05c6a"   # red    — partition mismatch
_MERKLE_PENDING  = "#1a2535"   # dark   — not yet verified
_MERKLE_ACTIVE   = "#9d6fff"   # purple — currently verifying

_MERKLE_STRIP_H = 26   # header strip height (same as migration strip)
_MERKLE_ROW_H   = 34   # px per Merkle table row (slightly taller for grid)


# ── Error classifier ───────────────────────────────────────────────────────────
_ERROR_CLASSES: list[tuple[str, str, str]] = [
    # (regex pattern, short label, user-friendly explanation)
    (r"expecting value|json|parse error|invalid.*json|decode",
     "JSON / Parse Error",
     "The database returned an empty or malformed response. "
     "This often means an empty result set, a NULL row, or an encoding mismatch "
     "between source and target."),

    (r"connection refused|could not connect|unreachable|network.*error|timed out|timeout",
     "Connection / Network Error",
     "The database server could not be reached. Check the hostname, port, "
     "firewall rules, VPN/network path, and that the server is running."),

    (r"password|authenti|login failed|access denied|invalid credentials|wrong password",
     "Authentication Error",
     "Credentials were rejected. Verify the username and password and that "
     "the user account has LOGIN permission on the target database."),

    (r"permission|privilege|not permitted|unauthorized|insufficient|cannot insert|read-only",
     "Privilege / Permission Error",
     "The database user lacks required privileges. Grant SELECT on the source "
     "schema and INSERT / COPY on the target table."),

    (r"does not exist|no such table|unknown table|relation .* does not exist|column .* does not exist",
     "Schema Mismatch",
     "A table or column was not found. Make sure DDL was applied to the target "
     "before migrating data, and that schema/table names are spelled correctly."),

    (r"duplicate key|unique.*constraint|violates.*constraint|integrity",
     "Constraint Violation",
     "A row violated a unique or foreign-key constraint on the target. "
     "Check for duplicate primary keys or enable 'truncate target before copy'."),

    (r"out of memory|memory error|memoryerror",
     "Out of Memory",
     "The migration process ran out of memory. Reduce the batch size in "
     "Migration Settings or increase available RAM."),

    (r"disk full|no space|enospc|storage",
     "Disk / Storage Full",
     "The target disk is full. Free up space on the target server or "
     "point the tablespace to a larger volume."),

    (r"ora-\d+|cx_oracle|oracledb",
     "Oracle Database Error",
     "Oracle returned a native error. Look up the ORA- code in Oracle docs "
     "for the specific cause and fix."),

    (r"psycopg|pgerror|postgresql|pg.*error",
     "PostgreSQL Error",
     "PostgreSQL returned a database error. Check data-type compatibility, "
     "column lengths, and target table constraints."),

    (r"ssl|certificate|tls|handshake",
     "SSL / TLS Error",
     "A secure connection could not be established. Verify SSL certificates, "
     "TLS versions, and that the server accepts encrypted connections."),

    (r"data type|type mismatch|cannot cast|unsupported type|overflow",
     "Data Type Error",
     "A value from the source could not be converted to the target column type. "
     "Check the type-mapping rules in Migration Settings."),
]

_BTN_CSS = (
    "QPushButton { background:#121e30; border:1px solid #2c3c58; "
    "color:#dce6f8; font-size:11px; font-weight:700; "
    "border-radius:4px; padding:5px 18px; }"
    "QPushButton:hover { background:#1a2d48; color:#ffffff; border-color:#f97316; }"
)
_BTN_RETRY_CSS = (
    "QPushButton { background:#0e2c18; border:1px solid #1a5c30; "
    "color:#3fdb8b; font-size:11px; font-weight:700; "
    "border-radius:4px; padding:5px 18px; }"
    "QPushButton:hover { background:#1a4028; color:#ffffff; border-color:#3fdb8b; }"
)


def _classify_error(error: str) -> tuple[str, str]:
    """Return (label, explanation) for an error string."""
    low = error.lower()
    for pattern, label, hint in _ERROR_CLASSES:
        if re.search(pattern, low):
            return label, hint
    return (
        "Unexpected Error",
        "An unexpected error occurred. Copy the full error text and check "
        "the application log (Help → Diagnostics) for the complete traceback.",
    )

# ── Status palette ─────────────────────────────────────────────────────────────
_DOT = {
    "QUEUED":  "#2c3547",
    "RUNNING": "#f97316",
    "DONE":    "#2dba6e",
    "FAILED":  "#e05c6a",
}
_TEXT = {
    "QUEUED":  "#4a5568",
    "RUNNING": "#dce6f8",
    "DONE":    "#2dba6e",
    "FAILED":  "#e05c6a",
}

_ROW_H   = 30    # px per table row
_STRIP_H = 26    # title bar height

#: Tallest the panel will make itself, however many tables are in the run.
#: Height used to be _STRIP_H + len(tables) * _ROW_H with no ceiling, which on
#: a 638-table schema asks for roughly 19,000px. The window cannot show that,
#: and a *fixed* height cannot be scrolled either, so every row past the
#: window edge — including the failures — was unreachable. Past this the
#: scroll area takes over.
_MAX_PANEL_H = 560


# ── Data model ─────────────────────────────────────────────────────────────────
@dataclass
class _Row:
    name:        str
    rows_done:   int   = 0
    rows_total:  int   = 0
    speed_rps:   float = 0.0
    elapsed_sec: float = 0.0
    status:      str   = "QUEUED"
    error_msg:   str   = ""
    start_time:  float = field(default_factory=time.time)

    # Widget refs (set once in _build_row)
    w_dot:   QLabel       = field(default=None, repr=False)
    w_name:  QLabel       = field(default=None, repr=False)
    w_bar:   QProgressBar = field(default=None, repr=False)
    w_rows:  QLabel       = field(default=None, repr=False)
    w_speed: QLabel       = field(default=None, repr=False)
    w_time:  QLabel       = field(default=None, repr=False)
    w_badge: QLabel       = field(default=None, repr=False)
    w_err:   QLabel       = field(default=None, repr=False)  # [detail] link


# ── Merkle row data model ──────────────────────────────────────────────────────
@dataclass
class _MerkleRow:
    name:              str
    partitions_done:   int   = 0
    partitions_total:  int   = 0
    matched:           int   = 0   # partitions that matched
    mismatched:        int   = 0   # partitions that diverged
    status:            str   = "PENDING"   # PENDING / VERIFYING / MATCH / MISMATCH
    elapsed_sec:       float = 0.0
    start_time:        float = field(default_factory=time.time)

    # Widget refs
    w_name:   QLabel       = field(default=None, repr=False)
    w_bar:    QProgressBar = field(default=None, repr=False)
    w_counts: QLabel       = field(default=None, repr=False)
    w_badge:  QLabel       = field(default=None, repr=False)
    w_time:   QLabel       = field(default=None, repr=False)


# ── Error detail popup ─────────────────────────────────────────────────────────
class _ErrorDialog(QDialog):
    """
    Structured error detail dialog.

    Shows:
      • Red header with table name
      • Amber error-type badge (classified from the raw message)
      • Scrollable monospaced raw error box
      • "What this means" explainer panel
      • Buttons: Copy Error | Retry Table (optional) | Close
    """

    def __init__(
        self,
        table:    str,
        error:    str,
        retry_cb: Optional[Callable[[], None]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self._error = error
        self.setWindowTitle(f"Error — {table}")
        self.setMinimumSize(600, 420)
        self.setStyleSheet(
            "background:#08111d; color:#dce6f8; "
            "font-size:12px; font-family:'Segoe UI',sans-serif;"
        )

        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.setContentsMargins(16, 14, 16, 14)

        # ── Header ──────────────────────────────────────────────────────────
        hdr = QLabel(f"  ✕  Table migration failed:  <b>{table}</b>")
        hdr.setStyleSheet(
            "color:#e05c6a; font-size:13px; font-weight:700; "
            "background:#1a0a0d; border:1px solid #5a1a22; "
            "border-radius:5px; padding:6px 10px;"
        )
        lay.addWidget(hdr)

        # ── Error-type badge ─────────────────────────────────────────────────
        err_type, err_hint = _classify_error(error)
        badge_row = QHBoxLayout()
        badge_row.setContentsMargins(0, 0, 0, 0)
        type_lbl = QLabel(f"  ⚠  {err_type}")
        type_lbl.setStyleSheet(
            "color:#ffb547; font-size:11px; font-weight:700; "
            "background:#1c1200; border:1px solid #4a3000; "
            "border-radius:4px; padding:3px 10px;"
        )
        badge_row.addWidget(type_lbl)
        badge_row.addStretch()
        lay.addLayout(badge_row)

        # ── Section label ────────────────────────────────────────────────────
        detail_cap = QLabel("ERROR DETAIL")
        detail_cap.setStyleSheet(
            "color:#2c3c58; font-size:9px; font-weight:700; letter-spacing:0.10em;"
        )
        lay.addWidget(detail_cap)

        # ── Raw error (scrollable, monospaced) ───────────────────────────────
        self._txt = QTextEdit()
        self._txt.setReadOnly(True)
        self._txt.setPlainText(error)
        self._txt.setStyleSheet(
            "background:#0a0f1c; border:1px solid #1e2535; "
            "color:#f0c0c0; font-size:11px; font-family:'Consolas',monospace; "
            "border-radius:4px; padding:8px;"
        )
        self._txt.setMinimumHeight(90)
        self._txt.setMaximumHeight(160)
        lay.addWidget(self._txt)

        # ── "What this means" explainer ──────────────────────────────────────
        hint_box = QFrame()
        hint_box.setStyleSheet(
            "QFrame { background:#090f1c; border:1px solid #0e1e38; "
            "border-radius:4px; }"
        )
        hint_inner = QVBoxLayout(hint_box)
        hint_inner.setContentsMargins(12, 8, 12, 8)
        hint_inner.setSpacing(4)

        what_cap = QLabel("WHAT THIS MEANS")
        what_cap.setStyleSheet(
            "color:#2a4a70; font-size:9px; font-weight:700; letter-spacing:0.10em;"
        )
        hint_inner.addWidget(what_cap)

        hint_lbl = QLabel(err_hint)
        hint_lbl.setWordWrap(True)
        hint_lbl.setStyleSheet("color:#6888a8; font-size:11px; line-height:1.4;")
        hint_inner.addWidget(hint_lbl)
        lay.addWidget(hint_box)

        # ── Buttons ──────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        copy_btn = QPushButton("📋  Copy Error")
        copy_btn.setStyleSheet(_BTN_CSS)
        copy_btn.setToolTip("Copy the full error text to the clipboard")
        copy_btn.clicked.connect(self._copy_error)
        btn_row.addWidget(copy_btn)

        btn_row.addStretch()

        if retry_cb is not None:
            retry_btn = QPushButton("↺  Retry Table")
            retry_btn.setStyleSheet(_BTN_RETRY_CSS)
            retry_btn.setToolTip("Re-run the migration for this table only")
            retry_btn.clicked.connect(lambda: (retry_cb(), self.accept()))
            btn_row.addWidget(retry_btn)

        close_btn = QPushButton("Close")
        close_btn.setStyleSheet(_BTN_CSS)
        close_btn.clicked.connect(self.close)
        btn_row.addWidget(close_btn)

        lay.addLayout(btn_row)

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _copy_error(self) -> None:
        QApplication.clipboard().setText(self._error)


# ── Failed-tables batch-retry dialog ──────────────────────────────────────────
class _FailedTablesDialog(QDialog):
    """
    Shows ALL failed tables after a migration run.

    The user can:
      • See every failed table with its error category
      • Check / uncheck individual tables
      • Click "Retry All Failed"  — queues every failed table
      • Click "Retry Selected"    — queues only checked tables
      • Click "Close"             — dismisses without action

    The dialog does NOT emit signals itself; MigrationPanel connects to
    its ``accepted_tables`` attribute after exec_() returns Accepted.
    """

    _DIALOG_CSS = (
        "background:#08111d; color:#dce6f8; "
        "font-size:12px; font-family:'Segoe UI',sans-serif;"
    )
    _ROW_CSS = (
        "QFrame { background:#0b1420; border:1px solid #1a2535; border-radius:5px; }"
        "QFrame:hover { background:#0e1a2e; }"
    )
    _CHK_CSS = (
        "QCheckBox { color:#c8d8f0; font-size:12px; font-weight:600; spacing:8px; }"
        "QCheckBox::indicator { width:16px; height:16px; border-radius:3px; "
        "  border:1px solid #2a4060; background:#0a1020; }"
        "QCheckBox::indicator:checked { background:#4f46e5; border-color:#6366f1; }"
    )
    _BTN_PRIMARY = (
        "QPushButton { background:#4f46e5; color:#fff; border:none; "
        "border-radius:5px; padding:7px 18px; font-weight:700; font-size:12px; }"
        "QPushButton:hover { background:#6366f1; }"
        "QPushButton:disabled { background:#1e2535; color:#3a4560; }"
    )
    _BTN_SECONDARY = (
        "QPushButton { background:#1a2535; color:#8899bb; border:1px solid #2a3a55; "
        "border-radius:5px; padding:7px 18px; font-size:12px; }"
        "QPushButton:hover { background:#212f44; color:#c8d8f0; }"
    )

    def __init__(self, failed_rows: list["_Row"], parent=None):
        super().__init__(parent)
        self.accepted_tables: list[str] = []   # populated when user confirms
        self._failed_rows = failed_rows
        self._checkboxes: list[QCheckBox] = []

        self.setWindowTitle("Re-Migrate Failed Tables")
        self.setMinimumSize(680, 480)
        self.setStyleSheet(self._DIALOG_CSS)

        lay = QVBoxLayout(self)
        lay.setSpacing(12)
        lay.setContentsMargins(18, 16, 18, 16)

        # ── Header ────────────────────────────────────────────────────────────
        hdr = QLabel(f"  ↺  {len(failed_rows)} table(s) failed — choose which to re-migrate")
        hdr.setStyleSheet(
            "color:#e8922a; font-size:13px; font-weight:700; "
            "background:#1a1000; border:1px solid #5a3a00; "
            "border-radius:5px; padding:7px 12px;"
        )
        lay.addWidget(hdr)

        # ── Select All / Deselect All ──────────────────────────────────────────
        sel_row = QHBoxLayout()
        sel_row.setSpacing(8)
        sel_all_btn = QPushButton("☑  Select All")
        sel_all_btn.setStyleSheet(self._BTN_SECONDARY)
        sel_all_btn.clicked.connect(self._select_all)
        sel_none_btn = QPushButton("☐  Deselect All")
        sel_none_btn.setStyleSheet(self._BTN_SECONDARY)
        sel_none_btn.clicked.connect(self._deselect_all)
        sel_row.addWidget(sel_all_btn)
        sel_row.addWidget(sel_none_btn)
        sel_row.addStretch()
        lay.addLayout(sel_row)

        # ── Scrollable table list ──────────────────────────────────────────────
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(
            "QScrollArea { border:1px solid #1a2535; border-radius:5px; background:#060c18; }"
        )
        inner = QWidget()
        inner.setStyleSheet("background:#060c18;")
        inner_lay = QVBoxLayout(inner)
        inner_lay.setContentsMargins(10, 10, 10, 10)
        inner_lay.setSpacing(6)

        for row in failed_rows:
            err_type, _ = _classify_error(row.error_msg)
            short_err   = (row.error_msg[:90] + "…") if len(row.error_msg) > 90 else row.error_msg

            frame = QFrame()
            frame.setStyleSheet(self._ROW_CSS)
            f_lay = QVBoxLayout(frame)
            f_lay.setContentsMargins(12, 8, 12, 8)
            f_lay.setSpacing(3)

            # Checkbox + table name
            chk = QCheckBox(row.name)
            chk.setChecked(True)   # default: all selected
            chk.setStyleSheet(self._CHK_CSS)
            chk.stateChanged.connect(self._refresh_buttons)
            self._checkboxes.append(chk)
            f_lay.addWidget(chk)

            # Error type badge + short error
            badge_row = QHBoxLayout()
            badge_row.setContentsMargins(20, 0, 0, 0)
            badge_row.setSpacing(8)
            type_lbl = QLabel(f"⚠ {err_type}")
            type_lbl.setStyleSheet(
                "color:#ffb547; font-size:10px; font-weight:700; "
                "background:#1c1200; border:1px solid #4a3000; "
                "border-radius:3px; padding:2px 8px;"
            )
            badge_row.addWidget(type_lbl)
            err_lbl = QLabel(short_err)
            err_lbl.setStyleSheet("color:#5a6a88; font-size:10px;")
            err_lbl.setWordWrap(True)
            badge_row.addWidget(err_lbl, 1)
            f_lay.addLayout(badge_row)

            inner_lay.addWidget(frame)

        inner_lay.addStretch()
        scroll.setWidget(inner)
        lay.addWidget(scroll, 1)

        # ── Divider ────────────────────────────────────────────────────────────
        div = QFrame()
        div.setFrameShape(QFrame.Shape.HLine)
        div.setStyleSheet("border:none; border-top:1px solid #1a2535;")
        lay.addWidget(div)

        # ── Button row ─────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self._retry_all_btn = QPushButton(f"↺  Retry All Failed  ({len(failed_rows)})")
        self._retry_all_btn.setStyleSheet(self._BTN_PRIMARY)
        self._retry_all_btn.setToolTip("Re-run migration for every failed table")
        self._retry_all_btn.clicked.connect(self._retry_all)
        btn_row.addWidget(self._retry_all_btn)

        self._retry_sel_btn = QPushButton("↺  Retry Selected  (0)")
        self._retry_sel_btn.setStyleSheet(self._BTN_PRIMARY)
        self._retry_sel_btn.setToolTip("Re-run migration for checked tables only")
        self._retry_sel_btn.clicked.connect(self._retry_selected)
        btn_row.addWidget(self._retry_sel_btn)

        btn_row.addStretch()

        close_btn = QPushButton("Close")
        close_btn.setStyleSheet(self._BTN_SECONDARY)
        close_btn.clicked.connect(self.reject)
        btn_row.addWidget(close_btn)

        lay.addLayout(btn_row)
        self._refresh_buttons()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _select_all(self):
        for chk in self._checkboxes:
            chk.setChecked(True)

    def _deselect_all(self):
        for chk in self._checkboxes:
            chk.setChecked(False)

    def _selected_names(self) -> list[str]:
        return [
            chk.text() for chk in self._checkboxes if chk.isChecked()
        ]

    def _refresh_buttons(self):
        n = len(self._selected_names())
        self._retry_sel_btn.setText(f"↺  Retry Selected  ({n})")
        self._retry_sel_btn.setEnabled(n > 0)

    def _retry_all(self):
        self.accepted_tables = [r.name for r in self._failed_rows]
        self.accept()

    def _retry_selected(self):
        self.accepted_tables = self._selected_names()
        if self.accepted_tables:
            self.accept()


# ── Main panel ────────────────────────────────────────────────────────────────
class MigrationPanel(QWidget):
    """Compact per-table strip, hidden when idle."""

    # Emitted when the user clicks "Retry Table" in the per-row error dialog (single).
    retry_requested = pyqtSignal(str)

    # Emitted when the user confirms batch retry from _FailedTablesDialog.
    # Payload: list of table names to re-migrate.
    retry_multiple_requested = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows:    list[_Row] = []
        self._wall_t0: float | None = None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._build_shell()
        self.hide()

    # ── Public API ────────────────────────────────────────────────────────────

    def show_panel(self, table_names: list[str]) -> None:
        self._clear_rows()
        self._wall_t0 = time.time()
        for tbl in table_names:
            row = _Row(name=tbl)
            self._rows.append(row)
            self._build_row(row)
        want = _STRIP_H + len(table_names) * _ROW_H + 2
        self.setFixedHeight(min(want, _MAX_PANEL_H))
        self._timer.start(1000)
        self.show()

    def update_table(
        self,
        table_name:  str,
        rows_done:   int,
        rows_total:  int,
        speed_rps:   float,
        elapsed_sec: float,
        status:      str,
        error:       str = "",
    ) -> None:
        row = self._find(table_name)
        if row is None:
            return
        prev_status     = row.status
        row.rows_done   = rows_done
        row.rows_total  = rows_total
        row.speed_rps   = speed_rps
        row.elapsed_sec = elapsed_sec
        row.status      = status.upper()
        if error:
            row.error_msg = error
        if row.status == "RUNNING" and row.start_time == 0:
            row.start_time = time.time()
        self._refresh_row(row)
        self._refresh_summary()

        # Self-driving brain: publish data.failed on the engine bus the
        # first time a row transitions into FAILED. The orchestrator (or
        # any subscriber, like DiagnosticsPanel) gets the event and can
        # diagnose / propose a fix.
        if row.status == "FAILED" and prev_status != "FAILED":
            try:
                from core.event_bus import bus, EngineEvent, EventKind, Severity
                bus().publish(EngineEvent(
                    kind=EventKind.DATA_FAILED,
                    engine="data",
                    severity=Severity.ERROR,
                    payload={
                        "table":       table_name,
                        "error":       row.error_msg,
                        "rows_done":   rows_done,
                        "rows_total":  rows_total,
                        "speed_rps":   speed_rps,
                        "elapsed_sec": elapsed_sec,
                    },
                ))
            except Exception:
                # Bus must never break a migration. Keep this swallowing.
                pass

    def finish_panel(self, summary: str) -> None:
        self._timer.stop()
        for row in self._rows:
            if row.status == "RUNNING":
                row.status = "DONE"
                self._refresh_row(row)
        failed = sum(1 for r in self._rows if r.status == "FAILED")
        if failed:
            self._summary_lbl.setText(
                f"{summary}   —   {failed} table(s) failed"
            )
            self._summary_lbl.setStyleSheet(
                "color:#e05c6a; font-size:10px; font-weight:700;"
            )
            # Show the batch-retry button with the count
            self._retry_failed_btn.setText(f"↺  Retry Failed Tables  ({failed})")
            self._retry_failed_btn.show()
        else:
            self._summary_lbl.setText(summary)
            self._summary_lbl.setStyleSheet(
                "color:#2dba6e; font-size:10px; font-weight:700;"
            )
            self._retry_failed_btn.hide()

    def reset_panel(self) -> None:
        self._timer.stop()
        self._clear_rows()
        self._retry_failed_btn.hide()
        self._reset_merkle_section()
        self.hide()

    # ── Merkle public API ─────────────────────────────────────────────────────

    def show_merkle_phase(self, table_names: list[str], partitions_per_table: int = 0) -> None:
        """
        Called at the start of Step 5.5.

        Shows the Merkle verification section below the migration rows.
        ``partitions_per_table`` is a hint for the progress bar max;
        pass 0 to use an indeterminate bar until the first update arrives.
        """
        self._reset_merkle_section()
        for name in table_names:
            row = _MerkleRow(name=name, partitions_total=partitions_per_table)
            self._merkle_rows.append(row)
            self._build_merkle_row(row)

        # Size the panel to include the Merkle section
        migration_h = _STRIP_H + len(self._rows) * _ROW_H + 2
        merkle_h    = _MERKLE_STRIP_H + len(table_names) * _MERKLE_ROW_H + 2
        self.setFixedHeight(migration_h + merkle_h)
        self._merkle_section.show()
        self._refresh_merkle_summary()

    def update_merkle_table(
        self,
        table_name:       str,
        partitions_done:  int,
        partitions_total: int,
        matched:          int,
        mismatched:       int,
    ) -> None:
        """
        Called repeatedly during Step 5.5 as partitions are verified.

        ``matched`` + ``mismatched`` should always equal ``partitions_done``.
        """
        row = self._find_merkle(table_name)
        if row is None:
            return
        if row.status == "PENDING":
            row.status     = "VERIFYING"
            row.start_time = time.time()

        row.partitions_done  = partitions_done
        row.partitions_total = partitions_total
        row.matched          = matched
        row.mismatched       = mismatched
        row.elapsed_sec      = time.time() - row.start_time

        if partitions_done >= partitions_total > 0:
            row.status = "MATCH" if mismatched == 0 else "MISMATCH"

        self._refresh_merkle_row(row)
        self._refresh_merkle_summary()

    def finish_merkle_phase(self, all_match: bool) -> None:
        """
        Called once when Step 5.5 is complete for all tables.

        Shows a green "All partitions match" or red "Divergence detected" banner.
        """
        # Ensure all rows show final status
        for row in self._merkle_rows:
            if row.status == "VERIFYING":
                row.status = "MATCH" if row.mismatched == 0 else "MISMATCH"
                self._refresh_merkle_row(row)

        # Banner
        banner_lay = QHBoxLayout(self._merkle_banner)
        banner_lay.setContentsMargins(12, 0, 12, 0)
        if all_match:
            self._merkle_banner.setStyleSheet(
                "QFrame { background:#061a0e; border-top:1px solid #1a4028; }"
            )
            icon_lbl = QLabel("✓")
            icon_lbl.setStyleSheet("color:#2dba6e; font-size:13px; font-weight:700;")
            msg_lbl  = QLabel("All partitions verified — cryptographic match confirmed")
            msg_lbl.setStyleSheet("color:#2dba6e; font-size:10px; font-weight:600;")
        else:
            self._merkle_banner.setStyleSheet(
                "QFrame { background:#1a060a; border-top:1px solid #4a1020; }"
            )
            icon_lbl = QLabel("✕")
            icon_lbl.setStyleSheet("color:#e05c6a; font-size:13px; font-weight:700;")
            msg_lbl  = QLabel("Divergence detected — check compare_report.html in 05_validation/")
            msg_lbl.setStyleSheet("color:#e05c6a; font-size:10px; font-weight:600;")

        banner_lay.addWidget(icon_lbl)
        banner_lay.addWidget(msg_lbl)
        banner_lay.addStretch()
        self._merkle_banner.show()
        self._refresh_merkle_summary()

    # ── Merkle private helpers ────────────────────────────────────────────────

    def _build_merkle_row(self, row: _MerkleRow) -> None:
        frame = QFrame()
        frame.setFixedHeight(_MERKLE_ROW_H)
        frame.setStyleSheet(
            "QFrame { background:#050810; border-bottom:1px solid #0a0f18; }"
            "QFrame:hover { background:#090e1c; }"
        )
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(24, 0, 12, 0)
        lay.setSpacing(8)

        # Table name
        name_lbl = QLabel(row.name)
        name_lbl.setFixedWidth(170)
        name_lbl.setStyleSheet("color:#3a3a60; font-size:11px; font-weight:700;")
        lay.addWidget(name_lbl)

        # Partition progress bar
        bar = QProgressBar()
        bar.setFixedHeight(5)
        bar.setTextVisible(False)
        bar.setValue(0)
        bar.setRange(0, max(row.partitions_total, 1))
        bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        bar.setStyleSheet(
            "QProgressBar { background:#0d1220; border:none; border-radius:2px; }"
            "QProgressBar::chunk { background:#5a3fa0; border-radius:2px; }"
        )
        lay.addWidget(bar)

        # Partition counts  e.g. "512 / 1024"
        counts_lbl = QLabel("—")
        counts_lbl.setFixedWidth(110)
        counts_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        counts_lbl.setStyleSheet("color:#2a2a45; font-size:10px;")
        lay.addWidget(counts_lbl)

        # Elapsed
        time_lbl = QLabel("—")
        time_lbl.setFixedWidth(40)
        time_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        time_lbl.setStyleSheet("color:#2a2a45; font-size:10px;")
        lay.addWidget(time_lbl)

        # Status badge
        badge = QLabel("PENDING")
        badge.setFixedWidth(72)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setStyleSheet("color:#2a2a45; font-size:9px; font-weight:700; letter-spacing:0.04em;")
        lay.addWidget(badge)

        row.w_name   = name_lbl
        row.w_bar    = bar
        row.w_counts = counts_lbl
        row.w_time   = time_lbl
        row.w_badge  = badge

        self._merkle_rows_lay.addWidget(frame)

    def _refresh_merkle_row(self, row: _MerkleRow) -> None:
        if row.w_name is None:
            return

        st = row.status

        # Name colour
        name_c = {
            "PENDING":   "#2a2a45",
            "VERIFYING": "#9d6fff",
            "MATCH":     "#2dba6e",
            "MISMATCH":  "#e05c6a",
        }.get(st, "#2a2a45")
        row.w_name.setStyleSheet(f"color:{name_c}; font-size:11px; font-weight:700;")

        # Progress bar
        total = max(row.partitions_total, 1)
        row.w_bar.setRange(0, total)
        row.w_bar.setValue(row.partitions_done)
        if st == "MATCH":
            bar_css = (
                "QProgressBar { background:#0d1220; border:none; border-radius:2px; }"
                "QProgressBar::chunk { background:#2dba6e; border-radius:2px; }"
            )
        elif st == "MISMATCH":
            bar_css = (
                "QProgressBar { background:#0d1220; border:none; border-radius:2px; }"
                "QProgressBar::chunk { background:#e05c6a; border-radius:2px; }"
            )
        elif st == "VERIFYING":
            bar_css = (
                "QProgressBar { background:#0d1220; border:none; border-radius:2px; }"
                "QProgressBar::chunk {"
                "  background:qlineargradient(x1:0,y1:0,x2:1,y2:0,"
                "    stop:0 #5a3fa0,stop:1 #9d6fff); border-radius:2px; }"
            )
        else:
            bar_css = (
                "QProgressBar { background:#0d1220; border:none; border-radius:2px; }"
                "QProgressBar::chunk { background:#5a3fa0; border-radius:2px; }"
            )
        row.w_bar.setStyleSheet(bar_css)

        # Counts
        if st == "PENDING":
            row.w_counts.setText("—")
            row.w_counts.setStyleSheet("color:#2a2a45; font-size:10px;")
        elif row.mismatched > 0:
            row.w_counts.setText(
                f"{row.partitions_done}/{row.partitions_total}  ⚠{row.mismatched}"
            )
            row.w_counts.setStyleSheet("color:#e05c6a; font-size:10px;")
        else:
            row.w_counts.setText(f"{row.partitions_done} / {row.partitions_total}")
            row.w_counts.setStyleSheet(f"color:{name_c}; font-size:10px;")

        # Elapsed
        if st != "PENDING":
            m, s = divmod(int(row.elapsed_sec), 60)
            row.w_time.setText(f"{m}:{s:02d}")
            row.w_time.setStyleSheet(f"color:{name_c}; font-size:10px;")
        else:
            row.w_time.setText("—")

        # Badge
        badge_text = {
            "PENDING":   "PENDING",
            "VERIFYING": "VERIFYING",
            "MATCH":     "✓ MATCH",
            "MISMATCH":  "✕ MISMATCH",
        }.get(st, st)
        row.w_badge.setText(badge_text)
        row.w_badge.setStyleSheet(
            f"color:{name_c}; font-size:9px; font-weight:700; letter-spacing:0.04em;"
        )

    def _refresh_merkle_summary(self) -> None:
        total     = len(self._merkle_rows)
        matched   = sum(1 for r in self._merkle_rows if r.status == "MATCH")
        mismatched = sum(1 for r in self._merkle_rows if r.status == "MISMATCH")
        verifying  = sum(1 for r in self._merkle_rows if r.status == "VERIFYING")

        if mismatched:
            txt   = f"{matched}/{total} tables ✓   {mismatched} diverged"
            color = "#e05c6a"
        elif matched == total and total > 0:
            txt   = f"All {total} tables verified ✓"
            color = "#2dba6e"
        elif verifying:
            txt   = f"{matched}/{total} verified"
            color = "#9d6fff"
        else:
            txt   = "Initialising…"
            color = "#3a3060"

        self._merkle_summary_lbl.setText(txt)
        self._merkle_summary_lbl.setStyleSheet(f"color:{color}; font-size:10px; font-weight:600;")

    def _reset_merkle_section(self) -> None:
        self._merkle_rows.clear()
        while self._merkle_rows_lay.count():
            child = self._merkle_rows_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        # Remove old banner widgets
        while self._merkle_banner.layout() and self._merkle_banner.layout().count():
            child = self._merkle_banner.layout().takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        self._merkle_banner.hide()
        self._merkle_section.hide()

    def _find_merkle(self, name: str) -> _MerkleRow | None:
        return next((r for r in self._merkle_rows if r.name == name), None)

    # ── Shell ─────────────────────────────────────────────────────────────────

    def _build_shell(self) -> None:
        self.setStyleSheet("background:#07090f;")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Title / summary strip
        strip = QFrame()
        strip.setFixedHeight(_STRIP_H)
        strip.setStyleSheet(
            "QFrame { background:#0a0d16; "
            "border-top:1px solid #1e2838; border-bottom:1px solid #111620; }"
        )
        s_lay = QHBoxLayout(strip)
        s_lay.setContentsMargins(12, 0, 14, 0)

        title = QLabel("MIGRATION PROGRESS")
        title.setStyleSheet(
            "color:#3a4c68; font-size:10px; font-weight:700; letter-spacing:0.12em;"
        )
        s_lay.addWidget(title)
        s_lay.addStretch()

        self._summary_lbl = QLabel("")
        self._summary_lbl.setStyleSheet("color:#3a4560; font-size:10px;")
        s_lay.addWidget(self._summary_lbl)

        # "↺ Retry Failed Tables" button — shown only when ≥1 table failed
        self._retry_failed_btn = QPushButton("↺  Retry Failed Tables")
        self._retry_failed_btn.setStyleSheet(
            "QPushButton { background:#3a1a00; color:#e8922a; border:1px solid #5a3a00; "
            "border-radius:4px; padding:3px 12px; font-size:10px; font-weight:700; }"
            "QPushButton:hover { background:#4a2a00; color:#ffb547; }"
        )
        self._retry_failed_btn.setToolTip(
            "Open the Failed Tables dialog to select which tables to re-migrate"
        )
        self._retry_failed_btn.clicked.connect(self._open_failed_tables_dialog)
        self._retry_failed_btn.hide()
        s_lay.addWidget(self._retry_failed_btn)

        lay.addWidget(strip)

        # Row container, inside a scroll area.
        #
        # The container used to be added straight to the layout. That is fine
        # for the dozen-table runs it was built against and unusable past the
        # window height: a 638-table migration drew every row, the window
        # clipped them, and there was no way to reach the rest — including the
        # failures, which are the rows you most need to see. The list scrolls
        # and the summary strip above it stays put.
        self._rows_container = QWidget()
        self._rows_container.setStyleSheet("background:transparent;")
        self._rows_lay = QVBoxLayout(self._rows_container)
        self._rows_lay.setContentsMargins(0, 0, 0, 0)
        self._rows_lay.setSpacing(0)
        self._rows_lay.addStretch()      # keeps rows top-aligned when few

        self._rows_scroll = QScrollArea()
        self._rows_scroll.setWidgetResizable(True)
        self._rows_scroll.setWidget(self._rows_container)
        self._rows_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._rows_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._rows_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._rows_scroll.setStyleSheet(
            "QScrollArea { background:transparent; border:none; }"
            "QScrollBar:vertical { background:#070b14; width:11px; margin:0; }"
            "QScrollBar::handle:vertical { background:#1e2838; border-radius:5px;"
            "  min-height:28px; }"
            "QScrollBar::handle:vertical:hover { background:#2b3a52; }"
            "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {"
            "  height:0; }"
            "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {"
            "  background:transparent; }"
        )
        lay.addWidget(self._rows_scroll, 1)      # takes the spare height

        # ── Merkle verification section (hidden until Step 5.5 starts) ────────
        self._merkle_rows:    list[_MerkleRow] = []
        self._merkle_section  = QWidget()
        self._merkle_section.setStyleSheet("background:transparent;")
        self._merkle_section.hide()
        m_outer = QVBoxLayout(self._merkle_section)
        m_outer.setContentsMargins(0, 0, 0, 0)
        m_outer.setSpacing(0)

        # Merkle header strip
        m_strip = QFrame()
        m_strip.setFixedHeight(_MERKLE_STRIP_H)
        m_strip.setStyleSheet(
            "QFrame { background:#09101e; "
            "border-top:1px solid #1a2838; border-bottom:1px solid #0f1820; }"
        )
        ms_lay = QHBoxLayout(m_strip)
        ms_lay.setContentsMargins(12, 0, 14, 0)

        m_title = QLabel("✦  STEP 5.5 · MERKLE VERIFICATION")
        m_title.setStyleSheet(
            "color:#5a3fa0; font-size:10px; font-weight:700; letter-spacing:0.12em;"
        )
        ms_lay.addWidget(m_title)
        ms_lay.addStretch()

        self._merkle_summary_lbl = QLabel("")
        self._merkle_summary_lbl.setStyleSheet("color:#3a3060; font-size:10px;")
        ms_lay.addWidget(self._merkle_summary_lbl)

        m_outer.addWidget(m_strip)

        # Merkle row container
        self._merkle_rows_container = QWidget()
        self._merkle_rows_container.setStyleSheet("background:transparent;")
        self._merkle_rows_lay = QVBoxLayout(self._merkle_rows_container)
        self._merkle_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._merkle_rows_lay.setSpacing(0)
        m_outer.addWidget(self._merkle_rows_container)

        # Merkle result banner (shown on finish)
        self._merkle_banner = QFrame()
        self._merkle_banner.setFixedHeight(32)
        self._merkle_banner.hide()
        m_outer.addWidget(self._merkle_banner)

        lay.addWidget(self._merkle_section)

    # ── Row builder ───────────────────────────────────────────────────────────

    def _build_row(self, row: _Row) -> None:
        frame = QFrame()
        frame.setFixedHeight(_ROW_H)
        frame.setStyleSheet(
            "QFrame { background:transparent; border-bottom:1px solid #0d1018; }"
            "QFrame:hover { background:#0d1625; }"
        )
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(12, 0, 12, 0)
        lay.setSpacing(8)

        # ● status dot
        dot = QLabel("●")
        dot.setFixedWidth(12)
        dot.setStyleSheet(f"color:{_DOT['QUEUED']}; font-size:10px;")
        lay.addWidget(dot)

        # table name (bold, truncated)
        name_lbl = QLabel(row.name)
        name_lbl.setFixedWidth(170)
        name_lbl.setStyleSheet(
            f"color:{_TEXT['QUEUED']}; font-size:11px; font-weight:700;"
        )
        name_lbl.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(name_lbl)

        # mini progress bar (4 px tall)
        bar = QProgressBar()
        bar.setFixedHeight(5)
        bar.setTextVisible(False)
        bar.setValue(0)
        bar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        bar.setStyleSheet(
            "QProgressBar { background:#1a2535; border:none; border-radius:2px; }"
            "QProgressBar::chunk {"
            "  background:qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "    stop:0 #f97316,stop:1 #9d6fff); border-radius:2px; }"
        )
        lay.addWidget(bar)

        # rows / error text
        rows_lbl = QLabel("—")
        rows_lbl.setFixedWidth(130)
        rows_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        rows_lbl.setStyleSheet("color:#3a4560; font-size:10px;")
        lay.addWidget(rows_lbl)

        # speed
        speed_lbl = QLabel("—")
        speed_lbl.setFixedWidth(72)
        speed_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        speed_lbl.setStyleSheet("color:#3a4560; font-size:10px;")
        lay.addWidget(speed_lbl)

        # elapsed
        time_lbl = QLabel("—")
        time_lbl.setFixedWidth(40)
        time_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        time_lbl.setStyleSheet("color:#3a4560; font-size:10px;")
        lay.addWidget(time_lbl)

        # status badge
        badge = QLabel("QUEUED")
        badge.setFixedWidth(56)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setStyleSheet(
            "color:#2c3547; font-size:9px; font-weight:700; letter-spacing:0.04em;"
        )
        lay.addWidget(badge)

        # [detail] link — only visible for FAILED
        err_lbl = QLabel("")
        err_lbl.setFixedWidth(52)
        err_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        err_lbl.setStyleSheet(
            "color:#e05c6a; font-size:9px; font-weight:700; "
            "text-decoration:underline;"
        )
        err_lbl.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        # capture row ref for the lambda
        _row_ref = row
        err_lbl.mousePressEvent = lambda _e, r=_row_ref: self._show_error(r)
        lay.addWidget(err_lbl)

        # store refs
        row.w_dot   = dot
        row.w_name  = name_lbl
        row.w_bar   = bar
        row.w_rows  = rows_lbl
        row.w_speed = speed_lbl
        row.w_time  = time_lbl
        row.w_badge = badge
        row.w_err   = err_lbl

        # make the whole row clickable for FAILED detail
        frame.mousePressEvent = lambda _e, r=_row_ref: self._show_error_if_failed(r)

        # Before the trailing stretch, or every row lands underneath it and
        # the list renders bottom-up.
        self._rows_lay.insertWidget(self._rows_lay.count() - 1, frame)

    # ── Row refresh ───────────────────────────────────────────────────────────

    def _refresh_row(self, row: _Row) -> None:
        if row.w_dot is None:
            return

        st     = row.status
        dot_c  = _DOT.get(st,  "#2c3547")
        txt_c  = _TEXT.get(st, "#4a5568")

        row.w_dot.setStyleSheet(f"color:{dot_c}; font-size:10px;")
        row.w_name.setStyleSheet(f"color:{txt_c}; font-size:11px; font-weight:700;")

        # Progress bar fill
        if st == "DONE":
            pct = 100
            bar_css = (
                "QProgressBar { background:#1a2535; border:none; border-radius:2px; }"
                "QProgressBar::chunk { background:#2dba6e; border-radius:2px; }"
            )
        elif st == "FAILED":
            pct = int(row.rows_done / row.rows_total * 100) if row.rows_total > 0 else 0
            bar_css = (
                "QProgressBar { background:#1a2535; border:none; border-radius:2px; }"
                "QProgressBar::chunk { background:#e05c6a; border-radius:2px; }"
            )
        else:
            pct = int(row.rows_done / row.rows_total * 100) if row.rows_total > 0 else 0
            bar_css = (
                "QProgressBar { background:#1a2535; border:none; border-radius:2px; }"
                "QProgressBar::chunk {"
                "  background:qlineargradient(x1:0,y1:0,x2:1,y2:0,"
                "    stop:0 #f97316,stop:1 #9d6fff); border-radius:2px; }"
            )
        row.w_bar.setValue(pct)
        row.w_bar.setStyleSheet(bar_css)

        # Rows / error
        if st == "FAILED" and row.error_msg:
            short = (row.error_msg[:34] + "…") if len(row.error_msg) > 34 else row.error_msg
            row.w_rows.setText(f"⚠ {short}")
            row.w_rows.setStyleSheet("color:#e05c6a; font-size:9px; font-style:italic;")
            row.w_rows.setToolTip(f"Full error:\n{row.error_msg}\n\nClick [detail] for more.")
            row.w_speed.setText("")
            row.w_speed.setStyleSheet("")
            row.w_err.setText("[detail]")
        else:
            row.w_err.setText("")
            row.w_rows.setToolTip("")
            r, t = row.rows_done, row.rows_total
            if st == "QUEUED":
                rows_txt = "—"
            elif t > 0:
                # Until the load finishes, the denominator is the source's own
                # row estimate — Oracle's ALL_TABLES.NUM_ROWS, which is an
                # optimiser statistic and not a count. It can be months stale,
                # or null on a table never analysed. Marking it "~" keeps a
                # running "98K / ~100K" from reading as 2,000 rows already
                # lost. On DONE the engine replaces it with the verified
                # count, so the tilde disappears exactly when the number
                # becomes trustworthy.
                est = "" if st == "DONE" else "~"
                rows_txt = f"{self._fmt(r)} / {est}{self._fmt(t)}"
            else:
                rows_txt = self._fmt(r) if r > 0 else "—"
            row.w_rows.setText(rows_txt)
            if st == "DONE" and r != t:
                row.w_rows.setToolTip(
                    f"{r:,} row(s) copied against a source count of {t:,}."
                )
            elif st != "QUEUED" and t > 0 and st != "DONE":
                row.w_rows.setToolTip(
                    f"{t:,} is the source's row estimate, not a count — "
                    f"it is replaced by the verified figure when the table "
                    f"finishes."
                )
            row.w_rows.setFixedWidth(130)
            row.w_rows.setStyleSheet(f"color:{txt_c}; font-size:10px;")

            if st == "RUNNING" and row.speed_rps > 0:
                row.w_speed.setText(self._fmt_speed(row.speed_rps))
                row.w_speed.setStyleSheet("color:#f97316; font-size:10px; font-weight:600;")
            elif st == "DONE" and row.speed_rps > 0:
                row.w_speed.setText(self._fmt_speed(row.speed_rps))
                row.w_speed.setStyleSheet("color:#3a4560; font-size:10px;")
            else:
                row.w_speed.setText("—")
                row.w_speed.setStyleSheet("color:#3a4560; font-size:10px;")

        # Elapsed
        if st != "QUEUED":
            m, s = divmod(int(row.elapsed_sec), 60)
            row.w_time.setText(f"{m}:{s:02d}")
            row.w_time.setStyleSheet(f"color:{txt_c}; font-size:10px;")
        else:
            row.w_time.setText("—")
            row.w_time.setStyleSheet("color:#3a4560; font-size:10px;")

        # Badge
        row.w_badge.setText(st)
        row.w_badge.setStyleSheet(
            f"color:{dot_c}; font-size:9px; font-weight:700; letter-spacing:0.04em;"
        )

    # ── Summary bar ───────────────────────────────────────────────────────────

    def _refresh_summary(self) -> None:
        done    = sum(1 for r in self._rows if r.status == "DONE")
        failed  = sum(1 for r in self._rows if r.status == "FAILED")
        running = sum(1 for r in self._rows if r.status == "RUNNING")
        total   = len(self._rows)
        rows    = sum(r.rows_done for r in self._rows)
        spd     = sum(r.speed_rps for r in self._rows if r.status == "RUNNING")
        elapsed = int(time.time() - self._wall_t0) if self._wall_t0 else 0
        m, s    = divmod(elapsed, 60)

        parts = [f"{done}/{total} tables", f"{self._fmt(rows)} rows"]
        if spd > 0:
            parts.append(self._fmt_speed(spd))
        if failed:
            parts.append(f"⚠ {failed} FAILED")
        parts.append(f"{m}:{s:02d}")

        color = "#e05c6a" if failed else ("#f97316" if running else "#3a4560")
        self._summary_lbl.setText("   ".join(parts))
        self._summary_lbl.setStyleSheet(f"color:{color}; font-size:10px; font-weight:600;")

    # ── Timer ─────────────────────────────────────────────────────────────────

    def _tick(self) -> None:
        for row in self._rows:
            if row.status == "RUNNING":
                row.elapsed_sec = time.time() - row.start_time
                if row.w_time:
                    m, s = divmod(int(row.elapsed_sec), 60)
                    row.w_time.setText(f"{m}:{s:02d}")
        self._refresh_summary()

    # ── Batch-retry dialog ────────────────────────────────────────────────────

    def _open_failed_tables_dialog(self) -> None:
        """Open _FailedTablesDialog with all failed rows.
        On confirmation, emit retry_multiple_requested with selected table names.
        """
        failed_rows = [r for r in self._rows if r.status == "FAILED"]
        if not failed_rows:
            return
        dlg = _FailedTablesDialog(failed_rows, parent=self.window())
        if dlg.exec() == QDialog.DialogCode.Accepted and dlg.accepted_tables:
            self.retry_multiple_requested.emit(dlg.accepted_tables)

    # ── Error popup ───────────────────────────────────────────────────────────

    def _show_error(self, row: _Row) -> None:
        if not row.error_msg:
            return
        # Provide a retry callback so the dialog can emit retry_requested.
        # The callback captures `row.name` at click-time (already a FAILED row).
        retry_cb = lambda: self.retry_requested.emit(row.name)
        dlg = _ErrorDialog(row.name, row.error_msg,
                           retry_cb=retry_cb, parent=self.window())
        dlg.exec()

    def _show_error_if_failed(self, row: _Row) -> None:
        if row.status == "FAILED":
            self._show_error(row)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _find(self, name: str) -> _Row | None:
        return next((r for r in self._rows if r.name == name), None)

    def _clear_rows(self) -> None:
        self._rows.clear()
        while self._rows_lay.count():
            child = self._rows_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        # The loop takes the trailing stretch too; put it back, or the rows
        # added after a clear spread down the full height of the scroll area.
        self._rows_lay.addStretch()

    @staticmethod
    def _fmt(n: int) -> str:
        if n >= 1_000_000_000: return f"{n/1e9:.1f}B"
        if n >= 1_000_000:     return f"{n/1e6:.1f}M"
        if n >= 1_000:         return f"{n/1e3:.0f}K"
        return str(n)

    @staticmethod
    def _fmt_speed(rps: float) -> str:
        if rps >= 1_000_000: return f"{rps/1e6:.1f}M/s"
        if rps >= 1_000:     return f"{rps/1e3:.0f}K/s"
        return f"{int(rps)}/s"
