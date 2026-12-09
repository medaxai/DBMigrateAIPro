"""
Migration Engine Panel — complete Migration + CDC workspace.

Sections:
  1. Source & Target summary
  2. Table selection
  3. Migration settings (parallel, batch, workers)
  4. CDC Configuration (mode, poll, source type, prerequisites)
  5. Controls (Start / Stop / Pause)
  6. Live progress (per-table bars, throughput, ETA)
"""
from __future__ import annotations
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QCheckBox, QComboBox, QSpinBox, QFrame,
    QScrollArea, QProgressBar, QTableWidget, QTableWidgetItem,
    QHeaderView,
)

_S = "QGroupBox {{ background:#0a0e17; border:1px solid {bc}; border-radius:8px; margin-top:12px; padding-top:20px; }} QGroupBox::title {{ color:{tc}; font-size:14px; font-weight:bold; subcontrol-origin:margin; left:12px; padding:0 6px; }}"
_LBL = "color:#8b949e; font-size:12px;"
_SPIN = "QSpinBox { background:#080e1a; border:1px solid #1e2d45; border-radius:5px; padding:4px 8px; color:#dce3f0; font-size:13px; } QSpinBox:focus { border-color:#f97316; }"
_COMBO = "QComboBox { background:#080e1a; border:1px solid #1e2d45; border-radius:5px; padding:5px 10px; color:#dce3f0; font-size:13px; } QComboBox:focus { border-color:#f97316; } QComboBox QAbstractItemView { background:#0d1018; color:#dce3f0; selection-background-color:#1a56db; }"
_CHK = "QCheckBox { color:#c9d1d9; font-size:13px; spacing:6px; } QCheckBox::indicator { width:16px; height:16px; border-radius:4px; border:1px solid #30363d; background:#0d1018; } QCheckBox::indicator:checked { background:#f97316; border-color:#f97316; }"
_BTN_GREEN = "QPushButton { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #3fb950, stop:1 #238636); color:#fff; font-weight:bold; font-size:14px; border:none; border-radius:8px; padding:12px 20px; } QPushButton:hover { background:#3fb950; } QPushButton:disabled { background:#1a2035; color:#3a4560; }"
_BTN_RED = "QPushButton { background:#da3633; color:#fff; font-weight:bold; font-size:13px; border:none; border-radius:8px; padding:10px 18px; } QPushButton:hover { background:#f85149; }"
_BTN_BLUE = "QPushButton { background:#1a56db; color:#fff; font-size:12px; border:none; border-radius:6px; padding:8px 14px; } QPushButton:hover { background:#2563eb; }"


class MigrationEnginePanel(QWidget):
    start_requested = pyqtSignal(dict)
    stop_requested = pyqtSignal()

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

        # Title
        title = QLabel("Migration Engine")
        title.setStyleSheet("color:#f97316; font-size:22px; font-weight:bold; padding-bottom:4px;")
        lay.addWidget(title)
        sub = QLabel("Configure and run database migration with optional CDC replication")
        sub.setStyleSheet("color:#6b7591; font-size:12px; padding-bottom:8px;")
        lay.addWidget(sub)

        # ═══════════════════════════════════════════
        # SECTION 1: MIGRATION MODE & SETTINGS
        # ═══════════════════════════════════════════
        g1 = QGroupBox("MIGRATION SETTINGS")
        g1.setStyleSheet(_S.format(bc="#1e2535", tc="#f97316"))
        v1 = QVBoxLayout(g1)
        v1.setSpacing(10)

        r = QHBoxLayout()
        r.addWidget(self._lbl("Migration Mode:"))
        self.mode = QComboBox()
        self.mode.addItems(["Initial Load (Full Copy)", "Initial Load + CDC", "CDC Only", "ETL Pipeline"])
        self.mode.setCurrentIndex(1)
        self.mode.setStyleSheet(_COMBO)
        self.mode.setFixedHeight(34)
        r.addWidget(self.mode, 1)
        v1.addLayout(r)

        # Parallelism row
        r = QHBoxLayout()
        self.parallel_spin = self._add_spin("Parallel Tables:", 4, 1, 16, r)
        self.workers_spin = self._add_spin("Workers/Table:", 0, 0, 256, r, auto=True)
        self.batch_spin = self._add_spin("Batch Size:", 0, 0, 1000000, r, auto=True, step=10000)
        r.addStretch()
        v1.addLayout(r)

        # Options
        r = QHBoxLayout()
        self.chk_drop = QCheckBox("Drop target tables before load")
        self.chk_drop.setChecked(True)
        self.chk_drop.setStyleSheet(_CHK)
        r.addWidget(self.chk_drop)
        self.chk_validate = QCheckBox("Validate after migration")
        self.chk_validate.setStyleSheet(_CHK)
        r.addWidget(self.chk_validate)
        r.addStretch()
        v1.addLayout(r)

        lay.addWidget(g1)

        # ═══════════════════════════════════════════
        # SECTION 2: CDC CONFIGURATION
        # ═══════════════════════════════════════════
        g2 = QGroupBox("CDC CONFIGURATION")
        g2.setStyleSheet(_S.format(bc="#2d1e53", tc="#9d6fff"))
        v2 = QVBoxLayout(g2)
        v2.setSpacing(10)

        r = QHBoxLayout()
        r.addWidget(self._lbl("CDC Source:"))
        self.cdc_source = QComboBox()
        self.cdc_source.addItems(["Oracle LogMiner (Redo Logs)", "PostgreSQL WAL (Logical Replication)", "MySQL Binlog"])
        self.cdc_source.setStyleSheet(_COMBO)
        self.cdc_source.setFixedHeight(34)
        r.addWidget(self.cdc_source, 1)
        v2.addLayout(r)

        r = QHBoxLayout()
        self.poll_spin = self._add_spin("Poll Interval (s):", 5, 1, 60, r)
        self.cdc_batch_spin = self._add_spin("CDC Batch Size:", 100, 10, 10000, r)
        r.addStretch()
        v2.addLayout(r)

        # CDC tracked fields
        info = QLabel(
            "Tracked Fields:  Transaction ID  |  SCN / LSN / Timestamp  |  Operation (I/U/D)  |  "
            "Before & After Image  |  Table & Schema  |  Commit TS  |  Primary Key  |  "
            "Column Changes  |  Sequence ID  |  Error Code"
        )
        info.setStyleSheet("color:#4a5568; font-size:11px; padding:6px; background:#0a0e17; border:1px solid #1e2535; border-radius:6px;")
        info.setWordWrap(True)
        v2.addWidget(info)

        # Prerequisites
        r = QHBoxLayout()
        prereq_btn = QPushButton("Check Prerequisites")
        prereq_btn.setStyleSheet(_BTN_BLUE)
        prereq_btn.setFixedHeight(34)
        r.addWidget(prereq_btn)
        supp_btn = QPushButton("Enable Supplemental Logging")
        supp_btn.setStyleSheet(_BTN_BLUE)
        supp_btn.setFixedHeight(34)
        r.addWidget(supp_btn)
        r.addStretch()
        v2.addLayout(r)

        lay.addWidget(g2)

        # ═══════════════════════════════════════════
        # SECTION 3: LIVE PROGRESS
        # ═══════════════════════════════════════════
        g3 = QGroupBox("LIVE PROGRESS")
        g3.setStyleSheet(_S.format(bc="#1e2535", tc="#3fb950"))
        v3 = QVBoxLayout(g3)
        v3.setSpacing(8)

        # KPI row
        kpi = QHBoxLayout()
        kpi.setSpacing(10)
        self.kpi_throughput = self._kpi("--", "Throughput", "#f97316", kpi)
        self.kpi_lag = self._kpi("--", "CDC Lag", "#e3b341", kpi)
        self.kpi_errors = self._kpi("0", "Errors", "#f85149", kpi)
        self.kpi_eta = self._kpi("--", "ETA", "#8b949e", kpi)
        v3.addLayout(kpi)

        # Overall progress
        self.overall_bar = QProgressBar()
        self.overall_bar.setValue(0)
        self.overall_bar.setFixedHeight(24)
        self.overall_bar.setStyleSheet(
            "QProgressBar { background:#0d1018; border:1px solid #1e2535; border-radius:6px; text-align:center; color:#c9d1d9; font-size:12px; }"
            "QProgressBar::chunk { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #f97316, stop:1 #3fb950); border-radius:5px; }"
        )
        self.overall_bar.setFormat("Migration Progress: %p%")
        v3.addWidget(self.overall_bar)

        # Per-table status
        self.table_status = QTableWidget(0, 5)
        self.table_status.setHorizontalHeaderLabels(["Table", "Status", "Rows", "Speed", "Elapsed"])
        self.table_status.horizontalHeader().setStretchLastSection(True)
        self.table_status.setAlternatingRowColors(True)
        self.table_status.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table_status.setFixedHeight(180)
        self.table_status.setStyleSheet(
            "QTableWidget { background:#07090f; color:#8e9ab5; gridline-color:#1e2535; font-size:12px; }"
            "QHeaderView::section { background:#0d1018; color:#6b7591; padding:5px; border:none; font-size:12px; }"
        )
        v3.addWidget(self.table_status)

        # Status label
        self.status_label = QLabel("IDLE — Configure settings and click Start")
        self.status_label.setStyleSheet("color:#6b7591; font-size:14px; font-weight:bold; padding:6px;")
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v3.addWidget(self.status_label)

        lay.addWidget(g3)

        # ═══════════════════════════════════════════
        # SECTION 4: ACTION BUTTONS
        # ═══════════════════════════════════════════
        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)
        self.start_btn = QPushButton("Start Migration + CDC")
        self.start_btn.setStyleSheet(_BTN_GREEN)
        self.start_btn.setFixedHeight(48)
        self.start_btn.clicked.connect(self._on_start)
        btn_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setStyleSheet(_BTN_RED)
        self.stop_btn.setFixedHeight(48)
        self.stop_btn.setFixedWidth(100)
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._on_stop)
        btn_row.addWidget(self.stop_btn)
        lay.addLayout(btn_row)

        lay.addStretch()
        scroll.setWidget(inner)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(scroll)

    # ── Helpers ──────────────────────────────────
    def _lbl(self, text):
        l = QLabel(text)
        l.setStyleSheet(_LBL)
        return l

    def _add_spin(self, label, default, min_v, max_v, parent, auto=False, step=1):
        parent.addWidget(self._lbl(label))
        s = QSpinBox()
        s.setRange(min_v, max_v)
        s.setValue(default)
        s.setFixedWidth(90)
        s.setFixedHeight(30)
        s.setSingleStep(step)
        s.setStyleSheet(_SPIN)
        if auto:
            s.setSpecialValueText("Auto")
        parent.addWidget(s)
        return s

    def _kpi(self, value, label, color, parent):
        frame = QFrame()
        frame.setStyleSheet(f"QFrame {{ background:#080e1a; border:1px solid #1e2535; border-radius:8px; }}")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(8, 6, 8, 6)
        val = QLabel(value)
        val.setStyleSheet(f"color:{color}; font-size:20px; font-weight:bold;")
        val.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl = QLabel(label)
        lbl.setStyleSheet("color:#4a5568; font-size:10px; font-weight:600;")
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        fl.addWidget(val)
        fl.addWidget(lbl)
        parent.addWidget(frame)
        return val

    def get_settings(self):
        mode_map = {0: "initial", 1: "initial+cdc", 2: "cdc", 3: "etl"}
        return {
            "mode": mode_map.get(self.mode.currentIndex(), "initial+cdc"),
            "parallel_tables": self.parallel_spin.value(),
            "num_workers": self.workers_spin.value() or 64,
            "batch_size": self.batch_spin.value() or 10_000,
            "drop_target": self.chk_drop.isChecked(),
            "validate": self.chk_validate.isChecked(),
            "poll_interval": self.poll_spin.value(),
            "cdc_batch": self.cdc_batch_spin.value(),
        }

    def _on_start(self):
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.status_label.setText("RUNNING")
        self.status_label.setStyleSheet("color:#f97316; font-size:14px; font-weight:bold; padding:6px;")
        self.start_requested.emit(self.get_settings())

    def _on_stop(self):
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.status_label.setText("STOPPED")
        self.status_label.setStyleSheet("color:#f85149; font-size:14px; font-weight:bold; padding:6px;")
        self.stop_requested.emit()
