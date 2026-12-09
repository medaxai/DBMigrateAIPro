"""
Data Profiler Panel — Visual data quality and profiling viewer.
Shows column statistics, PII detection, value distribution.
"""

from __future__ import annotations

import json
import random
from datetime import datetime
from typing import Optional, List

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer
from PyQt6.QtGui import QColor, QFont, QBrush
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QLineEdit, QComboBox, QFrame, QProgressBar, QTextEdit,
    QScrollArea, QGridLayout, QSplitter, QGroupBox,
    QTreeWidget, QTreeWidgetItem, QHeaderView, QSizePolicy,
    QFileDialog, QMessageBox, QSpinBox, QTableWidget,
    QTableWidgetItem, QAbstractItemView,
)

# ── Colours ───────────────────────────────────────────────────────────────────
C_BG      = "#080b11"
C_PANEL   = "#0d1117"
C_BORDER  = "#1e2533"
C_TEXT    = "#dce3f0"
C_MUTED   = "#6b7591"
C_ACCENT  = "#f97316"
C_GREEN   = "#00ff9f"
C_ORANGE  = "#ff8c00"
C_RED     = "#ff4444"
C_PURPLE  = "#9d6fff"
C_YELLOW  = "#ffd166"

PANEL_SS = f"""
    QWidget {{ background: {C_BG}; color: {C_TEXT}; font-family: 'JetBrains Mono', 'Consolas', monospace; font-size: 12px; }}
    QFrame#card {{ background: {C_PANEL}; border: 1px solid {C_BORDER}; border-radius: 8px; }}
    QComboBox {{
        background: {C_PANEL}; color: {C_TEXT}; border: 1px solid {C_BORDER};
        border-radius: 5px; padding: 5px 10px;
    }}
    QComboBox:hover {{ border-color: {C_ACCENT}; }}
    QComboBox::drop-down {{ border: none; width: 20px; }}
    QComboBox QAbstractItemView {{
        background: {C_PANEL}; color: {C_TEXT};
        border: 1px solid {C_BORDER}; selection-background-color: {C_ACCENT}33;
    }}
    QLineEdit, QSpinBox {{
        background: {C_PANEL}; color: {C_TEXT}; border: 1px solid {C_BORDER};
        border-radius: 5px; padding: 5px 10px;
    }}
    QLineEdit:focus, QSpinBox:focus {{ border-color: {C_ACCENT}; }}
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
    QPushButton#orange_btn {{
        background: #201408; border: 1px solid {C_ORANGE}66;
        color: {C_ORANGE}; font-weight: bold;
    }}
    QPushButton#orange_btn:hover {{ background: #2a1a0a; border-color: {C_ORANGE}; }}
    QProgressBar {{
        background: #121620; border: none; border-radius: 4px; height: 8px;
    }}
    QProgressBar::chunk {{
        background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 {C_ACCENT},stop:1 {C_PURPLE});
        border-radius: 4px;
    }}
    QTableWidget {{
        background: {C_PANEL}; border: 1px solid {C_BORDER}; border-radius: 6px;
        color: {C_TEXT}; gridline-color: {C_BORDER}; alternate-background-color: #0a0e16;
    }}
    QTableWidget::item {{ padding: 4px 6px; }}
    QTableWidget::item:hover {{ background: #121620; }}
    QTableWidget::item:selected {{ background: rgba(249, 115, 22,0.12); color: {C_ACCENT}; }}
    QHeaderView::section {{
        background: #0a0e16; color: {C_MUTED}; border: none;
        border-bottom: 1px solid {C_BORDER}; border-right: 1px solid {C_BORDER};
        padding: 5px 8px; font-size: 11px;
    }}
    QScrollArea {{ border: none; background: transparent; }}
    QScrollBar:vertical {{ background: {C_BG}; width: 8px; border-radius: 4px; }}
    QScrollBar::handle:vertical {{ background: {C_BORDER}; border-radius: 4px; min-height: 20px; }}
"""

# ── Simulated data ────────────────────────────────────────────────────────────

SAMPLE_PROFILES = [
    {
        "table": "EMPLOYEES",
        "row_count": 500_000,
        "sample_size": 10_000,
        "pii_columns": ["EMAIL", "PHONE_NUMBER", "SSN"],
        "columns": [
            {"name": "EMPLOYEE_ID",  "type": "NUMBER",    "null_pct":  0, "distinct_pct": 100, "min": "1",       "max": "500000", "pii": False},
            {"name": "FIRST_NAME",   "type": "VARCHAR2",  "null_pct":  0, "distinct_pct":  82, "min": "—",       "max": "—",      "pii": False},
            {"name": "LAST_NAME",    "type": "VARCHAR2",  "null_pct":  0, "distinct_pct":  91, "min": "—",       "max": "—",      "pii": False},
            {"name": "EMAIL",        "type": "VARCHAR2",  "null_pct":  2, "distinct_pct":  98, "min": "—",       "max": "—",      "pii": True},
            {"name": "PHONE_NUMBER", "type": "VARCHAR2",  "null_pct": 12, "distinct_pct":  87, "min": "—",       "max": "—",      "pii": True},
            {"name": "SSN",          "type": "VARCHAR2",  "null_pct":  1, "distinct_pct": 100, "min": "—",       "max": "—",      "pii": True},
            {"name": "HIRE_DATE",    "type": "DATE",      "null_pct":  0, "distinct_pct":  43, "min": "1990-01-05", "max": "2024-12-01", "pii": False},
            {"name": "SALARY",       "type": "NUMBER",    "null_pct":  5, "distinct_pct":   0, "min": "25000",   "max": "250000", "pii": False},
            {"name": "DEPARTMENT_ID","type": "NUMBER",    "null_pct":  2, "distinct_pct":   1, "min": "10",      "max": "110",    "pii": False},
        ],
    },
    {
        "table": "ORDERS",
        "row_count": 12_500_000,
        "sample_size": 10_000,
        "pii_columns": ["CUSTOMER_EMAIL"],
        "columns": [
            {"name": "ORDER_ID",       "type": "NUMBER",   "null_pct":  0, "distinct_pct": 100, "min": "1",        "max": "12500000", "pii": False},
            {"name": "CUSTOMER_EMAIL", "type": "VARCHAR2", "null_pct":  3, "distinct_pct":  55, "min": "—",        "max": "—",        "pii": True},
            {"name": "ORDER_DATE",     "type": "DATE",     "null_pct":  0, "distinct_pct":  12, "min": "2018-01-01","max": "2024-12-15","pii": False},
            {"name": "TOTAL_AMOUNT",   "type": "FLOAT",    "null_pct":  1, "distinct_pct":  78, "min": "0.01",     "max": "99999.99", "pii": False},
            {"name": "STATUS",         "type": "VARCHAR2", "null_pct":  0, "distinct_pct":   0, "min": "CANCELLED","max": "SHIPPED",  "pii": False},
        ],
    },
    {
        "table": "PRODUCTS",
        "row_count": 48_302,
        "sample_size": 10_000,
        "pii_columns": [],
        "columns": [
            {"name": "PRODUCT_ID",   "type": "NUMBER",   "null_pct":  0, "distinct_pct": 100, "min": "1",    "max": "48302", "pii": False},
            {"name": "PRODUCT_NAME", "type": "VARCHAR2", "null_pct":  0, "distinct_pct":  99, "min": "—",    "max": "—",     "pii": False},
            {"name": "CATEGORY",     "type": "VARCHAR2", "null_pct":  5, "distinct_pct":   0, "min": "BOOKS","max": "TOOLS", "pii": False},
            {"name": "PRICE",        "type": "FLOAT",    "null_pct":  0, "distinct_pct":  62, "min": "0.99", "max": "4999.0","pii": False},
            {"name": "STOCK_QTY",    "type": "NUMBER",   "null_pct":  8, "distinct_pct":  14, "min": "0",    "max": "9999",  "pii": False},
        ],
    },
]


# ── Worker thread ─────────────────────────────────────────────────────────────

class ProfilerWorker(QThread):
    progress = pyqtSignal(int, str)
    table_done = pyqtSignal(dict)      # one table profile at a time
    finished = pyqtSignal(list)        # all profiles
    error = pyqtSignal(str)

    def __init__(self, conn: str, schema: str, tables: str, sample: int):
        super().__init__()
        self._conn   = conn
        self._schema = schema
        self._tables = tables
        self._sample = sample

    def run(self):
        import time
        try:
            self.progress.emit(5, "Connecting to database...")
            time.sleep(0.4)

            profiles = SAMPLE_PROFILES
            n = len(profiles)
            results = []

            for i, prof in enumerate(profiles):
                pct = int(10 + 85 * i / n)
                self.progress.emit(pct, f"Profiling {prof['table']}...")
                time.sleep(0.6)
                self.table_done.emit(prof)
                results.append(prof)

            self.progress.emit(100, "Profiling complete")
            self.finished.emit(results)
        except Exception as e:
            self.error.emit(str(e))


# ── Panel ─────────────────────────────────────────────────────────────────────

class DataProfilerPanel(QWidget):
    """
    Data profiling panel with PII detection and column statistics.
    """

    masking_requested = pyqtSignal(object)   # Emits list of profile dicts

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(PANEL_SS)
        self._worker: Optional[ProfilerWorker] = None
        self._results: List[dict] = []
        self._build_ui()

    # ── Build UI ──────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Header
        hdr = QLabel("Data Profiler")
        hdr.setStyleSheet(f"font-size:18px; font-weight:700; color:{C_TEXT};")
        sub = QLabel("Analyze column statistics, detect PII, and assess data quality before migration.")
        sub.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        root.addWidget(hdr)
        root.addWidget(sub)

        # Controls card
        root.addWidget(self._build_controls_card())

        # Progress bar
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setFixedHeight(6)
        self._progress_bar.setVisible(False)
        root.addWidget(self._progress_bar)

        self._progress_lbl = QLabel("")
        self._progress_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:10px;")
        self._progress_lbl.setVisible(False)
        root.addWidget(self._progress_lbl)

        # Scroll area for results
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._results_widget = QWidget()
        self._results_layout = QVBoxLayout(self._results_widget)
        self._results_layout.setContentsMargins(0, 0, 0, 0)
        self._results_layout.setSpacing(12)

        self._placeholder_lbl = QLabel(
            "Connect to a database and click  ▶ Profile Now  to begin."
        )
        self._placeholder_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._placeholder_lbl.setStyleSheet(
            f"color:{C_MUTED}; font-size:13px; padding:60px;"
        )
        self._results_layout.addWidget(self._placeholder_lbl)
        self._results_layout.addStretch()

        scroll.setWidget(self._results_widget)
        root.addWidget(scroll, 1)

        # Action buttons
        root.addWidget(self._build_action_bar())

    def _build_controls_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        lay = QGridLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        lay.addWidget(self._muted("Connection:"), 0, 0)
        self._conn_combo = QComboBox()
        self._conn_combo.addItems([
            "Oracle — prod-db:1521/ORCL",
            "Oracle — staging:1521/STAG",
            "PostgreSQL — localhost:5432/migrated",
        ])
        lay.addWidget(self._conn_combo, 0, 1)

        lay.addWidget(self._muted("Schema:"), 0, 2)
        self._schema_input = QLineEdit("HR")
        self._schema_input.setFixedWidth(100)
        lay.addWidget(self._schema_input, 0, 3)

        lay.addWidget(self._muted("Sample Size:"), 0, 4)
        self._sample_spin = QSpinBox()
        self._sample_spin.setRange(100, 1_000_000)
        self._sample_spin.setValue(10_000)
        self._sample_spin.setSingleStep(1000)
        self._sample_spin.setFixedWidth(100)
        lay.addWidget(self._sample_spin, 0, 5)

        lay.addWidget(self._muted("Tables:"), 0, 6)
        self._tables_combo = QComboBox()
        self._tables_combo.addItems(["All Tables", "EMPLOYEES", "ORDERS", "PRODUCTS"])
        lay.addWidget(self._tables_combo, 0, 7)

        self._profile_btn = QPushButton("▶  Profile Now")
        self._profile_btn.setObjectName("primary")
        self._profile_btn.setFixedHeight(34)
        self._profile_btn.clicked.connect(self._run_profiling)
        lay.addWidget(self._profile_btn, 0, 8)

        lay.setColumnStretch(1, 3)
        return card

    def _build_action_bar(self) -> QWidget:
        bar = QWidget()
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self._export_btn = QPushButton("📄  Export Report")
        self._export_btn.setFixedHeight(32)
        self._export_btn.clicked.connect(self._export_report)
        self._export_btn.setEnabled(False)

        self._masking_btn = QPushButton("🔒  Apply Masking Rules")
        self._masking_btn.setObjectName("orange_btn")
        self._masking_btn.setFixedHeight(32)
        self._masking_btn.clicked.connect(self._apply_masking)
        self._masking_btn.setEnabled(False)

        lay.addWidget(self._export_btn)
        lay.addWidget(self._masking_btn)
        lay.addStretch()

        self._status_lbl = QLabel("No profiling run yet.")
        self._status_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        lay.addWidget(self._status_lbl)

        return bar

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _muted(self, text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        return lbl

    def _clear_results(self):
        while self._results_layout.count():
            item = self._results_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    # ── Profiling logic ───────────────────────────────────────────────────────

    def _run_profiling(self):
        self._profile_btn.setEnabled(False)
        self._profile_btn.setText("⏳  Profiling...")
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(True)
        self._progress_lbl.setVisible(True)
        self._export_btn.setEnabled(False)
        self._masking_btn.setEnabled(False)
        self._results = []
        self._clear_results()
        self._placeholder_lbl = QLabel("Profiling in progress...")
        self._placeholder_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._placeholder_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:13px; padding:40px;")
        self._results_layout.addWidget(self._placeholder_lbl)
        self._results_layout.addStretch()

        self._worker = ProfilerWorker(
            self._conn_combo.currentText(),
            self._schema_input.text().strip() or "HR",
            self._tables_combo.currentText(),
            self._sample_spin.value(),
        )
        self._worker.progress.connect(self._on_progress)
        self._worker.table_done.connect(self._on_table_done)
        self._worker.finished.connect(self._on_finished)
        self._worker.error.connect(self._on_error)
        self._worker.start()

    def _on_progress(self, pct: int, msg: str):
        self._progress_bar.setValue(pct)
        self._progress_lbl.setText(msg)

    def _on_table_done(self, profile: dict):
        """Add one table's results to the scroll area."""
        self._results.append(profile)

        # Remove placeholder on first result
        if len(self._results) == 1:
            self._clear_results()

        card = self._build_table_card(profile)
        self._results_layout.addWidget(card)

    def _on_finished(self, profiles: list):
        self._results_layout.addStretch()
        self._profile_btn.setEnabled(True)
        self._profile_btn.setText("▶  Profile Now")
        self._progress_bar.setVisible(False)
        self._progress_lbl.setVisible(False)
        self._export_btn.setEnabled(True)

        total_pii = sum(len(p["pii_columns"]) for p in profiles)
        self._masking_btn.setEnabled(total_pii > 0)
        self._status_lbl.setText(
            f"Profiled {len(profiles)} tables — {total_pii} PII columns detected."
        )
        self._status_lbl.setStyleSheet(
            f"color:{C_RED if total_pii else C_GREEN}; font-size:11px;"
        )

    def _on_error(self, msg: str):
        self._profile_btn.setEnabled(True)
        self._profile_btn.setText("▶  Profile Now")
        self._progress_bar.setVisible(False)
        self._progress_lbl.setVisible(False)
        self._status_lbl.setText(f"Error: {msg}")
        self._status_lbl.setStyleSheet(f"color:{C_RED}; font-size:11px;")

    def _build_table_card(self, profile: dict) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        card.setContentsMargins(0, 0, 0, 0)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)

        # Table header
        row_count = profile["row_count"]
        sample    = profile["sample_size"]
        pii_cols  = profile["pii_columns"]

        title_row = QHBoxLayout()
        title = QLabel(f"  TABLE: {profile['table']}")
        title.setStyleSheet(f"font-size:13px; font-weight:bold; color:{C_ACCENT};")
        title_row.addWidget(title)
        title_row.addStretch()

        meta = QLabel(f"{row_count:,} rows  ·  sampled {sample:,}")
        meta.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
        title_row.addWidget(meta)
        lay.addLayout(title_row)

        if pii_cols:
            pii_bar = QLabel(
                f"  ⚠  {len(pii_cols)} PII column{'s' if len(pii_cols) != 1 else ''} detected: "
                + ", ".join(pii_cols)
            )
            pii_bar.setStyleSheet(
                f"color:{C_ORANGE}; font-size:11px; font-weight:bold; "
                f"background:{C_ORANGE}15; border:1px solid {C_ORANGE}44; "
                f"border-radius:6px; padding:6px 12px;"
            )
            lay.addWidget(pii_bar)

        # Column table
        tbl = QTableWidget()
        tbl.setColumnCount(7)
        tbl.setHorizontalHeaderLabels(["Column", "Type", "Nulls%", "Distinct%", "Min", "Max", "PII"])
        tbl.setRowCount(len(profile["columns"]))
        tbl.setAlternatingRowColors(True)
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        tbl.verticalHeader().setVisible(False)

        hdr = tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i in range(1, 7):
            hdr.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)

        for row_i, col in enumerate(profile["columns"]):
            def _item(text, color=None, bold=False):
                it = QTableWidgetItem(str(text))
                it.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if color:
                    it.setForeground(QBrush(QColor(color)))
                if bold:
                    f = it.font()
                    f.setBold(True)
                    it.setFont(f)
                return it

            tbl.setItem(row_i, 0, _item(col["name"], C_TEXT if not col["pii"] else C_ORANGE, bold=col["pii"]))
            tbl.setItem(row_i, 1, _item(col["type"], C_MUTED))
            null_pct = col["null_pct"]
            tbl.setItem(row_i, 2, _item(f"{null_pct}%", C_RED if null_pct > 10 else C_TEXT))
            tbl.setItem(row_i, 3, _item(f"{col['distinct_pct']}%"))
            tbl.setItem(row_i, 4, _item(col["min"], C_MUTED))
            tbl.setItem(row_i, 5, _item(col["max"], C_MUTED))
            pii_text = "🔴 PII" if col["pii"] else ""
            tbl.setItem(row_i, 6, _item(pii_text, C_RED if col["pii"] else C_MUTED))

        # Auto-height
        tbl.setFixedHeight(min(300, 34 + len(profile["columns"]) * 30))
        lay.addWidget(tbl)

        return card

    # ── Actions ───────────────────────────────────────────────────────────────

    def _export_report(self):
        if not self._results:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Profiling Report",
            f"profile_report_{datetime.now():%Y%m%d_%H%M}.json",
            "JSON Files (*.json)"
        )
        if path:
            with open(path, "w") as f:
                json.dump(self._results, f, indent=2)
            QMessageBox.information(self, "Exported", f"Report saved to:\n{path}")

    def _apply_masking(self):
        if not self._results:
            return
        self.masking_requested.emit(self._results)
        pii_tables = [p["table"] for p in self._results if p["pii_columns"]]
        QMessageBox.information(
            self, "Masking Rules",
            f"Masking rules will be applied to PII columns in:\n"
            + "\n".join(f"  • {t}" for t in pii_tables)
            + "\n\nConnect to target and run migration to activate masking."
        )
