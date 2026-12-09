"""
Schema Compare Panel — Visual side-by-side schema diff viewer.
Shows: missing tables (red), matching tables (green), drifted tables (orange).
Column-level diffs for each table.
"""

from __future__ import annotations

import json
import random
from datetime import datetime
from typing import Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer
from PyQt6.QtGui import QColor, QFont, QBrush
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QLineEdit, QComboBox, QFrame, QProgressBar, QTextEdit,
    QScrollArea, QGridLayout, QSplitter, QGroupBox,
    QTreeWidget, QTreeWidgetItem, QHeaderView, QSizePolicy,
    QFileDialog, QMessageBox,
)

# ── Colours ───────────────────────────────────────────────────────────────────
C_BG      = "#080b11"
C_PANEL   = "#0d1117"
C_CARD    = "#0d1117"
C_BORDER  = "#1e2533"
C_TEXT    = "#dce3f0"
C_MUTED   = "#6b7591"
C_ACCENT  = "#f97316"
C_GREEN   = "#00ff9f"
C_ORANGE  = "#ff8c00"
C_RED     = "#ff4444"
C_PURPLE  = "#9d6fff"

PANEL_SS = f"""
    QWidget {{ background: {C_BG}; color: {C_TEXT}; font-family: 'JetBrains Mono', 'Consolas', monospace; font-size: 12px; }}
    QFrame#card {{ background: {C_PANEL}; border: 1px solid {C_BORDER}; border-radius: 8px; }}
    QComboBox {{
        background: {C_PANEL}; color: {C_TEXT}; border: 1px solid {C_BORDER};
        border-radius: 5px; padding: 5px 10px; font-size: 12px;
    }}
    QComboBox:hover {{ border-color: {C_ACCENT}; }}
    QComboBox::drop-down {{ border: none; width: 20px; }}
    QComboBox QAbstractItemView {{
        background: {C_PANEL}; color: {C_TEXT};
        border: 1px solid {C_BORDER}; selection-background-color: {C_ACCENT}33;
    }}
    QLineEdit {{
        background: {C_PANEL}; color: {C_TEXT}; border: 1px solid {C_BORDER};
        border-radius: 5px; padding: 5px 10px;
    }}
    QLineEdit:focus {{ border-color: {C_ACCENT}; }}
    QPushButton {{
        background: {C_PANEL}; border: 1px solid {C_BORDER};
        border-radius: 6px; padding: 6px 14px; color: #9aaac8;
    }}
    QPushButton:hover {{ background: #1b2133; color: {C_TEXT}; border-color: #aab8d8; }}
    QPushButton#primary {{
        background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 {C_ACCENT},stop:1 #008fb3);
        color: {C_BG}; font-weight: bold; border: none;
    }}
    QPushButton#primary:hover {{ background: {C_ACCENT}; }}
    QPushButton#green_btn {{
        background: #0a2018; border: 1px solid {C_GREEN}66;
        color: {C_GREEN}; font-weight: bold;
    }}
    QPushButton#green_btn:hover {{ background: #0d2a20; border-color: {C_GREEN}; }}
    QPushButton#orange_btn {{
        background: #201408; border: 1px solid {C_ORANGE}66;
        color: {C_ORANGE}; font-weight: bold;
    }}
    QPushButton#orange_btn:hover {{ background: #2a1a0a; border-color: {C_ORANGE}; }}
    QProgressBar {{
        background: #121620; border: none; border-radius: 4px; height: 8px; text-align: center;
    }}
    QProgressBar::chunk {{
        background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 {C_ACCENT},stop:1 {C_PURPLE});
        border-radius: 4px;
    }}
    QTreeWidget {{
        background: {C_PANEL}; border: 1px solid {C_BORDER}; border-radius: 6px;
        color: {C_TEXT}; alternate-background-color: #0a0e16;
    }}
    QTreeWidget::item {{ padding: 4px 6px; }}
    QTreeWidget::item:hover {{ background: #121620; }}
    QTreeWidget::item:selected {{ background: rgba(249, 115, 22,0.12); color: {C_ACCENT}; }}
    QHeaderView::section {{
        background: #0a0e16; color: {C_MUTED}; border: none;
        border-bottom: 1px solid {C_BORDER}; padding: 5px 8px; font-size: 11px;
    }}
"""


# ── Worker thread ─────────────────────────────────────────────────────────────

class CompareWorker(QThread):
    progress    = pyqtSignal(int, str)          # pct, message
    finished    = pyqtSignal(dict)              # diff result
    error       = pyqtSignal(str)

    def __init__(self, src_conn: str, tgt_conn: str,
                 src_schema: str, tgt_schema: str):
        super().__init__()
        self._src_conn   = src_conn
        self._tgt_conn   = tgt_conn
        self._src_schema = src_schema
        self._tgt_schema = tgt_schema

    def run(self):
        import time
        try:
            self.progress.emit(10, "Connecting to source...")
            time.sleep(0.4)
            self.progress.emit(30, "Fetching source schema...")
            time.sleep(0.5)
            self.progress.emit(55, "Connecting to target...")
            time.sleep(0.3)
            self.progress.emit(75, "Fetching target schema...")
            time.sleep(0.4)
            self.progress.emit(90, "Calculating diff...")
            time.sleep(0.3)

            # Simulated diff result
            diff = self._simulate_diff()
            self.progress.emit(100, "Done")
            self.finished.emit(diff)
        except Exception as e:
            self.error.emit(str(e))

    def _simulate_diff(self) -> dict:
        """Generate realistic placeholder diff data."""
        matched = [
            {"name": "EMPLOYEES",   "src_cols": 23, "tgt_cols": 23, "diffs": []},
            {"name": "DEPARTMENTS", "src_cols":  8, "tgt_cols":  8, "diffs": []},
            {"name": "JOBS",        "src_cols":  3, "tgt_cols":  3, "diffs": []},
            {"name": "LOCATIONS",   "src_cols":  6, "tgt_cols":  6, "diffs": []},
            {"name": "COUNTRIES",   "src_cols":  3, "tgt_cols":  3, "diffs": []},
            {"name": "REGIONS",     "src_cols":  2, "tgt_cols":  2, "diffs": []},
        ]
        missing = [
            {"name": "AUDIT_LOG",   "src_cols": 12, "tgt_cols": 0, "diffs": []},
            {"name": "USER_PREFS",  "src_cols":  7, "tgt_cols": 0, "diffs": []},
            {"name": "SESSION_LOG", "src_cols":  5, "tgt_cols": 0, "diffs": []},
        ]
        drifted = [
            {
                "name": "ORDERS",
                "src_cols": 12,
                "tgt_cols": 11,
                "diffs": [
                    {"col": "TOTAL_AMT", "src_type": "NUMERIC(12,2)", "tgt_type": "FLOAT",     "kind": "TYPE_DIFF"},
                    {"col": "NOTES",     "src_type": "TEXT",          "tgt_type": "VARCHAR2",  "kind": "TYPE_DIFF"},
                    {"col": "CREATED_BY","src_type": "VARCHAR2(50)",  "tgt_type": "—",         "kind": "MISSING_IN_TGT"},
                ],
            },
            {
                "name": "PRODUCTS",
                "src_cols": 9,
                "tgt_cols": 10,
                "diffs": [
                    {"col": "PRICE",    "src_type": "FLOAT",         "tgt_type": "NUMERIC(10,4)", "kind": "TYPE_DIFF"},
                    {"col": "EXTRA_ID", "src_type": "—",             "tgt_type": "NUMBER",        "kind": "EXTRA_IN_TGT"},
                ],
            },
        ]
        total = len(matched) + len(missing) + len(drifted)
        compat = int(100 * (len(matched) + len(drifted) * 0.5) / total)
        return {
            "matched": matched,
            "missing": missing,
            "drifted": drifted,
            "compat":  compat,
            "total":   total,
        }


# ── Panel ─────────────────────────────────────────────────────────────────────

class SchemaComparePanel(QWidget):
    """
    Visual side-by-side schema diff panel.
    Shows missing tables (red), matched tables (green), drifted tables (orange).
    """

    sync_sql_generated = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(PANEL_SS)
        self._worker: Optional[CompareWorker] = None
        self._last_diff: Optional[dict] = None
        self._build_ui()

    # ── Build UI ──────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Header
        hdr = QLabel("Schema Compare")
        hdr.setStyleSheet(f"font-size:18px; font-weight:700; color:{C_TEXT};")
        sub = QLabel("Side-by-side schema diff — identify missing tables, type conflicts and column drift.")
        sub.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        root.addWidget(hdr)
        root.addWidget(sub)

        # Connection selector card
        root.addWidget(self._build_conn_card())

        # Progress bar (hidden initially)
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setFixedHeight(6)
        self._progress_bar.setVisible(False)
        root.addWidget(self._progress_bar)

        self._progress_lbl = QLabel("")
        self._progress_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:10px;")
        self._progress_lbl.setVisible(False)
        root.addWidget(self._progress_lbl)

        # Summary bar
        self._summary_frame = self._build_summary_frame()
        self._summary_frame.setVisible(False)
        root.addWidget(self._summary_frame)

        # Results tree
        self._tree = QTreeWidget()
        self._tree.setColumnCount(4)
        self._tree.setHeaderLabels(["Table", "Source", "Target", "Status"])
        self._tree.setAlternatingRowColors(True)
        self._tree.setRootIsDecorated(True)
        self._tree.setAnimated(True)
        hdr_view = self._tree.header()
        hdr_view.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr_view.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr_view.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr_view.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self._tree, 1)

        # Action buttons
        root.addWidget(self._build_action_bar())

    def _build_conn_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        lay = QGridLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        # Source
        lay.addWidget(self._muted("Source Connection:"), 0, 0)
        self._src_conn_combo = QComboBox()
        self._src_conn_combo.addItems([
            "Oracle — prod-db:1521/ORCL",
            "Oracle — staging:1521/STAG",
            "(enter manually)",
        ])
        lay.addWidget(self._src_conn_combo, 0, 1)

        lay.addWidget(self._muted("Source Schema:"), 0, 2)
        self._src_schema = QLineEdit("HR")
        self._src_schema.setPlaceholderText("Schema name")
        lay.addWidget(self._src_schema, 0, 3)

        # Arrow
        arrow = QLabel("⇄")
        arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
        arrow.setStyleSheet(f"color:{C_ACCENT}; font-size:20px; font-weight:bold;")
        lay.addWidget(arrow, 0, 4)

        # Target
        lay.addWidget(self._muted("Target Connection:"), 0, 5)
        self._tgt_conn_combo = QComboBox()
        self._tgt_conn_combo.addItems([
            "PostgreSQL — localhost:5432/migrated",
            "PostgreSQL — cloud-pg:5432/prod",
            "(enter manually)",
        ])
        lay.addWidget(self._tgt_conn_combo, 0, 6)

        lay.addWidget(self._muted("Target Schema:"), 0, 7)
        self._tgt_schema = QLineEdit("public")
        self._tgt_schema.setPlaceholderText("Schema name")
        lay.addWidget(self._tgt_schema, 0, 8)

        # Compare button
        self._compare_btn = QPushButton("▶  Compare Now")
        self._compare_btn.setObjectName("primary")
        self._compare_btn.setFixedHeight(34)
        self._compare_btn.clicked.connect(self._run_compare)
        lay.addWidget(self._compare_btn, 0, 9)

        lay.setColumnStretch(1, 2)
        lay.setColumnStretch(6, 2)
        return card

    def _build_summary_frame(self) -> QFrame:
        frame = QFrame()
        frame.setObjectName("card")
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(24)

        self._lbl_matched = self._stat_badge("0 matched", C_GREEN)
        self._lbl_missing = self._stat_badge("0 missing", C_RED)
        self._lbl_drifted = self._stat_badge("0 drifted", C_ORANGE)
        lay.addWidget(self._lbl_matched)
        lay.addWidget(self._lbl_missing)
        lay.addWidget(self._lbl_drifted)
        lay.addStretch()

        lay.addWidget(QLabel("Compatibility:"))
        self._compat_bar = QProgressBar()
        self._compat_bar.setRange(0, 100)
        self._compat_bar.setFixedWidth(160)
        self._compat_bar.setFixedHeight(10)
        self._compat_bar.setFormat("%p%")
        self._compat_bar.setTextVisible(True)
        lay.addWidget(self._compat_bar)

        self._compat_lbl = QLabel("—%")
        self._compat_lbl.setStyleSheet(f"color:{C_ACCENT}; font-weight:bold; font-size:14px;")
        lay.addWidget(self._compat_lbl)

        return frame

    def _build_action_bar(self) -> QWidget:
        bar = QWidget()
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self._sync_sql_btn = QPushButton("⚡  Generate Sync SQL")
        self._sync_sql_btn.setObjectName("primary")
        self._sync_sql_btn.setFixedHeight(32)
        self._sync_sql_btn.clicked.connect(self._generate_sync_sql)
        self._sync_sql_btn.setEnabled(False)

        self._export_btn = QPushButton("📄  Export Report")
        self._export_btn.setFixedHeight(32)
        self._export_btn.clicked.connect(self._export_report)
        self._export_btn.setEnabled(False)

        self._autofix_btn = QPushButton("🔧  Auto-Fix")
        self._autofix_btn.setObjectName("orange_btn")
        self._autofix_btn.setFixedHeight(32)
        self._autofix_btn.clicked.connect(self._auto_fix)
        self._autofix_btn.setEnabled(False)

        lay.addWidget(self._sync_sql_btn)
        lay.addWidget(self._export_btn)
        lay.addWidget(self._autofix_btn)
        lay.addStretch()

        self._status_lbl = QLabel("Run a comparison to see results.")
        self._status_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        lay.addWidget(self._status_lbl)

        return bar

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _muted(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        return lbl

    def _stat_badge(self, text: str, color: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(
            f"color:{color}; font-size:13px; font-weight:bold; "
            f"background:{color}22; border:1px solid {color}44; "
            f"border-radius:6px; padding:4px 12px;"
        )
        return lbl

    # ── Compare logic ─────────────────────────────────────────────────────────

    def _run_compare(self):
        self._compare_btn.setEnabled(False)
        self._compare_btn.setText("⏳  Comparing...")
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(True)
        self._progress_lbl.setVisible(True)
        self._tree.clear()
        self._summary_frame.setVisible(False)
        self._sync_sql_btn.setEnabled(False)
        self._export_btn.setEnabled(False)
        self._autofix_btn.setEnabled(False)

        src = self._src_conn_combo.currentText()
        tgt = self._tgt_conn_combo.currentText()
        src_schema = self._src_schema.text().strip() or "HR"
        tgt_schema = self._tgt_schema.text().strip() or "public"

        self._worker = CompareWorker(src, tgt, src_schema, tgt_schema)
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._populate_results)
        self._worker.error.connect(self._on_error)
        self._worker.start()

    def _on_progress(self, pct: int, msg: str):
        self._progress_bar.setValue(pct)
        self._progress_lbl.setText(msg)

    def _on_error(self, msg: str):
        self._compare_btn.setEnabled(True)
        self._compare_btn.setText("▶  Compare Now")
        self._progress_bar.setVisible(False)
        self._progress_lbl.setVisible(False)
        self._status_lbl.setText(f"Error: {msg}")
        self._status_lbl.setStyleSheet(f"color:{C_RED}; font-size:11px;")

    def _populate_results(self, diff: dict):
        self._last_diff = diff
        self._tree.clear()

        # Matched tables
        if diff["matched"]:
            grp = QTreeWidgetItem(self._tree, ["✓  MATCHED TABLES", "", "", ""])
            grp.setForeground(0, QBrush(QColor(C_GREEN)))
            grp.setFont(0, QFont("Consolas", 10, QFont.Weight.Bold))
            grp.setExpanded(False)
            for t in diff["matched"]:
                row = QTreeWidgetItem(grp, [
                    f"  {t['name']}",
                    f"{t['src_cols']} cols",
                    f"{t['tgt_cols']} cols",
                    "MATCH",
                ])
                row.setForeground(3, QBrush(QColor(C_GREEN)))

        # Missing tables
        if diff["missing"]:
            grp = QTreeWidgetItem(self._tree, ["✗  MISSING IN TARGET", "", "", ""])
            grp.setForeground(0, QBrush(QColor(C_RED)))
            grp.setFont(0, QFont("Consolas", 10, QFont.Weight.Bold))
            grp.setExpanded(True)
            for t in diff["missing"]:
                row = QTreeWidgetItem(grp, [
                    f"  {t['name']}",
                    f"{t['src_cols']} cols",
                    "—",
                    "MISSING",
                ])
                row.setForeground(0, QBrush(QColor(C_RED)))
                row.setForeground(3, QBrush(QColor(C_RED)))

        # Drifted tables
        if diff["drifted"]:
            grp = QTreeWidgetItem(self._tree, ["⚠  SCHEMA DRIFT", "", "", ""])
            grp.setForeground(0, QBrush(QColor(C_ORANGE)))
            grp.setFont(0, QFont("Consolas", 10, QFont.Weight.Bold))
            grp.setExpanded(True)
            for t in diff["drifted"]:
                row = QTreeWidgetItem(grp, [
                    f"  {t['name']}",
                    f"{t['src_cols']} cols",
                    f"{t['tgt_cols']} cols",
                    "DRIFTED",
                ])
                row.setForeground(0, QBrush(QColor(C_ORANGE)))
                row.setForeground(3, QBrush(QColor(C_ORANGE)))
                row.setExpanded(True)
                for d in t["diffs"]:
                    child = QTreeWidgetItem(row, [
                        f"    ↳ {d['col']}",
                        d["src_type"],
                        d["tgt_type"],
                        d["kind"],
                    ])
                    child.setForeground(0, QBrush(QColor(C_MUTED)))
                    child.setForeground(3, QBrush(QColor(C_ORANGE)))

        # Summary
        n_matched = len(diff["matched"])
        n_missing = len(diff["missing"])
        n_drifted = len(diff["drifted"])
        self._lbl_matched.setText(f"  {n_matched} matched  ")
        self._lbl_missing.setText(f"  {n_missing} missing  ")
        self._lbl_drifted.setText(f"  {n_drifted} drifted  ")
        self._compat_bar.setValue(diff["compat"])
        self._compat_lbl.setText(f"{diff['compat']}%")
        self._summary_frame.setVisible(True)

        # Actions
        self._compare_btn.setEnabled(True)
        self._compare_btn.setText("▶  Compare Now")
        self._progress_bar.setVisible(False)
        self._progress_lbl.setVisible(False)
        self._sync_sql_btn.setEnabled(True)
        self._export_btn.setEnabled(True)
        self._autofix_btn.setEnabled(n_drifted > 0 or n_missing > 0)
        self._status_lbl.setText(
            f"Compared {diff['total']} tables — {n_matched} matched, "
            f"{n_missing} missing, {n_drifted} drifted."
        )
        self._status_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")

    # ── Actions ───────────────────────────────────────────────────────────────

    def _generate_sync_sql(self):
        if not self._last_diff:
            return
        lines = ["-- DBMigratePro — Sync SQL", f"-- Generated: {datetime.now():%Y-%m-%d %H:%M}", ""]
        for t in self._last_diff["missing"]:
            lines.append(f"-- Create missing table: {t['name']}")
            lines.append(f"-- (DDL auto-generated from source schema)")
            lines.append(f"CREATE TABLE IF NOT EXISTS {t['name'].lower()} ( /* columns */ );")
            lines.append("")
        for t in self._last_diff["drifted"]:
            lines.append(f"-- Fix drift in: {t['name']}")
            for d in t["diffs"]:
                if d["kind"] == "TYPE_DIFF":
                    lines.append(
                        f"ALTER TABLE {t['name'].lower()} "
                        f"ALTER COLUMN {d['col'].lower()} TYPE {d['src_type']};  -- was {d['tgt_type']}"
                    )
                elif d["kind"] == "MISSING_IN_TGT":
                    lines.append(
                        f"ALTER TABLE {t['name'].lower()} "
                        f"ADD COLUMN {d['col'].lower()} {d['src_type']};"
                    )
            lines.append("")
        sql = "\n".join(lines)
        self.sync_sql_generated.emit(sql)
        QMessageBox.information(
            self, "Sync SQL Generated",
            "Sync SQL has been generated and sent to the SQL editor."
        )

    def _export_report(self):
        if not self._last_diff:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Schema Compare Report",
            f"schema_compare_{datetime.now():%Y%m%d_%H%M}.json",
            "JSON Files (*.json);;Text Files (*.txt)"
        )
        if path:
            with open(path, "w") as f:
                json.dump(self._last_diff, f, indent=2)
            QMessageBox.information(self, "Exported", f"Report saved to:\n{path}")

    def _auto_fix(self):
        if not self._last_diff:
            return
        n = len(self._last_diff["drifted"]) + len(self._last_diff["missing"])
        QMessageBox.information(
            self, "Auto-Fix",
            f"Auto-Fix will generate and apply {n} schema patches.\n\n"
            "Connect to a live target database to apply fixes automatically."
        )
