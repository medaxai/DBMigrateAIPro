"""
Column Mapping Editor — drag & drop column-level mapping dialog.
Shows source columns on the left, target columns on the right.
User drags source column onto target column to create a mapping.
Supports: auto-map by name, auto-map by type, manual override, transformations.
"""
from dataclasses import dataclass, field
from typing import Optional

from PyQt6.QtCore import (
    QMimeData, QPointF, QRectF, Qt, QTimer, pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush, QColor, QDrag, QFont, QPainter, QPen,
)
from PyQt6.QtWidgets import (
    QDialog, QFrame, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QScrollArea, QSizePolicy,
    QSplitter, QVBoxLayout, QWidget, QComboBox, QLineEdit,
    QCheckBox, QGroupBox,
)


# ── Data model ────────────────────────────────────────────────

@dataclass
class ColumnDef:
    name: str
    data_type: str
    nullable: bool = True
    is_pk: bool = False


@dataclass
class ColumnMapping:
    source_col: str
    target_col: str
    source_type: str
    target_type: str
    transform: str = "none"       # none | rename | cast | filter | constant
    transform_expr: str = ""      # expression for cast/filter/constant
    enabled: bool = True


@dataclass
class TableMapping:
    source_table: str
    target_table: str
    column_mappings: list[ColumnMapping] = field(default_factory=list)

    def auto_map_by_name(
        self,
        source_cols: list[ColumnDef],
        target_cols: list[ColumnDef],
    ) -> None:
        """Auto-map columns with matching names (case-insensitive)."""
        target_by_name = {c.name.lower(): c for c in target_cols}
        self.column_mappings.clear()
        for src in source_cols:
            tgt = target_by_name.get(src.name.lower())
            if tgt:
                self.column_mappings.append(ColumnMapping(
                    source_col=src.name,
                    target_col=tgt.name,
                    source_type=src.data_type,
                    target_type=tgt.data_type,
                ))

    def unmapped_source_cols(self, source_cols: list[ColumnDef]) -> list[str]:
        mapped = {m.source_col for m in self.column_mappings}
        return [c.name for c in source_cols if c.name not in mapped]

    def unmapped_target_cols(self, target_cols: list[ColumnDef]) -> list[str]:
        mapped = {m.target_col for m in self.column_mappings}
        return [c.name for c in target_cols if c.name not in mapped]


# ── Column row widget ─────────────────────────────────────────

class ColumnRow(QFrame):
    """Single draggable column row widget."""

    mapping_changed = pyqtSignal()

    def __init__(self, col: ColumnDef, side: str, parent=None):
        super().__init__(parent)
        self.col = col
        self.side = side  # "source" or "target"
        self._mapped = False

        self.setFixedHeight(34)
        self.setCursor(Qt.CursorShape.OpenHandCursor)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(6)

        # PK badge
        if col.is_pk:
            pk = QLabel("PK")
            pk.setStyleSheet(
                "background:#ffb520; color:#080b11; font-size:8px; "
                "font-weight:700; border-radius:3px; padding:1px 4px;"
            )
            layout.addWidget(pk)

        # Column name
        self._name_lbl = QLabel(col.name)
        self._name_lbl.setStyleSheet("color:#b8c2d8; font-size:11px;")
        layout.addWidget(self._name_lbl, 1)

        # Type badge
        type_lbl = QLabel(col.data_type)
        type_lbl.setStyleSheet(
            "color:#6b7591; font-size:9px; background:#121620; "
            "border-radius:3px; padding:1px 5px;"
        )
        layout.addWidget(type_lbl)

        self._update_style()

    def set_mapped(self, mapped: bool) -> None:
        self._mapped = mapped
        self._update_style()

    def _update_style(self) -> None:
        if self._mapped:
            self.setStyleSheet(
                "QFrame { background:#0a1f0a; border:1px solid rgba(45,255,159,0.3); "
                "border-radius:6px; }"
            )
            self._name_lbl.setStyleSheet("color:#2dff9f; font-size:11px;")
        else:
            self.setStyleSheet(
                "QFrame { background:#121620; border:1px solid #232a38; "
                "border-radius:6px; }"
                "QFrame:hover { border-color:#2c3547; background:#181d28; }"
            )
            self._name_lbl.setStyleSheet("color:#b8c2d8; font-size:11px;")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.side == "source":
            drag = QDrag(self)
            mime = QMimeData()
            mime.setText(f"col:{self.col.name}:{self.col.data_type}")
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.MoveAction)


# ── Mapping line widget ───────────────────────────────────────

class MappingLineWidget(QFrame):
    """Shows one active column mapping with transform options."""

    removed = pyqtSignal(object)

    def __init__(self, mapping: ColumnMapping, parent=None):
        super().__init__(parent)
        self.mapping = mapping
        self.setFixedHeight(36)
        self.setStyleSheet(
            "QFrame { background:#0d1a2a; border:1px solid rgba(249, 115, 22,0.2); "
            "border-radius:6px; }"
        )

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        layout.setSpacing(8)

        # Source col
        src = QLabel(mapping.source_col)
        src.setStyleSheet("color:#f97316; font-size:10px; font-weight:700;")
        layout.addWidget(src)

        # Arrow
        arrow = QLabel("→")
        arrow.setStyleSheet("color:#6b7591; font-size:12px;")
        layout.addWidget(arrow)

        # Target col
        tgt = QLabel(mapping.target_col)
        tgt.setStyleSheet("color:#2dff9f; font-size:10px; font-weight:700;")
        layout.addWidget(tgt)

        layout.addStretch()

        # Transform selector
        self._transform_combo = QComboBox()
        self._transform_combo.addItems(["none", "rename", "cast", "constant", "skip"])
        self._transform_combo.setCurrentText(mapping.transform)
        self._transform_combo.setFixedWidth(80)
        self._transform_combo.setStyleSheet(
            "QComboBox { background:#121620; border:1px solid #232a38; "
            "border-radius:4px; color:#8e9ab5; font-size:10px; padding:2px 4px; }"
        )
        self._transform_combo.currentTextChanged.connect(self._on_transform_changed)
        layout.addWidget(self._transform_combo)

        # Transform expression input
        self._expr_input = QLineEdit()
        self._expr_input.setPlaceholderText("expression...")
        self._expr_input.setFixedWidth(100)
        self._expr_input.setVisible(mapping.transform not in ("none", "skip"))
        self._expr_input.setText(mapping.transform_expr)
        self._expr_input.setStyleSheet(
            "QLineEdit { background:#121620; border:1px solid #232a38; "
            "border-radius:4px; color:#b8c2d8; font-size:10px; padding:2px 4px; }"
        )
        self._expr_input.textChanged.connect(
            lambda t: setattr(mapping, "transform_expr", t)
        )
        layout.addWidget(self._expr_input)

        # Remove button
        rm_btn = QPushButton("×")
        rm_btn.setFixedSize(20, 20)
        rm_btn.setStyleSheet(
            "QPushButton { background:transparent; color:#ff4a6e; "
            "font-size:14px; border:none; font-weight:700; }"
            "QPushButton:hover { color:#ff0044; }"
        )
        rm_btn.clicked.connect(lambda: self.removed.emit(self))
        layout.addWidget(rm_btn)

    def _on_transform_changed(self, value: str) -> None:
        self.mapping.transform = value
        self._expr_input.setVisible(value not in ("none", "skip"))


# ── Column Mapping Dialog ─────────────────────────────────────

class ColumnMappingDialog(QDialog):
    """
    Full column mapping editor dialog.
    Left: source columns (draggable)
    Center: active mappings list
    Right: target columns (drop targets)
    """

    mapping_saved = pyqtSignal(object)  # emits TableMapping

    def __init__(
        self,
        source_table: str,
        target_table: str,
        source_cols: list[ColumnDef],
        target_cols: list[ColumnDef],
        existing_mapping: Optional[TableMapping] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.source_table = source_table
        self.target_table = target_table
        self.source_cols = source_cols
        self.target_cols = target_cols
        self._mapping = existing_mapping or TableMapping(source_table, target_table)

        self.setWindowTitle(f"Column Mapping — {source_table} → {target_table}")
        self.resize(900, 600)
        self.setStyleSheet("QDialog { background:#080b11; color:#dce3f0; }")

        self._build_ui()

        # Auto-map by name on first open
        if not self._mapping.column_mappings:
            self._auto_map()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        # Header
        header = QHBoxLayout()
        title = QLabel(f"<b>{self.source_table}</b>  →  <b>{self.target_table}</b>")
        title.setStyleSheet("color:#dce3f0; font-size:13px;")
        header.addWidget(title)
        header.addStretch()

        auto_btn = QPushButton("⚡ Auto-Map by Name")
        auto_btn.clicked.connect(self._auto_map)
        clear_btn = QPushButton("🗑 Clear All")
        clear_btn.clicked.connect(self._clear_mappings)
        header.addWidget(auto_btn)
        header.addWidget(clear_btn)
        root.addLayout(header)

        # Main 3-panel splitter
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # LEFT: Source columns
        src_panel = self._make_col_panel(
            "SOURCE COLUMNS", self.source_cols, "source"
        )
        splitter.addWidget(src_panel)

        # CENTER: Active mappings
        self._map_panel = self._make_mapping_panel()
        splitter.addWidget(self._map_panel)

        # RIGHT: Target columns
        tgt_panel = self._make_col_panel(
            "TARGET COLUMNS", self.target_cols, "target"
        )
        splitter.addWidget(tgt_panel)
        splitter.setSizes([260, 360, 260])
        root.addWidget(splitter, 1)

        # Bottom toolbar
        btns = QHBoxLayout()
        btns.addStretch()
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        save = QPushButton("✓  Save Mapping")
        save.setObjectName("flash_btn")
        save.clicked.connect(self._save)
        btns.addWidget(cancel)
        btns.addWidget(save)
        root.addLayout(btns)

    def _make_col_panel(self, title: str, cols: list[ColumnDef], side: str) -> QWidget:
        panel = QWidget()
        panel.setStyleSheet(
            "QWidget { background:#0d1018; border:1px solid #232a38; border-radius:8px; }"
        )
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(4)

        lbl = QLabel(title)
        lbl.setStyleSheet(
            "color:#6b7591; font-size:9px; letter-spacing:0.06em; font-weight:700;"
        )
        layout.addWidget(lbl)

        # Search box
        search = QLineEdit()
        search.setPlaceholderText("Filter columns...")
        search.setStyleSheet(
            "QLineEdit { background:#121620; border:1px solid #232a38; "
            "border-radius:5px; padding:4px 8px; color:#8e9ab5; font-size:10px; }"
        )
        layout.addWidget(search)

        # Scroll area for column rows
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border:none; }")
        container = QWidget()
        col_layout = QVBoxLayout(container)
        col_layout.setSpacing(2)
        col_layout.setContentsMargins(0, 0, 0, 0)

        self._col_rows = getattr(self, "_col_rows", {})
        for col in cols:
            row = ColumnRow(col, side)
            col_layout.addWidget(row)
            self._col_rows[f"{side}:{col.name}"] = row

        col_layout.addStretch()
        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        # Drop target for target side
        if side == "target":
            panel.setAcceptDrops(True)
            panel.dragEnterEvent = lambda e: e.acceptProposedAction() if e.mimeData().hasText() else None
            panel.dropEvent = self._on_drop_to_target

        return panel

    def _make_mapping_panel(self) -> QWidget:
        panel = QWidget()
        panel.setStyleSheet(
            "QWidget { background:#0d1018; border:1px solid #232a38; border-radius:8px; }"
        )
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(4)

        lbl = QLabel("ACTIVE MAPPINGS")
        lbl.setStyleSheet(
            "color:#6b7591; font-size:9px; letter-spacing:0.06em; font-weight:700;"
        )
        layout.addWidget(lbl)

        self._map_count_lbl = QLabel("0 mappings")
        self._map_count_lbl.setStyleSheet("color:#6b7591; font-size:10px;")
        layout.addWidget(self._map_count_lbl)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border:none; }")
        self._map_container = QWidget()
        self._map_layout = QVBoxLayout(self._map_container)
        self._map_layout.setSpacing(3)
        self._map_layout.setContentsMargins(0, 0, 0, 0)
        self._map_layout.addStretch()
        scroll.setWidget(self._map_container)
        layout.addWidget(scroll, 1)

        self._refresh_mapping_ui()
        return panel

    def _refresh_mapping_ui(self) -> None:
        """Rebuild the mapping list from self._mapping."""
        # Remove old widgets (except stretch at end)
        while self._map_layout.count() > 1:
            item = self._map_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        for m in self._mapping.column_mappings:
            widget = MappingLineWidget(m)
            widget.removed.connect(self._remove_mapping_widget)
            self._map_layout.insertWidget(self._map_layout.count() - 1, widget)

        self._map_count_lbl.setText(f"{len(self._mapping.column_mappings)} mappings")
        self._update_col_row_states()

    def _update_col_row_states(self) -> None:
        mapped_src = {m.source_col for m in self._mapping.column_mappings}
        mapped_tgt = {m.target_col for m in self._mapping.column_mappings}
        for key, row in self._col_rows.items():
            side, name = key.split(":", 1)
            if side == "source":
                row.set_mapped(name in mapped_src)
            else:
                row.set_mapped(name in mapped_tgt)

    def _on_drop_to_target(self, event) -> None:
        """Handle drop of source column onto target panel."""
        text = event.mimeData().text()
        if not text.startswith("col:"):
            return
        _, src_name, src_type = text.split(":", 2)

        # Find the widget under cursor to identify target column
        pos = event.position().toPoint()
        target_widget = self.childAt(pos)
        if isinstance(target_widget, ColumnRow) and target_widget.side == "target":
            tgt_col = target_widget.col
        else:
            # Map to first unmapped target column
            mapped_tgt = {m.target_col for m in self._mapping.column_mappings}
            unmapped = [c for c in self.target_cols if c.name not in mapped_tgt]
            if not unmapped:
                return
            tgt_col = unmapped[0]

        self._add_mapping(src_name, src_type, tgt_col.name, tgt_col.data_type)
        event.acceptProposedAction()

    def _add_mapping(
        self, src_name: str, src_type: str, tgt_name: str, tgt_type: str
    ) -> None:
        # Remove existing mapping for this source or target
        self._mapping.column_mappings = [
            m for m in self._mapping.column_mappings
            if m.source_col != src_name and m.target_col != tgt_name
        ]
        self._mapping.column_mappings.append(ColumnMapping(
            source_col=src_name, target_col=tgt_name,
            source_type=src_type, target_type=tgt_type,
        ))
        self._refresh_mapping_ui()

    def _remove_mapping_widget(self, widget: MappingLineWidget) -> None:
        m = widget.mapping
        self._mapping.column_mappings = [
            cm for cm in self._mapping.column_mappings
            if not (cm.source_col == m.source_col and cm.target_col == m.target_col)
        ]
        self._refresh_mapping_ui()

    def _auto_map(self) -> None:
        self._mapping.auto_map_by_name(self.source_cols, self.target_cols)
        self._refresh_mapping_ui()

    def _clear_mappings(self) -> None:
        self._mapping.column_mappings.clear()
        self._refresh_mapping_ui()

    def _save(self) -> None:
        self.mapping_saved.emit(self._mapping)
        self.accept()

    def get_mapping(self) -> TableMapping:
        return self._mapping
