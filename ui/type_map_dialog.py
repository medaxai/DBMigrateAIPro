"""
Type Mapping Editor Dialog
Lets the user review and override source→target data-type mappings
for NEW tables only (tables that do not yet exist on the target side).

Constructor:
    TypeMappingDialog(
        parent,
        source_db   = "oracle",
        target_db   = "postgres",
        table_columns = {
            "dept":  [ColumnMeta(...)],
            "emp":   [ColumnMeta(...)],
        },
        type_mapper = TypeMapper(...)
    )

Returns:
    dialog.get_overrides()
        → { "dept": {"DEPTNO": "INTEGER", ...}, "emp": {...} }
"""
from __future__ import annotations

from typing import Dict, List, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QComboBox, QHeaderView,
    QWidget, QFrame,
)


# ── Target-type lists per DB ──────────────────────────────────────────────

_PG_TYPES = [
    "SMALLINT", "INTEGER", "BIGINT",
    "NUMERIC", "REAL", "DOUBLE PRECISION",
    "VARCHAR", "TEXT", "CHAR",
    "BOOLEAN",
    "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ", "INTERVAL",
    "BYTEA", "JSONB", "UUID",
]

_TARGET_TYPES: dict[str, list[str]] = {
    "postgres":  _PG_TYPES,
    "mysql":     ["INT", "BIGINT", "SMALLINT", "TINYINT", "DECIMAL",
                  "FLOAT", "DOUBLE", "VARCHAR(n)", "CHAR(n)", "TEXT",
                  "MEDIUMTEXT", "LONGTEXT", "DATE", "DATETIME", "TIMESTAMP",
                  "BLOB", "JSON"],
    "mssql":     ["INT", "BIGINT", "SMALLINT", "NUMERIC", "FLOAT", "REAL",
                  "VARCHAR(n)", "NVARCHAR(n)", "CHAR(n)", "TEXT", "BIT",
                  "DATE", "TIME", "DATETIME2", "DATETIMEOFFSET",
                  "VARBINARY(MAX)", "UNIQUEIDENTIFIER", "XML"],
    "oracle":    ["NUMBER", "INTEGER", "VARCHAR2(n)", "NVARCHAR2(n)", "CHAR(n)",
                  "CLOB", "BLOB", "DATE", "TIMESTAMP",
                  "INTERVAL YEAR TO MONTH", "INTERVAL DAY TO SECOND",
                  "RAW(n)", "XMLTYPE"],
}

# Column indices in the QTableWidget
_COL_TABLE   = 0
_COL_COLUMN  = 1
_COL_SRC     = 2
_COL_DEFAULT = 3
_COL_OVERRIDE = 4


class TypeMappingDialog(QDialog):
    """
    Shows Table | Column | Source Type | Default Target | Override Target
    for every column of every NEW table that will be created.
    Existing tables are not shown — their schema is already in place.
    """

    def __init__(
        self,
        parent: Optional[QWidget],
        source_db: str,
        target_db: str,
        table_columns: Dict[str, list],   # {tgt_table_name: [ColumnMeta, ...]}
        type_mapper,                       # TypeMapper instance
    ):
        super().__init__(parent)
        self.setWindowTitle("⚙  Data Type Mapping  —  New Tables Only")
        self.setMinimumSize(860, 560)
        self.setModal(True)
        self.setStyleSheet("background:#0d1117; color:#c9d1d9;")

        self._source_db    = source_db.lower()
        self._target_db    = target_db.lower()
        self._tbl_cols     = table_columns   # {table: [ColumnMeta]}
        self._mapper       = type_mapper
        # {table_name: {col_name: override_type}}
        self._overrides: Dict[str, Dict[str, str]] = {}

        self._build_ui()
        self._populate()

    # ── UI ────────────────────────────────────────────────────────────

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 12)
        layout.setSpacing(10)

        n_tables = len(self._tbl_cols)
        n_cols   = sum(len(v) for v in self._tbl_cols.values())
        hdr = QLabel(
            f"<b>{n_tables}</b> new table(s) &nbsp;·&nbsp; "
            f"<b>{n_cols}</b> column(s) total &nbsp;·&nbsp; "
            f"Source: <b style='color:#f0883e'>{self._source_db.upper()}</b> → "
            f"Target: <b style='color:#58a6ff'>{self._target_db.upper()}</b> &nbsp;|&nbsp; "
            "<span style='color:#8b949e'>Already-existing tables are skipped — "
            "their schema is unchanged.</span>"
        )
        hdr.setStyleSheet("font-size:11px; color:#c9d1d9; padding:4px 0;")
        hdr.setWordWrap(True)
        layout.addWidget(hdr)

        # ── Batch apply row ───────────────────────────────────────────
        batch = QWidget()
        bl = QHBoxLayout(batch)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)

        _lbl_style = "color:#6b7591; font-size:10px;"
        bl.addWidget(QLabel("Apply to all:"))
        for w in bl.children():
            if isinstance(w, QLabel):
                w.setStyleSheet(_lbl_style)

        self._batch_src = QComboBox()
        self._batch_src.setFixedWidth(170)
        self._batch_src.setStyleSheet(self._combo_style())
        bl.addWidget(self._batch_src)

        lbl_arrow = QLabel("→")
        lbl_arrow.setStyleSheet("color:#6b7591;")
        bl.addWidget(lbl_arrow)

        self._batch_tgt = QComboBox()
        self._batch_tgt.setFixedWidth(170)
        self._batch_tgt.setStyleSheet(self._combo_style())
        self._batch_tgt.addItems(_TARGET_TYPES.get(self._target_db, _PG_TYPES))
        bl.addWidget(self._batch_tgt)

        apply_btn = QPushButton("Apply to All of This Type")
        apply_btn.setFixedHeight(24)
        apply_btn.setStyleSheet(
            "QPushButton{background:#0e3a1a;border:1px solid #2dff9f44;"
            "color:#2dff9f;font-size:9px;border-radius:4px;padding:0 10px;}"
            "QPushButton:hover{background:#154d25;}")
        apply_btn.clicked.connect(self._apply_batch)
        bl.addWidget(apply_btn)

        reset_btn = QPushButton("Reset All")
        reset_btn.setFixedHeight(24)
        reset_btn.setStyleSheet(
            "QPushButton{background:#200808;border:1px solid #f8514944;"
            "color:#f85149;font-size:9px;border-radius:4px;padding:0 10px;}"
            "QPushButton:hover{background:#300a0a;}")
        reset_btn.clicked.connect(self._reset_all)
        bl.addWidget(reset_btn)

        bl.addStretch()
        layout.addWidget(batch)

        div = QFrame()
        div.setFrameShape(QFrame.Shape.HLine)
        div.setStyleSheet("color:#1a2035;")
        layout.addWidget(div)

        # ── Table ─────────────────────────────────────────────────────
        self._tbl = QTableWidget()
        self._tbl.setColumnCount(5)
        self._tbl.setHorizontalHeaderLabels(
            ["Table", "Column", "Source Type", "Default Target", "Override"]
        )
        self._tbl.setStyleSheet("""
            QTableWidget{
                background:#07090f;border:1px solid #1a2035;
                gridline-color:#1a2035;color:#c9d1d9;font-size:11px;
            }
            QTableWidget::item{padding:3px 8px;}
            QTableWidget::item:selected{background:rgba(249, 115, 22,0.10);}
            QHeaderView::section{
                background:#0d1117;color:#6b7591;font-size:10px;
                font-weight:600;padding:5px 8px;
                border:none;border-bottom:1px solid #30363d;
            }
        """)
        hh = self._tbl.horizontalHeader()
        hh.setSectionResizeMode(_COL_TABLE,    QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(_COL_COLUMN,   QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(_COL_SRC,      QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(_COL_DEFAULT,  QHeaderView.ResizeMode.ResizeToContents)
        hh.setSectionResizeMode(_COL_OVERRIDE, QHeaderView.ResizeMode.Stretch)
        self._tbl.verticalHeader().setVisible(False)
        self._tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self._tbl)

        # ── Footer buttons ────────────────────────────────────────────
        foot = QWidget()
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(0, 0, 0, 0)

        self._info_lbl = QLabel("No overrides")
        self._info_lbl.setStyleSheet("color:#6b7591; font-size:10px;")
        fl.addWidget(self._info_lbl)
        fl.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setFixedHeight(30)
        cancel_btn.setStyleSheet(
            "QPushButton{background:#121620;border:1px solid #232a38;"
            "color:#8e9ab5;border-radius:6px;padding:0 16px;}"
            "QPushButton:hover{background:#181d28;color:#dce3f0;}")
        cancel_btn.clicked.connect(self.reject)
        fl.addWidget(cancel_btn)

        ok_btn = QPushButton("▶   Start Migration")
        ok_btn.setFixedHeight(30)
        ok_btn.setStyleSheet(
            "QPushButton{background:qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "stop:0 #f97316,stop:1 #008fb3);color:#080b11;font-weight:700;"
            "border:none;border-radius:6px;padding:0 20px;}"
            "QPushButton:hover{background:#f97316;}")
        ok_btn.clicked.connect(self.accept)
        fl.addWidget(ok_btn)

        layout.addWidget(foot)

    @staticmethod
    def _combo_style() -> str:
        return (
            "QComboBox{background:#121620;border:1px solid #232a38;"
            "color:#dce3f0;padding:2px 6px;border-radius:4px;font-size:10px;}"
            "QComboBox::drop-down{border:none;}"
            "QComboBox QAbstractItemView{background:#161b22;color:#c9d1d9;"
            "selection-background-color:#1f6feb;}"
        )

    # ── Populate ──────────────────────────────────────────────────────

    def _populate(self):
        from core.type_mapper import ColumnType

        tgt_types  = _TARGET_TYPES.get(self._target_db, _PG_TYPES)
        src_type_set: set[str] = set()

        # Count total rows
        total_rows = sum(len(cols) for cols in self._tbl_cols.values())
        self._tbl.setRowCount(total_rows)

        row = 0
        for tbl_name, columns in self._tbl_cols.items():
            for col in columns:
                src_type_set.add(col.data_type)

                ct  = ColumnType(name=col.data_type, precision=col.precision,
                                 scale=col.scale, nullable=col.nullable,
                                 length=col.length)
                tgt = self._mapper.map(ct)
                default_tgt = tgt.name

                # Table name cell — bold amber
                tbl_item = QTableWidgetItem(tbl_name)
                tbl_item.setForeground(QColor("#e3b341"))
                f = tbl_item.font()
                f.setBold(True)
                tbl_item.setFont(f)
                self._tbl.setItem(row, _COL_TABLE, tbl_item)

                # Column name cell — blue-white
                col_item = QTableWidgetItem(col.name)
                col_item.setForeground(QColor("#c9d1d9"))
                self._tbl.setItem(row, _COL_COLUMN, col_item)

                # Source type cell
                src_item = QTableWidgetItem(col.data_type)
                src_item.setForeground(QColor("#79c0ff"))
                self._tbl.setItem(row, _COL_SRC, src_item)

                # Default target type cell
                def_item = QTableWidgetItem(default_tgt)
                def_item.setForeground(QColor("#8b949e"))
                self._tbl.setItem(row, _COL_DEFAULT, def_item)

                # Override combobox
                combo = QComboBox()
                combo.addItem(f"— default  ({default_tgt})")
                combo.addItems(tgt_types)
                combo.setStyleSheet(self._combo_style())
                combo.setProperty("tbl",         tbl_name)
                combo.setProperty("col_name",    col.name)
                combo.setProperty("default_tgt", default_tgt)
                combo.currentIndexChanged.connect(self._on_combo_changed)
                self._tbl.setCellWidget(row, _COL_OVERRIDE, combo)

                row += 1

        self._tbl.resizeRowsToContents()

        # Populate batch source combo
        self._batch_src.clear()
        self._batch_src.addItems(sorted(src_type_set))

    # ── Slot: override changed ────────────────────────────────────────

    def _on_combo_changed(self, _idx: int):
        combo: QComboBox = self.sender()
        tbl_name    = combo.property("tbl")
        col_name    = combo.property("col_name")
        default_tgt = combo.property("default_tgt")

        if _idx == 0:
            # Reverted to default
            if tbl_name in self._overrides:
                self._overrides[tbl_name].pop(col_name, None)
                if not self._overrides[tbl_name]:
                    del self._overrides[tbl_name]
        else:
            chosen = combo.currentText()
            if chosen != default_tgt:
                self._overrides.setdefault(tbl_name, {})[col_name] = chosen
            else:
                if tbl_name in self._overrides:
                    self._overrides[tbl_name].pop(col_name, None)

        total = sum(len(v) for v in self._overrides.values())
        self._info_lbl.setText(f"{total} override(s)" if total else "No overrides")

    # ── Batch apply ───────────────────────────────────────────────────

    def _apply_batch(self):
        src_filter = self._batch_src.currentText()
        new_tgt    = self._batch_tgt.currentText()
        for r in range(self._tbl.rowCount()):
            if self._tbl.item(r, _COL_SRC).text() == src_filter:
                combo: QComboBox = self._tbl.cellWidget(r, _COL_OVERRIDE)
                if combo:
                    idx = combo.findText(new_tgt)
                    if idx >= 0:
                        combo.setCurrentIndex(idx)

    def _reset_all(self):
        for r in range(self._tbl.rowCount()):
            combo: QComboBox = self._tbl.cellWidget(r, _COL_OVERRIDE)
            if combo:
                combo.setCurrentIndex(0)
        self._overrides.clear()
        self._info_lbl.setText("No overrides")

    # ── Public API ────────────────────────────────────────────────────

    def get_overrides(self) -> Dict[str, Dict[str, str]]:
        """
        Returns  { table_name: { col_name: "TARGET_TYPE" } }
        for every user override.  Empty dict = use defaults for everything.
        """
        return {t: dict(cols) for t, cols in self._overrides.items()}
