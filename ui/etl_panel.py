"""
ETL Panel — Transformations & Streaming workspace.

Sections:
  1. Transformation Rules (column mapping, masking, enrichment)
  2. SQL Filter & Type Mapping
  3. ETL + CDC Streaming mode
  4. Scheduling (batch/streaming)
  5. Pipeline Status
"""
from __future__ import annotations
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QCheckBox, QComboBox, QSpinBox, QLineEdit,
    QFrame, QScrollArea, QTextEdit, QTableWidget, QTableWidgetItem,
)

_S = "QGroupBox {{ background:#0a0e17; border:1px solid {bc}; border-radius:8px; margin-top:12px; padding-top:20px; }} QGroupBox::title {{ color:{tc}; font-size:14px; font-weight:bold; subcontrol-origin:margin; left:12px; padding:0 6px; }}"
_LBL = "color:#8b949e; font-size:12px;"
_CHK = "QCheckBox { color:#c9d1d9; font-size:13px; spacing:6px; } QCheckBox::indicator { width:16px; height:16px; border-radius:4px; border:1px solid #30363d; background:#0d1018; } QCheckBox::indicator:checked { background:#d2a8ff; border-color:#d2a8ff; }"
_COMBO = "QComboBox { background:#080e1a; border:1px solid #1e2d45; border-radius:5px; padding:5px 10px; color:#dce3f0; font-size:13px; } QComboBox:focus { border-color:#d2a8ff; } QComboBox QAbstractItemView { background:#0d1018; color:#dce3f0; }"
_INPUT = "QLineEdit { background:#080e1a; border:1px solid #1e2d45; border-radius:5px; padding:6px 10px; color:#dce3f0; font-size:13px; } QLineEdit:focus { border-color:#d2a8ff; }"
_BTN_PURPLE = "QPushButton { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #9d6fff, stop:1 #7c3aed); color:#fff; font-weight:bold; font-size:14px; border:none; border-radius:8px; padding:12px 20px; } QPushButton:hover { background:#9d6fff; } QPushButton:disabled { background:#1a2035; color:#3a4560; }"
_BTN_SMALL = "QPushButton { background:#1a1a2e; border:1px solid #30363d; color:#d2a8ff; font-size:12px; border-radius:6px; padding:8px 14px; } QPushButton:hover { background:#252540; border-color:#d2a8ff; }"


class ETLPanel(QWidget):
    apply_requested = pyqtSignal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()

    def _build_ui(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea{background:#0d1018;border:none;} QScrollBar:vertical{background:#080b11;width:8px;border-radius:4px;} QScrollBar::handle:vertical{background:#2c3547;border-radius:4px;}")
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setSpacing(10)
        lay.setContentsMargins(16, 16, 16, 16)

        title = QLabel("ETL — Extract, Transform, Load")
        title.setStyleSheet("color:#d2a8ff; font-size:22px; font-weight:bold; padding-bottom:4px;")
        lay.addWidget(title)
        sub = QLabel("Configure data transformations, masking, enrichment, and streaming ETL pipelines")
        sub.setStyleSheet("color:#6b7591; font-size:12px; padding-bottom:8px;")
        lay.addWidget(sub)

        # ═══════════════════════════════════════════
        # SECTION 1: TRANSFORMATION RULES
        # ═══════════════════════════════════════════
        g1 = QGroupBox("TRANSFORMATION RULES")
        g1.setStyleSheet(_S.format(bc="#2d1e53", tc="#d2a8ff"))
        v1 = QVBoxLayout(g1)
        v1.setSpacing(10)

        r = QHBoxLayout()
        self.chk_col_map = QCheckBox("Column Mapping")
        self.chk_col_map.setStyleSheet(_CHK)
        self.chk_col_map.setToolTip("Map source columns to different target column names")
        r.addWidget(self.chk_col_map)
        self.chk_mask = QCheckBox("Data Masking (PII)")
        self.chk_mask.setStyleSheet(_CHK)
        self.chk_mask.setToolTip("Mask sensitive data: email, phone, SSN, credit card")
        r.addWidget(self.chk_mask)
        self.chk_enrich = QCheckBox("Data Enrichment")
        self.chk_enrich.setStyleSheet(_CHK)
        self.chk_enrich.setToolTip("Add computed columns or lookup values during migration")
        r.addWidget(self.chk_enrich)
        r.addStretch()
        v1.addLayout(r)

        r = QHBoxLayout()
        self.chk_dedup = QCheckBox("Deduplication")
        self.chk_dedup.setStyleSheet(_CHK)
        r.addWidget(self.chk_dedup)
        self.chk_cast = QCheckBox("Type Casting")
        self.chk_cast.setStyleSheet(_CHK)
        r.addWidget(self.chk_cast)
        self.chk_null_handle = QCheckBox("NULL Handling")
        self.chk_null_handle.setStyleSheet(_CHK)
        r.addWidget(self.chk_null_handle)
        r.addStretch()
        v1.addLayout(r)

        # Column mapping table
        map_btn = QPushButton("Open Column Mapper")
        map_btn.setStyleSheet(_BTN_SMALL)
        map_btn.setFixedHeight(32)
        v1.addWidget(map_btn)

        lay.addWidget(g1)

        # ═══════════════════════════════════════════
        # SECTION 2: SQL FILTER & TYPE MAPPING
        # ═══════════════════════════════════════════
        g2 = QGroupBox("FILTERS & TYPE MAPPING")
        g2.setStyleSheet(_S.format(bc="#1e2535", tc="#79c0ff"))
        v2 = QVBoxLayout(g2)
        v2.setSpacing(10)

        v2.addWidget(QLabel("SQL WHERE Filter:"))
        self.sql_filter = QLineEdit()
        self.sql_filter.setPlaceholderText("e.g. status = 'ACTIVE' AND created_date > '2024-01-01'")
        self.sql_filter.setFixedHeight(34)
        self.sql_filter.setStyleSheet(_INPUT)
        v2.addWidget(self.sql_filter)

        r = QHBoxLayout()
        r.addWidget(self._lbl("Type Mapping:"))
        self.type_map = QComboBox()
        self.type_map.addItems(["Auto (Oracle -> PostgreSQL)", "Auto (MySQL -> PostgreSQL)", "Auto (MSSQL -> PostgreSQL)", "Custom Mapping"])
        self.type_map.setStyleSheet(_COMBO)
        self.type_map.setFixedHeight(34)
        r.addWidget(self.type_map, 1)
        v2.addLayout(r)

        edit_map_btn = QPushButton("Edit Type Mappings")
        edit_map_btn.setStyleSheet(_BTN_SMALL)
        edit_map_btn.setFixedHeight(32)
        v2.addWidget(edit_map_btn)

        lay.addWidget(g2)

        # ═══════════════════════════════════════════
        # SECTION 3: ETL + CDC STREAMING
        # ═══════════════════════════════════════════
        g3 = QGroupBox("ETL + CDC STREAMING")
        g3.setStyleSheet(_S.format(bc="#1e3520", tc="#3fb950"))
        v3 = QVBoxLayout(g3)
        v3.setSpacing(10)

        r = QHBoxLayout()
        self.chk_streaming = QCheckBox("Enable Streaming ETL with CDC")
        self.chk_streaming.setStyleSheet(_CHK.replace("#d2a8ff", "#3fb950"))
        self.chk_streaming.setToolTip("Apply transformations on real-time CDC events")
        r.addWidget(self.chk_streaming)
        r.addStretch()
        v3.addLayout(r)

        r = QHBoxLayout()
        r.addWidget(self._lbl("Pipeline Mode:"))
        self.pipeline_mode = QComboBox()
        self.pipeline_mode.addItems(["Batch (one-time)", "Streaming (continuous)", "Batch + Streaming"])
        self.pipeline_mode.setStyleSheet(_COMBO)
        self.pipeline_mode.setFixedHeight(34)
        r.addWidget(self.pipeline_mode, 1)
        v3.addLayout(r)

        r = QHBoxLayout()
        r.addWidget(self._lbl("Schedule:"))
        self.schedule = QComboBox()
        self.schedule.addItems(["Run Once (Manual)", "Every Hour", "Every 6 Hours", "Daily", "Weekly", "Custom Cron"])
        self.schedule.setStyleSheet(_COMBO)
        self.schedule.setFixedHeight(34)
        r.addWidget(self.schedule, 1)
        v3.addLayout(r)

        lay.addWidget(g3)

        # ═══════════════════════════════════════════
        # SECTION 4: PIPELINE STATUS
        # ═══════════════════════════════════════════
        g4 = QGroupBox("PIPELINE STATUS")
        g4.setStyleSheet(_S.format(bc="#1e2535", tc="#e3b341"))
        v4 = QVBoxLayout(g4)
        v4.setSpacing(8)

        self.status_label = QLabel("NO PIPELINE CONFIGURED")
        self.status_label.setStyleSheet("color:#6b7591; font-size:14px; font-weight:bold; padding:8px;")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v4.addWidget(self.status_label)

        # Steps list
        steps_info = QLabel(
            "ETL Pipeline Steps:\n"
            "  1. Extract  — Read from source (Oracle/MySQL/PG)\n"
            "  2. Transform — Apply column mappings, masking, enrichment\n"
            "  3. Load     — Write to target (PostgreSQL/Aurora)\n"
            "  4. Validate — Row count + checksum verification\n"
            "  5. CDC      — Continue with real-time streaming (if enabled)"
        )
        steps_info.setStyleSheet("color:#4a5568; font-size:12px; padding:8px; background:#0a0e17; border:1px solid #1e2535; border-radius:6px;")
        steps_info.setWordWrap(True)
        v4.addWidget(steps_info)

        lay.addWidget(g4)

        # ═══════════════════════════════════════════
        # ACTION BUTTONS
        # ═══════════════════════════════════════════
        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)
        self.apply_btn = QPushButton("Apply ETL Configuration")
        self.apply_btn.setStyleSheet(_BTN_PURPLE)
        self.apply_btn.setFixedHeight(48)
        self.apply_btn.clicked.connect(self._on_apply)
        btn_row.addWidget(self.apply_btn)
        lay.addLayout(btn_row)

        lay.addStretch()
        scroll.setWidget(inner)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(scroll)

    def _lbl(self, text):
        l = QLabel(text)
        l.setStyleSheet(_LBL)
        return l

    def get_settings(self):
        return {
            "column_mapping": self.chk_col_map.isChecked(),
            "data_masking": self.chk_mask.isChecked(),
            "data_enrichment": self.chk_enrich.isChecked(),
            "deduplication": self.chk_dedup.isChecked(),
            "type_casting": self.chk_cast.isChecked(),
            "null_handling": self.chk_null_handle.isChecked(),
            "sql_filter": self.sql_filter.text().strip(),
            "streaming_cdc": self.chk_streaming.isChecked(),
            "pipeline_mode": self.pipeline_mode.currentText(),
            "schedule": self.schedule.currentText(),
        }

    def _on_apply(self):
        self.status_label.setText("ETL CONFIGURATION APPLIED")
        self.status_label.setStyleSheet("color:#3fb950; font-size:14px; font-weight:bold; padding:8px;")
        self.apply_requested.emit(self.get_settings())
