"""
SchedulerPanel — Migration job scheduler management panel for DBMigratePro.

Provides a dark-themed PyQt6 panel for creating, viewing, and managing
scheduled migration jobs (cron and one-time).
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional

from PyQt6.QtCore import Qt, QDateTime, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from loguru import logger

from core.scheduler import MigrationScheduler, ScheduledJob


# ── Palette ──────────────────────────────────────────────────────────────────

C_BG     = "#060912"
C_CARD   = "#0d1117"
C_BORDER = "#1e2533"
C_TEXT   = "#c9d1d9"
C_MUTED  = "#8b949e"
C_ACCENT = "#f97316"
C_GREEN  = "#2dba6e"
C_RED    = "#ff4d6a"

_STATUS_COLORS: Dict[str, str] = {
    "idle":      C_MUTED,
    "running":   C_ACCENT,
    "completed": C_GREEN,
    "failed":    C_RED,
}

# Common cron presets for the helper dropdown
_CRON_PRESETS = [
    ("Custom", ""),
    ("Daily at 2:00 AM",       "0 2 * * *"),
    ("Daily at midnight",      "0 0 * * *"),
    ("Every 6 hours",          "0 */6 * * *"),
    ("Every 12 hours",         "0 0,12 * * *"),
    ("Weekdays at 3:00 AM",    "0 3 * * 1-5"),
    ("Saturdays at 1:00 AM",   "0 1 * * 6"),
    ("Sundays at 4:00 AM",     "0 4 * * 0"),
    ("First of month at 2 AM", "0 2 1 * *"),
    ("Every 30 minutes",       "*/30 * * * *"),
]


# ── Style helpers ────────────────────────────────────────────────────────────

def _btn_style(color: str, text_color: str = "#ffffff") -> str:
    return (
        f"QPushButton {{ background: {color}; color: {text_color}; border: none;"
        f"  border-radius: 6px; padding: 7px 16px; font-weight: 600;"
        f"  font-size: 12px; }}"
        f"QPushButton:hover {{ opacity: 0.85; }}"
        f"QPushButton:disabled {{ background: {C_BORDER}; color: {C_MUTED}; }}"
    )


def _input_style() -> str:
    return (
        f"QLineEdit, QComboBox, QDateTimeEdit {{"
        f"  background: {C_BG}; color: {C_TEXT}; border: 1px solid {C_BORDER};"
        f"  border-radius: 4px; padding: 6px; font-size: 13px;"
        f"}}"
        f"QLineEdit:focus, QDateTimeEdit:focus {{"
        f"  border-color: {C_ACCENT};"
        f"}}"
    )


def _status_badge(status: str) -> QLabel:
    """Create a coloured status badge label."""
    color = _STATUS_COLORS.get(status, C_MUTED)
    lbl = QLabel(status.title())
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lbl.setStyleSheet(
        f"background: {color}; color: #000; font-size: 11px;"
        f" font-weight: 700; border-radius: 4px; padding: 2px 8px;"
    )
    lbl.setFixedHeight(20)
    return lbl


# ── NewScheduleDialog ────────────────────────────────────────────────────────

class _NewScheduleDialog(QDialog):
    """Dialog for creating a new scheduled migration job."""

    def __init__(
        self,
        project_names: List[str],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("New Scheduled Job")
        self.setMinimumSize(460, 420)
        self.setStyleSheet(
            f"QDialog {{ background: {C_BG}; }}"
            f"QFrame {{ background: {C_CARD}; border: 1px solid {C_BORDER};"
            f"  border-radius: 8px; }}"
            f"QRadioButton {{ color: {C_TEXT}; font-size: 13px; }}"
            f"QLabel {{ color: {C_TEXT}; font-size: 13px; }}"
            + _input_style()
        )
        self._project_names = project_names
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 20, 20, 20)
        root.setSpacing(14)

        title = QLabel("Create Scheduled Migration")
        title.setStyleSheet(f"color: {C_ACCENT}; font-size: 18px; font-weight: 700;")
        root.addWidget(title)

        card = QFrame()
        form = QVBoxLayout(card)
        form.setContentsMargins(16, 14, 16, 14)
        form.setSpacing(10)

        # Job name
        form.addWidget(QLabel("Job Name"))
        self._name_input = QLineEdit()
        self._name_input.setPlaceholderText("Nightly migration run")
        form.addWidget(self._name_input)

        # Project
        form.addWidget(QLabel("Project"))
        self._project_combo = QComboBox()
        for pn in self._project_names:
            self._project_combo.addItem(pn)
        form.addWidget(self._project_combo)

        # Schedule type
        form.addWidget(QLabel("Schedule Type"))
        type_row = QHBoxLayout()
        self._radio_cron = QRadioButton("Cron (recurring)")
        self._radio_cron.setChecked(True)
        self._radio_once = QRadioButton("One-time")
        type_row.addWidget(self._radio_cron)
        type_row.addWidget(self._radio_once)
        type_row.addStretch()
        form.addLayout(type_row)
        self._radio_cron.toggled.connect(self._on_type_changed)

        # Cron section
        self._cron_frame = QFrame()
        self._cron_frame.setStyleSheet("border: none;")
        cron_lay = QVBoxLayout(self._cron_frame)
        cron_lay.setContentsMargins(0, 0, 0, 0)
        cron_lay.setSpacing(6)

        cron_lay.addWidget(QLabel("Preset"))
        self._preset_combo = QComboBox()
        for label, expr in _CRON_PRESETS:
            self._preset_combo.addItem(label, expr)
        self._preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        cron_lay.addWidget(self._preset_combo)

        cron_lay.addWidget(QLabel("Cron Expression (M H D Mon W)"))
        self._cron_input = QLineEdit()
        self._cron_input.setPlaceholderText("0 2 * * *")
        cron_lay.addWidget(self._cron_input)
        form.addWidget(self._cron_frame)

        # One-time section
        self._once_frame = QFrame()
        self._once_frame.setStyleSheet("border: none;")
        once_lay = QVBoxLayout(self._once_frame)
        once_lay.setContentsMargins(0, 0, 0, 0)
        once_lay.setSpacing(6)
        once_lay.addWidget(QLabel("Run At"))
        self._datetime_edit = QDateTimeEdit()
        self._datetime_edit.setCalendarPopup(True)
        self._datetime_edit.setDateTime(QDateTime.currentDateTime().addSecs(3600))
        self._datetime_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        once_lay.addWidget(self._datetime_edit)
        form.addWidget(self._once_frame)
        self._once_frame.hide()

        root.addWidget(card)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {C_MUTED};"
            f"  border: 1px solid {C_BORDER}; border-radius: 6px;"
            f"  padding: 8px 18px; font-size: 13px; }}"
        )
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        create_btn = QPushButton("Create")
        create_btn.setStyleSheet(_btn_style(C_GREEN))
        create_btn.clicked.connect(self.accept)
        btn_row.addWidget(create_btn)
        root.addLayout(btn_row)

    def _on_type_changed(self, cron_checked: bool) -> None:
        self._cron_frame.setVisible(cron_checked)
        self._once_frame.setVisible(not cron_checked)

    def _on_preset_changed(self, index: int) -> None:
        expr = self._preset_combo.currentData()
        if expr:
            self._cron_input.setText(expr)

    # ── Result accessors ─────────────────────────────────────────────────────

    def get_job_name(self) -> str:
        return self._name_input.text().strip()

    def get_project_name(self) -> str:
        return self._project_combo.currentText()

    def is_cron(self) -> bool:
        return self._radio_cron.isChecked()

    def get_cron_expr(self) -> str:
        return self._cron_input.text().strip()

    def get_run_at(self) -> datetime:
        qdt = self._datetime_edit.dateTime()
        return datetime(
            qdt.date().year(), qdt.date().month(), qdt.date().day(),
            qdt.time().hour(), qdt.time().minute(), 0,
            tzinfo=timezone.utc,
        )


# ── SchedulerPanel ───────────────────────────────────────────────────────────

class SchedulerPanel(QWidget):
    """
    Panel for managing scheduled migration jobs.

    Displays a table of all jobs with status, toggle, and action buttons.
    Bind via :meth:`bind_scheduler` to connect to a
    :class:`MigrationScheduler` instance.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._scheduler: Optional[MigrationScheduler] = None
        self._project_names: List[str] = []
        self.setStyleSheet(f"background: {C_BG};")
        self._build_ui()

        # Auto-refresh every 30 seconds
        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self._refresh)

    # ── UI construction ──────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Toolbar
        toolbar = QHBoxLayout()
        title = QLabel("Scheduled Migrations")
        title.setStyleSheet(
            f"color: {C_ACCENT}; font-size: 20px; font-weight: 700;"
        )
        toolbar.addWidget(title)
        toolbar.addStretch()

        self._new_btn = QPushButton("+ New Schedule")
        self._new_btn.setStyleSheet(_btn_style(C_GREEN))
        self._new_btn.clicked.connect(self._on_new_schedule)
        self._new_btn.setEnabled(False)
        toolbar.addWidget(self._new_btn)
        root.addLayout(toolbar)

        # Job table
        self._table = QTableWidget()
        self._table.setColumnCount(7)
        self._table.setHorizontalHeaderLabels([
            "Name", "Project", "Schedule", "Next Run", "Last Run", "Status", "Actions",
        ])
        self._table.setStyleSheet(
            f"QTableWidget {{"
            f"  background: {C_CARD}; color: {C_TEXT};"
            f"  border: 1px solid {C_BORDER}; border-radius: 8px;"
            f"  gridline-color: {C_BORDER}; font-size: 13px;"
            f"}}"
            f"QTableWidget::item {{ padding: 6px; }}"
            f"QHeaderView::section {{"
            f"  background: {C_BG}; color: {C_MUTED}; border: none;"
            f"  border-bottom: 1px solid {C_BORDER}; padding: 8px;"
            f"  font-weight: 700; font-size: 12px;"
            f"}}"
            f"QTableWidget::item:selected {{ background: {C_BORDER}; }}"
        )
        self._table.verticalHeader().setVisible(False)
        self._table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        header = self._table.horizontalHeader()
        if header is not None:
            header.setStretchLastSection(True)
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            for col in range(1, 7):
                header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)

        root.addWidget(self._table, 1)

    # ── Binding ──────────────────────────────────────────────────────────────

    def bind_scheduler(
        self,
        scheduler: MigrationScheduler,
        project_names: Optional[List[str]] = None,
    ) -> None:
        """Connect to a scheduler instance and load its jobs."""
        self._scheduler = scheduler
        self._project_names = project_names or []
        self._new_btn.setEnabled(True)
        self._refresh()
        self._timer.start()

    # ── Refresh ──────────────────────────────────────────────────────────────

    def _refresh(self) -> None:
        """Reload the job list from the scheduler and rebuild the table."""
        if self._scheduler is None:
            return

        jobs = self._scheduler.list_jobs()
        self._table.setRowCount(len(jobs))

        for row, job in enumerate(jobs):
            # Name
            self._table.setItem(row, 0, self._text_item(job.name))

            # Project
            self._table.setItem(row, 1, self._text_item(job.project_path))

            # Schedule
            schedule_text = job.cron_expr if job.cron_expr else (
                f"Once: {self._fmt_dt(job.run_at)}" if job.run_at else "N/A"
            )
            self._table.setItem(row, 2, self._text_item(schedule_text))

            # Next Run
            self._table.setItem(row, 3, self._text_item(self._fmt_dt(job.next_run)))

            # Last Run
            self._table.setItem(row, 4, self._text_item(self._fmt_dt(job.last_run)))

            # Status badge
            badge = _status_badge(job.status)
            self._table.setCellWidget(row, 5, badge)

            # Actions
            actions = self._build_action_widget(job)
            self._table.setCellWidget(row, 6, actions)

        self._table.resizeRowsToContents()

    # ── Actions per row ──────────────────────────────────────────────────────

    def _build_action_widget(self, job: ScheduledJob) -> QWidget:
        """Build a row of action buttons for a single job."""
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(4, 2, 4, 2)
        lay.setSpacing(6)

        # Enable / Disable toggle
        toggle = QCheckBox("Enabled")
        toggle.setChecked(job.enabled)
        toggle.setStyleSheet(f"QCheckBox {{ color: {C_TEXT}; font-size: 11px; }}")
        toggle.toggled.connect(lambda checked, jid=job.id: self._on_toggle(jid, checked))
        lay.addWidget(toggle)

        # Run Now
        run_btn = QPushButton("Run Now")
        run_btn.setStyleSheet(_btn_style(C_ACCENT))
        run_btn.setFixedHeight(24)
        run_btn.clicked.connect(lambda _, jid=job.id: self._on_run_now(jid))
        lay.addWidget(run_btn)

        # Delete
        del_btn = QPushButton("Delete")
        del_btn.setStyleSheet(_btn_style(C_RED))
        del_btn.setFixedHeight(24)
        del_btn.clicked.connect(lambda _, jid=job.id: self._on_delete(jid))
        lay.addWidget(del_btn)

        return w

    # ── Slots ────────────────────────────────────────────────────────────────

    def _on_new_schedule(self) -> None:
        """Open the new-schedule dialog."""
        if self._scheduler is None:
            return

        dlg = _NewScheduleDialog(self._project_names, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        name = dlg.get_job_name()
        if not name:
            return

        project = dlg.get_project_name()
        try:
            if dlg.is_cron():
                expr = dlg.get_cron_expr()
                if not expr:
                    logger.warning("Empty cron expression — skipping")
                    return
                self._scheduler.schedule_cron(name, expr, project)
            else:
                run_at = dlg.get_run_at()
                self._scheduler.schedule_once(name, run_at, project)
            self._refresh()
        except Exception as exc:
            logger.error("Failed to create scheduled job: {}", exc)

    def _on_toggle(self, job_id: str, enabled: bool) -> None:
        if self._scheduler is None:
            return
        try:
            if enabled:
                self._scheduler.enable(job_id)
            else:
                self._scheduler.disable(job_id)
        except Exception as exc:
            logger.error("Failed to toggle job {}: {}", job_id, exc)

    def _on_run_now(self, job_id: str) -> None:
        if self._scheduler is None:
            return
        try:
            jobs = {j.id: j for j in self._scheduler.list_jobs()}
            job = jobs.get(job_id)
            if job is not None:
                self._scheduler._execute_job(job)
                self._refresh()
        except Exception as exc:
            logger.error("Failed to run job {}: {}", job_id, exc)

    def _on_delete(self, job_id: str) -> None:
        if self._scheduler is None:
            return

        reply = QMessageBox.question(
            self,
            "Delete Scheduled Job",
            "Are you sure you want to delete this scheduled job?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        try:
            self._scheduler.cancel(job_id)
            self._refresh()
        except Exception as exc:
            logger.error("Failed to delete job {}: {}", job_id, exc)

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _text_item(text: str) -> QTableWidgetItem:
        item = QTableWidgetItem(text or "")
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        return item

    @staticmethod
    def _fmt_dt(iso_str: Optional[str]) -> str:
        """Format an ISO datetime string for display, or return '--'."""
        if not iso_str:
            return "--"
        try:
            dt = datetime.fromisoformat(iso_str)
            return dt.strftime("%Y-%m-%d %H:%M")
        except (ValueError, TypeError):
            return iso_str
