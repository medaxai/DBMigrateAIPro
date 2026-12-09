"""
MigrationHistoryPanel — PyQt6 panel showing all past migration runs.

Features
--------
- Filterable/sortable table of all migration runs
- Status badges (Success / Failed / Cancelled / Rolled-back)
- Row-count, duration, throughput columns
- Right-click context menu: View Details / Rollback / Export report
- Live search bar (filters by table name, project, date)
- Detail drawer: per-table breakdown + step timing
"""
from __future__ import annotations

import json
import os
import time
from typing import List, Optional

from PyQt6.QtCore import (
    Qt, QSortFilterProxyModel, QAbstractTableModel, QModelIndex,
    QThread, pyqtSignal, QTimer,
)
from PyQt6.QtGui import QColor, QFont, QIcon, QBrush
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QTableView, QHeaderView, QFrame, QSplitter,
    QTextEdit, QComboBox, QMenu, QDialog, QDialogButtonBox,
    QAbstractItemView, QSizePolicy,
)
from loguru import logger


# ── Palette ───────────────────────────────────────────────────────────────────

_BG      = "#080b11"
_CARD    = "#0d1117"
_BORDER  = "#1e2533"
_CYAN    = "#f97316"
_GREEN   = "#00ff9f"
_RED     = "#ff4d6a"
_YELLOW  = "#ffd000"
_TEXT    = "#c9d1d9"
_MUTED   = "#8b949e"

_STATUS_COLORS = {
    "completed":   _GREEN,
    "failed":      _RED,
    "cancelled":   _YELLOW,
    "rolled_back": _MUTED,
    "running":     _CYAN,
    "queued":      _MUTED,
}


# ── Data model ────────────────────────────────────────────────────────────────

class HistoryRecord:
    """Lightweight representation of one migration run."""
    __slots__ = (
        "run_id", "project", "source_db", "target_db",
        "status", "tables", "rows", "duration_sec", "started_at",
        "error", "details",
    )

    def __init__(self, d: dict):
        self.run_id      = d.get("run_id", "")
        self.project     = d.get("project", "—")
        self.source_db   = d.get("source_db", "—")
        self.target_db   = d.get("target_db", "—")
        self.status      = d.get("status", "unknown")
        self.tables      = d.get("tables_migrated", 0)
        self.rows        = d.get("rows_migrated", 0)
        self.duration_sec= d.get("duration_sec", 0.0)
        self.started_at  = d.get("started_at", 0.0)
        self.error       = d.get("error", "")
        self.details     = d.get("details", {})

    @property
    def throughput(self) -> str:
        if self.duration_sec > 0:
            rps = self.rows / self.duration_sec
            if rps >= 1_000_000:
                return f"{rps/1_000_000:.1f}M r/s"
            if rps >= 1_000:
                return f"{rps/1_000:.1f}K r/s"
            return f"{rps:.0f} r/s"
        return "—"

    @property
    def started_str(self) -> str:
        if self.started_at:
            import datetime
            dt = datetime.datetime.fromtimestamp(self.started_at)
            return dt.strftime("%Y-%m-%d %H:%M")
        return "—"

    @property
    def duration_str(self) -> str:
        s = self.duration_sec
        if s <= 0:
            return "—"
        if s < 60:
            return f"{s:.1f}s"
        m, s2 = divmod(int(s), 60)
        if m < 60:
            return f"{m}m {s2}s"
        h, m2 = divmod(m, 60)
        return f"{h}h {m2}m"


# ── Table model ───────────────────────────────────────────────────────────────

_COLUMNS = ["Started", "Project", "Source → Target", "Status", "Tables", "Rows", "Duration", "Throughput"]

class HistoryTableModel(QAbstractTableModel):

    def __init__(self, records: Optional[List[HistoryRecord]] = None):
        super().__init__()
        self._records: List[HistoryRecord] = records or []

    def rowCount(self, parent=QModelIndex()) -> int:
        return len(self._records)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(_COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return _COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        rec = self._records[index.row()]
        col = index.column()

        if role == Qt.ItemDataRole.DisplayRole:
            vals = [
                rec.started_str,
                rec.project,
                f"{rec.source_db} → {rec.target_db}",
                rec.status.upper(),
                str(rec.tables),
                f"{rec.rows:,}",
                rec.duration_str,
                rec.throughput,
            ]
            return vals[col]

        if role == Qt.ItemDataRole.ForegroundRole:
            if col == 3:  # Status column
                color = _STATUS_COLORS.get(rec.status, _MUTED)
                return QBrush(QColor(color))
            return QBrush(QColor(_TEXT))

        if role == Qt.ItemDataRole.UserRole:
            return rec

        return None

    def load_records(self, records: List[HistoryRecord]):
        self.beginResetModel()
        self._records = records
        self.endResetModel()

    def record_at(self, row: int) -> Optional[HistoryRecord]:
        if 0 <= row < len(self._records):
            return self._records[row]
        return None


# ── Detail dialog ─────────────────────────────────────────────────────────────

class MigrationDetailDialog(QDialog):
    def __init__(self, rec: HistoryRecord, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Migration Details — {rec.run_id[:8]}…")
        self.setMinimumSize(700, 500)
        self.setStyleSheet(f"background:{_BG}; color:{_TEXT};")

        layout = QVBoxLayout(self)

        # Header
        hdr = QLabel(f"<b>{rec.project}</b>  |  {rec.source_db} → {rec.target_db}")
        hdr.setStyleSheet(f"color:{_CYAN}; font-size:14px;")
        layout.addWidget(hdr)

        status_lbl = QLabel(rec.status.upper())
        color = _STATUS_COLORS.get(rec.status, _MUTED)
        status_lbl.setStyleSheet(
            f"color:{color}; font-weight:bold; font-size:16px; padding:4px;"
        )
        layout.addWidget(status_lbl)

        # Stats row
        stats = QHBoxLayout()
        for label, val in [
            ("Started",    rec.started_str),
            ("Duration",   rec.duration_str),
            ("Tables",     str(rec.tables)),
            ("Rows",       f"{rec.rows:,}"),
            ("Throughput", rec.throughput),
        ]:
            card = self._stat_card(label, val)
            stats.addWidget(card)
        layout.addLayout(stats)

        # Detail JSON / error
        detail_txt = QTextEdit()
        detail_txt.setReadOnly(True)
        detail_txt.setStyleSheet(
            f"background:{_CARD}; color:{_TEXT}; font-family:Consolas,monospace; border:1px solid {_BORDER};"
        )
        content = {}
        if rec.error:
            content["error"] = rec.error
        content["details"] = rec.details
        detail_txt.setPlainText(json.dumps(content, indent=2))
        layout.addWidget(detail_txt)

        # Close button
        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        btns.rejected.connect(self.reject)
        btns.setStyleSheet(f"color:{_TEXT};")
        layout.addWidget(btns)

    def _stat_card(self, label: str, value: str) -> QFrame:
        card = QFrame()
        card.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:6px; padding:8px;}}"
        )
        v = QVBoxLayout(card)
        v.setSpacing(2)
        lbl = QLabel(label)
        lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        val = QLabel(value)
        val.setStyleSheet(f"color:{_TEXT}; font-size:13px; font-weight:bold;")
        v.addWidget(lbl)
        v.addWidget(val)
        return card


# ── Main Panel ────────────────────────────────────────────────────────────────

class MigrationHistoryPanel(QWidget):
    """
    Full migration history panel with search, filters, and detail view.
    """

    rollback_requested = pyqtSignal(str)            # emits run_id
    open_verification_requested = pyqtSignal(str)   # emits project_path of the selected run —
                                                    # MainWindow uses this to switch to the
                                                    # Verification panel preloaded with that run's
                                                    # 05_validation/ folder.

    def __init__(self, parent=None):
        super().__init__(parent)
        self._records: List[HistoryRecord] = []
        self._project_path: Optional[str] = None
        self._build_ui()
        # Don't load sample data — wait for project binding
        # self._load_sample_data()

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        self.setStyleSheet(f"background:{_BG}; color:{_TEXT};")
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Title row
        title_row = QHBoxLayout()
        title = QLabel("Migration History")
        title.setStyleSheet(f"color:{_CYAN}; font-size:20px; font-weight:bold;")
        title_row.addWidget(title)
        title_row.addStretch()

        refresh_btn = QPushButton("Refresh")
        refresh_btn.setFixedWidth(90)
        refresh_btn.setStyleSheet(self._btn_style(_CYAN))
        refresh_btn.clicked.connect(self._refresh)
        title_row.addWidget(refresh_btn)

        export_btn = QPushButton("Export CSV")
        export_btn.setFixedWidth(100)
        export_btn.setStyleSheet(self._btn_style(_MUTED))
        export_btn.clicked.connect(self._export_csv)
        title_row.addWidget(export_btn)

        root.addLayout(title_row)

        # Summary cards
        self._cards_row = QHBoxLayout()
        self._total_lbl      = self._make_card("Total Runs",   "0",   _CYAN)
        self._success_lbl    = self._make_card("Succeeded",    "0",   _GREEN)
        self._failed_lbl     = self._make_card("Failed",       "0",   _RED)
        self._rows_lbl       = self._make_card("Rows Migrated","0",   _TEXT)
        root.addLayout(self._cards_row)

        # Filter bar
        filter_bar = QHBoxLayout()

        self._search = QLineEdit()
        self._search.setPlaceholderText("Search by project, status, DB type…")
        self._search.setStyleSheet(
            f"background:{_CARD}; color:{_TEXT}; border:1px solid {_BORDER};"
            f" border-radius:4px; padding:6px;"
        )
        self._search.textChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._search, 3)

        self._status_filter = QComboBox()
        self._status_filter.addItems(["All Statuses", "completed", "failed", "cancelled", "rolled_back"])
        self._status_filter.setStyleSheet(
            f"background:{_CARD}; color:{_TEXT}; border:1px solid {_BORDER}; border-radius:4px; padding:4px;"
        )
        self._status_filter.currentTextChanged.connect(self._apply_filter)
        filter_bar.addWidget(self._status_filter, 1)

        self._scope_lbl = QLabel("Showing: All Projects")
        self._scope_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px; font-style:italic;")
        filter_bar.addWidget(self._scope_lbl)

        root.addLayout(filter_bar)

        # Table
        self._model = HistoryTableModel()
        self._proxy = QSortFilterProxyModel()
        self._proxy.setSourceModel(self._model)
        self._proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._proxy.setFilterKeyColumn(-1)

        self._table = QTableView()
        self._table.setModel(self._proxy)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setAlternatingRowColors(False)
        self._table.setSortingEnabled(True)
        self._table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._context_menu)
        self._table.doubleClicked.connect(self._open_detail)
        self._table.setStyleSheet(
            f"""
            QTableView {{
                background:{_CARD}; color:{_TEXT}; gridline-color:{_BORDER};
                border:1px solid {_BORDER}; border-radius:6px;
                selection-background-color:#1e3a5f;
            }}
            QHeaderView::section {{
                background:{_BG}; color:{_MUTED}; border:1px solid {_BORDER};
                padding:6px; font-weight:bold;
            }}
            """
        )
        hh = self._table.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(3, 110)

        root.addWidget(self._table)

        # Status bar
        self._status_lbl = QLabel("Ready")
        self._status_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        root.addWidget(self._status_lbl)

    # ── Helper widgets ────────────────────────────────────────────────────────

    def _make_card(self, label: str, value: str, color: str) -> QLabel:
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:8px; padding:10px;}}"
        )
        v = QVBoxLayout(frame)
        v.setSpacing(2)
        lbl = QLabel(label)
        lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        val = QLabel(value)
        val.setStyleSheet(f"color:{color}; font-size:22px; font-weight:bold;")
        v.addWidget(lbl)
        v.addWidget(val)
        self._cards_row.addWidget(frame)
        return val

    def _btn_style(self, color: str) -> str:
        return (
            f"QPushButton{{background:transparent; color:{color}; border:1px solid {color};"
            f" border-radius:4px; padding:6px 12px;}}"
            f"QPushButton:hover{{background:{color}22;}}"
        )

    # ── Data loading ──────────────────────────────────────────────────────────

    def load_records(self, records: List[dict]):
        self._records = [HistoryRecord(r) for r in records]
        self._model.load_records(self._records)
        self._update_summary()
        self._status_lbl.setText(f"{len(self._records)} run(s) loaded")

    def bind_project(self, project_path: str):
        """Load history from a specific project's history.db (creates if needed)."""
        self._project_path = project_path
        db_path = os.path.join(project_path, "history.db")
        try:
            from core.migration_history import MigrationHistory
            history = MigrationHistory(db_path=db_path)   # creates DB if missing
            records = history.get_recent(limit=100)
            if records:
                self.load_records(records)
                self._scope_lbl.setText(f"Showing: Current Project ({len(records)} run(s))")
            else:
                self._scope_lbl.setText("Showing: Current Project (no runs yet)")
                self.load_records([])
        except Exception as e:
            from loguru import logger
            logger.error(f"[History] Failed to load project history: {e}")
            self._scope_lbl.setText(f"History error: {e}")

    def _load_sample_data(self):
        """Populate with placeholder records so UI is not empty."""
        sample = [
            {
                "run_id":       "aabb1234-0000-0000-0000-aabb12340000",
                "project":      "PG → Oracle (prod)",
                "source_db":    "PostgreSQL",
                "target_db":    "Oracle 19c",
                "status":       "completed",
                "tables_migrated": 42,
                "rows_migrated":   8_400_000,
                "duration_sec":    312.5,
                "started_at":      time.time() - 3600,
            },
            {
                "run_id":       "ccdd5678-0000-0000-0000-ccdd56780000",
                "project":      "MySQL → Snowflake",
                "source_db":    "MySQL",
                "target_db":    "Snowflake",
                "status":       "failed",
                "tables_migrated": 5,
                "rows_migrated":   120_000,
                "duration_sec":    45.1,
                "started_at":      time.time() - 7200,
                "error":           "Connection timeout on table 'orders'",
            },
            {
                "run_id":       "eeff9012-0000-0000-0000-eeff90120000",
                "project":      "MSSQL → BigQuery",
                "source_db":    "SQL Server",
                "target_db":    "BigQuery",
                "status":       "completed",
                "tables_migrated": 18,
                "rows_migrated":   2_200_000,
                "duration_sec":    189.0,
                "started_at":      time.time() - 86400,
            },
        ]
        self.load_records(sample)

    def _refresh(self):
        """Re-load data — uses project DB if bound, else sample data."""
        self._status_lbl.setText("Refreshing…")
        if self._project_path:
            self.bind_project(self._project_path)
        else:
            self._load_sample_data()
        self._status_lbl.setText("Refreshed")

    # ── Filtering ─────────────────────────────────────────────────────────────

    def _apply_filter(self):
        text   = self._search.text().strip()
        status = self._status_filter.currentText()
        if status == "All Statuses":
            status = ""

        if status:
            filtered = [r for r in self._records if status in r.status]
        else:
            filtered = self._records

        if text:
            tl = text.lower()
            filtered = [
                r for r in filtered
                if tl in r.project.lower()
                or tl in r.source_db.lower()
                or tl in r.target_db.lower()
                or tl in r.status.lower()
            ]

        self._model.load_records(filtered)
        self._status_lbl.setText(f"Showing {len(filtered)} / {len(self._records)} run(s)")

    # ── Summary cards ─────────────────────────────────────────────────────────

    def _update_summary(self):
        total     = len(self._records)
        succeeded = sum(1 for r in self._records if r.status == "completed")
        failed    = sum(1 for r in self._records if r.status == "failed")
        rows      = sum(r.rows for r in self._records)
        self._total_lbl.setText(str(total))
        self._success_lbl.setText(str(succeeded))
        self._failed_lbl.setText(str(failed))
        if rows >= 1_000_000:
            self._rows_lbl.setText(f"{rows/1_000_000:.1f}M")
        elif rows >= 1_000:
            self._rows_lbl.setText(f"{rows/1_000:.1f}K")
        else:
            self._rows_lbl.setText(str(rows))

    # ── Context menu ──────────────────────────────────────────────────────────

    def _context_menu(self, pos):
        idx = self._table.indexAt(pos)
        if not idx.isValid():
            return
        src_idx = self._proxy.mapToSource(idx)
        rec = self._model.record_at(src_idx.row())
        if not rec:
            return

        menu = QMenu(self)
        menu.setStyleSheet(
            f"QMenu{{background:{_CARD}; color:{_TEXT}; border:1px solid {_BORDER};}}"
            f"QMenu::item:selected{{background:#1e3a5f;}}"
        )

        details_act  = menu.addAction("View Details")
        verify_act   = menu.addAction("✦ Open Verification (Merkle proof)")
        # Verification report only exists for completed runs that ran with --merkle.
        # If no project_path is bound, we can't locate 05_validation/ either.
        if rec.status != "completed" or not self._project_path:
            verify_act.setEnabled(False)
        menu.addSeparator()
        rollback_act = menu.addAction("Rollback This Run")
        if rec.status not in ("completed", "failed"):
            rollback_act.setEnabled(False)

        menu.addSeparator()
        export_act = menu.addAction("Export Report")

        action = menu.exec(self._table.viewport().mapToGlobal(pos))
        if action == details_act:
            self._show_detail(rec)
        elif action == verify_act:
            # Emit the project's 05_validation/ path (the VerificationPanel loads
            # this folder). project_path is the migration project root.
            if self._project_path:
                self.open_verification_requested.emit(self._project_path)
        elif action == rollback_act:
            self.rollback_requested.emit(rec.run_id)
        elif action == export_act:
            self._export_report(rec)

    def _open_detail(self, idx: QModelIndex):
        src_idx = self._proxy.mapToSource(idx)
        rec     = self._model.record_at(src_idx.row())
        if rec:
            self._show_detail(rec)

    def _show_detail(self, rec: HistoryRecord):
        dlg = MigrationDetailDialog(rec, self)
        dlg.exec()

    def _export_csv(self):
        from PyQt6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getSaveFileName(self, "Export CSV", "migration_history.csv", "CSV (*.csv)")
        if not path:
            return
        import csv
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(_COLUMNS)
            for rec in self._records:
                w.writerow([
                    rec.started_str, rec.project,
                    f"{rec.source_db} -> {rec.target_db}",
                    rec.status, rec.tables, rec.rows,
                    rec.duration_str, rec.throughput,
                ])
        self._status_lbl.setText(f"Exported to {path}")

    def _export_report(self, rec: HistoryRecord):
        logger.info(f"[History] Export report for run {rec.run_id}")
