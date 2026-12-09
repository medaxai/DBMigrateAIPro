"""
TypeMapEditor -- Column-level type mapping editor with per-column override support.

Shows a table of columns with editable target types.  Each row displays the
auto-mapped type via a QComboBox; the user can override to any valid target
type.  An orange badge marks overridden columns.
"""
from __future__ import annotations

from typing import Dict, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QFont, QPainter
from PyQt6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStyledItemDelegate,
    QStyle,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from connectors.base import ColumnMeta, TableMeta
from core.type_mapper import ColumnType, TypeMapper

# ── Dark-theme palette ──────────────────────────────────────────────────────
C_BG = "#060912"
C_CARD = "#0d1117"
C_BORDER = "#1e2533"
C_TEXT = "#c9d1d9"
C_MUTED = "#8b949e"
C_ACCENT = "#f97316"
C_GREEN = "#2dba6e"
C_ORANGE = "#ff9f43"

_ARROW = "\u2192"  # →

# Column indices
COL_SRC_NAME = 0
COL_SRC_TYPE = 1
COL_ARROW = 2
COL_TGT_TYPE = 3
COL_BADGE = 4

_STYLE = f"""
QWidget {{
    background: {C_BG};
    color: {C_TEXT};
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}}
QTableWidget {{
    background: {C_CARD};
    border: 1px solid {C_BORDER};
    gridline-color: {C_BORDER};
    selection-background-color: rgba(249, 115, 22, 0.12);
    selection-color: {C_TEXT};
    alternate-background-color: #0a0f19;
}}
QTableWidget::item {{
    padding: 4px 8px;
}}
QHeaderView::section {{
    background: {C_CARD};
    color: {C_MUTED};
    border: none;
    border-bottom: 1px solid {C_BORDER};
    padding: 6px 8px;
    font-weight: 600;
    font-size: 12px;
    text-transform: uppercase;
}}
QComboBox {{
    background: {C_CARD};
    color: {C_TEXT};
    border: 1px solid {C_BORDER};
    border-radius: 4px;
    padding: 3px 8px;
    min-width: 120px;
}}
QComboBox:hover {{
    border-color: {C_ACCENT};
}}
QComboBox::drop-down {{
    border: none;
    width: 20px;
}}
QComboBox QAbstractItemView {{
    background: {C_CARD};
    color: {C_TEXT};
    border: 1px solid {C_BORDER};
    selection-background-color: rgba(249, 115, 22, 0.18);
}}
QPushButton {{
    background: {C_CARD};
    color: {C_TEXT};
    border: 1px solid {C_BORDER};
    border-radius: 4px;
    padding: 6px 16px;
    font-weight: 600;
}}
QPushButton:hover {{
    border-color: {C_ACCENT};
    color: {C_ACCENT};
}}
QPushButton:pressed {{
    background: rgba(249, 115, 22, 0.10);
}}
QPushButton#resetAll {{
    border-color: {C_ORANGE};
    color: {C_ORANGE};
}}
QPushButton#resetAll:hover {{
    background: rgba(255, 159, 67, 0.10);
}}
"""


class _OverrideBadge(QWidget):
    """Small orange dot displayed when a column type is overridden."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._active = False
        self.setFixedSize(24, 24)

    @property
    def active(self) -> bool:
        return self._active

    @active.setter
    def active(self, value: bool) -> None:
        self._active = value
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        if not self._active:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(QBrush(QColor(C_ORANGE)))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(7, 7, 10, 10)
        painter.end()


class TypeMapEditor(QWidget):
    """Column-level type mapping editor with per-column override support."""

    overrides_changed = pyqtSignal()

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setStyleSheet(_STYLE)

        self._source_db: str = ""
        self._target_db: str = ""
        self._table_name: str = ""
        self._columns: list[ColumnMeta] = []
        self._available_types: list[str] = []
        self._auto_mapped: Dict[str, str] = {}   # col_name -> auto type
        self._overrides: Dict[str, str] = {}      # "TABLE.COL" -> override type
        self._combos: Dict[int, QComboBox] = {}   # row -> combo
        self._badges: Dict[int, _OverrideBadge] = {}  # row -> badge

        self._build_ui()

    # ────────────────────────────────────────────────────────────
    # UI construction
    # ────────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # ── Header row with title + buttons ─────────────────────
        header = QHBoxLayout()
        header.setSpacing(10)

        title = QLabel("Column Type Mapping")
        title.setStyleSheet(
            f"font-size: 15px; font-weight: 700; color: {C_TEXT}; background: transparent;"
        )
        header.addWidget(title)
        header.addStretch()

        self._lbl_info = QLabel("")
        self._lbl_info.setStyleSheet(
            f"color: {C_MUTED}; font-size: 12px; background: transparent;"
        )
        header.addWidget(self._lbl_info)

        self._btn_load = QPushButton("⟳ Load from Source")
        self._btn_load.setObjectName("loadBtn")
        self._btn_load.setStyleSheet(
            f"QPushButton {{ background:{C_ACCENT}22; color:{C_ACCENT}; "
            f"border:1px solid {C_ACCENT}55; border-radius:4px; padding:4px 12px; "
            f"font-size:10px; font-weight:bold; }}"
            f"QPushButton:hover {{ background:{C_ACCENT}44; }}"
        )
        self._btn_load.clicked.connect(self._on_load_from_source)
        header.addWidget(self._btn_load)

        self._btn_reset_sel = QPushButton("Reset Selected")
        self._btn_reset_sel.setObjectName("resetSel")
        self._btn_reset_sel.clicked.connect(self._on_reset_selected)
        header.addWidget(self._btn_reset_sel)

        self._btn_reset_all = QPushButton("Reset All")
        self._btn_reset_all.setObjectName("resetAll")
        self._btn_reset_all.clicked.connect(self._on_reset_all)
        header.addWidget(self._btn_reset_all)

        root.addLayout(header)

        # ── Table widget ────────────────────────────────────────
        self._table = QTableWidget()
        self._table.setColumnCount(5)
        self._table.setHorizontalHeaderLabels([
            "Source Column", "Source Type", "", "Target Type", "",
        ])
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QTableWidget.SelectionMode.ExtendedSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(True)

        hdr = self._table.horizontalHeader()
        hdr.setSectionResizeMode(COL_SRC_NAME, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(COL_SRC_TYPE, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_ARROW, QHeaderView.ResizeMode.Fixed)
        hdr.resizeSection(COL_ARROW, 36)
        hdr.setSectionResizeMode(COL_TGT_TYPE, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_BADGE, QHeaderView.ResizeMode.Fixed)
        hdr.resizeSection(COL_BADGE, 32)

        root.addWidget(self._table, stretch=1)

        # ── Footer: override count ──────────────────────────────
        self._lbl_status = QLabel("")
        self._lbl_status.setStyleSheet(
            f"color: {C_MUTED}; font-size: 12px; background: transparent;"
        )
        root.addWidget(self._lbl_status)

    # ────────────────────────────────────────────────────────────
    # Public API
    # ────────────────────────────────────────────────────────────
    def load_table(
        self,
        table_meta: TableMeta,
        source_db: str,
        target_db: str,
        overrides: Dict[str, str] | None = None,
    ) -> None:
        """Populate the editor with columns from *table_meta*."""
        self._source_db = source_db.strip().lower()
        self._target_db = target_db.strip().lower()
        self._table_name = table_meta.name
        self._columns = list(table_meta.columns)
        self._available_types = TypeMapper.get_available_types(self._target_db)
        self._overrides = dict(overrides or {})
        self._combos.clear()
        self._badges.clear()
        self._auto_mapped.clear()

        mapper = TypeMapper(self._source_db, self._target_db)

        self._table.setRowCount(0)
        self._table.setRowCount(len(self._columns))

        for row, col in enumerate(self._columns):
            src_type = ColumnType(
                name=col.data_type,
                precision=col.precision,
                scale=col.scale,
                nullable=col.nullable,
                length=getattr(col, "length", None),
            )
            auto_type = mapper.map(src_type)
            self._auto_mapped[col.name] = auto_type.name

            # Source Column name
            item_name = QTableWidgetItem(col.name)
            item_name.setFlags(item_name.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item_name.setForeground(QBrush(QColor(C_TEXT)))
            self._table.setItem(row, COL_SRC_NAME, item_name)

            # Source Type
            src_display = col.data_type
            if col.precision is not None and col.scale is not None and col.scale > 0:
                src_display = f"{col.data_type}({col.precision},{col.scale})"
            elif col.precision is not None:
                src_display = f"{col.data_type}({col.precision})"
            elif getattr(col, "length", None) is not None:
                src_display = f"{col.data_type}({col.length})"
            item_src = QTableWidgetItem(src_display)
            item_src.setFlags(item_src.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item_src.setForeground(QBrush(QColor(C_MUTED)))
            self._table.setItem(row, COL_SRC_TYPE, item_src)

            # Arrow
            item_arrow = QTableWidgetItem(_ARROW)
            item_arrow.setFlags(item_arrow.flags() & ~Qt.ItemFlag.ItemIsEditable)
            item_arrow.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_arrow.setForeground(QBrush(QColor(C_MUTED)))
            self._table.setItem(row, COL_ARROW, item_arrow)

            # Target Type combo
            combo = QComboBox()
            combo.addItems(self._available_types)
            override_key = f"{self._table_name}.{col.name}".upper()
            current_type = self._overrides.get(override_key, auto_type.name)
            idx = combo.findText(current_type, Qt.MatchFlag.MatchFixedString)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            else:
                # If the current type is not in the list, add it
                combo.addItem(current_type)
                combo.setCurrentText(current_type)
            combo.setProperty("row", row)
            combo.setProperty("col_name", col.name)
            combo.currentTextChanged.connect(self._on_combo_changed)
            self._combos[row] = combo
            self._table.setCellWidget(row, COL_TGT_TYPE, combo)

            # Override badge
            badge = _OverrideBadge()
            badge.active = override_key in self._overrides
            self._badges[row] = badge
            self._table.setCellWidget(row, COL_BADGE, badge)

        self._update_info()
        self._lbl_info.setText(
            f"{self._source_db.upper()} \u2192 {self._target_db.upper()}"
        )

    def get_overrides(self) -> Dict[str, str]:
        """Return dict of column overrides: ``{"TABLE.COL": "BIGINT", ...}``."""
        return dict(self._overrides)

    # ────────────────────────────────────────────────────────────
    # Slots
    # ────────────────────────────────────────────────────────────
    def _on_combo_changed(self, new_text: str) -> None:
        combo: QComboBox = self.sender()  # type: ignore[assignment]
        if combo is None:
            return
        row: int = combo.property("row")
        col_name: str = combo.property("col_name")
        override_key = f"{self._table_name}.{col_name}".upper()

        auto = self._auto_mapped.get(col_name, "")
        if new_text.upper() == auto.upper():
            # Reverted to auto -- remove override
            self._overrides.pop(override_key, None)
            if row in self._badges:
                self._badges[row].active = False
        else:
            self._overrides[override_key] = new_text
            if row in self._badges:
                self._badges[row].active = True

        self._update_info()
        self.overrides_changed.emit()

    def _on_reset_selected(self) -> None:
        selected_rows = {idx.row() for idx in self._table.selectedIndexes()}
        if not selected_rows:
            return
        for row in selected_rows:
            self._reset_row(row)
        self._update_info()
        self.overrides_changed.emit()

    def _on_load_from_source(self) -> None:
        """Load table metadata from the canvas source node."""
        try:
            # Walk up to MainWindow to access canvas
            main_win = self.window()
            if not hasattr(main_win, 'canvas'):
                self._lbl_info.setText("No canvas found — open from Classic view")
                return

            from ui.nodes import DBNode
            src_node = None
            for item in main_win.canvas.scene().items():
                if isinstance(item, DBNode):
                    src_node = item
                    break

            if not src_node:
                self._lbl_info.setText("No source node on canvas")
                return

            cfg = src_node.config
            if not cfg.get("host"):
                self._lbl_info.setText("Source not configured — Test Connection first")
                return

            schema = cfg.get("schema") or cfg.get("database") or "public"
            tables = getattr(src_node, 'selected_tables', []) or getattr(src_node, 'tables', [])

            if not tables:
                self._lbl_info.setText("No tables found — Refresh tables first")
                return

            # Get target node for target DB type
            tgt_node = None
            edges = getattr(main_win.canvas, '_edges', [])
            for edge in edges:
                if isinstance(edge.target, DBNode):
                    tgt_node = edge.target
                    break
            tgt_db = tgt_node.db_type if tgt_node else "postgres"

            # Build connector and load first table's metadata
            connector = main_win._build_connector_for_node(src_node)
            connector.connect()
            meta = connector.get_table_meta(schema, tables[0])
            connector.disconnect()

            self.load_table(meta, src_node.db_type, tgt_db)
            self._lbl_info.setText(f"Loaded: {tables[0]} ({len(meta.columns)} columns, {src_node.db_type} → {tgt_db})")

        except Exception as e:
            self._lbl_info.setText(f"Error: {str(e)[:60]}")

    def _on_reset_all(self) -> None:
        if not self._overrides:
            return
        for row in range(self._table.rowCount()):
            self._reset_row(row)
        self._update_info()
        self.overrides_changed.emit()

    # ────────────────────────────────────────────────────────────
    # Helpers
    # ────────────────────────────────────────────────────────────
    def _reset_row(self, row: int) -> None:
        combo = self._combos.get(row)
        if combo is None:
            return
        col_name: str = combo.property("col_name")
        override_key = f"{self._table_name}.{col_name}".upper()
        auto = self._auto_mapped.get(col_name, "")
        self._overrides.pop(override_key, None)

        # Block signals to avoid recursive emit
        combo.blockSignals(True)
        idx = combo.findText(auto, Qt.MatchFlag.MatchFixedString)
        if idx >= 0:
            combo.setCurrentIndex(idx)
        combo.blockSignals(False)

        if row in self._badges:
            self._badges[row].active = False

    def _update_info(self) -> None:
        n = len(self._overrides)
        if n == 0:
            self._lbl_status.setText("No overrides")
            self._lbl_status.setStyleSheet(
                f"color: {C_MUTED}; font-size: 12px; background: transparent;"
            )
        else:
            self._lbl_status.setText(
                f"{n} override{'s' if n != 1 else ''} active"
            )
            self._lbl_status.setStyleSheet(
                f"color: {C_ORANGE}; font-size: 12px; font-weight: 600; background: transparent;"
            )
