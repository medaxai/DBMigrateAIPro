"""
TaskPanel — Kanban-style task tracking panel for DBMigratePro.

Four-column layout (To Do | In Progress | Done | Blocked) with
drag-and-drop cards, inline task creation, and bulk generation
from migration plans and advisor reports.

Lower section: CDC Sessions — persistent list of past/active CDC
replication jobs with Restart / Delete actions.
"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QAction, QFont
from PyQt6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from loguru import logger

from core.task_manager import Task, TaskManager, TaskPriority, TaskStatus


# ── Palette ──────────────────────────────────────────────────────────────────

C_BG     = "#060912"
C_CARD   = "#0d1117"
C_BORDER = "#1e2533"
C_TEXT   = "#c9d1d9"
C_MUTED  = "#8b949e"
C_ACCENT = "#f97316"
C_GREEN  = "#2dba6e"
C_RED    = "#ff4d6a"

_PRIORITY_COLORS: Dict[TaskPriority, str] = {
    TaskPriority.CRITICAL: "#ff4d6a",
    TaskPriority.HIGH:     "#ff9f43",
    TaskPriority.MEDIUM:   "#ffd000",
    TaskPriority.LOW:      "#f97316",
}

_STATUS_LABELS: Dict[TaskStatus, str] = {
    TaskStatus.TODO:        "To Do",
    TaskStatus.IN_PROGRESS: "In Progress",
    TaskStatus.DONE:        "Done",
    TaskStatus.BLOCKED:     "Blocked",
}

_STATUS_COLORS: Dict[TaskStatus, str] = {
    TaskStatus.TODO:        C_MUTED,
    TaskStatus.IN_PROGRESS: C_ACCENT,
    TaskStatus.DONE:        C_GREEN,
    TaskStatus.BLOCKED:     C_RED,
}


# ── TaskCard ─────────────────────────────────────────────────────────────────

class TaskCard(QFrame):
    """Visual card representing a single task inside a Kanban column."""

    move_requested = pyqtSignal(str, object)  # task_id, new TaskStatus
    delete_requested = pyqtSignal(str)         # task_id

    def __init__(self, task: Task, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.task = task
        self.setObjectName("TaskCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            f"#TaskCard {{"
            f"  background: {C_CARD}; border: 1px solid {C_BORDER};"
            f"  border-radius: 8px;"
            f"}}"
            f"#TaskCard:hover {{ border-color: {C_ACCENT}; }}"
        )
        self._build(task)

    def _build(self, task: Task) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(6)

        # Top row: priority badge + source badge
        top = QHBoxLayout()
        top.setSpacing(6)
        prio_color = _PRIORITY_COLORS.get(task.priority, C_MUTED)
        prio_lbl = QLabel(task.priority.value.upper())
        prio_lbl.setStyleSheet(
            f"background: {prio_color}; color: #000; font-size: 10px;"
            f" font-weight: 700; border-radius: 3px; padding: 2px 6px;"
        )
        prio_lbl.setFixedHeight(18)
        top.addWidget(prio_lbl)

        if task.source and task.source != "manual":
            src_lbl = QLabel(task.source)
            src_lbl.setStyleSheet(
                f"background: {C_BORDER}; color: {C_MUTED}; font-size: 10px;"
                f" border-radius: 3px; padding: 2px 6px;"
            )
            src_lbl.setFixedHeight(18)
            top.addWidget(src_lbl)
        top.addStretch()
        lay.addLayout(top)

        # Title
        title_lbl = QLabel(task.title)
        title_lbl.setWordWrap(True)
        title_lbl.setStyleSheet(
            f"color: {C_TEXT}; font-size: 13px; font-weight: 600; border: none;"
        )
        lay.addWidget(title_lbl)

        # Description (truncated)
        if task.description:
            desc_text = task.description if len(task.description) <= 120 else task.description[:117] + "..."
            desc_lbl = QLabel(desc_text)
            desc_lbl.setWordWrap(True)
            desc_lbl.setStyleSheet(
                f"color: {C_MUTED}; font-size: 11px; border: none;"
            )
            lay.addWidget(desc_lbl)

        # Bottom row: related table + due date
        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        if task.related_table:
            tbl_lbl = QLabel(f"Table: {task.related_table}")
            tbl_lbl.setStyleSheet(
                f"color: {C_ACCENT}; font-size: 10px; border: none;"
            )
            bottom.addWidget(tbl_lbl)
        if task.due_date:
            due_lbl = QLabel(f"Due: {task.due_date}")
            due_lbl.setStyleSheet(
                f"color: {C_MUTED}; font-size: 10px; border: none;"
            )
            bottom.addWidget(due_lbl)
        bottom.addStretch()
        lay.addLayout(bottom)

    # ── Context menu ─────────────────────────────────────────────────────────

    def contextMenuEvent(self, event) -> None:  # type: ignore[override]
        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu {{ background: {C_CARD}; color: {C_TEXT}; border: 1px solid {C_BORDER};"
            f"  border-radius: 4px; padding: 4px; }}"
            f"QMenu::item:selected {{ background: {C_BORDER}; }}"
        )

        move_menu = menu.addMenu("Move To")
        for status in TaskStatus:
            if status == self.task.status:
                continue
            action = move_menu.addAction(_STATUS_LABELS[status])
            action.setData(status)
            action.triggered.connect(
                lambda checked, s=status: self.move_requested.emit(self.task.id, s)
            )

        delete_action = menu.addAction("Delete")
        delete_action.triggered.connect(
            lambda: self.delete_requested.emit(self.task.id)
        )

        menu.exec(event.globalPos())


# ── KanbanColumn ─────────────────────────────────────────────────────────────

class _KanbanColumn(QWidget):
    """A single column in the Kanban board."""

    def __init__(self, status: TaskStatus, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.status = status
        self._cards: List[TaskCard] = []

        self.setStyleSheet(f"background: transparent;")

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # Header
        header = QHBoxLayout()
        color = _STATUS_COLORS.get(status, C_MUTED)
        dot = QLabel("\u25cf")
        dot.setStyleSheet(f"color: {color}; font-size: 14px;")
        dot.setFixedWidth(18)
        header.addWidget(dot)

        name_lbl = QLabel(_STATUS_LABELS[status])
        name_lbl.setStyleSheet(
            f"color: {C_TEXT}; font-size: 14px; font-weight: 700;"
        )
        header.addWidget(name_lbl)

        self._count_lbl = QLabel("0")
        self._count_lbl.setStyleSheet(
            f"background: {C_BORDER}; color: {C_MUTED}; font-size: 11px;"
            f" border-radius: 8px; padding: 1px 7px; font-weight: 600;"
        )
        header.addWidget(self._count_lbl)
        header.addStretch()
        root.addLayout(header)

        # Scroll area for cards
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(
            f"QScrollArea {{ background: transparent; border: none; }}"
            f"QScrollBar:vertical {{ width: 6px; background: {C_BG}; }}"
            f"QScrollBar::handle:vertical {{ background: {C_BORDER}; border-radius: 3px; }}"
        )

        self._container = QWidget()
        self._container.setStyleSheet("background: transparent;")
        self._card_layout = QVBoxLayout(self._container)
        self._card_layout.setContentsMargins(0, 0, 0, 0)
        self._card_layout.setSpacing(8)
        self._card_layout.addStretch()

        scroll.setWidget(self._container)
        root.addWidget(scroll)

    def add_card(self, card: TaskCard) -> None:
        """Insert a card above the stretch spacer."""
        self._cards.append(card)
        self._card_layout.insertWidget(self._card_layout.count() - 1, card)
        self._count_lbl.setText(str(len(self._cards)))

    def clear_cards(self) -> None:
        """Remove all cards from the column."""
        for card in self._cards:
            self._card_layout.removeWidget(card)
            card.deleteLater()
        self._cards.clear()
        self._count_lbl.setText("0")


# ── Inline add-task form ─────────────────────────────────────────────────────

class _AddTaskForm(QFrame):
    """Small inline form for quickly adding a task."""

    task_submitted = pyqtSignal(str, object)  # title, TaskPriority

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setStyleSheet(
            f"QFrame {{ background: {C_CARD}; border: 1px solid {C_BORDER};"
            f"  border-radius: 8px; }}"
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)

        self._title_input = QLineEdit()
        self._title_input.setPlaceholderText("New task title...")
        self._title_input.setStyleSheet(
            f"QLineEdit {{ background: {C_BG}; color: {C_TEXT};"
            f"  border: 1px solid {C_BORDER}; border-radius: 4px;"
            f"  padding: 6px; font-size: 13px; }}"
            f"QLineEdit:focus {{ border-color: {C_ACCENT}; }}"
        )
        self._title_input.returnPressed.connect(self._submit)
        lay.addWidget(self._title_input, 1)

        self._priority_combo = QComboBox()
        self._priority_combo.setStyleSheet(
            f"QComboBox {{ background: {C_BG}; color: {C_TEXT};"
            f"  border: 1px solid {C_BORDER}; border-radius: 4px;"
            f"  padding: 5px 8px; font-size: 12px; }}"
        )
        for p in TaskPriority:
            self._priority_combo.addItem(p.value.title(), p)
        self._priority_combo.setCurrentIndex(1)  # MEDIUM
        lay.addWidget(self._priority_combo)

        add_btn = QPushButton("Add")
        add_btn.setStyleSheet(
            f"QPushButton {{ background: {C_GREEN}; color: #fff; border: none;"
            f"  border-radius: 4px; padding: 6px 14px; font-weight: 600;"
            f"  font-size: 12px; }}"
        )
        add_btn.clicked.connect(self._submit)
        lay.addWidget(add_btn)

    def _submit(self) -> None:
        title = self._title_input.text().strip()
        if not title:
            return
        priority = self._priority_combo.currentData()
        self.task_submitted.emit(title, priority)
        self._title_input.clear()


# ── TaskPanel (main widget) ──────────────────────────────────────────────────

class TaskPanel(QWidget):
    """
    Kanban-style task management panel.

    Bind to a project via :meth:`bind_project` to load and display tasks.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._task_manager: Optional[TaskManager] = None
        self._cdc_store = None
        self._cdc_restart_callback: Optional[Callable] = None
        self._columns: Dict[TaskStatus, _KanbanColumn] = {}
        self.setStyleSheet(f"background: {C_BG};")
        self._build_ui()

    # ── UI construction ──────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Toolbar
        toolbar = QHBoxLayout()
        title = QLabel("Tasks")
        title.setStyleSheet(
            f"color: {C_ACCENT}; font-size: 20px; font-weight: 700;"
        )
        toolbar.addWidget(title)
        toolbar.addStretch()

        self._gen_plan_btn = QPushButton("Auto-Generate from Plan")
        self._gen_plan_btn.setStyleSheet(self._toolbar_btn_style())
        self._gen_plan_btn.clicked.connect(self._on_gen_from_plan)
        self._gen_plan_btn.setEnabled(False)
        toolbar.addWidget(self._gen_plan_btn)

        self._gen_advisor_btn = QPushButton("Auto-Generate from Advisor")
        self._gen_advisor_btn.setStyleSheet(self._toolbar_btn_style())
        self._gen_advisor_btn.clicked.connect(self._on_gen_from_advisories)
        self._gen_advisor_btn.setEnabled(False)
        toolbar.addWidget(self._gen_advisor_btn)

        root.addLayout(toolbar)

        # Splitter: top = Kanban + add form, bottom = CDC Sessions
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setStyleSheet(
            f"QSplitter::handle {{ background: {C_BORDER}; height: 3px; }}"
        )

        # ── Top: Kanban board ───────────────────────────────────────
        kanban_widget = QWidget()
        kanban_lay = QVBoxLayout(kanban_widget)
        kanban_lay.setContentsMargins(0, 0, 0, 0)
        kanban_lay.setSpacing(10)

        # Inline add-task form
        self._add_form = _AddTaskForm()
        self._add_form.task_submitted.connect(self._on_add_task)
        kanban_lay.addWidget(self._add_form)

        # Kanban columns
        columns_layout = QHBoxLayout()
        columns_layout.setSpacing(12)

        for status in TaskStatus:
            col = _KanbanColumn(status)
            self._columns[status] = col
            columns_layout.addWidget(col, 1)

        kanban_lay.addLayout(columns_layout, 1)
        splitter.addWidget(kanban_widget)

        # ── Bottom: CDC Sessions ────────────────────────────────────
        cdc_widget = QWidget()
        cdc_lay = QVBoxLayout(cdc_widget)
        cdc_lay.setContentsMargins(0, 8, 0, 0)
        cdc_lay.setSpacing(8)

        cdc_header = QHBoxLayout()
        cdc_title = QLabel("CDC Replication Sessions")
        cdc_title.setStyleSheet(
            f"color: {C_ACCENT}; font-size: 16px; font-weight: 700;"
        )
        cdc_header.addWidget(cdc_title)
        cdc_header.addStretch()

        self._cdc_refresh_btn = QPushButton("Refresh")
        self._cdc_refresh_btn.setStyleSheet(self._toolbar_btn_style())
        self._cdc_refresh_btn.clicked.connect(self.refresh_cdc_sessions)
        cdc_header.addWidget(self._cdc_refresh_btn)
        cdc_lay.addLayout(cdc_header)

        # CDC table
        self._cdc_table = QTableWidget(0, 7)
        self._cdc_table.setHorizontalHeaderLabels([
            "Name", "Source", "Target", "Tables", "Status", "Last Updated", "Actions"
        ])
        self._cdc_table.horizontalHeader().setStretchLastSection(True)
        self._cdc_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._cdc_table.verticalHeader().setVisible(False)
        self._cdc_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._cdc_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._cdc_table.setAlternatingRowColors(True)
        self._cdc_table.setStyleSheet(
            f"QTableWidget {{ background: {C_BG}; color: {C_TEXT};"
            f"  gridline-color: {C_BORDER}; border: 1px solid {C_BORDER};"
            f"  border-radius: 6px; font-size: 12px; }}"
            f"QTableWidget::item {{ padding: 6px; }}"
            f"QTableWidget::item:alternate {{ background: #0d1117; }}"
            f"QHeaderView::section {{ background: {C_CARD}; color: {C_ACCENT};"
            f"  border: 1px solid {C_BORDER}; padding: 6px;"
            f"  font-weight: 600; font-size: 12px; }}"
        )
        cdc_lay.addWidget(self._cdc_table, 1)

        self._cdc_empty_label = QLabel(
            "No CDC sessions yet. Start a CDC replication from the CDC panel "
            "and it will appear here for restart/resume."
        )
        self._cdc_empty_label.setStyleSheet(
            f"color: {C_MUTED}; font-size: 12px; padding: 20px;"
        )
        self._cdc_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cdc_lay.addWidget(self._cdc_empty_label)

        splitter.addWidget(cdc_widget)

        # Default split ratio: 60% kanban, 40% CDC
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

        root.addWidget(splitter, 1)

    # ── Binding ──────────────────────────────────────────────────────────────

    def bind_project(self, task_manager: TaskManager) -> None:
        """Connect to a project's TaskManager and refresh the board."""
        self._task_manager = task_manager
        self._gen_plan_btn.setEnabled(True)
        self._gen_advisor_btn.setEnabled(True)
        self._refresh()

    def bind_cdc_store(self, cdc_store, restart_callback: Callable = None) -> None:
        """Connect to a CDCSessionStore for displaying past CDC sessions."""
        self._cdc_store = cdc_store
        self._cdc_restart_callback = restart_callback
        self.refresh_cdc_sessions()

    # ── Refresh ──────────────────────────────────────────────────────────────

    def _refresh(self) -> None:
        """Reload all tasks from the manager and rebuild cards."""
        if self._task_manager is None:
            return

        for col in self._columns.values():
            col.clear_cards()

        tasks = self._task_manager.list()
        for task in tasks:
            card = TaskCard(task)
            card.move_requested.connect(self._on_move_task)
            card.delete_requested.connect(self._on_delete_task)
            col = self._columns.get(task.status)
            if col is not None:
                col.add_card(card)

    # ── Slots ────────────────────────────────────────────────────────────────

    def _on_add_task(self, title: str, priority: TaskPriority) -> None:
        if self._task_manager is None:
            return
        try:
            self._task_manager.add(title, priority=priority)
            self._refresh()
        except Exception as exc:
            logger.error("Failed to add task: {}", exc)

    def _on_move_task(self, task_id: str, new_status: TaskStatus) -> None:
        if self._task_manager is None:
            return
        try:
            self._task_manager.update(task_id, status=new_status)
            self._refresh()
        except Exception as exc:
            logger.error("Failed to move task {}: {}", task_id, exc)

    def _on_delete_task(self, task_id: str) -> None:
        if self._task_manager is None:
            return
        try:
            self._task_manager.delete(task_id)
            self._refresh()
        except Exception as exc:
            logger.error("Failed to delete task {}: {}", task_id, exc)

    def _on_gen_from_plan(self) -> None:
        """Placeholder — caller should set self._plan before invoking."""
        if self._task_manager is None:
            return
        plan = getattr(self, "_plan", None)
        if plan is None:
            logger.warning("No migration plan bound — cannot generate tasks")
            return
        try:
            self._task_manager.from_plan(plan)
            self._refresh()
        except Exception as exc:
            logger.error("Failed to generate tasks from plan: {}", exc)

    def _on_gen_from_advisories(self) -> None:
        """Placeholder — caller should set self._advisories before invoking."""
        if self._task_manager is None:
            return
        advisories = getattr(self, "_advisories", None)
        if not advisories:
            logger.warning("No advisories bound — cannot generate tasks")
            return
        try:
            self._task_manager.from_advisories(advisories)
            self._refresh()
        except Exception as exc:
            logger.error("Failed to generate tasks from advisories: {}", exc)

    # ── CDC Sessions ────────────────────────────────────────────────────────

    def refresh_cdc_sessions(self) -> None:
        """Reload CDC sessions from the store and rebuild the table."""
        if self._cdc_store is None:
            return

        sessions = self._cdc_store.list_sessions()
        self._cdc_table.setRowCount(len(sessions))
        self._cdc_empty_label.setVisible(len(sessions) == 0)
        self._cdc_table.setVisible(len(sessions) > 0)

        _STATUS_BADGE = {
            "running":   (C_ACCENT,  "RUNNING"),
            "paused":    ("#ffd000",  "PAUSED"),
            "stopped":   (C_MUTED,   "STOPPED"),
            "completed": (C_GREEN,   "COMPLETED"),
            "error":     (C_RED,     "ERROR"),
        }

        for row, session in enumerate(sessions):
            # Name
            self._cdc_table.setItem(row, 0, QTableWidgetItem(session.name))

            # Source type
            self._cdc_table.setItem(row, 1,
                QTableWidgetItem(session.source_db_type.upper()))

            # Target type
            self._cdc_table.setItem(row, 2,
                QTableWidgetItem(session.target_db_type.upper()))

            # Tables count
            n_tables = len(session.table_map) if session.table_map else 0
            self._cdc_table.setItem(row, 3,
                QTableWidgetItem(f"{n_tables} table(s)"))

            # Status badge
            color, label = _STATUS_BADGE.get(
                session.status.value, (C_MUTED, session.status.value.upper())
            )
            status_item = QTableWidgetItem(label)
            from PyQt6.QtGui import QColor as _QColor
            status_item.setForeground(_QColor(color))
            font = status_item.font()
            font.setBold(True)
            status_item.setFont(font)
            self._cdc_table.setItem(row, 4, status_item)

            # Last updated
            ts = session.stopped_at or session.updated_at or session.created_at
            if ts:
                try:
                    from datetime import datetime as _dt
                    dt = _dt.fromisoformat(ts.replace("Z", "+00:00"))
                    ts_display = dt.strftime("%Y-%m-%d %H:%M")
                except Exception:
                    ts_display = ts[:16]
            else:
                ts_display = "—"
            self._cdc_table.setItem(row, 5, QTableWidgetItem(ts_display))

            # Action buttons
            actions_widget = QWidget()
            actions_lay = QHBoxLayout(actions_widget)
            actions_lay.setContentsMargins(4, 2, 4, 2)
            actions_lay.setSpacing(6)

            # Restart button (only if stopped/error/completed)
            if session.status.value in ("stopped", "error", "completed", "paused"):
                restart_btn = QPushButton("Restart")
                restart_btn.setStyleSheet(
                    f"QPushButton {{ background: {C_ACCENT}; color: #000;"
                    f"  border: none; border-radius: 4px; padding: 4px 12px;"
                    f"  font-size: 11px; font-weight: 600; }}"
                    f"QPushButton:hover {{ background: #33e0ff; }}"
                )
                sid = session.id
                restart_btn.clicked.connect(
                    lambda checked, s=sid: self._on_cdc_restart(s)
                )
                actions_lay.addWidget(restart_btn)

            # Delete button
            delete_btn = QPushButton("Delete")
            delete_btn.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {C_RED};"
                f"  border: 1px solid {C_RED}; border-radius: 4px;"
                f"  padding: 4px 10px; font-size: 11px; }}"
                f"QPushButton:hover {{ background: {C_RED}; color: #fff; }}"
            )
            sid = session.id
            delete_btn.clicked.connect(
                lambda checked, s=sid: self._on_cdc_delete(s)
            )
            actions_lay.addWidget(delete_btn)
            actions_lay.addStretch()

            self._cdc_table.setCellWidget(row, 6, actions_widget)

    def _on_cdc_restart(self, session_id: str) -> None:
        """Restart a CDC session via the callback from MainWindow."""
        if self._cdc_restart_callback:
            self._cdc_restart_callback(session_id)

    def _on_cdc_delete(self, session_id: str) -> None:
        """Delete a CDC session from the store."""
        if self._cdc_store is None:
            return
        try:
            self._cdc_store.delete_session(session_id)
            self.refresh_cdc_sessions()
        except Exception as exc:
            logger.error("Failed to delete CDC session {}: {}", session_id, exc)

    # ── Style helpers ────────────────────────────────────────────────────────

    @staticmethod
    def _toolbar_btn_style() -> str:
        return (
            f"QPushButton {{ background: transparent; color: {C_ACCENT};"
            f"  border: 1px solid {C_BORDER}; border-radius: 6px;"
            f"  padding: 6px 14px; font-size: 12px; font-weight: 600; }}"
            f"QPushButton:hover {{ border-color: {C_ACCENT}; background: {C_CARD}; }}"
            f"QPushButton:disabled {{ color: {C_MUTED}; border-color: {C_BORDER}; }}"
        )
