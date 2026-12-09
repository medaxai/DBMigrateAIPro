"""
AutoPilot Panel — Self-Driving Migration UI for DBMigratePro.

One-click panel: connect source + target → press START → the engine
handles everything automatically with real-time status, issue log,
and per-table progress — no manual steps required.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QLineEdit, QComboBox, QFrame, QProgressBar, QTextEdit,
    QScrollArea, QGridLayout, QSplitter, QGroupBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QSizePolicy,
    QDialog, QStackedWidget, QCheckBox, QSpinBox,
)

from ai.autopilot import AutoPilot, AutoPilotStatus, Phase, TableStatus
from ai.intelligence import IntelligenceLevel


# ── Colours (dark theme) ──────────────────────────────────────────────────────

C_BG      = "#0b0f1a"
C_PANEL   = "#111827"
C_CARD    = "#1a2235"
C_BORDER  = "#2a3550"
C_TEXT    = "#dce3f0"
C_MUTED   = "#6b7591"
C_ACCENT  = "#f97316"
C_GREEN   = "#2dff9f"
C_YELLOW  = "#ffd166"
C_RED     = "#ff4d6d"
C_PURPLE  = "#9d6fff"
C_ORANGE  = "#ff9f43"


# ── Background worker ─────────────────────────────────────────────────────────

class AutoPilotWorker(QThread):
    status_update      = pyqtSignal(object)   # AutoPilotStatus
    approval_requested = pyqtSignal(object, object)  # (MigrationIssue, FixResult)

    def __init__(self, pilot: AutoPilot, src_conn, tgt_conn,
                 src_schema, tgt_schema, src_type, tgt_type,
                 tables=None, validate=True):
        super().__init__()
        self._pilot = pilot
        self._args  = (src_conn, tgt_conn, src_schema, tgt_schema, src_type, tgt_type)
        self._tables   = tables
        self._validate = validate

    def run(self):
        self._pilot.on_status(lambda s: self.status_update.emit(s))
        self._pilot.run(
            *self._args,
            tables=self._tables,
            validate=self._validate
        )


# ── Connection card ───────────────────────────────────────────────────────────

class ConnectionCard(QFrame):
    """Compact DB connection input card."""

    test_ok     = pyqtSignal(str)    # connection_name
    test_failed = pyqtSignal(str, str)  # connection_name, error

    def __init__(self, title: str, conn_name: str, parent=None):
        super().__init__(parent)
        self._name = conn_name
        self._connector = None
        self._db_type   = "oracle"
        self._setup(title)

    # ── DB-specific field config ──────────────────────────────────────────────
    _DB_CONFIG = {
        "oracle": {
            "port": "1521",
            "host_ph": "192.168.1.100",
            "db_label": "SID / Service:",
            "db_ph": "ORCL",
            "schema_label": "Schema:",
            "schema_ph": "HR",
            "user_ph": "hr",
            "extra_hint": "",
        },
        "postgres": {
            "port": "5432",
            "host_ph": "localhost",
            "db_label": "Database:",
            "db_ph": "postgres",
            "schema_label": "Schema:",
            "schema_ph": "public",
            "user_ph": "postgres",
            "extra_hint": "",
        },
        "mysql": {
            "port": "3306",
            "host_ph": "localhost",
            "db_label": "Database:",
            "db_ph": "mydb",
            "schema_label": "Schema:",
            "schema_ph": "mydb",
            "user_ph": "root",
            "extra_hint": "",
        },
        "mssql": {
            "port": "1433",
            "host_ph": "localhost\\SQLEXPRESS",
            "db_label": "Database:",
            "db_ph": "master",
            "schema_label": "Schema:",
            "schema_ph": "dbo",
            "user_ph": "sa",
            "extra_hint": "",
        },
        "mongodb": {
            "port": "27017",
            "host_ph": "localhost",
            "db_label": "Database:",
            "db_ph": "mydb",
            "schema_label": "Collection:",
            "schema_ph": "(optional)",
            "user_ph": "admin",
            "extra_hint": "",
        },
        "bigquery": {
            "port": "443",
            "host_ph": "bigquery.googleapis.com",
            "db_label": "Project ID:",
            "db_ph": "my-gcp-project",
            "schema_label": "Dataset:",
            "schema_ph": "my_dataset",
            "user_ph": "service-account@project.iam",
            "extra_hint": "Password = path to JSON key file",
        },
        "snowflake": {
            "port": "443",
            "host_ph": "xy12345.us-east-1.snowflakecomputing.com",
            "db_label": "Database:",
            "db_ph": "MY_DB",
            "schema_label": "Schema:",
            "schema_ph": "PUBLIC",
            "user_ph": "migration_user",
            "extra_hint": "Host = <account>.snowflakecomputing.com",
        },
    }

    def _setup(self, title: str):
        self.setStyleSheet(f"""
            QFrame {{
                background: {C_CARD};
                border: 1px solid {C_BORDER};
                border-radius: 10px;
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        # Title
        ttl = QLabel(title)
        ttl.setStyleSheet(f"font-size:13px; font-weight:bold; color:{C_ACCENT};")
        layout.addWidget(ttl)

        # DB type row
        row0 = QHBoxLayout()
        db_lbl = QLabel("DB Type:")
        db_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px; min-width:60px;")
        row0.addWidget(db_lbl)
        self._db_combo = QComboBox()
        self._db_combo.addItems(["oracle","postgres","mysql","mssql","mongodb","bigquery","snowflake"])
        self._db_combo.setStyleSheet(f"""
            QComboBox {{
                background:{C_BG}; color:{C_TEXT}; border:1px solid {C_BORDER};
                border-radius:5px; padding:5px 10px; font-size:12px; font-weight:bold;
            }}
            QComboBox:hover {{ border-color:{C_ACCENT}; }}
            QComboBox::drop-down {{ border:none; width:20px; }}
            QComboBox::down-arrow {{ color:{C_ACCENT}; }}
            QComboBox QAbstractItemView {{
                background:{C_PANEL}; color:{C_TEXT};
                border:1px solid {C_BORDER}; selection-background-color:{C_ACCENT}33;
            }}
        """)
        self._db_combo.currentTextChanged.connect(self._on_db_changed)
        row0.addWidget(self._db_combo, 1)
        layout.addLayout(row0)

        # Extra hint label (e.g., Snowflake account format)
        self._hint_lbl = QLabel("")
        self._hint_lbl.setStyleSheet(f"color:{C_YELLOW}; font-size:10px; font-style:italic;")
        self._hint_lbl.setWordWrap(True)
        layout.addWidget(self._hint_lbl)

        # Grid of fields
        grid = QGridLayout()
        grid.setSpacing(6)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)

        field_defs = [
            ("Host:",     "host",     "192.168.1.100"),
            ("Port:",     "port",     "1521"),
            ("SID / Service:", "database", "ORCL"),
            ("Schema:",   "schema",   "HR"),
            ("User:",     "username", "migration_user"),
            ("Password:", "password", ""),
        ]

        self._fields       = {}
        self._field_labels = {}   # key → QLabel (so we can update text)

        for i, (label, key, ph) in enumerate(field_defs):
            lbl = QLabel(label)
            lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px;")
            inp = QLineEdit()
            inp.setPlaceholderText(ph)
            if key == "password":
                inp.setEchoMode(QLineEdit.EchoMode.Password)
            inp.setStyleSheet(f"""
                QLineEdit {{
                    background:{C_BG}; color:{C_TEXT};
                    border:1px solid {C_BORDER};
                    border-radius:5px; padding:5px 8px; font-size:12px;
                }}
                QLineEdit:focus {{ border-color:{C_ACCENT}; }}
            """)
            row, col = divmod(i, 2)
            grid.addWidget(lbl, row * 2,     col)
            grid.addWidget(inp, row * 2 + 1, col)
            self._fields[key]       = inp
            self._field_labels[key] = lbl

        layout.addLayout(grid)

        # Buttons row: Test + Save + Load
        bottom = QHBoxLayout()

        self._test_btn = QPushButton("⚡ Test Connection")
        # Without an explicit minimum width the label clipped to "Test Connectio"
        # at typical left-column widths (~300 px).  Pin a sensible floor and
        # surface the full label via a tooltip when even that's too tight.
        self._test_btn.setMinimumWidth(160)
        self._test_btn.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._test_btn.setToolTip("Test connection — open + close the source/target DB to confirm credentials and reachability")
        self._test_btn.setStyleSheet(f"""
            QPushButton {{
                background:{C_ACCENT}22; color:{C_ACCENT};
                border:1px solid {C_ACCENT}55; border-radius:6px;
                padding:5px 14px; font-size:12px; font-weight:bold;
            }}
            QPushButton:hover {{ background:{C_ACCENT}44; }}
        """)
        self._test_btn.clicked.connect(self._test)
        bottom.addWidget(self._test_btn)

        _btn_style = f"""
            QPushButton {{
                background:{C_CARD}; color:{C_TEXT};
                border:1px solid {C_BORDER}; border-radius:6px;
                padding:5px 10px; font-size:11px;
            }}
            QPushButton:hover {{ background:{C_BORDER}; color:{C_ACCENT}; border-color:{C_ACCENT}; }}
        """
        self._save_btn = QPushButton("💾 Save")
        self._save_btn.setStyleSheet(_btn_style)
        self._save_btn.setToolTip("Save this connection profile")
        self._save_btn.clicked.connect(self._save_connection)
        bottom.addWidget(self._save_btn)

        self._load_btn = QPushButton("📂 Load")
        self._load_btn.setStyleSheet(_btn_style)
        self._load_btn.setToolTip("Load a saved connection profile")
        self._load_btn.clicked.connect(self._load_connection)
        bottom.addWidget(self._load_btn)

        self._status_lbl = QLabel("")
        self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_MUTED};")
        bottom.addWidget(self._status_lbl)
        bottom.addStretch()
        layout.addLayout(bottom)

        # Apply defaults for oracle (initial state)
        self._on_db_changed("oracle")

    def _on_db_changed(self, db_type: str):
        """Update all field placeholders, labels, and defaults when DB type changes."""
        self._db_type = db_type
        cfg = self._DB_CONFIG.get(db_type, self._DB_CONFIG["oracle"])

        # Update port (only if user hasn't typed something)
        port_field = self._fields.get("port")
        if port_field and (not port_field.text() or port_field.text() in
                           [c["port"] for c in self._DB_CONFIG.values()]):
            port_field.setText(cfg["port"])

        # Update host placeholder
        self._fields["host"].setPlaceholderText(cfg["host_ph"])

        # Update database label + placeholder
        self._field_labels["database"].setText(cfg["db_label"])
        self._fields["database"].setPlaceholderText(cfg["db_ph"])

        # Update schema label + placeholder
        self._field_labels["schema"].setText(cfg["schema_label"])
        self._fields["schema"].setPlaceholderText(cfg["schema_ph"])

        # Update user placeholder
        self._fields["username"].setPlaceholderText(cfg["user_ph"])

        # Show/hide extra hint
        hint = cfg.get("extra_hint", "")
        self._hint_lbl.setText(hint)
        self._hint_lbl.setVisible(bool(hint))

        # Reset connection status when DB type changes
        self._connector = None
        self._status_lbl.setText(f"● {db_type.upper()} selected")
        self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_ACCENT};")

    def _test(self):
        from connectors import CONNECTOR_REGISTRY
        from connectors.base import ConnectionConfig
        self._test_btn.setEnabled(False)
        self._status_lbl.setText("Testing…")
        self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_YELLOW};")

        db_type = self._db_combo.currentText()
        try:
            port_txt = self._fields["port"].text().strip()
            config = ConnectionConfig(
                host=self._fields["host"].text().strip(),
                port=int(port_txt) if port_txt else None,
                database=self._fields["database"].text().strip(),
                username=self._fields["username"].text().strip(),
                password=self._fields["password"].text().strip(),
                schema=self._fields["schema"].text().strip(),
            )
            cls = CONNECTOR_REGISTRY.get(db_type)
            if not cls:
                raise ValueError(f"Unsupported DB type: {db_type}")
            conn = cls(config)
            conn.connect()
            self._connector = conn
            self._status_lbl.setText("✅ Connected")
            self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_GREEN};")
            self.test_ok.emit(self._name)
        except Exception as exc:
            self._status_lbl.setText(f"❌ {str(exc)[:60]}")
            self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_RED};")
            self.test_failed.emit(self._name, str(exc))
        finally:
            self._test_btn.setEnabled(True)

    @property
    def connector(self):
        return self._connector

    @property
    def db_type(self) -> str:
        return self._db_combo.currentText()

    @property
    def schema(self) -> str:
        return self._fields["schema"].text().strip()

    # ── Save / Load connection profiles ──────────────────────────────────────

    def _save_connection(self):
        """Save current connection fields to ~/.dbmigrate_pro/connections.json."""
        from ui.connection_store import upsert as _upsert
        name = f"{self._name}_{self._db_combo.currentText()}_{self._fields['host'].text()}"
        conn = {
            "name":     name,
            "db_type":  self._db_combo.currentText(),
            "host":     self._fields["host"].text().strip(),
            "port":     self._fields["port"].text().strip(),
            "database": self._fields["database"].text().strip(),
            "schema":   self._fields["schema"].text().strip(),
            "username": self._fields["username"].text().strip(),
            "password": self._fields["password"].text().strip(),
        }
        try:
            _upsert(conn)
            self._status_lbl.setText(f"Saved as '{name}'")
            self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_GREEN};")
        except Exception as e:
            self._status_lbl.setText(f"Save failed: {e}")
            self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_RED};")

    def _load_connection(self):
        """Load a saved connection profile from a popup list."""
        from ui.connection_store import load_all as _load_all
        try:
            all_conns = _load_all()
        except Exception:
            all_conns = []

        if not all_conns:
            self._status_lbl.setText("No saved connections found")
            self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_YELLOW};")
            return

        # Build a quick selection dialog
        from PyQt6.QtWidgets import QInputDialog
        names = [c.get("name", "unnamed") for c in all_conns]
        chosen, ok = QInputDialog.getItem(
            self, "Load Connection", "Select a saved profile:", names, 0, False
        )
        if not ok or not chosen:
            return

        conn = next((c for c in all_conns if c.get("name") == chosen), None)
        if not conn:
            return

        # Populate fields
        self._db_combo.setCurrentText(conn.get("db_type", "oracle"))
        self._fields["host"].setText(conn.get("host", ""))
        self._fields["port"].setText(str(conn.get("port", "")))
        self._fields["database"].setText(conn.get("database", ""))
        self._fields["schema"].setText(conn.get("schema", ""))
        self._fields["username"].setText(conn.get("username", ""))
        self._fields["password"].setText(conn.get("password", ""))
        self._status_lbl.setText(f"📂 Loaded '{chosen}'")
        self._status_lbl.setStyleSheet(f"font-size:11px; color:{C_GREEN};")

    def get_connection_dict(self) -> dict:
        """Return current fields as a dict (for project persistence)."""
        return {
            "db_type":  self._db_combo.currentText(),
            "host":     self._fields["host"].text().strip(),
            "port":     self._fields["port"].text().strip(),
            "database": self._fields["database"].text().strip(),
            "schema":   self._fields["schema"].text().strip(),
            "username": self._fields["username"].text().strip(),
            "password": self._fields["password"].text().strip(),
        }

    def set_connection_dict(self, conn: dict):
        """Populate fields from a dict (for project persistence)."""
        self._db_combo.setCurrentText(conn.get("db_type", "oracle"))
        self._fields["host"].setText(conn.get("host", ""))
        self._fields["port"].setText(str(conn.get("port", "")))
        self._fields["database"].setText(conn.get("database", ""))
        self._fields["schema"].setText(conn.get("schema", ""))
        self._fields["username"].setText(conn.get("username", ""))
        self._fields["password"].setText(conn.get("password", ""))


# ── Progress card ─────────────────────────────────────────────────────────────

class PhaseCard(QFrame):
    """Shows current phase + overall progress bar."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"""
            QFrame {{ background:{C_CARD}; border:1px solid {C_BORDER};
                      border-radius:10px; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)

        # Phase label
        self._phase_lbl = QLabel("⏸ Idle — ready to start")
        self._phase_lbl.setStyleSheet(f"font-size:14px; font-weight:bold; color:{C_TEXT};")
        layout.addWidget(self._phase_lbl)

        # Progress bar
        self._bar = QProgressBar()
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._bar.setTextVisible(True)
        self._bar.setStyleSheet(f"""
            QProgressBar {{
                background:{C_BG}; border:1px solid {C_BORDER};
                border-radius:6px; height:18px; color:{C_TEXT}; font-size:11px;
            }}
            QProgressBar::chunk {{
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 {C_ACCENT}, stop:1 {C_PURPLE});
                border-radius:6px;
            }}
        """)
        layout.addWidget(self._bar)

        # Stats row
        stats = QHBoxLayout()
        self._stats = {}
        for key, label in [("tables", "Tables"), ("rows", "Rows"),
                            ("throughput", "Speed"), ("elapsed", "Elapsed"),
                            ("eta", "ETA")]:
            col = QVBoxLayout()
            col.setSpacing(2)
            val_lbl = QLabel("—")
            val_lbl.setStyleSheet(f"font-size:13px; font-weight:bold; color:{C_ACCENT};")
            cap_lbl = QLabel(label)
            cap_lbl.setStyleSheet(f"font-size:10px; color:{C_MUTED};")
            col.addWidget(val_lbl)
            col.addWidget(cap_lbl)
            stats.addLayout(col)
            if key != "eta":
                sep = QFrame()
                sep.setFrameShape(QFrame.Shape.VLine)
                sep.setStyleSheet(f"color:{C_BORDER};")
                stats.addWidget(sep)
            self._stats[key] = val_lbl
        layout.addLayout(stats)

    def update_status(self, s: AutoPilotStatus):
        # Phase
        phase_colours = {
            Phase.IDLE:        C_MUTED,
            Phase.DISCOVERING: C_ACCENT,
            Phase.PLANNING:    C_ACCENT,
            Phase.PRE_FLIGHT:  C_YELLOW,
            Phase.MIGRATING:   C_GREEN,
            Phase.FIXING:      C_ORANGE,
            Phase.VALIDATING:  C_PURPLE,
            Phase.DONE:        C_GREEN,
            Phase.FAILED:      C_RED,
            Phase.PAUSED:      C_YELLOW,
        }
        colour = phase_colours.get(s.phase, C_MUTED)
        self._phase_lbl.setText(s.phase_label)
        self._phase_lbl.setStyleSheet(f"font-size:14px; font-weight:bold; color:{colour};")

        # Bar
        self._bar.setValue(int(s.progress_pct))
        self._bar.setFormat(f"{s.progress_pct:.1f}%  —  {s.current_table}")

        # Stats
        self._stats["tables"].setText(f"{s.tables_done}/{s.tables_total}")
        self._stats["rows"].setText(f"{s.rows_done:,}")
        speed = s.throughput
        self._stats["throughput"].setText(
            f"{speed:,.0f} r/s" if speed < 1_000_000 else f"{speed/1e6:.1f}M r/s"
        )
        mins, secs = divmod(int(s.elapsed_sec), 60)
        self._stats["elapsed"].setText(f"{mins:02d}:{secs:02d}")
        if s.eta_seconds > 0:
            em, es = divmod(int(s.eta_seconds), 60)
            self._stats["eta"].setText(f"{em:02d}:{es:02d}")
        else:
            self._stats["eta"].setText("—")


# ── Issues panel ──────────────────────────────────────────────────────────────

class IssuesPanel(QFrame):
    """Live feed of detected issues and auto-fixes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"""
            QFrame {{ background:{C_CARD}; border:1px solid {C_BORDER};
                      border-radius:10px; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)

        hdr = QHBoxLayout()
        ttl = QLabel("🔧 Auto-Fix Log")
        ttl.setStyleSheet(f"font-size:12px; font-weight:bold; color:{C_ORANGE};")
        hdr.addWidget(ttl)
        self._counter = QLabel("0 issues detected")
        self._counter.setStyleSheet(f"font-size:11px; color:{C_MUTED};")
        hdr.addStretch()
        hdr.addWidget(self._counter)
        layout.addLayout(hdr)

        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setStyleSheet(f"""
            QTextEdit {{
                background:{C_BG}; color:{C_TEXT};
                border:1px solid {C_BORDER}22;
                border-radius:6px; font-size:11px;
                font-family:'Consolas','Courier New',monospace;
            }}
        """)
        layout.addWidget(self._log)

    def update_status(self, s: AutoPilotStatus):
        self._counter.setText(
            f"{s.issues_detected} detected  ·  {s.issues_fixed} fixed"
            + (f"  ·  {s.issues_critical} critical" if s.issues_critical else "")
        )
        if not s.table_results:
            return
        self._log.clear()
        for r in s.table_results:
            for issue in r.issues:
                icon = "✅" if issue.fixed else ("⚠️" if not issue.fixed else "❌")
                line = f"{icon} [{r.table_name}] {issue.message}"
                if issue.fix_applied:
                    line += f"\n   🔧 Fix: {issue.fix_applied}"
                self._log.append(line)


# ── Table grid ────────────────────────────────────────────────────────────────

class TableGrid(QFrame):
    """Per-table migration status grid."""

    STATUS_COLOURS = {
        TableStatus.QUEUED:  C_MUTED,
        TableStatus.RUNNING: C_ACCENT,
        TableStatus.DONE:    C_GREEN,
        TableStatus.FIXED:   C_ORANGE,
        TableStatus.FAILED:  C_RED,
        TableStatus.SKIPPED: C_MUTED,
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"""
            QFrame {{ background:{C_CARD}; border:1px solid {C_BORDER};
                      border-radius:10px; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)

        ttl = QLabel("📋 Table Status")
        ttl.setStyleSheet(f"font-size:12px; font-weight:bold; color:{C_TEXT};")
        layout.addWidget(ttl)

        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["Table", "Status", "Rows Done", "Total Rows", "Speed", "Fixes"]
        )
        self._table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i in range(1, 6):
            self._table.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        self._table.setShowGrid(False)
        self._table.setAlternatingRowColors(True)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._table.setStyleSheet(f"""
            QTableWidget {{
                background:{C_BG}; color:{C_TEXT}; border:none;
                font-size:11px; gridline-color:{C_BORDER};
            }}
            QHeaderView::section {{
                background:{C_PANEL}; color:{C_MUTED};
                border:none; padding:6px; font-size:10px;
            }}
            QTableWidget::item:alternate {{ background:{C_CARD}; }}
        """)
        layout.addWidget(self._table)
        self._row_map: dict = {}   # table_name → row_index

    def update_status(self, s: AutoPilotStatus):
        for r in s.table_results:
            if r.table_name not in self._row_map:
                row_idx = self._table.rowCount()
                self._table.insertRow(row_idx)
                self._row_map[r.table_name] = row_idx

            row_idx = self._row_map[r.table_name]
            colour = self.STATUS_COLOURS.get(r.status, C_MUTED)

            status_icons = {
                TableStatus.QUEUED:  "⏳ Queued",
                TableStatus.RUNNING: "🔄 Running",
                TableStatus.DONE:    "✅ Done",
                TableStatus.FIXED:   "🔧 Fixed",
                TableStatus.FAILED:  "❌ Failed",
                TableStatus.SKIPPED: "⏭ Skipped",
            }

            def cell(text, colour=colour):
                item = QTableWidgetItem(str(text))
                item.setForeground(QColor(colour))
                return item

            self._table.setItem(row_idx, 0, cell(r.table_name, C_TEXT))
            self._table.setItem(row_idx, 1, cell(status_icons.get(r.status, "?"), colour))
            self._table.setItem(row_idx, 2, cell(f"{r.rows_done:,}"))
            self._table.setItem(row_idx, 3, cell(f"{r.rows_total:,}"))
            spd = r.throughput
            self._table.setItem(row_idx, 4, cell(f"{spd:,.0f} r/s" if spd else "—"))
            self._table.setItem(row_idx, 5, cell(str(r.fixes_applied) if r.fixes_applied else "—",
                                                  C_ORANGE if r.fixes_applied else C_MUTED))


# ── Fix approval dialog (EXPERT level) ───────────────────────────────────────

class FixApprovalDialog(QDialog):
    """Modal dialog for EXPERT-level fix approval."""
    APPROVE = 1
    REJECT  = 2
    SKIP    = 3

    _SEVERITY_COLOURS = {
        "LOW":      C_MUTED,
        "MEDIUM":   C_YELLOW,
        "HIGH":     C_ORANGE,
        "CRITICAL": C_RED,
    }

    def __init__(self, issue, fix_result, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Fix Approval Required")
        self.setMinimumSize(520, 420)
        self.setStyleSheet(f"""
            QDialog {{
                background: {C_BG};
                color: {C_TEXT};
            }}
            QLabel {{
                color: {C_TEXT};
            }}
        """)
        self._build(issue, fix_result)

    def _build(self, issue, fix_result):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)

        # ── Title ────────────────────────────────────────────────────────
        title = QLabel("🛡  Fix Approval Required")
        title.setStyleSheet(f"font-size:16px; font-weight:bold; color:{C_ACCENT};")
        layout.addWidget(title)

        # ── Severity badge + issue type ──────────────────────────────────
        info_row = QHBoxLayout()
        sev_name = getattr(issue.severity, "value", str(issue.severity))
        sev_colour = self._SEVERITY_COLOURS.get(sev_name, C_MUTED)
        sev_badge = QLabel(sev_name)
        sev_badge.setStyleSheet(f"""
            QLabel {{
                background:{sev_colour}22; color:{sev_colour};
                border:1px solid {sev_colour}55; border-radius:4px;
                padding:2px 10px; font-size:11px; font-weight:bold;
            }}
        """)
        info_row.addWidget(sev_badge)

        type_name = getattr(issue.issue_type, "value", str(issue.issue_type))
        type_lbl = QLabel(type_name)
        type_lbl.setStyleSheet(f"font-size:12px; font-weight:bold; color:{C_TEXT};")
        info_row.addWidget(type_lbl)

        if issue.table:
            tbl_lbl = QLabel(f"Table: {issue.table}")
            tbl_lbl.setStyleSheet(f"font-size:12px; color:{C_PURPLE};")
            info_row.addWidget(tbl_lbl)

        info_row.addStretch()
        layout.addLayout(info_row)

        # ── Error message ────────────────────────────────────────────────
        err_frame = QFrame()
        err_frame.setStyleSheet(f"""
            QFrame {{
                background:{C_CARD}; border:1px solid {C_BORDER};
                border-radius:6px;
            }}
        """)
        err_lay = QVBoxLayout(err_frame)
        err_lay.setContentsMargins(12, 8, 12, 8)

        err_title = QLabel("Error")
        err_title.setStyleSheet(f"font-size:10px; color:{C_MUTED}; font-weight:bold;")
        err_lay.addWidget(err_title)

        err_msg = QLabel(issue.message)
        err_msg.setWordWrap(True)
        err_msg.setStyleSheet(f"font-size:12px; color:{C_RED};")
        err_lay.addWidget(err_msg)

        layout.addWidget(err_frame)

        # ── Fix description ──────────────────────────────────────────────
        fix_frame = QFrame()
        fix_frame.setStyleSheet(f"""
            QFrame {{
                background:{C_CARD}; border:1px solid {C_BORDER};
                border-radius:6px;
            }}
        """)
        fix_lay = QVBoxLayout(fix_frame)
        fix_lay.setContentsMargins(12, 8, 12, 8)

        fix_title = QLabel("Proposed Fix")
        fix_title.setStyleSheet(f"font-size:10px; color:{C_MUTED}; font-weight:bold;")
        fix_lay.addWidget(fix_title)

        fix_desc = QLabel(fix_result.description)
        fix_desc.setWordWrap(True)
        fix_desc.setStyleSheet(f"font-size:12px; color:{C_GREEN};")
        fix_lay.addWidget(fix_desc)

        # Config changes
        if fix_result.config_changes:
            cfg_title = QLabel("Config Changes")
            cfg_title.setStyleSheet(
                f"font-size:10px; color:{C_MUTED}; font-weight:bold; margin-top:6px;"
            )
            fix_lay.addWidget(cfg_title)
            for key, val in fix_result.config_changes.items():
                cfg_line = QLabel(f"  {key}: {val}")
                cfg_line.setStyleSheet(
                    f"font-size:11px; color:{C_YELLOW}; "
                    f"font-family:'Consolas','Courier New',monospace;"
                )
                fix_lay.addWidget(cfg_line)

        layout.addWidget(fix_frame)

        # ── Online solutions (EXPERT level) ──────────────────────────────
        online = getattr(fix_result, "online_solutions", None)
        if online:
            sol_frame = QFrame()
            sol_frame.setStyleSheet(f"""
                QFrame {{
                    background:{C_CARD}; border:1px solid {C_BORDER};
                    border-radius:6px;
                }}
            """)
            sol_lay = QVBoxLayout(sol_frame)
            sol_lay.setContentsMargins(12, 8, 12, 8)

            sol_title = QLabel("Online Solutions")
            sol_title.setStyleSheet(f"font-size:10px; color:{C_MUTED}; font-weight:bold;")
            sol_lay.addWidget(sol_title)

            for sol in online[:3]:
                src = getattr(sol, "source_url", getattr(sol, "url", ""))
                desc = getattr(sol, "description", getattr(sol, "summary", str(sol)))
                sol_lbl = QLabel(f"• {desc}")
                sol_lbl.setWordWrap(True)
                sol_lbl.setStyleSheet(f"font-size:11px; color:{C_TEXT};")
                sol_lay.addWidget(sol_lbl)
                if src:
                    url_lbl = QLabel(f"  {src}")
                    url_lbl.setWordWrap(True)
                    url_lbl.setStyleSheet(f"font-size:10px; color:{C_ACCENT};")
                    sol_lay.addWidget(url_lbl)

            layout.addWidget(sol_frame)

        layout.addStretch()

        # ── Buttons ──────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)

        btn_apply = QPushButton("✅  Apply Fix")
        btn_apply.setFixedHeight(38)
        btn_apply.setStyleSheet(f"""
            QPushButton {{
                background:{C_GREEN}22; color:{C_GREEN};
                border:1px solid {C_GREEN}55; border-radius:6px;
                padding:6px 20px; font-size:13px; font-weight:bold;
            }}
            QPushButton:hover {{ background:{C_GREEN}44; }}
        """)
        btn_apply.clicked.connect(lambda: self.done(self.APPROVE))

        btn_skip = QPushButton("⏭  Skip Fix")
        btn_skip.setFixedHeight(38)
        btn_skip.setStyleSheet(f"""
            QPushButton {{
                background:{C_YELLOW}22; color:{C_YELLOW};
                border:1px solid {C_YELLOW}55; border-radius:6px;
                padding:6px 20px; font-size:13px; font-weight:bold;
            }}
            QPushButton:hover {{ background:{C_YELLOW}44; }}
        """)
        btn_skip.clicked.connect(lambda: self.done(self.SKIP))

        btn_stop = QPushButton("⛔  Stop Migration")
        btn_stop.setFixedHeight(38)
        btn_stop.setStyleSheet(f"""
            QPushButton {{
                background:{C_RED}22; color:{C_RED};
                border:1px solid {C_RED}55; border-radius:6px;
                padding:6px 20px; font-size:13px; font-weight:bold;
            }}
            QPushButton:hover {{ background:{C_RED}44; }}
        """)
        btn_stop.clicked.connect(lambda: self.done(self.REJECT))

        btn_row.addWidget(btn_apply)
        btn_row.addWidget(btn_skip)
        btn_row.addWidget(btn_stop)
        layout.addLayout(btn_row)


# ── Main AutoPilot Panel ──────────────────────────────────────────────────────

class AutoPilotPanel(QWidget):
    """
    The complete self-driving migration UI.
    Embedded as a tab in the main window.
    """
    # Emitted when migration starts — carries (src_conn, tgt_conn, src_type, tgt_type, src_schema, tgt_schema)
    migration_started = pyqtSignal(object, object, str, str, str, str)
    # Emitted on every status update — carries AutoPilotStatus
    status_updated = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._pilot:  Optional[AutoPilot]        = None
        self._worker: Optional[AutoPilotWorker]  = None
        self._setup_ui()

    def _setup_ui(self):
        self.setStyleSheet(f"background:{C_BG}; color:{C_TEXT};")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ── Top header bar ────────────────────────────────────────────────
        root.addWidget(self._make_header())

        # ── Main body (splitter: left config | right dashboard) ───────────
        body = QSplitter(Qt.Orientation.Horizontal)
        body.setStyleSheet(f"QSplitter::handle {{ background:{C_BORDER}; }}")

        # Left: connection setup + controls
        # Minimum bumped 360→420 px so the "⚡ Test Connection" button on each
        # ConnectionCard can't clip to "Test Connectio".  Default split also
        # bumped (see body.setSizes below) — keeps the right dashboard wide
        # enough on 1366-px laptops while guaranteeing the left labels read.
        left = QWidget()
        left.setStyleSheet(f"background:{C_BG};")
        left.setMinimumWidth(420)
        left.setMaximumWidth(520)
        outer = QVBoxLayout(left)
        outer.setContentsMargins(0, 0, 0, 12)
        outer.setSpacing(10)

        # The cards and options scroll; the Start controls stay pinned below.
        # Without the scroll area a window shorter than the column squeezed
        # every row under its minimum height, and labels such as the Host /
        # Port rows and "Validate after migration" rendered cut in half.
        scroll_body = QWidget()
        scroll_body.setStyleSheet(f"background:{C_BG};")
        left_layout = QVBoxLayout(scroll_body)
        left_layout.setContentsMargins(12, 12, 6, 0)
        left_layout.setSpacing(10)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(scroll_body)
        outer.addWidget(scroll, 1)

        # Source card
        self._src_card = ConnectionCard("🔵  Source Database", "source")
        left_layout.addWidget(self._src_card)

        # Target card
        self._tgt_card = ConnectionCard("🟢  Target Database", "target")
        left_layout.addWidget(self._tgt_card)

        # Options
        opts = self._make_options()
        left_layout.addWidget(opts)

        left_layout.addStretch()

        # Control buttons
        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(12, 0, 6, 0)
        controls_layout.addWidget(self._make_controls())
        outer.addWidget(controls)

        body.addWidget(left)

        # Right: dashboard
        right = QWidget()
        right.setStyleSheet(f"background:{C_BG};")
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(6, 12, 12, 12)
        right_layout.setSpacing(10)

        # Phase progress card
        self._phase_card = PhaseCard()
        right_layout.addWidget(self._phase_card)

        # Table grid (always visible)
        self._table_grid = TableGrid()
        right_layout.addWidget(self._table_grid)

        # Stacked panels: IssuesPanel / AutoFix / SelfHealing
        self._right_stack = QStackedWidget()

        # Panel 0: Issues/AI Planning (default)
        self._issues_panel = IssuesPanel()
        self._right_stack.addWidget(self._issues_panel)

        # Panel 1: Auto-Fix Log
        self._autofix_panel = self._build_autofix_panel()
        self._right_stack.addWidget(self._autofix_panel)

        # Panel 2: Self-Healing Dashboard
        self._selfheal_panel = self._build_selfheal_panel()
        self._right_stack.addWidget(self._selfheal_panel)

        right_layout.addWidget(self._right_stack, 1)

        # Activity log
        self._log_box = QTextEdit()
        self._log_box.setReadOnly(True)
        self._log_box.setFixedHeight(140)
        self._log_box.setStyleSheet(f"""
            QTextEdit {{
                background:{C_PANEL}; color:{C_TEXT};
                border:1px solid {C_BORDER}; border-radius:6px;
                font-size:11px; font-family:'Consolas','Courier New',monospace;
            }}
        """)
        right_layout.addWidget(self._log_box)

        body.addWidget(right)
        # Left default 440 (was 400) so the Test/Save/Load buttons fit on a
        # fresh window without the user having to drag the splitter.
        body.setSizes([440, 780])

        root.addWidget(body, 1)

    def _make_header(self) -> QWidget:
        bar = QFrame()
        bar.setFixedHeight(44)
        bar.setStyleSheet(f"""
            QFrame {{
                background:{C_PANEL};
                border-bottom:1px solid {C_BORDER};
            }}
        """)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(16, 0, 16, 0)
        layout.setSpacing(8)

        icon = QLabel("🤖")
        icon.setStyleSheet("font-size:20px;")
        layout.addWidget(icon)

        # Single-line title; the marketing tagline is removed.  Until a real
        # LLM-backed AutoPilot lands (v1.2 Copilot), the visible promise stays
        # modest — see docs/specs/v1_1_5_speed_proposals.md for what's actually
        # automated underneath today (auto-scaler, retry, deferred indexes).
        title = QLabel("DBMigratePro  AutoPilot")
        title.setStyleSheet(f"font-size:15px; font-weight:800; color:{C_ACCENT};")
        title.setToolTip(
            "AutoPilot mode\n"
            "Automated worker scaling, retry on transient errors, and deferred "
            "index build during bulk load.\n"
            "LLM-backed planning ships in v1.2 (Copilot)."
        )
        layout.addWidget(title)
        layout.addStretch()

        # Badges — clickable, switch right panel content.
        # Each carries a tooltip so the abbreviated label is self-explaining
        # on hover, and the badges quietly collapse into a Diagnostic-area
        # control if the window narrows below ~960px (see resizeEvent).
        self._badge_btns = {}
        _badge_meta = [
            ("AI PLANNING",  C_PURPLE,
             "Planning view — shows the migration plan AutoScaler built "
             "(workers, batch size, partition strategy) before Start."),
            ("AUTO-FIX",     C_ORANGE,
             "Auto-Fix log — every transient error the engine recovered "
             "from without operator intervention (retries, type coercions)."),
            ("SELF-HEALING", C_GREEN,
             "Self-Healing status — checkpoint resume, partial-load recovery, "
             "and rollback availability for the current run."),
        ]
        for badge_text, colour, tip in _badge_meta:
            b = QPushButton(badge_text)
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setToolTip(tip)
            b.setStyleSheet(f"""
                QPushButton {{
                    background:{colour}22; color:{colour};
                    border:1px solid {colour}55; border-radius:4px;
                    padding:3px 10px; font-size:10px; font-weight:bold;
                }}
                QPushButton:hover {{
                    background:{colour}44; border-color:{colour};
                }}
                QPushButton:checked {{
                    background:{colour}44; border-color:{colour};
                    border-width:2px;
                }}
            """)
            b.clicked.connect(lambda _, t=badge_text: self._on_badge_clicked(t))
            layout.addWidget(b)
            self._badge_btns[badge_text] = b

        return bar

    # ── Responsive: badges collapse when window narrows ─────────────────────
    def resizeEvent(self, ev):
        """
        Below ~960 px the three colored badges in the header are visually
        noisy and can clip.  Hide them and let users reach the same views via
        the existing top-bar nav.  Tooltips on the title still cue the user
        that AutoPilot mode is active.
        """
        super().resizeEvent(ev)
        if not hasattr(self, "_badge_btns"):
            return
        narrow = self.width() < 960
        for b in self._badge_btns.values():
            b.setVisible(not narrow)

    def _make_options(self) -> QFrame:
        frame = QFrame()
        frame.setStyleSheet(f"""
            QFrame {{ background:{C_CARD}; border:1px solid {C_BORDER};
                      border-radius:8px; }}
        """)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        ttl = QLabel("⚙  Options")
        ttl.setStyleSheet(f"font-size:12px; font-weight:bold; color:{C_TEXT};")
        layout.addWidget(ttl)

        row1 = QHBoxLayout()
        self._validate_cb = self._make_checkbox("Validate after migration", True)
        row1.addWidget(self._validate_cb)
        layout.addLayout(row1)

        # AI Intelligence Level
        row2 = QHBoxLayout()
        ai_lbl = QLabel("AI Level:")
        ai_lbl.setStyleSheet(f"color:{C_MUTED}; font-size:11px; min-width:55px;")
        row2.addWidget(ai_lbl)
        self._intel_combo = QComboBox()
        self._intel_combo.addItems(["BASIC", "SMART", "EXPERT"])
        self._intel_combo.setStyleSheet(f"""
            QComboBox {{
                background:{C_BG}; color:{C_TEXT}; border:1px solid {C_BORDER};
                border-radius:5px; padding:5px 10px; font-size:12px; font-weight:bold;
            }}
            QComboBox:hover {{ border-color:{C_ACCENT}; }}
            QComboBox::drop-down {{ border:none; width:20px; }}
            QComboBox::down-arrow {{ color:{C_ACCENT}; }}
            QComboBox QAbstractItemView {{
                background:{C_PANEL}; color:{C_TEXT};
                border:1px solid {C_BORDER}; selection-background-color:{C_ACCENT}33;
            }}
        """)
        row2.addWidget(self._intel_combo, 1)
        layout.addLayout(row2)

        # ── Performance Settings ──────────────────────────────────
        perf_lbl = QLabel("⚡  Performance")
        perf_lbl.setStyleSheet(f"font-size:12px; font-weight:bold; color:{C_ACCENT}; margin-top:6px;")
        layout.addWidget(perf_lbl)

        _spin_style = f"""
            QSpinBox {{
                background:{C_BG}; color:{C_TEXT}; border:1px solid {C_BORDER};
                border-radius:4px; padding:3px 8px; font-size:11px;
            }}
            QSpinBox:hover {{ border-color:{C_ACCENT}; }}
        """
        _lbl_style = f"color:{C_MUTED}; font-size:10px; min-width:100px;"

        # Parallel table workers
        row_w = QHBoxLayout()
        w_lbl = QLabel("Parallel Tables:")
        w_lbl.setStyleSheet(_lbl_style)
        w_lbl.setToolTip("Number of tables migrated simultaneously.\nHigher = faster but uses more CPU/RAM/connections.")
        row_w.addWidget(w_lbl)
        self._workers_spin = QSpinBox()
        self._workers_spin.setRange(1, 16)
        self._workers_spin.setValue(4)
        self._workers_spin.setToolTip("1 = sequential (safe), 4 = default, 8-16 = aggressive")
        self._workers_spin.setStyleSheet(_spin_style)
        row_w.addWidget(self._workers_spin, 1)
        layout.addLayout(row_w)

        # Batch size per partition
        row_b = QHBoxLayout()
        b_lbl = QLabel("Batch Size:")
        b_lbl.setStyleSheet(_lbl_style)
        b_lbl.setToolTip("Rows per batch in FlashDirectPipe COPY.\nAuto-tuned if set to 0.")
        row_b.addWidget(b_lbl)
        self._batch_spin = QSpinBox()
        self._batch_spin.setRange(0, 1000000)
        self._batch_spin.setValue(0)
        self._batch_spin.setSingleStep(10000)
        self._batch_spin.setSpecialValueText("Auto")
        self._batch_spin.setToolTip("0 = Auto-tune based on table size\n10000-500000 = manual override")
        self._batch_spin.setStyleSheet(_spin_style)
        row_b.addWidget(self._batch_spin, 1)
        layout.addLayout(row_b)

        # Max pipe workers per table
        row_p = QHBoxLayout()
        p_lbl = QLabel("Pipe Workers:")
        p_lbl.setStyleSheet(_lbl_style)
        p_lbl.setToolTip("Parallel COPY streams per table.\nAuto-tuned if set to 0.")
        row_p.addWidget(p_lbl)
        self._pipe_spin = QSpinBox()
        self._pipe_spin.setRange(0, 256)
        self._pipe_spin.setValue(0)
        self._pipe_spin.setSpecialValueText("Auto")
        self._pipe_spin.setToolTip("0 = Auto-tune (1-256 based on table size)\n64 = standard, 256 = max throughput")
        self._pipe_spin.setStyleSheet(_spin_style)
        row_p.addWidget(self._pipe_spin, 1)
        layout.addLayout(row_p)

        return frame

    def _make_checkbox(self, label: str, checked: bool) -> QPushButton:
        btn = QPushButton(("☑ " if checked else "☐ ") + label)
        btn.setCheckable(True)
        btn.setChecked(checked)
        btn.setStyleSheet(f"""
            QPushButton {{ background:transparent; color:{C_TEXT};
                           border:none; text-align:left; font-size:12px; }}
            QPushButton:checked {{ color:{C_GREEN}; }}
        """)
        btn.toggled.connect(lambda c: btn.setText(("☑ " if c else "☐ ") + label))
        return btn

    def _make_controls(self) -> QFrame:
        frame = QFrame()
        frame.setStyleSheet("background:transparent;")
        layout = QHBoxLayout(frame)
        layout.setSpacing(8)
        layout.setContentsMargins(0, 0, 0, 0)

        self._start_btn = QPushButton("🚀  START AutoPilot")
        self._start_btn.setFixedHeight(44)
        self._start_btn.setStyleSheet(f"""
            QPushButton {{
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #006699, stop:1 #004488);
                color:white; border:none; border-radius:8px;
                font-size:14px; font-weight:900;
            }}
            QPushButton:hover {{
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 {C_ACCENT}, stop:1 {C_PURPLE});
            }}
            QPushButton:disabled {{ background:{C_BORDER}; color:{C_MUTED}; }}
        """)
        self._start_btn.clicked.connect(self._start)
        layout.addWidget(self._start_btn, 2)

        self._pause_btn = QPushButton("⏸")
        self._stop_btn  = QPushButton("⏹")
        for btn in (self._pause_btn, self._stop_btn):
            btn.setFixedSize(44, 44)
            btn.setEnabled(False)
            btn.setStyleSheet(f"""
                QPushButton {{
                    background:{C_CARD}; color:{C_TEXT};
                    border:1px solid {C_BORDER}; border-radius:8px;
                    font-size:16px;
                }}
                QPushButton:hover {{ border-color:{C_ACCENT}; color:{C_ACCENT}; }}
                QPushButton:disabled {{ color:{C_MUTED}; }}
            """)

        self._pause_btn.clicked.connect(self._pause_resume)
        self._stop_btn.clicked.connect(self._stop)
        layout.addWidget(self._pause_btn)
        layout.addWidget(self._stop_btn)

        return frame

    # ── Control actions ───────────────────────────────────────────────────────

    def _start(self):
        src = self._src_card.connector
        tgt = self._tgt_card.connector

        if not src:
            self._append_log("❌ Please test Source connection first")
            return
        if not tgt:
            self._append_log("❌ Please test Target connection first")
            return

        src_schema = self._src_card.schema
        tgt_schema = self._tgt_card.schema
        if not src_schema:
            self._append_log("❌ Source schema is required")
            return

        # ── Project (mig-stream) prompt ─────────────────────────
        project_info = self._prompt_project(
            self._src_card.db_type, src_schema,
            self._tgt_card.db_type, tgt_schema or src_schema,
        )
        if project_info is None:
            return   # cancelled

        # Resolve selected intelligence level
        level_name = self._intel_combo.currentText()
        intel_level = IntelligenceLevel[level_name]

        self._pilot = AutoPilot(intelligence_level=intel_level)

        # Create project directory and attach to pilot
        from core.project_manager import ProjectManager
        self._project = ProjectManager.create(
            source_db_type=self._src_card.db_type,
            source_host=self._src_card._fields.get("host", {}).text() if hasattr(self._src_card, "_fields") else "",
            source_schema=src_schema,
            target_db_type=self._tgt_card.db_type,
            target_host=self._tgt_card._fields.get("host", {}).text() if hasattr(self._tgt_card, "_fields") else "",
            target_schema=tgt_schema or src_schema,
            project_name=project_info[0],
            base_dir=project_info[1],
        )
        self._pilot._project = self._project

        # Pass performance settings to the pilot
        parallel_tables = self._workers_spin.value()
        batch_override = self._batch_spin.value() or None  # 0 = auto
        pipe_override = self._pipe_spin.value() or None    # 0 = auto
        self._pilot._parallel_tables = parallel_tables
        self._pilot._batch_override = batch_override
        self._pilot._pipe_override = pipe_override

        self._append_log(f"📁 Project: {project_info[0]}")
        self._append_log(f"📂 Folder:  {self._project.dir}")
        self._append_log(f"⚡ Performance: {parallel_tables} parallel tables, "
                         f"batch={'auto' if not batch_override else f'{batch_override:,}'}, "
                         f"pipes={'auto' if not pipe_override else pipe_override}")

        # Register approval callback (emits signal so UI thread opens dialog)
        self._pilot.on_approval(
            lambda issue, fix: self._worker.approval_requested.emit(issue, fix)
        )

        self._worker = AutoPilotWorker(
            pilot=self._pilot,
            src_conn=src,
            tgt_conn=tgt,
            src_schema=src_schema,
            tgt_schema=tgt_schema or src_schema,
            src_type=self._src_card.db_type,
            tgt_type=self._tgt_card.db_type,
            validate=self._validate_cb.isChecked(),
        )
        self._worker.status_update.connect(self._on_status)
        self._worker.approval_requested.connect(self._on_approval_requested)
        self._worker.start()

        self._start_btn.setEnabled(False)
        self._pause_btn.setEnabled(True)
        self._stop_btn.setEnabled(True)
        self._append_log("🚀 AutoPilot started!")

        # Notify main window so other panels can bind to this session
        self.migration_started.emit(
            src, tgt,
            self._src_card.db_type, self._tgt_card.db_type,
            src_schema, tgt_schema or src_schema,
        )

    # ── Badge tab switching ─────────────────────────────────────────────────

    def _on_badge_clicked(self, badge_text: str):
        """Switch right panel based on badge clicked."""
        mapping = {"AI PLANNING": 0, "AUTO-FIX": 1, "SELF-HEALING": 2}
        idx = mapping.get(badge_text, 0)

        # Toggle: if same badge clicked again, go back to default
        if self._right_stack.currentIndex() == idx:
            self._right_stack.setCurrentIndex(0)
            for b in self._badge_btns.values():
                b.setChecked(False)
            return

        self._right_stack.setCurrentIndex(idx)
        for name, btn in self._badge_btns.items():
            btn.setChecked(name == badge_text)

    def _build_autofix_panel(self) -> QWidget:
        """Auto-Fix panel: shows detected issues and applied fixes."""
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr = QLabel("🔧  Auto-Fix Engine")
        hdr.setStyleSheet(f"color:{C_ORANGE}; font-size:14px; font-weight:bold;")
        layout.addWidget(hdr)

        desc = QLabel(
            "Automatically detects and fixes common migration issues:\n"
            "NULL constraints, type mismatches, encoding errors, FK violations,\n"
            "sequence conflicts, index conflicts, and more."
        )
        desc.setStyleSheet(f"color:{C_MUTED}; font-size:10px;")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        # Fix stats
        stats_row = QHBoxLayout()
        self._af_detected = QLabel("0")
        self._af_detected.setStyleSheet(f"color:{C_ORANGE}; font-size:24px; font-weight:bold;")
        stats_row.addWidget(self._af_detected)
        stats_row.addWidget(QLabel("detected"))
        self._af_fixed = QLabel("0")
        self._af_fixed.setStyleSheet(f"color:{C_GREEN}; font-size:24px; font-weight:bold;")
        stats_row.addWidget(self._af_fixed)
        stats_row.addWidget(QLabel("auto-fixed"))
        self._af_manual = QLabel("0")
        self._af_manual.setStyleSheet(f"color:#f85149; font-size:24px; font-weight:bold;")
        stats_row.addWidget(self._af_manual)
        stats_row.addWidget(QLabel("manual"))
        stats_row.addStretch()
        layout.addLayout(stats_row)

        # Fix log
        self._af_log = QTextEdit()
        self._af_log.setReadOnly(True)
        self._af_log.setStyleSheet(f"""
            QTextEdit {{
                background:{C_PANEL}; color:{C_TEXT};
                border:1px solid {C_BORDER}; border-radius:6px;
                font-size:10px; font-family:'Consolas',monospace;
            }}
        """)
        self._af_log.setPlaceholderText("Auto-fix log will appear here during migration...")
        layout.addWidget(self._af_log, 1)

        return panel

    def _build_selfheal_panel(self) -> QWidget:
        """Self-Healing panel: shows error analysis and recovery actions."""
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        hdr = QLabel("💚  Self-Healing Engine")
        hdr.setStyleSheet(f"color:{C_GREEN}; font-size:14px; font-weight:bold;")
        layout.addWidget(hdr)

        desc = QLabel(
            "When a migration step fails, the self-healing engine:\n"
            "1. Analyzes the error log to identify root cause\n"
            "2. Matches against 25+ known issue patterns\n"
            "3. Applies the correct fix automatically\n"
            "4. Retries the failed operation\n"
            "5. If fix fails, escalates to manual review"
        )
        desc.setStyleSheet(f"color:{C_MUTED}; font-size:10px;")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        # Healing stats
        stats_row = QHBoxLayout()
        self._sh_errors = QLabel("0")
        self._sh_errors.setStyleSheet(f"color:#f85149; font-size:24px; font-weight:bold;")
        stats_row.addWidget(self._sh_errors)
        stats_row.addWidget(QLabel("errors caught"))
        self._sh_healed = QLabel("0")
        self._sh_healed.setStyleSheet(f"color:{C_GREEN}; font-size:24px; font-weight:bold;")
        stats_row.addWidget(self._sh_healed)
        stats_row.addWidget(QLabel("self-healed"))
        self._sh_retries = QLabel("0")
        self._sh_retries.setStyleSheet(f"color:{C_ACCENT}; font-size:24px; font-weight:bold;")
        stats_row.addWidget(self._sh_retries)
        stats_row.addWidget(QLabel("retries"))
        stats_row.addStretch()
        layout.addLayout(stats_row)

        # Issue type breakdown
        self._sh_breakdown = QTableWidget()
        self._sh_breakdown.setColumnCount(4)
        self._sh_breakdown.setHorizontalHeaderLabels(["Issue Type", "Count", "Auto-Fixed", "Status"])
        self._sh_breakdown.horizontalHeader().setStretchLastSection(True)
        self._sh_breakdown.setStyleSheet(f"""
            QTableWidget {{ background:{C_PANEL}; color:{C_TEXT}; gridline-color:{C_BORDER}; }}
            QHeaderView::section {{ background:{C_CARD}; color:{C_MUTED}; padding:4px; border:none; }}
        """)
        layout.addWidget(self._sh_breakdown, 1)

        # Healing log
        self._sh_log = QTextEdit()
        self._sh_log.setReadOnly(True)
        self._sh_log.setFixedHeight(100)
        self._sh_log.setStyleSheet(f"""
            QTextEdit {{
                background:{C_PANEL}; color:{C_TEXT};
                border:1px solid {C_BORDER}; border-radius:6px;
                font-size:10px; font-family:'Consolas',monospace;
            }}
        """)
        self._sh_log.setPlaceholderText("Self-healing actions will appear here...")
        layout.addWidget(self._sh_log)

        return panel

    def update_autofix_stats(self, detected: int, fixed: int, manual: int):
        """Update auto-fix panel stats from migration worker."""
        self._af_detected.setText(str(detected))
        self._af_fixed.setText(str(fixed))
        self._af_manual.setText(str(manual))

    def append_autofix_log(self, line: str):
        """Add a line to the auto-fix log."""
        self._af_log.append(line)

    def update_selfheal_stats(self, errors: int, healed: int, retries: int):
        """Update self-healing panel stats."""
        self._sh_errors.setText(str(errors))
        self._sh_healed.setText(str(healed))
        self._sh_retries.setText(str(retries))

    def append_selfheal_log(self, line: str):
        """Add a line to the self-healing log."""
        self._sh_log.append(line)

    def _prompt_project(self, src_type, src_schema, tgt_type, tgt_schema):
        """Quick mig-stream dialog. Returns (name, dir) or None."""
        from PyQt6.QtWidgets import (
            QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
            QPushButton, QFileDialog, QDialogButtonBox,
        )
        from pathlib import Path
        import os

        dlg = QDialog(self)
        dlg.setWindowTitle("Migration Stream")
        dlg.setMinimumWidth(480)
        dlg.setStyleSheet(
            "QDialog { background:#0d1117; }"
            "QLabel { color:#c9d1d9; font-size:11px; }"
            "QLineEdit { background:#0d1018; border:1px solid #30363d; "
            "  border-radius:5px; padding:6px 10px; color:#e6edf3; font-size:11px; }"
            "QLineEdit:focus { border-color:#2dff9f; }"
            "QPushButton { background:#161b22; border:1px solid #30363d; "
            "  border-radius:5px; padding:6px 14px; color:#c9d1d9; font-size:11px; }"
            "QPushButton:hover { background:#1f2937; border-color:#2dff9f; color:#2dff9f; }"
        )
        layout = QVBoxLayout(dlg)
        layout.setSpacing(10)
        layout.setContentsMargins(20, 16, 20, 14)

        hdr = QLabel("Define Migration Stream")
        hdr.setStyleSheet("color:#2dff9f; font-size:13px; font-weight:bold;")
        layout.addWidget(hdr)

        sub = QLabel(f"{src_type.upper()} ({src_schema}) → {tgt_type.upper()} ({tgt_schema})")
        sub.setStyleSheet("color:#8b949e; font-size:10px;")
        layout.addWidget(sub)

        layout.addWidget(QLabel("Project Name"))
        default_name = f"{src_schema}-to-{tgt_schema}-migration"
        name_edit = QLineEdit(default_name)
        name_edit.selectAll()
        layout.addWidget(name_edit)

        layout.addWidget(QLabel("Output Directory"))
        dir_row = QHBoxLayout()
        default_dir = str(Path(os.getcwd()) / "projects")
        dir_edit = QLineEdit(default_dir)
        dir_row.addWidget(dir_edit, 1)
        browse_btn = QPushButton("Browse…")
        browse_btn.setFixedWidth(72)
        browse_btn.clicked.connect(lambda: (
            lambda d: dir_edit.setText(d) if d else None
        )(QFileDialog.getExistingDirectory(dlg, "Select Directory", dir_edit.text())))
        dir_row.addWidget(browse_btn)
        layout.addLayout(dir_row)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = QPushButton("Start Migration")
        ok_btn.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "  stop:0 #2dff9f, stop:1 #00c878);"
            "  color:#080b11; font-weight:bold; border:none; border-radius:5px;"
            "  padding:7px 20px; font-size:12px; }"
            "QPushButton:hover { background:#2dff9f; }"
        )
        ok_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(ok_btn)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet("color:#8b949e;")
        cancel_btn.clicked.connect(dlg.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        name_edit.setFocus()
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return (
            name_edit.text().strip() or default_name,
            dir_edit.text().strip() or default_dir,
        )

    def _pause_resume(self):
        if not self._pilot:
            return
        if self._pilot._paused:
            self._pilot.resume()
            self._pause_btn.setText("⏸")
        else:
            self._pilot.pause()
            self._pause_btn.setText("▶")

    def _stop(self):
        if self._pilot:
            self._pilot.stop()
        self._start_btn.setEnabled(True)
        self._pause_btn.setEnabled(False)
        self._stop_btn.setEnabled(False)

    # ── Status update ─────────────────────────────────────────────────────────

    def _on_status(self, status: AutoPilotStatus):
        # Forward to main window so other panels get updates
        self.status_updated.emit(status)

        # Update all sub-widgets
        self._phase_card.update_status(status)
        self._table_grid.update_status(status)
        self._issues_panel.update_status(status)

        # Update auto-fix stats from issues
        issues = getattr(status, 'issues', [])
        total_issues = len(issues)
        fixed_issues = sum(1 for i in issues if getattr(i, 'fixed', False))
        manual_issues = total_issues - fixed_issues
        self.update_autofix_stats(total_issues, fixed_issues, manual_issues)

        # Update self-healing stats from table results
        table_results = getattr(status, 'table_results', [])
        errors = sum(1 for r in table_results if getattr(r, 'status', None) == TableStatus.FAILED)
        healed = sum(1 for r in table_results if getattr(r, 'status', None) == TableStatus.FIXED)
        retries = sum(getattr(r, 'fixes_applied', 0) for r in table_results)
        self.update_selfheal_stats(errors, healed, retries)

        # Feed auto-fix log with issue details
        for issue in issues:
            fix_text = f"[{'FIXED' if issue.fixed else 'OPEN'}] {issue.table}: {issue.message}"
            if fix_text not in (self._af_log.toPlainText() or ""):
                color = C_GREEN if issue.fixed else C_ORANGE
                self._af_log.append(f"<span style='color:{color}'>{fix_text}</span>")

        # Feed self-healing log
        for r in table_results:
            if getattr(r, 'fixes_applied', 0) > 0:
                heal_text = f"[HEALED] {r.table_name}: {r.fixes_applied} fix(es) applied"
                if heal_text not in (self._sh_log.toPlainText() or ""):
                    self._sh_log.append(f"<span style='color:{C_GREEN}'>{heal_text}</span>")

        # Update log (only append new lines)
        existing = self._log_box.toPlainText()
        existing_lines = set(existing.splitlines())
        for line in status.log_lines[-30:]:
            if line not in existing_lines:
                self._log_box.append(line)

        # Auto-scroll log
        sb = self._log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

        # Re-enable start when done
        if status.phase in (Phase.DONE, Phase.FAILED):
            self._start_btn.setEnabled(True)
            self._pause_btn.setEnabled(False)
            self._stop_btn.setEnabled(False)

    def _on_approval_requested(self, issue, fix_result):
        """Open FixApprovalDialog on the UI thread and relay the decision."""
        dlg = FixApprovalDialog(issue, fix_result, parent=self)
        result = dlg.exec()

        if result == FixApprovalDialog.APPROVE:
            self._append_log(f"✅ Fix approved for [{issue.table}]")
            self._pilot.respond_approval(True)
        elif result == FixApprovalDialog.SKIP:
            self._append_log(f"⏭ Fix skipped for [{issue.table}]")
            self._pilot.respond_approval(False)
        else:
            # REJECT = stop migration
            self._append_log(f"⛔ Migration stopped by user at [{issue.table}]")
            self._pilot.respond_approval(False)
            self._stop()

    def _append_log(self, text: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_box.append(f"[{ts}] {text}")
