"""
ui/pg_to_pg_panel.py — PostgreSQL → PostgreSQL migration & sync panel.

Layout
------
  Left sidebar  : Source schema list (click to load tables)
  Centre        : Table checkboxes + column info (rows, size, ts-col, pk)
  Right panel   : Task queue (selected tables as scheduled sync jobs)
  Bottom toolbar: Add to Tasks / Run All / mode + interval config
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QGroupBox, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QPushButton,
    QScrollArea, QSpinBox, QSplitter,
    QTextEdit, QVBoxLayout, QWidget,
)

from loguru import logger


# ── Background workers (QThread — safe cross-thread signal delivery) ──────────

class _SchemaLoader(QThread):
    """Loads schema list from a PostgreSQL DSN in a background thread."""
    done  = pyqtSignal(list)   # list[str]
    error = pyqtSignal(str)

    def __init__(self, dsn: str, parent=None):
        super().__init__(parent)
        self._dsn = dsn

    def run(self):
        try:
            from core.pg_incremental import list_schemas
            self.done.emit(list_schemas(self._dsn))
        except Exception as e:
            self.error.emit(str(e))


class _TableLoader(QThread):
    """Loads table list for a schema in a background thread."""
    done  = pyqtSignal(str, list)   # schema, list[(name, rows, size)]
    error = pyqtSignal(str)

    def __init__(self, dsn: str, schema: str, parent=None):
        super().__init__(parent)
        self._dsn    = dsn
        self._schema = schema

    def run(self):
        try:
            from core.pg_incremental import list_tables
            self.done.emit(self._schema, list_tables(self._dsn, self._schema))
        except Exception as e:
            self.error.emit(str(e))


class _MigrationWorker(QThread):
    """
    Runs PgFastCopyEngine (binary COPY) for selected tables in a background
    thread.  Emits granular progress messages so the log stays live.
    """
    progress = pyqtSignal(str, str)   # (message, color_hex)
    done     = pyqtSignal(str)        # final summary line
    error    = pyqtSignal(str)

    def __init__(self, src_dsn: str, tgt_dsn: str,
                 tables: list,          # [(schema, table_name), ...]
                 tgt_schema: str = "",  # override target schema (empty = same as src)
                 workers: int = 16,
                 parent=None):
        super().__init__(parent)
        self._src_dsn   = src_dsn
        self._tgt_dsn   = tgt_dsn
        self._tables    = tables        # [(schema, name), ...]
        self._tgt_schema = tgt_schema
        self._workers   = workers

    def run(self):
        try:
            from collections import defaultdict
            from core.pg_fast_copy import PgFastCopyEngine, PgCopyConfig

            # Group tables by source schema
            by_schema: dict[str, list[str]] = defaultdict(list)
            for schema, name in self._tables:
                by_schema[schema].append(name)

            combined_ok    = 0
            combined_err   = 0
            combined_bytes = 0
            combined_rows  = 0
            combined_secs  = 0.0

            for schema, tbl_names in by_schema.items():
                self.progress.emit(
                    f"▶ Schema '{schema}': migrating {len(tbl_names)} table(s) …",
                    "#22d3ee"   # _CYAN
                )

                def on_prog(evt, _s=schema):
                    if evt.event == "table_start":
                        self.progress.emit(
                            f"  ▶ {evt.schema}.{evt.table}  "
                            f"({evt.total_chunks} chunk(s))",
                            "#22d3ee",
                        )
                    elif evt.event == "chunk_done":
                        pct = int(100 * evt.chunk_idx / max(evt.total_chunks, 1))
                        self.progress.emit(
                            f"    {evt.schema}.{evt.table}  [{pct:3d}%]  "
                            f"{evt.mb_per_s:.0f} MB/s",
                            "#64748b",  # _MUTED
                        )
                    elif evt.event == "table_done":
                        self.progress.emit(
                            f"  ✓ {evt.schema}.{evt.table}  "
                            f"{evt.rows_copied:,} rows  "
                            f"{evt.elapsed_s:.1f}s",
                            "#22c55e",  # _GREEN
                        )
                    elif evt.event == "error":
                        self.progress.emit(
                            f"  ✗ {evt.schema}.{evt.table}: {evt.error}",
                            "#ef4444",  # _RED
                        )

                cfg = PgCopyConfig(
                    src_dsn=self._src_dsn,
                    tgt_dsn=self._tgt_dsn,
                    schemas=[schema],
                    tables=tbl_names,
                    workers=self._workers,
                    on_progress=on_prog,
                    # the chosen target schema (was collected but never used —
                    # tables always landed under the source schema's name)
                    schema_map=({schema: self._tgt_schema}
                                if self._tgt_schema else None),
                )
                engine = PgFastCopyEngine(cfg)
                result = engine.run()

                combined_ok    += result.tables_ok
                combined_err   += result.tables_err
                combined_bytes += result.total_bytes
                combined_rows  += result.total_rows
                combined_secs  += result.elapsed_s

            gb  = combined_bytes / 1_073_741_824
            mbs = (combined_bytes / 1_048_576) / max(combined_secs, 0.001)
            self.done.emit(
                f"⚡ Migration complete — {combined_ok} table(s) OK, "
                f"{combined_err} error(s) | "
                f"{gb:.2f} GB in {combined_secs:.1f}s ({mbs:.0f} MB/s) | "
                f"{combined_rows:,} rows"
            )
        except Exception as exc:
            self.error.emit(str(exc))

# ── Colours ───────────────────────────────────────────────────────────────────
_BG     = "#0f0f1a"
_CARD   = "#1a1a2e"
_BORDER = "#2a2a4a"
_GREEN  = "#22c55e"
_CYAN   = "#22d3ee"
_INDIGO = "#6366f1"
_ORANGE = "#f97316"
_RED    = "#ef4444"
_MUTED  = "#64748b"
_FG     = "#e2e8f0"


# ── Connection string building and diagnosis ──────────────────────────────────
#
# These are module-level and Qt-free so they can be tested without a window.


def build_pg_dsn(
    host: str, port: str, database: str, user: str, password: str,
    connect_timeout: int = 10,
) -> str:
    """
    Build a libpq connection string with proper quoting.

    Interpolating these fields into an f-string looks fine until a value
    contains a space, a quote or a backslash. ``password=my pass`` makes libpq
    read the password as "my" and then choke on "pass" as a keyword, and a
    field left as whitespace produces ``dbname=   user=postgres``, where libpq
    takes *user=postgres* as the database name — which is why a blank Database
    box reported `database "user=postgres" does not exist`.

    psycopg's make_conninfo quotes every value correctly, so it is used
    instead of string formatting.
    """
    from psycopg.conninfo import make_conninfo

    return make_conninfo(
        host=(host or "").strip() or "localhost",
        port=(port or "").strip() or "5432",
        dbname=(database or "").strip() or "postgres",
        user=(user or "").strip() or "postgres",
        password=password or "",
        sslmode="disable",
        connect_timeout=str(connect_timeout),
        application_name="DBMigratePro",
    )


def validate_pg_fields(
    host: str, port: str, database: str, user: str,
) -> Optional[str]:
    """
    Check the fields before dialling out, returning a message or None.

    Catching these here turns libpq's reply into something actionable: a
    mistyped host otherwise comes back only as "label empty or too long",
    which says nothing about what to fix.
    """
    host = (host or "").strip()
    if not host:
        return "Host is required"
    if any(ch.isspace() for ch in host):
        return f'Host "{host}" contains a space'
    if ".." in host:
        return f'Host "{host}" has an empty part — check the dots'
    if host.startswith(".") or host.endswith("."):
        return f'Host "{host}" starts or ends with a dot'

    port = (port or "").strip()
    if not port:
        return "Port is required"
    if not port.isdigit() or not (1 <= int(port) <= 65535):
        return f'Port "{port}" must be a number between 1 and 65535'

    if not (database or "").strip():
        return "Database is required"
    if not (user or "").strip():
        return "User is required"
    return None


def friendly_pg_error(exc: Exception, host: str, port: str,
                      database: str, user: str) -> str:
    """
    Turn a libpq failure into something a person can act on.

    psycopg reports the server's own wording, which is accurate but often
    unhelpful out of context, and sometimes very long: a failed localhost
    connection returns every address it tried, over several lines.
    """
    raw = " ".join(str(exc).split())
    low = raw.lower()

    if "label empty or too long" in low or "could not translate host name" in low:
        return f'Host "{host}" could not be resolved — check the address'
    if "password authentication failed" in low:
        return f'Password rejected for user "{user}"'
    if "no password supplied" in low:
        return f'User "{user}" requires a password'
    if "does not exist" in low and "database" in low:
        return f'Database "{database}" does not exist on {host}'
    if "does not exist" in low and "role" in low:
        return f'User "{user}" does not exist on {host}'
    if "no pg_hba.conf entry" in low:
        return f"Server refused this client — add a pg_hba.conf entry for it"
    if ("connection refused" in low or "timeout expired" in low
            or "could not connect" in low):
        return f"No PostgreSQL answering on {host}:{port}"

    # Unrecognised: show the first sentence rather than a mid-word cut.
    first = raw.split(" Multiple connection attempts")[0]
    return first[:120] + ("…" if len(first) > 120 else "")


# ── DSN widget ────────────────────────────────────────────────────────────────

class _DsnWidget(QGroupBox):
    connected = pyqtSignal(str)   # emits dsn on successful connect

    def __init__(self, title: str, parent=None):
        super().__init__(title, parent)
        self._dsn_val: str = ""
        self._build()

    def _build(self):
        v = QVBoxLayout(self)
        v.setSpacing(5)

        def row(lbl_text, widget):
            h = QHBoxLayout()
            l = QLabel(lbl_text)
            l.setFixedWidth(58)
            l.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
            h.addWidget(l)
            h.addWidget(widget)
            v.addLayout(h)
            return widget

        self._host = row("Host",     QLineEdit("localhost"))
        self._port = row("Port",     QLineEdit("5432"))
        self._db   = row("Database", QLineEdit())
        self._user = row("User",     QLineEdit("postgres"))
        self._pw   = row("Password", QLineEdit())
        self._pw.setEchoMode(QLineEdit.EchoMode.Password)

        for w in [self._host, self._port, self._db, self._user, self._pw]:
            w.setStyleSheet(
                f"background:{_CARD}; border:1px solid {_BORDER}; "
                f"border-radius:5px; color:{_FG}; padding:3px 7px; font-size:11px;"
            )

        self._status = QLabel("Not connected")
        self._status.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        v.addWidget(self._status)

        btn = QPushButton("Connect")
        btn.setFixedHeight(26)
        btn.clicked.connect(self._on_connect)
        v.addWidget(btn)

    def _fields(self) -> tuple[str, str, str, str, str]:
        return (self._host.text(), self._port.text(), self._db.text(),
                self._user.text(), self._pw.text())

    def dsn(self) -> str:
        if self._dsn_val:
            return self._dsn_val
        host, port, db, user, pw = self._fields()
        return build_pg_dsn(host, port, db, user, pw)

    def _set_status(self, text: str, colour: str, tooltip: str = "") -> None:
        self._status.setText(text)
        self._status.setStyleSheet(f"color:{colour}; font-size:10px;")
        # The label is small and the message may be long, so keep the full
        # text available on hover.
        self._status.setToolTip(tooltip or text)

    def _on_connect(self):
        host, port, db, user, pw = self._fields()

        problem = validate_pg_fields(host, port, db, user)
        if problem:
            self._dsn_val = ""
            self._set_status(f"✗ {problem}", _RED)
            return

        dsn = build_pg_dsn(host, port, db, user, pw, connect_timeout=5)
        try:
            import psycopg
            conn = psycopg.connect(dsn)
            ver  = conn.execute("SELECT version()").fetchone()[0].split(" ")[1]
            conn.close()
            # Store the longer-timeout form for the migration itself.
            self._dsn_val = build_pg_dsn(host, port, db, user, pw)
            self._set_status(f"✓ PostgreSQL {ver}", _GREEN,
                             f"Connected to {db} on {host}:{port} as {user}")
            self.connected.emit(self._dsn_val)
        except Exception as e:
            self._dsn_val = ""
            self._set_status(
                f"✗ {friendly_pg_error(e, host.strip(), port.strip(), db.strip(), user.strip())}",
                _RED,
                " ".join(str(e).split()),
            )


# ── Schema list ───────────────────────────────────────────────────────────────

class _SchemaList(QWidget):
    schema_selected = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)

        hdr = QLabel("Schemas")
        hdr.setStyleSheet(
            f"color:{_MUTED}; font-size:10px; font-weight:700; "
            f"padding:4px 8px; background:{_CARD}; border-bottom:1px solid {_BORDER};"
        )
        v.addWidget(hdr)

        self._list = QListWidget()
        self._list.setStyleSheet(f"""
            QListWidget {{
                background:{_BG}; border:none; color:{_FG};
                font-size:12px;
            }}
            QListWidget::item {{ padding:6px 10px; border-bottom:1px solid {_BORDER}; }}
            QListWidget::item:selected {{
                background:{_INDIGO}44; color:{_CYAN};
                border-left:3px solid {_CYAN};
            }}
            QListWidget::item:hover {{ background:{_CARD}; }}
        """)
        self._list.currentTextChanged.connect(self.schema_selected)
        v.addWidget(self._list, 1)

    def load(self, schemas: List[str]):
        self._list.clear()
        for s in schemas:
            self._list.addItem(s)
        if schemas:
            self._list.setCurrentRow(0)


# ── Table picker ──────────────────────────────────────────────────────────────

class _TableRow(QWidget):
    def __init__(self, schema: str, name: str, rows: int, size: str,
                 ts_col: str, pk_col: str, parent=None):
        super().__init__(parent)
        self.schema  = schema
        self.name    = name
        self.ts_col  = ts_col
        self.pk_col  = pk_col

        h = QHBoxLayout(self)
        h.setContentsMargins(8, 4, 8, 4)
        h.setSpacing(10)

        self._chk = QCheckBox()
        h.addWidget(self._chk)

        tbl = QLabel(name)
        tbl.setFixedWidth(180)
        tbl.setStyleSheet(f"color:{_FG}; font-size:12px; font-family:monospace;")
        h.addWidget(tbl)

        row_lbl = QLabel(f"{rows:,}" if rows >= 0 else "?")
        row_lbl.setFixedWidth(80)
        row_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        row_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        h.addWidget(row_lbl)

        sz = QLabel(size)
        sz.setFixedWidth(60)
        sz.setAlignment(Qt.AlignmentFlag.AlignRight)
        sz.setStyleSheet(f"color:{_MUTED}; font-size:11px;")
        h.addWidget(sz)

        ts = QLabel(ts_col or "—")
        ts.setFixedWidth(100)
        ts.setStyleSheet(
            f"color:{'#22d3ee' if ts_col else _MUTED}; font-size:10px; font-family:monospace;"
        )
        ts.setToolTip("Timestamp column used for incremental sync")
        h.addWidget(ts)

        pk = QLabel(pk_col or "—")
        pk.setFixedWidth(80)
        pk.setStyleSheet(
            f"color:{'#a78bfa' if pk_col else _MUTED}; font-size:10px; font-family:monospace;"
        )
        pk.setToolTip("Primary key column for upsert")
        h.addWidget(pk)

        self.setStyleSheet(
            f"background:{_CARD}; border-bottom:1px solid {_BORDER};"
        )

    def is_checked(self) -> bool:
        return self._chk.isChecked()

    def set_checked(self, v: bool):
        self._chk.setChecked(v)


class _TablePicker(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # Header row
        hdr = QWidget()
        hdr.setFixedHeight(28)
        hdr.setStyleSheet(
            f"background:{_CARD}; border-bottom:1px solid {_BORDER};"
        )
        hh = QHBoxLayout(hdr)
        hh.setContentsMargins(8, 0, 8, 0)
        hh.setSpacing(10)

        chk_hdr = QCheckBox()
        chk_hdr.stateChanged.connect(self._select_all)
        hh.addWidget(chk_hdr)

        for text, width in [("Table", 180), ("Rows", 80), ("Size", 60),
                             ("Ts column", 100), ("PK", 80)]:
            lbl = QLabel(text)
            lbl.setFixedWidth(width)
            lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px; font-weight:700;")
            if text in ("Rows", "Size"):
                lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
            hh.addWidget(lbl)
        hh.addStretch()
        v.addWidget(hdr)

        # Scrollable table list
        self._container = QWidget()
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidget(self._container)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(f"QScrollArea {{ border:none; background:{_BG}; }}")
        v.addWidget(scroll, 1)

        self._rows: List[_TableRow] = []

    def load(self, schema: str, tables: List[tuple], src_dsn: str = ""):
        """
        tables = [(name, rows, size, ts_col, pk_col), ...]  ← 5-tuple from list_tables()
        Falls back gracefully to 3-tuple (name, rows, size) for any legacy caller.
        """
        # Clear existing rows
        while self._layout.count() > 1:
            item = self._layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._rows.clear()

        for tbl_data in tables:
            name   = tbl_data[0]
            rows   = tbl_data[1]
            size   = tbl_data[2]
            ts_col = tbl_data[3] if len(tbl_data) > 3 else ""
            pk_col = tbl_data[4] if len(tbl_data) > 4 else ""
            row = _TableRow(schema, name, rows, size, ts_col, pk_col)
            self._layout.insertWidget(self._layout.count() - 1, row)
            self._rows.append(row)

    def _select_all(self, state: int):
        checked = state == Qt.CheckState.Checked.value
        for r in self._rows:
            r.set_checked(checked)

    def selected_rows(self) -> List[_TableRow]:
        return [r for r in self._rows if r.is_checked()]

    def set_ts_pk(self, table: str, ts_col: str, pk_col: str):
        for r in self._rows:
            if r.name == table:
                # Update labels — find the ts/pk labels by position
                h = r.layout()
                if h and h.count() >= 6:
                    ts_item = h.itemAt(5)
                    pk_item = h.itemAt(6)
                    if ts_item and ts_item.widget():
                        ts_item.widget().setText(ts_col or "—")
                    if pk_item and pk_item.widget():
                        pk_item.widget().setText(pk_col or "—")
                r.ts_col = ts_col
                r.pk_col = pk_col


# ── Task list ─────────────────────────────────────────────────────────────────

class _TaskItem(QWidget):
    run_clicked    = pyqtSignal(str)
    delete_clicked = pyqtSignal(str)
    toggle_clicked = pyqtSignal(str, bool)

    def __init__(self, task, parent=None):
        super().__init__(parent)
        self.task_id = task.task_id
        h = QHBoxLayout(self)
        h.setContentsMargins(8, 6, 8, 6)
        h.setSpacing(8)

        # Enable toggle
        self._toggle = QCheckBox()
        self._toggle.setChecked(task.enabled)
        self._toggle.toggled.connect(lambda v: self.toggle_clicked.emit(self.task_id, v))
        h.addWidget(self._toggle)

        # Name
        name = QLabel(f"{task.schema}.{task.table}")
        name.setFixedWidth(150)
        name.setStyleSheet(f"color:{_FG}; font-size:11px; font-family:monospace;")
        h.addWidget(name)

        # Mode badge
        mode_colors = {
            "timestamp": (_CYAN,   "TIMESTAMP"),
            "pk_cursor": ("#a78bfa","PK CURSOR"),
            "cdc":       (_GREEN,  "CDC"),
            "full":      (_ORANGE, "FULL"),
        }
        mc, ml = mode_colors.get(task.mode, (_MUTED, task.mode.upper()))
        mode_lbl = QLabel(ml)
        mode_lbl.setFixedWidth(72)
        mode_lbl.setStyleSheet(
            f"background:{mc}22; color:{mc}; border:1px solid {mc}44; "
            f"border-radius:4px; font-size:9px; font-weight:700; padding:1px 5px;"
        )
        h.addWidget(mode_lbl)

        # Status
        self._status_lbl = QLabel(task.status.value.upper())
        sc = {
            "ok":      _GREEN, "error": _RED,
            "running": _CYAN,  "pending": _MUTED, "paused": _ORANGE,
        }
        self._status_lbl.setStyleSheet(
            f"color:{sc.get(task.status.value, _MUTED)}; font-size:10px; font-weight:600;"
        )
        self._status_lbl.setFixedWidth(56)
        h.addWidget(self._status_lbl)

        # Last run + rows
        self._last_run = QLabel(task.last_run_at or "never")
        self._last_run.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        self._last_run.setFixedWidth(80)
        h.addWidget(self._last_run)

        rows_str = f"{task.rows_last_run:,}" if task.rows_last_run > 0 else "—"
        self._rows_lbl = QLabel(rows_str)
        self._rows_lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        self._rows_lbl.setFixedWidth(60)
        h.addWidget(self._rows_lbl)

        h.addStretch()

        run_btn = QPushButton("▶ Run")
        run_btn.setFixedSize(52, 22)
        run_btn.setStyleSheet(
            f"background:{_INDIGO}; color:white; border-radius:5px; "
            f"font-size:10px; font-weight:600;"
        )
        run_btn.clicked.connect(lambda: self.run_clicked.emit(self.task_id))
        h.addWidget(run_btn)

        del_btn = QPushButton("✕")
        del_btn.setFixedSize(24, 22)
        del_btn.setStyleSheet(
            f"background:{_RED}22; color:{_RED}; border:1px solid {_RED}44; "
            f"border-radius:5px; font-size:10px;"
        )
        del_btn.clicked.connect(lambda: self.delete_clicked.emit(self.task_id))
        h.addWidget(del_btn)

        self.setStyleSheet(
            f"background:{_CARD}; border-bottom:1px solid {_BORDER};"
        )

    def refresh(self, task):
        from core.pg_incremental import SyncStatus
        sc = {
            "ok":      _GREEN, "error": _RED,
            "running": _CYAN,  "pending": _MUTED, "paused": _ORANGE,
        }
        status_val = task.status if isinstance(task.status, str) else task.status.value
        self._status_lbl.setText(status_val.upper())
        self._status_lbl.setStyleSheet(
            f"color:{sc.get(status_val, _MUTED)}; font-size:10px; font-weight:600;"
        )
        # A red ERROR with no way to see the reason leaves the user stuck; the
        # task already carries the message, so hovering now reveals it.
        error_msg = " ".join((getattr(task, "error_msg", "") or "").split())
        if status_val == "error" and error_msg:
            self._status_lbl.setToolTip(error_msg)
        else:
            self._status_lbl.setToolTip(
                f"{status_val.upper()} — {task.table}" if task.table else status_val.upper())
        self._last_run.setText(task.last_run_at or "never")
        rows_str = f"{task.rows_last_run:,}" if task.rows_last_run > 0 else "—"
        self._rows_lbl.setText(rows_str)


class _TaskPanel(QWidget):
    run_task    = pyqtSignal(str)
    delete_task = pyqtSignal(str)
    toggle_task = pyqtSignal(str, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)

        # Header
        hdr = QWidget()
        hdr.setFixedHeight(28)
        hdr.setStyleSheet(
            f"background:{_CARD}; border-bottom:1px solid {_BORDER};"
        )
        hh = QHBoxLayout(hdr)
        hh.setContentsMargins(8, 0, 8, 0)
        hh.setSpacing(8)
        for text, width in [("", 18), ("Table", 150), ("Mode", 72), ("Status", 56),
                             ("Last run", 80), ("Rows", 60)]:
            lbl = QLabel(text)
            lbl.setFixedWidth(width)
            lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px; font-weight:700;")
            hh.addWidget(lbl)
        hh.addStretch()
        v.addWidget(hdr)

        self._container = QWidget()
        self._layout = QVBoxLayout(self._container)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        empty = QLabel("No tasks yet — select tables and click 'Add to Tasks'")
        empty.setObjectName("empty_lbl")
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setStyleSheet(f"color:{_MUTED}; font-size:12px; padding:32px;")
        self._layout.addWidget(empty)
        self._layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidget(self._container)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(f"QScrollArea {{ border:none; background:{_BG}; }}")
        v.addWidget(scroll, 1)

        self._items: Dict[str, _TaskItem] = {}

    def _remove_empty(self):
        for i in range(self._layout.count()):
            item = self._layout.itemAt(i)
            if item and item.widget() and item.widget().objectName() == "empty_lbl":
                item.widget().hide()
                break

    def add_task(self, task):
        self._remove_empty()
        item = _TaskItem(task)
        item.run_clicked.connect(self.run_task)
        item.delete_clicked.connect(self._on_delete)
        item.toggle_clicked.connect(self.toggle_task)
        self._layout.insertWidget(self._layout.count() - 1, item)
        self._items[task.task_id] = item

    def refresh_task(self, task):
        item = self._items.get(task.task_id)
        if item:
            item.refresh(task)

    def remove_task(self, task_id: str):
        item = self._items.pop(task_id, None)
        if item:
            item.deleteLater()

    def _on_delete(self, task_id: str):
        self.remove_task(task_id)
        self.delete_task.emit(task_id)


# ── Log widget ────────────────────────────────────────────────────────────────

class _Log(QTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setFont(QFont("Courier New", 10))
        self.setStyleSheet(
            f"background:{_BG}; color:{_FG}; border:none; padding:8px;"
        )
        self.setMaximumHeight(160)

    def append_line(self, text: str, color: str = _MUTED):
        ts = time.strftime("%H:%M:%S")
        self.append(
            f'<span style="color:{_MUTED};">[{ts}]</span> '
            f'<span style="color:{color};">{text}</span>'
        )
        self.verticalScrollBar().setValue(self.verticalScrollBar().maximum())


# ── Main panel ────────────────────────────────────────────────────────────────

class PgToPgPanel(QWidget):
    migration_started  = pyqtSignal()
    migration_finished = pyqtSignal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._src_dsn: str = ""
        self._tgt_dsn: str = ""
        self._current_schema: str = ""
        self._runner = None
        self._store  = None
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(3000)
        self._refresh_timer.timeout.connect(self._refresh_tasks)
        self._build_ui()
        self._apply_style()
        self._init_store()

    # ── Store / runner init ───────────────────────────────────────────

    def _init_store(self):
        from core.pg_incremental import SyncTaskStore, TaskRunner
        self._store = SyncTaskStore()
        self._runner = TaskRunner(
            self._store,
            on_task_update=self._on_task_update_thread,
        )
        self._runner.start()
        self._refresh_timer.start()
        # Load existing tasks into UI
        for task in self._store.all():
            self._task_panel.add_task(task)

    # ── UI build ──────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.setContentsMargins(12, 12, 12, 12)

        # ── Header ───────────────────────────────────────────────────
        hdr = QHBoxLayout()
        title = QLabel("PostgreSQL → PostgreSQL  Sync")
        title.setStyleSheet(f"color:{_FG}; font-size:17px; font-weight:700;")
        hdr.addWidget(title)
        hdr.addStretch()
        badge = QLabel("⚡ Binary COPY · Incremental Upsert · CDC")
        badge.setStyleSheet(
            f"background:{_INDIGO}; color:white; border-radius:10px; "
            f"font-size:10px; font-weight:600; padding:3px 10px;"
        )
        hdr.addWidget(badge)
        root.addLayout(hdr)

        # ── Connection row ────────────────────────────────────────────
        conn_row = QHBoxLayout()
        self._src_widget = _DsnWidget("Source PostgreSQL")
        self._tgt_widget = _DsnWidget("Target PostgreSQL")
        self._src_widget.connected.connect(self._on_src_connected)
        self._tgt_widget.connected.connect(self._on_tgt_connected)
        conn_row.addWidget(self._src_widget)
        conn_row.addWidget(self._tgt_widget)
        root.addLayout(conn_row)

        # ── Main splitter: left=schemas, centre=tables, right=tasks ──
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(4)
        splitter.setStyleSheet(
            "QSplitter::handle { background:#2a2a4a; }"
        )

        # Left — schema list
        self._schema_list = _SchemaList()
        self._schema_list.schema_selected.connect(self._on_schema_selected)
        self._schema_list.setMinimumWidth(130)
        self._schema_list.setMaximumWidth(180)
        splitter.addWidget(self._schema_list)

        # Centre — table picker
        centre = QWidget()
        cv = QVBoxLayout(centre)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)

        self._table_picker = _TablePicker()
        cv.addWidget(self._table_picker, 1)

        # Bottom toolbar for centre pane
        toolbar = QWidget()
        toolbar.setFixedHeight(44)
        toolbar.setStyleSheet(
            f"background:{_CARD}; border-top:1px solid {_BORDER};"
        )
        tb = QHBoxLayout(toolbar)
        tb.setContentsMargins(8, 6, 8, 6)
        tb.setSpacing(10)

        # Target schema selector
        tgt_schema_lbl = QLabel("→ Target schema:")
        tgt_schema_lbl.setStyleSheet(f"color:{_CYAN}; font-size:11px; font-weight:600;")
        tb.addWidget(tgt_schema_lbl)
        self._tgt_schema_combo = QComboBox()
        self._tgt_schema_combo.setFixedWidth(110)
        self._tgt_schema_combo.setPlaceholderText("connect target")
        self._tgt_schema_combo.setToolTip("Target schema where selected tables will be created")
        tb.addWidget(self._tgt_schema_combo)

        sep = QLabel("│")
        sep.setStyleSheet(f"color:{_BORDER};")
        tb.addWidget(sep)

        # Sync mode
        tb.addWidget(QLabel("Mode:"))
        self._mode_combo = QComboBox()
        self._mode_combo.addItems(["Timestamp (upsert)", "PK Cursor (append)", "CDC (logical repl)", "Full copy"])
        self._mode_combo.setFixedWidth(170)
        tb.addWidget(self._mode_combo)

        # Interval
        tb.addWidget(QLabel("Every:"))
        self._interval_spin = QSpinBox()
        self._interval_spin.setRange(0, 99999)
        self._interval_spin.setValue(300)
        self._interval_spin.setFixedWidth(65)
        tb.addWidget(self._interval_spin)
        tb.addWidget(QLabel("sec  (0=manual)"))

        tb.addStretch()

        self._migrate_btn = QPushButton("⚡ Start Migration")
        self._migrate_btn.setFixedHeight(30)
        self._migrate_btn.setEnabled(False)
        self._migrate_btn.setToolTip(
            "Immediately copy selected tables using ultra-fast binary COPY\n"
            "(64 workers, direct byte pipe, no task queue needed)"
        )
        self._migrate_btn.clicked.connect(self._on_start_migration)
        tb.addWidget(self._migrate_btn)

        self._add_btn = QPushButton("＋ Add to Tasks")
        self._add_btn.setFixedHeight(30)
        self._add_btn.setEnabled(False)
        self._add_btn.setToolTip("Add selected tables as recurring scheduled sync jobs")
        self._add_btn.clicked.connect(self._on_add_tasks)
        tb.addWidget(self._add_btn)
        toolbar.setLayout(tb)
        cv.addWidget(toolbar)

        splitter.addWidget(centre)

        # Right — task panel + log
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)

        tasks_hdr = QWidget()
        tasks_hdr.setFixedHeight(32)
        tasks_hdr.setStyleSheet(
            f"background:{_CARD}; border-bottom:1px solid {_BORDER};"
        )
        th = QHBoxLayout(tasks_hdr)
        th.setContentsMargins(10, 0, 10, 0)
        lbl = QLabel("Sync Tasks")
        lbl.setStyleSheet(f"color:{_FG}; font-size:12px; font-weight:700;")
        th.addWidget(lbl)
        th.addStretch()
        run_all_btn = QPushButton("▶▶ Run All")
        run_all_btn.setFixedHeight(22)
        run_all_btn.setStyleSheet(
            f"background:{_GREEN}22; color:{_GREEN}; border:1px solid {_GREEN}44; "
            f"border-radius:5px; font-size:10px; font-weight:600;"
        )
        run_all_btn.clicked.connect(self._on_run_all)
        th.addWidget(run_all_btn)
        rv.addWidget(tasks_hdr)

        self._task_panel = _TaskPanel()
        self._task_panel.run_task.connect(self._on_run_task)
        self._task_panel.delete_task.connect(self._on_delete_task)
        self._task_panel.toggle_task.connect(self._on_toggle_task)
        rv.addWidget(self._task_panel, 1)

        # Log at bottom of right panel
        self._log = _Log()
        rv.addWidget(self._log)

        splitter.addWidget(right)
        splitter.setSizes([150, 560, 340])
        root.addWidget(splitter, 1)

    # ── Event handlers ────────────────────────────────────────────────

    def _on_src_connected(self, dsn: str):
        self._src_dsn = dsn
        self._log.append_line("Source connected — loading schemas…", _GREEN)
        both = bool(self._tgt_dsn)
        self._add_btn.setEnabled(both)
        self._migrate_btn.setEnabled(both)
        self._start_schema_load(dsn, target=False)

    def _on_tgt_connected(self, dsn: str):
        self._tgt_dsn = dsn
        self._log.append_line("Target connected — loading schemas…", _GREEN)
        both = bool(self._src_dsn)
        self._add_btn.setEnabled(both)
        self._migrate_btn.setEnabled(both)
        self._start_schema_load(dsn, target=True)

    def _start_schema_load(self, dsn: str, target: bool):
        loader = _SchemaLoader(dsn, parent=self)
        if target:
            loader.done.connect(self._on_tgt_schemas_loaded)
            loader.error.connect(lambda e: self._log.append_line(
                f"Target schema load error: {e}", _RED))
        else:
            loader.done.connect(self._on_src_schemas_loaded)
            loader.error.connect(lambda e: self._log.append_line(
                f"Source schema load error: {e}", _RED))
        loader.start()
        # Keep reference so GC doesn't kill the thread
        if not hasattr(self, '_loaders'):
            self._loaders = []
        self._loaders.append(loader)

    def _on_src_schemas_loaded(self, schemas: list):
        self._schema_list.load(schemas)
        self._log.append_line(
            f"Source: {len(schemas)} schemas found — click one to list tables", _GREEN)

    def _on_tgt_schemas_loaded(self, schemas: list):
        self._tgt_schema_combo.clear()
        for s in schemas:
            self._tgt_schema_combo.addItem(s)
        # Default to "public" if present
        idx = self._tgt_schema_combo.findText("public")
        if idx >= 0:
            self._tgt_schema_combo.setCurrentIndex(idx)
        self._log.append_line(
            f"Target: {len(schemas)} schemas available", _GREEN)

    def _on_schema_selected(self, schema: str):
        if not schema or not self._src_dsn:
            return
        self._current_schema = schema
        self._log.append_line(f"Loading tables for '{schema}'…", _MUTED)
        loader = _TableLoader(self._src_dsn, schema, parent=self)
        loader.done.connect(self._on_tables_loaded)
        loader.error.connect(lambda e: self._log.append_line(
            f"Table load error: {e}", _RED))
        loader.start()
        if not hasattr(self, '_loaders'):
            self._loaders = []
        self._loaders.append(loader)

    def _on_tables_loaded(self, schema: str, tables: list):
        self._table_picker.load(schema, tables, self._src_dsn)
        self._log.append_line(
            f"'{schema}': {len(tables)} tables — check boxes to select", _MUTED)

    def _on_add_tasks(self):
        from core.pg_incremental import SyncTask, SyncMode
        if not self._src_dsn or not self._tgt_dsn:
            self._log.append_line("Connect both source and target first.", _ORANGE)
            return
        selected = self._table_picker.selected_rows()
        if not selected:
            self._log.append_line("Select at least one table.", _ORANGE)
            return

        mode_map = {
            0: SyncMode.TIMESTAMP,
            1: SyncMode.PK_CURSOR,
            2: SyncMode.CDC,
            3: SyncMode.FULL,
        }
        mode        = mode_map[self._mode_combo.currentIndex()]
        interval    = self._interval_spin.value()
        tgt_schema  = self._tgt_schema_combo.currentText() or "public"
        added = 0
        for row in selected:
            # Check for duplicate (same src schema.table)
            existing = [
                t for t in self._store.all()
                if t.src_schema == row.schema and t.table == row.name
            ]
            if existing:
                self._log.append_line(
                    f"Task for {row.schema}.{row.name} already exists — skipping",
                    _ORANGE,
                )
                continue

            # Auto-degrade mode when the required column is missing
            effective_mode = mode
            if mode == SyncMode.TIMESTAMP and not row.ts_col:
                if row.pk_col:
                    effective_mode = SyncMode.PK_CURSOR
                    self._log.append_line(
                        f"⚠ {row.name}: no timestamp column — using PK Cursor mode",
                        _ORANGE,
                    )
                else:
                    effective_mode = SyncMode.FULL
                    self._log.append_line(
                        f"⚠ {row.name}: no ts or pk column — using Full copy mode",
                        _ORANGE,
                    )
            elif mode == SyncMode.PK_CURSOR and not row.pk_col:
                effective_mode = SyncMode.FULL
                self._log.append_line(
                    f"⚠ {row.name}: no primary key — using Full copy mode",
                    _ORANGE,
                )

            task = SyncTask(
                src_dsn=self._src_dsn,
                tgt_dsn=self._tgt_dsn,
                src_schema=row.schema,
                tgt_schema=tgt_schema,
                table=row.name,
                mode=effective_mode,
                ts_column=row.ts_col or "",
                pk_column=row.pk_col or "",
                interval_sec=interval,
            )
            self._store.upsert(task)
            self._task_panel.add_task(task)
            added += 1

        if added:
            self._log.append_line(
                f"Added {added} task(s)  {self._current_schema} → {tgt_schema}  "
                f"mode={mode.value}  every {interval}s",
                _GREEN,
            )

    # ── Start Migration (immediate binary COPY) ───────────────────────

    def _on_start_migration(self):
        if not self._src_dsn or not self._tgt_dsn:
            self._log.append_line("Connect both source and target first.", _ORANGE)
            return
        selected = self._table_picker.selected_rows()
        if not selected:
            self._log.append_line(
                "Select at least one table (tick the checkboxes).", _ORANGE
            )
            return

        tables     = [(row.schema, row.name) for row in selected]
        tgt_schema = self._tgt_schema_combo.currentText() or "public"

        self._log.append_line(
            f"⚡ Starting binary-COPY migration — {len(tables)} table(s)  "
            f"→ target schema '{tgt_schema}'",
            _CYAN,
        )

        self._migrate_btn.setEnabled(False)
        self._migrate_btn.setText("⚡ Migrating…")

        if not hasattr(self, "_workers"):
            self._workers = []

        worker = _MigrationWorker(
            self._src_dsn, self._tgt_dsn, tables,
            tgt_schema=tgt_schema,
            workers=16,    # sensible default; 64 needs local NVMe
            parent=self,
        )
        worker.progress.connect(
            lambda msg, col: self._log.append_line(msg, col)
        )
        worker.done.connect(self._on_migration_done)
        worker.error.connect(
            lambda e: self._log.append_line(f"✗ Migration error: {e}", _RED)
        )
        worker.done.connect(lambda _: self._reset_migrate_btn())
        worker.error.connect(lambda _: self._reset_migrate_btn())
        worker.start()
        self._workers.append(worker)

    def _on_migration_done(self, summary: str):
        self._log.append_line(summary, _GREEN)
        self.migration_finished.emit(None)

    def _reset_migrate_btn(self):
        self._migrate_btn.setEnabled(True)
        self._migrate_btn.setText("⚡ Start Migration")

    def _on_run_task(self, task_id: str):
        task = self._store.get(task_id)
        if task:
            self._log.append_line(
                f"▶ Running {task.schema}.{task.table} now…", _CYAN
            )
            self._runner.run_now(task_id)

    def _on_run_all(self):
        for task in self._store.all():
            if task.enabled:
                self._runner.run_now(task.task_id)
        self._log.append_line("▶▶ All enabled tasks queued.", _CYAN)

    def _on_delete_task(self, task_id: str):
        self._store.delete(task_id)
        self._log.append_line(f"Task {task_id} deleted.", _MUTED)

    def _on_toggle_task(self, task_id: str, enabled: bool):
        task = self._store.get(task_id)
        if task:
            task.enabled = enabled
            self._store.upsert(task)

    # ── Task update (from background thread) ─────────────────────────

    def _on_task_update_thread(self, task_id: str, status, msg: str):
        """Called from TaskRunner thread — schedule UI update."""
        QTimer.singleShot(0, lambda: self._on_task_update_ui(task_id, status, msg))

    def _on_task_update_ui(self, task_id: str, status, msg: str):
        from core.pg_incremental import SyncStatus
        task = self._store.get(task_id)
        if task:
            self._task_panel.refresh_task(task)
        status_val = status if isinstance(status, str) else status.value
        color = {
            "ok": _GREEN, "error": _RED, "running": _CYAN
        }.get(status_val, _MUTED)
        if msg:
            self._log.append_line(f"[{task_id}] {msg}", color)

    def _refresh_tasks(self):
        """Periodic refresh of task statuses from store."""
        if self._store:
            for task in self._store.all():
                self._task_panel.refresh_task(task)

    # ── Style ─────────────────────────────────────────────────────────

    def _apply_style(self):
        self.setStyleSheet(f"""
            PgToPgPanel {{ background:{_BG}; }}
            QGroupBox {{
                color:{_MUTED}; font-size:11px; font-weight:600;
                border:1px solid {_BORDER}; border-radius:8px;
                margin-top:8px; padding-top:5px;
            }}
            QGroupBox::title {{
                subcontrol-origin:margin; subcontrol-position:top left;
                padding:0 6px; color:{_MUTED};
            }}
            QLineEdit {{
                background:{_CARD}; border:1px solid {_BORDER};
                border-radius:5px; color:{_FG}; padding:4px 8px; font-size:11px;
            }}
            QLineEdit:focus {{ border-color:{_INDIGO}; }}
            QSpinBox {{
                background:{_CARD}; border:1px solid {_BORDER};
                border-radius:5px; color:{_FG}; padding:3px 6px; font-size:11px;
            }}
            QComboBox {{
                background:{_CARD}; border:1px solid {_BORDER};
                border-radius:5px; color:{_FG}; padding:3px 8px; font-size:11px;
            }}
            QComboBox::drop-down {{ border:none; }}
            QComboBox QAbstractItemView {{
                background:{_CARD}; color:{_FG}; border:1px solid {_BORDER};
                selection-background-color:{_INDIGO}44;
            }}
            QPushButton {{
                background:{_CARD}; color:{_FG};
                border:1px solid {_BORDER}; border-radius:6px;
                padding:4px 14px; font-size:11px; font-weight:600;
            }}
            QPushButton:hover {{ background:{_BORDER}; }}
            QPushButton:disabled {{ color:{_MUTED}; background:{_BG}; }}
            QLabel {{ color:{_FG}; font-size:11px; }}
        """)
        self._migrate_btn.setStyleSheet(
            f"background:{_GREEN}; color:#0f1a0f; border:none; border-radius:6px; "
            f"padding:4px 16px; font-size:11px; font-weight:700;"
        )
        self._migrate_btn.setStyleSheet(
            # Gradient glow on the main CTA button
            f"QPushButton {{ "
            f"  background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            f"    stop:0 {_GREEN}, stop:1 #16a34a); "
            f"  color: #052e16; border:none; border-radius:6px; "
            f"  padding:4px 16px; font-size:11px; font-weight:700; "
            f"}} "
            f"QPushButton:hover {{ background:{_GREEN}; }} "
            f"QPushButton:disabled {{ background:#1e3a1e; color:{_MUTED}; border:none; }}"
        )
        self._add_btn.setStyleSheet(
            f"background:{_INDIGO}; color:white; border:none; border-radius:6px; "
            f"padding:4px 14px; font-size:11px; font-weight:700;"
        )
