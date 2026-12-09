"""
New / Open Project dialogs for DBMigratePro.

NewProjectDialog  — create a fresh migration project
OpenProjectDialog — browse and open existing projects
"""
from __future__ import annotations

from typing import Optional, Tuple

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.project_store import ProjectMeta, ProjectStore

# ── Theme colours ────────────────────────────────────────────────────────────

C_BG     = "#060912"
C_CARD   = "#0d1117"
C_BORDER = "#1e2533"
C_TEXT   = "#c9d1d9"
C_MUTED  = "#8b949e"
C_ACCENT = "#f97316"
C_GREEN  = "#2dba6e"
C_RED    = "#ff4d6a"

# ── Supported databases ─────────────────────────────────────────────────────

_DB_TYPES = ["oracle", "postgres", "mysql", "mssql", "snowflake", "bigquery"]

# ── Status badge colours ────────────────────────────────────────────────────

_STATUS_COLORS = {
    "CREATED":   ("#1e3a5f", "#58a6ff"),
    "ASSESSING": ("#3b2e00", "#d29922"),
    "MIGRATING": ("#1e3a5f", "#58a6ff"),
    "DONE":      ("#0e3a1a", C_GREEN),
    "FAILED":    ("#3d0c0c", C_RED),
}


# ── Shared style helpers ────────────────────────────────────────────────────

def _dialog_base_style() -> str:
    return (
        f"QDialog {{ background: {C_BG}; color: {C_TEXT}; }}"
        f"QLabel {{ color: {C_TEXT}; }}"
    )


def _input_style() -> str:
    return (
        f"QLineEdit, QTextEdit {{"
        f"  background: {C_CARD}; color: {C_TEXT};"
        f"  border: 1px solid {C_BORDER}; border-radius: 6px;"
        f"  padding: 6px 10px; font-size: 13px;"
        f"}}"
        f"QLineEdit:focus, QTextEdit:focus {{"
        f"  border-color: {C_ACCENT};"
        f"}}"
    )


def _combo_style() -> str:
    return (
        f"QComboBox {{"
        f"  background: {C_CARD}; color: {C_TEXT};"
        f"  border: 1px solid {C_BORDER}; border-radius: 6px;"
        f"  padding: 5px 10px; font-size: 13px; min-width: 140px;"
        f"}}"
        f"QComboBox::drop-down {{"
        f"  border: none; width: 24px;"
        f"}}"
        f"QComboBox QAbstractItemView {{"
        f"  background: {C_CARD}; color: {C_TEXT};"
        f"  border: 1px solid {C_BORDER}; selection-background-color: #1a3a5c;"
        f"}}"
    )


def _btn_style(bg: str, fg: str, hover_bg: str) -> str:
    return (
        f"QPushButton {{"
        f"  background: {bg}; color: {fg};"
        f"  border: 1px solid {fg}44; border-radius: 6px;"
        f"  padding: 8px 24px; font-size: 13px; font-weight: 600;"
        f"}}"
        f"QPushButton:hover {{ background: {hover_bg}; }}"
        f"QPushButton:disabled {{ opacity: 0.4; }}"
    )


def _table_style() -> str:
    return (
        f"QTableWidget {{"
        f"  background: {C_CARD}; color: {C_TEXT};"
        f"  border: 1px solid {C_BORDER}; border-radius: 6px;"
        f"  gridline-color: {C_BORDER}; font-size: 12px;"
        f"  selection-background-color: #162d50;"
        f"}}"
        f"QTableWidget::item {{ padding: 4px 8px; }}"
        f"QTableWidget::item:selected {{ background: #162d50; }}"
        f"QHeaderView::section {{"
        f"  background: {C_BG}; color: {C_MUTED};"
        f"  border: none; border-bottom: 1px solid {C_BORDER};"
        f"  padding: 6px 8px; font-size: 11px; font-weight: 600;"
        f"}}"
    )


def _title_label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet(
        f"color: {C_TEXT}; font-size: 18px; font-weight: 700;"
        f"padding: 0 0 4px 0;"
    )
    return lbl


def _field_label(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet(f"color: {C_MUTED}; font-size: 11px; font-weight: 600;")
    return lbl


# ═════════════════════════════════════════════════════════════════════════════
#  NewProjectDialog
# ═════════════════════════════════════════════════════════════════════════════

class NewProjectDialog(QDialog):
    """
    Modal dialog for creating a new migration project.

    Usage::

        dlg = NewProjectDialog(parent)
        if dlg.exec():
            name, src, tgt, desc = dlg.get_result()
    """

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setWindowTitle("New Migration Project")
        self.setMinimumSize(520, 420)
        self.setModal(True)
        self.setStyleSheet(_dialog_base_style() + _input_style() + _combo_style())

        self._result: Optional[Tuple[str, str, str, str]] = None
        self._build_ui()

    # ── UI construction ──────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(0)

        # Title
        root.addWidget(_title_label("New Migration Project"))
        root.addSpacing(6)

        sub = QLabel("Configure source and target databases for your migration.")
        sub.setStyleSheet(f"color: {C_MUTED}; font-size: 12px; padding-bottom: 16px;")
        root.addWidget(sub)

        # -- Project Name --
        root.addWidget(_field_label("PROJECT NAME"))
        root.addSpacing(4)
        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("e.g. hr-oracle-to-postgres")
        self._name_edit.setFixedHeight(36)
        root.addWidget(self._name_edit)
        root.addSpacing(14)

        # -- DB type row --
        row = QHBoxLayout()
        row.setSpacing(16)

        # Source
        src_col = QVBoxLayout()
        src_col.setSpacing(4)
        src_col.addWidget(_field_label("SOURCE DATABASE"))
        self._source_combo = QComboBox()
        self._source_combo.addItems(_DB_TYPES)
        self._source_combo.setFixedHeight(36)
        src_col.addWidget(self._source_combo)
        row.addLayout(src_col)

        # Arrow
        arrow = QLabel("\u2192")
        arrow.setStyleSheet(
            f"color: {C_ACCENT}; font-size: 22px; font-weight: 700;"
        )
        arrow.setAlignment(Qt.AlignmentFlag.AlignCenter)
        arrow.setFixedWidth(40)
        arrow.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        row.addWidget(arrow)

        # Target
        tgt_col = QVBoxLayout()
        tgt_col.setSpacing(4)
        tgt_col.addWidget(_field_label("TARGET DATABASE"))
        self._target_combo = QComboBox()
        self._target_combo.addItems(_DB_TYPES)
        self._target_combo.setCurrentIndex(1)  # default postgres
        self._target_combo.setFixedHeight(36)
        tgt_col.addWidget(self._target_combo)
        row.addLayout(tgt_col)

        root.addLayout(row)
        root.addSpacing(14)

        # -- Description --
        root.addWidget(_field_label("DESCRIPTION (OPTIONAL)"))
        root.addSpacing(4)
        self._desc_edit = QTextEdit()
        self._desc_edit.setPlaceholderText(
            "Brief description of this migration project..."
        )
        self._desc_edit.setFixedHeight(72)
        root.addWidget(self._desc_edit)

        root.addStretch()
        root.addSpacing(16)

        # -- Buttons --
        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)
        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(_btn_style(C_CARD, C_MUTED, "#161b22"))
        cancel_btn.setFixedHeight(38)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        create_btn = QPushButton("Create Project")
        create_btn.setStyleSheet(_btn_style("#0e3a1a", C_GREEN, "#154d25"))
        create_btn.setFixedHeight(38)
        create_btn.clicked.connect(self._on_create)
        btn_row.addWidget(create_btn)

        root.addLayout(btn_row)

    # ── Slots ────────────────────────────────────────────────────────────

    def _on_create(self) -> None:
        name = self._name_edit.text().strip()
        if not name:
            QMessageBox.warning(
                self, "Validation",
                "Please enter a project name.",
            )
            self._name_edit.setFocus()
            return

        src = self._source_combo.currentText()
        tgt = self._target_combo.currentText()
        desc = self._desc_edit.toPlainText().strip()

        if src == tgt:
            QMessageBox.warning(
                self, "Validation",
                "Source and target database types must be different.",
            )
            return

        self._result = (name, src, tgt, desc)
        self.accept()

    # ── Public API ───────────────────────────────────────────────────────

    def get_result(self) -> Optional[Tuple[str, str, str, str]]:
        """
        Returns (name, source_type, target_type, description) if the user
        clicked Create, or None if they cancelled.
        """
        return self._result


# ═════════════════════════════════════════════════════════════════════════════
#  OpenProjectDialog
# ═════════════════════════════════════════════════════════════════════════════

class OpenProjectDialog(QDialog):
    """
    Modal dialog for browsing and opening existing projects.

    Usage::

        dlg = OpenProjectDialog(parent, store=my_store)
        if dlg.exec():
            project_name = dlg.get_result()
    """

    _COL_NAME    = 0
    _COL_ROUTE   = 1
    _COL_STATUS  = 2
    _COL_CREATED = 3
    _COL_OPENED  = 4

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        store: Optional[ProjectStore] = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("Open Project")
        self.setMinimumSize(780, 480)
        self.setModal(True)
        self.setStyleSheet(
            _dialog_base_style() + _table_style() + _input_style()
        )

        self._store = store or ProjectStore()
        self._result: Optional[str] = None
        self._build_ui()
        self._refresh()

    # ── UI construction ──────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 20)
        root.setSpacing(0)

        # Title
        root.addWidget(_title_label("Open Project"))
        root.addSpacing(4)
        sub = QLabel("Select an existing migration project to continue.")
        sub.setStyleSheet(f"color: {C_MUTED}; font-size: 12px; padding-bottom: 14px;")
        root.addWidget(sub)

        # -- Table --
        self._table = QTableWidget()
        self._table.setColumnCount(5)
        self._table.setHorizontalHeaderLabels([
            "Name", "Source \u2192 Target", "Status", "Created", "Last Opened",
        ])
        self._table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows,
        )
        self._table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection,
        )
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.verticalHeader().setVisible(False)
        self._table.setShowGrid(False)
        self._table.setAlternatingRowColors(False)

        hdr = self._table.horizontalHeader()
        hdr.setStretchLastSection(True)
        hdr.setSectionResizeMode(self._COL_NAME, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(self._COL_ROUTE, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(self._COL_STATUS, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(self._COL_CREATED, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(self._COL_OPENED, QHeaderView.ResizeMode.ResizeToContents)

        self._table.doubleClicked.connect(self._on_open)
        root.addWidget(self._table, stretch=1)
        root.addSpacing(14)

        # -- Buttons --
        btn_row = QHBoxLayout()
        btn_row.setSpacing(12)

        del_btn = QPushButton("Delete")
        del_btn.setStyleSheet(_btn_style("#200808", C_RED, "#3d0c0c"))
        del_btn.setFixedHeight(38)
        del_btn.clicked.connect(self._on_delete)
        btn_row.addWidget(del_btn)

        btn_row.addStretch()

        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(_btn_style(C_CARD, C_MUTED, "#161b22"))
        cancel_btn.setFixedHeight(38)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        open_btn = QPushButton("Open")
        open_btn.setStyleSheet(_btn_style("#0a2d4a", C_ACCENT, "#123d5e"))
        open_btn.setFixedHeight(38)
        open_btn.clicked.connect(self._on_open)
        btn_row.addWidget(open_btn)

        root.addLayout(btn_row)

    # ── Populate ─────────────────────────────────────────────────────────

    def _refresh(self) -> None:
        """Reload the project list from the store."""
        projects = self._store.list_projects()
        self._table.setRowCount(len(projects))

        for row, meta in enumerate(projects):
            self._table.setRowHeight(row, 38)

            # Name
            name_item = QTableWidgetItem(meta.name)
            name_item.setFont(_make_font(12, bold=True))
            name_item.setForeground(QColor(C_TEXT))
            self._table.setItem(row, self._COL_NAME, name_item)

            # Source -> Target
            route = f"{meta.source_db_type.upper()} \u2192 {meta.target_db_type.upper()}"
            route_item = QTableWidgetItem(route)
            route_item.setForeground(QColor(C_MUTED))
            route_item.setTextAlignment(
                Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
            )
            self._table.setItem(row, self._COL_ROUTE, route_item)

            # Status badge
            status_item = QTableWidgetItem(meta.status)
            bg_hex, fg_hex = _STATUS_COLORS.get(
                meta.status, ("#1e2533", C_MUTED)
            )
            status_item.setBackground(QColor(bg_hex))
            status_item.setForeground(QColor(fg_hex))
            status_item.setFont(_make_font(10, bold=True))
            status_item.setTextAlignment(
                Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
            )
            self._table.setItem(row, self._COL_STATUS, status_item)

            # Created
            created_str = _format_datetime(meta.created_at)
            created_item = QTableWidgetItem(created_str)
            created_item.setForeground(QColor(C_MUTED))
            created_item.setTextAlignment(
                Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
            )
            self._table.setItem(row, self._COL_CREATED, created_item)

            # Last Opened
            opened_str = _format_datetime(meta.last_opened)
            opened_item = QTableWidgetItem(opened_str)
            opened_item.setForeground(QColor(C_MUTED))
            opened_item.setTextAlignment(
                Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter
            )
            self._table.setItem(row, self._COL_OPENED, opened_item)

        if projects:
            self._table.selectRow(0)

    # ── Slots ────────────────────────────────────────────────────────────

    def _on_open(self) -> None:
        row = self._table.currentRow()
        if row < 0:
            QMessageBox.information(
                self, "No Selection", "Please select a project to open."
            )
            return
        name_item = self._table.item(row, self._COL_NAME)
        if name_item:
            self._result = name_item.text()
            self.accept()

    def _on_delete(self) -> None:
        row = self._table.currentRow()
        if row < 0:
            QMessageBox.information(
                self, "No Selection", "Please select a project to delete."
            )
            return

        name_item = self._table.item(row, self._COL_NAME)
        if not name_item:
            return
        name = name_item.text()

        reply = QMessageBox.question(
            self,
            "Confirm Deletion",
            (
                f"Are you sure you want to permanently delete project "
                f"<b>{name}</b>?<br><br>"
                f"This will remove all project files, logs, checkpoints, "
                f"and reports. This action cannot be undone."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self._store.delete(name)
            except Exception as exc:
                QMessageBox.critical(
                    self, "Error",
                    f"Failed to delete project: {exc}",
                )
                return
            self._refresh()

    # ── Public API ───────────────────────────────────────────────────────

    def get_result(self) -> Optional[str]:
        """Return the selected project name, or None if cancelled."""
        return self._result


# ── Utility functions ────────────────────────────────────────────────────────

def _make_font(size: int = 12, bold: bool = False) -> QFont:
    font = QFont()
    font.setPointSize(size)
    font.setBold(bold)
    return font


def _format_datetime(iso_str: str) -> str:
    """Format an ISO datetime string to a human-friendly short form."""
    if not iso_str:
        return "\u2014"
    try:
        from datetime import datetime, timezone

        dt = datetime.fromisoformat(iso_str)
        # Convert to local if timezone-aware
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return iso_str[:16] if len(iso_str) >= 16 else iso_str
