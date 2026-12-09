"""
Migrate with CDC & ETL — standalone panel.

Opens as a popup window from the top toolbar. Contains:
  1. Migration Engine settings
  2. CDC Engine configuration
  3. ETL Transformation rules
  4. Validation options
  5. Live Monitoring metrics
  6. Start/Stop controls
  7. CDC Issue Diagnostics
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QGroupBox, QCheckBox, QComboBox, QSpinBox, QLineEdit,
    QFrame, QScrollArea,
)


class MigrateCDCPanel(QWidget):
    """Unified Migration + CDC + ETL panel."""

    # Signals emitted to MainWindow
    start_requested = pyqtSignal(dict)   # settings dict
    stop_requested  = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._build_ui()

    # ── Styles ────────────────────────────────────────────────────
    _SECTION = (
        "QGroupBox { background:#0a0e17; border:1px solid #1e2535; "
        "border-radius:6px; margin-top:10px; padding-top:18px; }"
        "QGroupBox::title { color:#f97316; font-size:10px; font-weight:bold; "
        "subcontrol-origin:margin; left:10px; padding:0 4px; letter-spacing:0.04em; }"
    )
    _LBL = "color:#6b7591; font-size:9px; letter-spacing:0.03em;"
    _SPIN = (
        "QSpinBox { background:#080e1a; border:1px solid #1e2d45; "
        "border-radius:4px; padding:2px 6px; color:#dce3f0; font-size:10px; }"
        "QSpinBox:focus { border-color:#f97316; }"
    )
    _COMBO = (
        "QComboBox { background:#080e1a; border:1px solid #1e2d45; "
        "border-radius:4px; padding:3px 8px; color:#dce3f0; font-size:10px; }"
        "QComboBox:focus { border-color:#f97316; }"
        "QComboBox QAbstractItemView { background:#0d1018; color:#dce3f0; "
        "selection-background-color:#1a56db; }"
    )
    _CHK = (
        "QCheckBox { color:#c9d1d9; font-size:10px; spacing:5px; }"
        "QCheckBox::indicator { width:13px; height:13px; border-radius:3px; "
        "border:1px solid #30363d; background:#0d1018; }"
        "QCheckBox::indicator:checked { background:#f97316; border-color:#f97316; }"
    )
    _METRIC = (
        "QLabel { background:#080e1a; border:1px solid #1e2535; border-radius:5px; "
        "padding:4px 8px; color:#f97316; font-size:14px; font-weight:bold; }"
    )

    def _build_ui(self):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet(
            "QScrollArea { background:#0d1018; border:none; }"
            "QScrollBar:vertical { background:#080b11; width:6px; border-radius:3px; }"
            "QScrollBar::handle:vertical { background:#2c3547; border-radius:3px; }"
        )

        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setSpacing(6)
        lay.setContentsMargins(10, 10, 10, 10)

        # ═══════════════════════════════════════════════════════
        # 1. MIGRATION ENGINE
        # ═══════════════════════════════════════════════════════
        g1 = QGroupBox("MIGRATION ENGINE")
        g1.setStyleSheet(self._SECTION)
        v1 = QVBoxLayout(g1)
        v1.setSpacing(5)

        # Mode
        r = QHBoxLayout()
        r.addWidget(self._lbl("Mode:"))
        self.mode_combo = QComboBox()
        self.mode_combo.addItems([
            "Initial Load (Full Copy)",
            "Initial Load + CDC",
            "CDC Only (No Copy)",
            "ETL Pipeline",
        ])
        self.mode_combo.setCurrentIndex(1)
        self.mode_combo.setStyleSheet(self._COMBO)
        self.mode_combo.setFixedHeight(26)
        r.addWidget(self.mode_combo, 1)
        v1.addLayout(r)

        # Parallelism
        r = QHBoxLayout()
        self.tables_spin = self._spin("Tables:", 4, 1, 16, "Concurrent tables", r)
        self.workers_spin = self._spin("Workers:", 0, 0, 256, "Per-table workers (0=Auto)", r)
        self.batch_spin = self._spin("Batch:", 0, 0, 1000000, "Rows per batch (0=Auto)", r)
        if self.workers_spin:
            self.workers_spin.setSpecialValueText("Auto")
        if self.batch_spin:
            self.batch_spin.setSpecialValueText("Auto")
            self.batch_spin.setSingleStep(10000)
        r.addStretch()
        v1.addLayout(r)

        # Options
        r = QHBoxLayout()
        self.chk_drop = QCheckBox("Drop target tables")
        self.chk_drop.setChecked(True)
        self.chk_drop.setStyleSheet(self._CHK)
        r.addWidget(self.chk_drop)
        self.chk_validate = QCheckBox("Validate after load")
        self.chk_validate.setStyleSheet(self._CHK)
        r.addWidget(self.chk_validate)
        r.addStretch()
        v1.addLayout(r)

        # Source type
        r = QHBoxLayout()
        r.addWidget(self._lbl("Source:"))
        self.source_combo = QComboBox()
        self.source_combo.addItems([
            "Oracle LogMiner (Redo Logs)",
            "PostgreSQL WAL (Logical Replication)",
            "MySQL Binlog",
        ])
        self.source_combo.setStyleSheet(self._COMBO)
        self.source_combo.setFixedHeight(24)
        r.addWidget(self.source_combo, 1)
        v1.addLayout(r)

        lay.addWidget(g1)

        # ═══════════════════════════════════════════════════════
        # 2. CDC ENGINE
        # ═══════════════════════════════════════════════════════
        g2 = QGroupBox("CDC ENGINE (Change Data Capture)")
        g2.setStyleSheet(self._SECTION)
        v2 = QVBoxLayout(g2)
        v2.setSpacing(5)

        r = QHBoxLayout()
        self.poll_spin = self._spin("Poll (s):", 5, 1, 60, "LogMiner poll interval", r)
        self.cdc_batch_spin = self._spin("Batch:", 100, 10, 10000, "Events per commit", r)
        r.addStretch()
        v2.addLayout(r)

        info = QLabel(
            "Tracked: TxnID | SCN/LSN | Operation | Before/After Image | Table | Schema | "
            "Commit TS | PK | Column Changes | Sequence"
        )
        info.setStyleSheet("color:#3a4560; font-size:8px; padding:2px;")
        info.setWordWrap(True)
        v2.addWidget(info)

        lay.addWidget(g2)

        # ═══════════════════════════════════════════════════════
        # 3. ETL TRANSFORMATION RULES
        # ═══════════════════════════════════════════════════════
        g3 = QGroupBox("ETL TRANSFORMATION RULES")
        g3.setStyleSheet(self._SECTION)
        v3 = QVBoxLayout(g3)
        v3.setSpacing(5)

        r = QHBoxLayout()
        self.chk_col_map = QCheckBox("Column Mapping")
        self.chk_col_map.setStyleSheet(self._CHK)
        r.addWidget(self.chk_col_map)
        self.chk_mask = QCheckBox("Data Masking")
        self.chk_mask.setStyleSheet(self._CHK)
        r.addWidget(self.chk_mask)
        self.chk_enrich = QCheckBox("Data Enrichment")
        self.chk_enrich.setStyleSheet(self._CHK)
        r.addWidget(self.chk_enrich)
        r.addStretch()
        v3.addLayout(r)

        r = QHBoxLayout()
        r.addWidget(self._lbl("SQL Filter:"))
        self.sql_filter = QLineEdit()
        self.sql_filter.setPlaceholderText("e.g. status = 'ACTIVE' AND created_date > '2024-01-01'")
        self.sql_filter.setFixedHeight(24)
        self.sql_filter.setStyleSheet(
            "QLineEdit { background:#080e1a; border:1px solid #1e2d45; "
            "border-radius:4px; padding:2px 8px; color:#dce3f0; font-size:10px; }"
            "QLineEdit:focus { border-color:#f97316; }"
        )
        r.addWidget(self.sql_filter, 1)
        v3.addLayout(r)

        r = QHBoxLayout()
        r.addWidget(self._lbl("Type Map:"))
        self.type_map_combo = QComboBox()
        self.type_map_combo.addItems([
            "Auto (Oracle -> PostgreSQL)",
            "Auto (MySQL -> PostgreSQL)",
            "Custom Mapping",
        ])
        self.type_map_combo.setStyleSheet(self._COMBO)
        self.type_map_combo.setFixedHeight(24)
        r.addWidget(self.type_map_combo, 1)
        v3.addLayout(r)

        lay.addWidget(g3)

        # ═══════════════════════════════════════════════════════
        # 4. VALIDATION ENGINE
        # ═══════════════════════════════════════════════════════
        g4 = QGroupBox("VALIDATION ENGINE")
        g4.setStyleSheet(self._SECTION)
        v4 = QVBoxLayout(g4)
        v4.setSpacing(5)

        r = QHBoxLayout()
        self.chk_val_count = QCheckBox("Row Count")
        self.chk_val_count.setChecked(True)
        self.chk_val_count.setStyleSheet(self._CHK)
        r.addWidget(self.chk_val_count)
        self.chk_val_checksum = QCheckBox("Column Checksum")
        self.chk_val_checksum.setStyleSheet(self._CHK)
        r.addWidget(self.chk_val_checksum)
        self.chk_val_sample = QCheckBox("Sample Rows")
        self.chk_val_sample.setStyleSheet(self._CHK)
        r.addWidget(self.chk_val_sample)
        self.chk_val_schema = QCheckBox("Schema Compare")
        self.chk_val_schema.setChecked(True)
        self.chk_val_schema.setStyleSheet(self._CHK)
        r.addWidget(self.chk_val_schema)
        r.addStretch()
        v4.addLayout(r)

        lay.addWidget(g4)

        # ═══════════════════════════════════════════════════════
        # 5. LIVE MONITORING
        # ═══════════════════════════════════════════════════════
        g5 = QGroupBox("LIVE MONITORING")
        g5.setStyleSheet(self._SECTION)
        v5 = QVBoxLayout(g5)
        v5.setSpacing(4)

        # Row 1: Throughput, Lag, Errors
        mr1 = QHBoxLayout()
        mr1.setSpacing(6)
        self.metric_throughput = self._metric_tile("--", mr1)
        self.metric_lag = self._metric_tile("--", mr1)
        self.metric_errors = self._metric_tile("0", mr1, color="#f85149")
        v5.addLayout(mr1)

        lr1 = QHBoxLayout()
        for t in ["Throughput", "CDC Lag", "Errors"]:
            lr1.addWidget(self._center_lbl(t))
        v5.addLayout(lr1)

        # Row 2: INSERT, UPDATE, DELETE
        mr2 = QHBoxLayout()
        mr2.setSpacing(6)
        self.metric_inserts = self._metric_tile("0", mr2, color="#3fb950")
        self.metric_updates = self._metric_tile("0", mr2, color="#e3b341")
        self.metric_deletes = self._metric_tile("0", mr2, color="#f85149")
        v5.addLayout(mr2)

        lr2 = QHBoxLayout()
        for t in ["INSERT", "UPDATE", "DELETE"]:
            lr2.addWidget(self._center_lbl(t))
        v5.addLayout(lr2)

        # Status
        self.status_label = QLabel("IDLE")
        self.status_label.setStyleSheet(
            "color:#555; font-size:11px; font-weight:bold; padding:4px;"
        )
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        v5.addWidget(self.status_label)

        lay.addWidget(g5)

        # ═══════════════════════════════════════════════════════
        # 6. ACTION BUTTONS
        # ═══════════════════════════════════════════════════════
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.start_btn = QPushButton("Start Migration + CDC")
        self.start_btn.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "stop:0 #3fb950, stop:1 #238636); color:#ffffff; font-weight:bold; "
            "font-size:12px; border:none; border-radius:6px; padding:10px 16px; }"
            "QPushButton:hover { background:#3fb950; }"
            "QPushButton:disabled { background:#1a2035; color:#3a4560; }"
        )
        self.start_btn.setFixedHeight(42)
        self.start_btn.clicked.connect(self._on_start)
        btn_row.addWidget(self.start_btn)

        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setStyleSheet(
            "QPushButton { background:#da3633; color:#ffffff; font-weight:bold; "
            "font-size:11px; border:none; border-radius:6px; padding:8px 16px; }"
            "QPushButton:hover { background:#f85149; }"
        )
        self.stop_btn.setFixedHeight(42)
        self.stop_btn.setFixedWidth(80)
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._on_stop)
        btn_row.addWidget(self.stop_btn)

        lay.addLayout(btn_row)

        # ═══════════════════════════════════════════════════════
        # 7. CDC ISSUE DIAGNOSTICS
        # ═══════════════════════════════════════════════════════
        g6 = QGroupBox("CDC ISSUE DIAGNOSTICS")
        g6.setStyleSheet(self._SECTION)
        v6 = QVBoxLayout(g6)
        diag = QLabel(
            "If DML metrics not reflecting, check:\n"
            "1. LogMiner connected? (Process Log)\n"
            "2. PostgresApplier connected? (schema correct?)\n"
            "3. First event logged? (do test INSERT on source)\n"
            "4. Apply errors? (column case, table not found)\n"
            "5. Poll interval (default 5s) + processing delay"
        )
        diag.setStyleSheet("color:#4a5568; font-size:9px;")
        diag.setWordWrap(True)
        v6.addWidget(diag)
        lay.addWidget(g6)

        lay.addStretch()

        scroll.setWidget(inner)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(scroll)

    # ── Helpers ───────────────────────────────────────────────
    def _lbl(self, text):
        l = QLabel(text)
        l.setStyleSheet(self._LBL)
        return l

    def _spin(self, label, default, min_v, max_v, tip, parent_layout):
        parent_layout.addWidget(self._lbl(label))
        s = QSpinBox()
        s.setRange(min_v, max_v)
        s.setValue(default)
        s.setToolTip(tip)
        s.setFixedWidth(65)
        s.setFixedHeight(24)
        s.setStyleSheet(self._SPIN)
        parent_layout.addWidget(s)
        return s

    def _metric_tile(self, text, parent_layout, color="#f97316"):
        l = QLabel(text)
        style = self._METRIC.replace("#f97316", color)
        l.setStyleSheet(style)
        l.setAlignment(Qt.AlignmentFlag.AlignCenter)
        l.setFixedHeight(40)
        parent_layout.addWidget(l)
        return l

    def _center_lbl(self, text):
        l = QLabel(text)
        l.setStyleSheet("color:#3a4560; font-size:8px; font-weight:600;")
        l.setAlignment(Qt.AlignmentFlag.AlignCenter)
        return l

    # ── Public API ────────────────────────────────────────────
    def get_settings(self) -> dict:
        """Return all settings as a dict for the migration engine."""
        mode_map = {0: "initial", 1: "initial+cdc", 2: "cdc", 3: "etl"}
        return {
            "mode": mode_map.get(self.mode_combo.currentIndex(), "initial+cdc"),
            "parallel_tables": self.tables_spin.value(),
            "num_workers": self.workers_spin.value() or 64,
            "batch_size": self.batch_spin.value() or 10_000,
            "drop_target": self.chk_drop.isChecked(),
            "validate": self.chk_validate.isChecked(),
            "poll_interval": self.poll_spin.value(),
            "cdc_batch": self.cdc_batch_spin.value(),
            "sql_filter": self.sql_filter.text().strip(),
            "column_mapping": self.chk_col_map.isChecked(),
            "data_masking": self.chk_mask.isChecked(),
            "data_enrichment": self.chk_enrich.isChecked(),
            "val_row_count": self.chk_val_count.isChecked(),
            "val_checksum": self.chk_val_checksum.isChecked(),
            "val_sample": self.chk_val_sample.isChecked(),
            "val_schema": self.chk_val_schema.isChecked(),
        }

    def set_status(self, text: str, color: str = "#555"):
        self.status_label.setText(text)
        self.status_label.setStyleSheet(
            f"color:{color}; font-size:11px; font-weight:bold; padding:4px;"
        )

    def update_metrics(self, throughput=None, lag=None, errors=None,
                       inserts=None, updates=None, deletes=None):
        if throughput is not None:
            self.metric_throughput.setText(f"{throughput:,.1f}/s")
        if lag is not None:
            self.metric_lag.setText(f"{lag} ms" if lag >= 0 else "--")
        if errors is not None:
            self.metric_errors.setText(str(errors))
        if inserts is not None:
            self.metric_inserts.setText(str(inserts))
        if updates is not None:
            self.metric_updates.setText(str(updates))
        if deletes is not None:
            self.metric_deletes.setText(str(deletes))

    def _on_start(self):
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.set_status("RUNNING", "#f97316")
        self.start_requested.emit(self.get_settings())

    def _on_stop(self):
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self.set_status("STOPPED", "#f85149")
        self.stop_requested.emit()
