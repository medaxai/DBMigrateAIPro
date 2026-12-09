"""
Migration Builder — the redesigned primary workspace shell.

A faithful PyQt6 implementation of the high-fidelity prototype in
``designs/migration-builder/index.html``: a four-row shell
(top bar · sub bar · body · status bar), where the body is a three-column
grid — sidebar (sources) · canvas (node graph + wizard) · inspector.

Built on the shared design tokens in :mod:`ui.theme` (``T``/``S``) so it stays
in lockstep with the brand-orange theme. This module is self-contained and
launchable on its own (``python -m ui.migration_builder``) for visual review
before it is wired in as the main window's primary view.

The shell is faithful to the prototype; the center embeds the real interactive
``ui.canvas.MigrationCanvas`` (drag-drop nodes, ports, edges) and the inspector
reads live saved connections from ``ui.connection_store``. Remaining wiring:
sidebar interactivity and the engine actions behind the sub-bar buttons.
"""
from __future__ import annotations

from PyQt6.QtCore import Qt, QPointF, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QScrollArea, QStackedWidget, QTextEdit, QVBoxLayout, QWidget,
)

from ui.theme import T

# ── DB icon palette (matches the prototype .ico.* swatches) ──────────────────
DB_ICON_COLORS = {
    "oracle": "#c74634", "pg": "#31648c", "mysql": "#00758f", "mssql": "#a4262c",
    "mongo": "#13aa52", "snow": "#29b5e8", "bq": "#4285f4", "aws": "#ff9900",
    "azure": "#0078d4", "gcp": "#ea4335", "oci": "#c74634",
}

# ── db_type → (2-letter glyph, icon-palette key) for the inspector header ─────
_DB_GLYPH = {
    "oracle": ("OR", "oracle"), "postgres": ("PG", "pg"), "postgresql": ("PG", "pg"),
    "mysql": ("MY", "mysql"), "mariadb": ("MY", "mysql"), "mssql": ("MS", "mssql"),
    "sqlserver": ("MS", "mssql"), "mongodb": ("MO", "mongo"), "snowflake": ("SF", "snow"),
    "bigquery": ("BQ", "bq"),
}


# ═══════════════════════════════════════════════════════════════════════════
#  Small reusable widget builders
# ═══════════════════════════════════════════════════════════════════════════

def _icon_tile(letters: str, key: str, size: int = 22, radius: int = 6) -> QLabel:
    """The database's brand mark (ui/db_logos.py) — it replaced a coloured
    tile with a 2-letter glyph ('OR'). Vendors without a bundled mark get a
    monogram badge in their brand colour."""
    from .db_logos import logo_pixmap
    lab = QLabel()
    lab.setFixedSize(size, size)
    lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lab.setStyleSheet("background:transparent;")
    lab.setPixmap(logo_pixmap(key, size - 2))
    lab.setToolTip(letters)
    return lab


def _chip(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setStyleSheet(
        f"border:1px solid {T.LINE_STRONG}; color:{T.TEXT_SEC};"
        f"border-radius:7px; padding:3px 9px; font-size:10px;"
        f"font-weight:600; letter-spacing:0.4px;"
    )
    return lab


def _dot_pill(text: str, color: str) -> QLabel:
    lab = QLabel(f"●  {text}")
    lab.setStyleSheet(
        f"color:{color}; border:1px solid {color}55; background:{color}14;"
        f"padding:3px 10px; border-radius:11px; font-size:11px; font-weight:600;"
    )
    return lab


def _icon_button(glyph: str, tooltip: str = "") -> QPushButton:
    b = QPushButton(glyph)
    b.setFixedSize(28, 28)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    if tooltip:
        b.setToolTip(tooltip)
    b.setStyleSheet(
        f"QPushButton{{background:{T.BG_RAISED}; color:{T.TEXT_SEC};"
        f"border:1px solid {T.LINE}; border-radius:7px; font-size:15px;}}"
        f"QPushButton:hover{{background:{T.BG_OVERLAY}; color:{T.TEXT};"
        f"border-color:{T.LINE_STRONG};}}"
    )
    return b


def _pill_badge(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setStyleSheet(
        f"background:{T.ACCENT}; color:#fff; font-size:9px; font-weight:700;"
        f"border-radius:8px; padding:1px 6px;"
    )
    return lab


# ═══════════════════════════════════════════════════════════════════════════
#  Top bar
# ═══════════════════════════════════════════════════════════════════════════

class _TopBar(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(52)
        self.setStyleSheet(
            f"background:{T.BG_HEADER}; border-bottom:1px solid {T.LINE};"
        )
        row = QHBoxLayout(self)
        row.setContentsMargins(18, 0, 18, 0)
        row.setSpacing(0)

        # Brand
        logo = QLabel("»")
        logo.setFixedSize(26, 26)
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setStyleSheet(
            f"background: qlineargradient(x1:0,y1:0,x2:1,y2:1,"
            f"stop:0 {T.ACCENT}, stop:1 {T.ACCENT_DIM});"
            f"color:#fff; border-radius:7px; font-size:16px; font-weight:800;"
        )
        row.addWidget(logo)
        row.addSpacing(10)
        name = QLabel("DBMigrate Pro")
        name.setStyleSheet(f"color:{T.TEXT}; font-size:14px; font-weight:700;")
        row.addWidget(name)
        row.addSpacing(6)
        from core.version import display_version

        ver = QLabel(display_version())
        ver.setStyleSheet(f"color:{T.TEXT_MUTED}; font-size:11px;")
        row.addWidget(ver)

        row.addSpacing(28)

        # Nav
        for text, badge, active in [
            ("Workspaces", None, False),
            ("Migrations", None, True),   # no count until there is one to count
            ("Reports", None, False),
            ("AI Assistant", None, False),
        ]:
            row.addWidget(self._nav_item(text, badge, active))
            row.addSpacing(2)

        row.addStretch(1)

        # No plan chip. Licensing was removed and every feature is unlocked,
        # so a tier badge names a plan that does not exist.
        row.addSpacing(10)
        row.addWidget(_icon_button("⌕", "Search"))
        row.addSpacing(4)
        row.addWidget(_icon_button("?", "Help"))
        row.addSpacing(10)
        avatar = QLabel("RM")
        avatar.setFixedSize(28, 28)
        avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        avatar.setStyleSheet(
            f"background:{T.LINE_STRONG}; color:#cdd6ea; border-radius:7px;"
            f"font-size:11px; font-weight:700;"
        )
        row.addWidget(avatar)

    def _nav_item(self, text: str, badge: str | None, active: bool) -> QWidget:
        w = QFrame()
        w.setCursor(Qt.CursorShape.PointingHandCursor)
        bg = T.BG_OVERLAY if active else "transparent"
        fg = "#ffffff" if active else T.TEXT_SEC
        w.setStyleSheet(
            f"QFrame{{background:{bg}; border-radius:7px;}}"
            f"QFrame:hover{{background:{T.BG_OVERLAY};}}"
        )
        lay = QHBoxLayout(w)
        lay.setContentsMargins(12, 6, 12, 6)
        lay.setSpacing(7)
        lbl = QLabel(text)
        lbl.setStyleSheet(f"color:{fg}; font-size:13px; background:transparent;")
        lay.addWidget(lbl)
        if badge:
            lay.addWidget(_pill_badge(badge))
        return w


# ═══════════════════════════════════════════════════════════════════════════
#  Sub bar
# ═══════════════════════════════════════════════════════════════════════════

class _SubBar(QFrame):
    save_clicked = pyqtSignal()
    test_clicked = pyqtSignal()
    start_clicked = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(50)
        self.setStyleSheet(
            f"background:{T.BG_HEADER}; border-bottom:1px solid {T.LINE};"
        )
        row = QHBoxLayout(self)
        row.setContentsMargins(18, 0, 18, 0)
        row.setSpacing(14)

        crumb = QLabel(
            f"<span style='color:{T.TEXT_MUTED};'>Migrations &nbsp;/&nbsp; </span>"
            f"<span style='color:{T.TEXT}; font-weight:600;'>Oracle → PostgreSQL</span>"
        )
        crumb.setStyleSheet("font-size:13px;")
        row.addWidget(crumb)
        # No connection pill and no "20 tables · 35 TB" here. Both were fixed
        # strings describing a pipeline nobody had connected or introspected,
        # which is the most misleading thing a status line can do. They come
        # back when the screen reads real connection and schema state.

        row.addStretch(1)

        save = QPushButton("Save draft")
        save.setCursor(Qt.CursorShape.PointingHandCursor)
        save.setStyleSheet(
            f"QPushButton{{background:transparent; color:{T.TEXT_SEC}; border:none;"
            f"padding:7px 12px; font-size:13px; font-weight:600;}}"
            f"QPushButton:hover{{color:#fff;}}"
        )
        save.clicked.connect(self.save_clicked)
        row.addWidget(save)

        test = QPushButton("Test pipeline")
        test.setCursor(Qt.CursorShape.PointingHandCursor)
        test.setStyleSheet(
            f"QPushButton{{background:{T.BG_RAISED}; color:{T.TEXT};"
            f"border:1px solid {T.LINE_STRONG}; border-radius:8px;"
            f"padding:7px 14px; font-size:13px; font-weight:600;}}"
            f"QPushButton:hover{{border-color:#3a4a6e; background:{T.BG_OVERLAY};}}"
        )
        test.clicked.connect(self.test_clicked)
        row.addWidget(test)

        start = QPushButton("Start migration  ▶")
        start.setCursor(Qt.CursorShape.PointingHandCursor)
        start.setStyleSheet(
            f"QPushButton{{background: qlineargradient(x1:0,y1:0,x2:0,y2:1,"
            f"stop:0 {T.ACCENT_HI}, stop:1 {T.ACCENT}); color:#fff; border:none;"
            f"border-radius:8px; padding:7px 16px; font-size:13px; font-weight:700;}}"
            f"QPushButton:hover{{background:{T.ACCENT_HI};}}"
        )
        start.clicked.connect(self.start_clicked)
        row.addWidget(start)


# ═══════════════════════════════════════════════════════════════════════════
#  Sidebar
# ═══════════════════════════════════════════════════════════════════════════

class _ClickFrame(QFrame):
    """A QFrame that emits `clicked` on a left mouse press (for sidebar rows)."""
    clicked = pyqtSignal()

    def mousePressEvent(self, e):  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)


class _Sidebar(QScrollArea):
    source_clicked = pyqtSignal(str)   # connector db_type when a source is clicked

    def __init__(self) -> None:
        super().__init__()
        self._rows: list = []          # (row_widget, lowercase label) for search filtering
        self.setFixedWidth(248)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet(
            f"QScrollArea{{background:{T.BG_BASE}; border:none;"
            f"border-right:1px solid {T.LINE};}}"
        )
        body = QWidget()
        body.setStyleSheet(f"background:{T.BG_BASE};")
        self.setWidget(body)
        col = QVBoxLayout(body)
        col.setContentsMargins(12, 12, 12, 12)
        col.setSpacing(0)

        # Search box
        search = QFrame()
        search.setStyleSheet(
            f"background:{T.BG_INPUT}; border:1px solid {T.LINE}; border-radius:8px;"
        )
        srow = QHBoxLayout(search)
        srow.setContentsMargins(10, 6, 10, 6)
        mag = QLabel("⌕")
        mag.setStyleSheet(f"color:{T.TEXT_MUTED}; background:transparent;")
        srow.addWidget(mag)
        self._search = QLineEdit()
        self._search.setPlaceholderText("Search databases")
        self._search.setStyleSheet(
            f"background:transparent; border:none; color:{T.TEXT}; font-size:12px;"
        )
        self._search.textChanged.connect(self._apply_filter)
        srow.addWidget(self._search, 1)
        kbd = QLabel("⌘K")
        kbd.setStyleSheet(
            f"color:{T.TEXT_DIM}; border:1px solid {T.LINE_STRONG};"
            f"border-radius:4px; padding:1px 5px; font-size:10px;"
        )
        srow.addWidget(kbd)
        col.addWidget(search)
        col.addSpacing(6)

        # Source groups
        col.addWidget(self._group_label("ON-PREMISE"))
        for letters, key, label, dbtype in [
            ("OR", "oracle", "Oracle", "oracle"), ("PG", "pg", "PostgreSQL", "postgres"),
            ("MY", "mysql", "MySQL", "mysql"), ("MS", "mssql", "SQL Server", "mssql"),
            ("MO", "mongo", "MongoDB", "mongodb"),
        ]:
            col.addWidget(self._source_row(letters, key, label, dbtype))

        col.addWidget(self._group_label("WAREHOUSE"))
        for letters, key, label, dbtype in [
            ("SF", "snow", "Snowflake", "snowflake"), ("BQ", "bq", "BigQuery", "bigquery"),
        ]:
            col.addWidget(self._source_row(letters, key, label, dbtype))

        col.addWidget(self._group_label("CLOUD"))
        for letters, key, label, children in [
            ("AW", "aws", "AWS", [("RDS PostgreSQL", "postgres"), ("RDS MySQL", "mysql"),
                                  ("Aurora PostgreSQL", "postgres"), ("Aurora MySQL", "mysql")]),
            ("AZ", "azure", "Azure", [("Azure SQL", "mssql"), ("Postgres Flexible", "postgres")]),
            ("GC", "gcp", "GCP", [("Cloud SQL", "postgres"), ("AlloyDB", "postgres")]),
            ("OC", "oci", "OCI", [("Autonomous DB", "oracle"), ("Base DB", "oracle")]),
        ]:
            col.addWidget(self._source_row(letters, key, label, None, group=True))
            for child_label, child_type in children:
                col.addWidget(self._child_row(child_label, child_type))

        col.addStretch(1)

    def _group_label(self, text: str) -> QLabel:
        lab = QLabel(text)
        lab.setStyleSheet(
            f"color:{T.TEXT_DIM}; font-size:10px; font-weight:700;"
            f"letter-spacing:1.2px; margin:14px 4px 6px; background:transparent;"
        )
        return lab

    def _apply_filter(self, text: str) -> None:
        """Show only rows whose label contains the search query."""
        q = text.strip().lower()
        for w, hay in self._rows:
            w.setVisible(q in hay)

    def _source_row(self, letters: str, key: str, label: str,
                    db_type: "str | None" = None, group: bool = False) -> QWidget:
        w = _ClickFrame()
        w.setCursor(Qt.CursorShape.PointingHandCursor)
        w.setStyleSheet(
            f"QFrame{{background:transparent; border-radius:8px;}}"
            f"QFrame:hover{{background:{T.BG_RAISED};}}"
        )
        lay = QHBoxLayout(w)
        lay.setContentsMargins(8, 6, 8, 6)
        lay.setSpacing(10)
        if group:
            caret = QLabel("›")
            caret.setStyleSheet(f"color:{T.TEXT_DIM}; background:transparent;")
            lay.setSpacing(6)
            lay.addWidget(caret)
        lay.addWidget(_icon_tile(letters, key))
        name = QLabel(label)
        name.setStyleSheet(f"color:{T.TEXT_SEC}; font-size:13px; background:transparent;")
        lay.addWidget(name, 1)
        if db_type:
            w.clicked.connect(lambda dt=db_type: self.source_clicked.emit(dt))
        self._rows.append((w, label.lower()))
        return w

    def _child_row(self, label: str, db_type: str) -> QWidget:
        w = _ClickFrame()
        w.setCursor(Qt.CursorShape.PointingHandCursor)
        w.setStyleSheet(
            f"QFrame{{background:transparent; border-radius:8px;}}"
            f"QFrame:hover{{background:{T.BG_RAISED};}}"
        )
        lay = QHBoxLayout(w)
        lay.setContentsMargins(30, 5, 8, 5)
        name = QLabel(label)
        name.setStyleSheet(f"color:{T.TEXT_MUTED}; font-size:12px; background:transparent;")
        lay.addWidget(name)
        w.clicked.connect(lambda dt=db_type: self.source_clicked.emit(dt))
        self._rows.append((w, label.lower()))
        return w


# ═══════════════════════════════════════════════════════════════════════════
#  Canvas — wizard strip + node graph
# ═══════════════════════════════════════════════════════════════════════════

class _Canvas(QWidget):
    def __init__(self) -> None:
        super().__init__()
        col = QVBoxLayout(self)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        col.addWidget(self._wizard())
        self.graph = self._build_graph()
        col.addWidget(self.graph, 1)

    def _build_graph(self) -> QWidget:
        """The real interactive MigrationCanvas (drag-drop nodes, ports, edges).

        Seeded with a representative source→target pair positioned to straddle
        the scene origin (where the view is centered) so both are framed on open.
        Seeding is best-effort and illustrative — in use, nodes come from the
        sidebar/saved connections and their tables from schema introspection.
        """
        from ui.canvas import MigrationCanvas

        graph = MigrationCanvas()
        if self._restore_draft(graph):
            return graph
        try:
            # Named as examples on purpose. "prod_oracle_hr" and
            # "aws-rds-pg-prod" read as the user's own production systems,
            # which is a bad thing for placeholder nodes to do.
            src = graph.add_db_node(
                "oracle", "example_oracle_source",
                ["CATALOG_RETURNS", "CATALOG_SALES", "CUSTOMER", "CUSTOMER_ADDRESS"],
                QPointF(-360, -150))
            tgt = graph.add_db_node(
                "postgres", "example_postgres_target",
                ["catalog_returns", "catalog_sales", "customer"],
                QPointF(60, 120))
            graph.connect_nodes(src, tgt)
        except Exception:
            pass  # an empty canvas is a fine fallback
        return graph

    @staticmethod
    def _restore_draft(graph) -> bool:
        """Rebuild the canvas from a saved draft (nodes + edges). Returns True if
        a non-empty draft was restored, else False (caller seeds the demo)."""
        import json
        import pathlib
        try:
            p = pathlib.Path.home() / ".dbmigratepro" / "builder_draft.json"
            if not p.exists():
                return False
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return False
        specs = data.get("nodes") or []
        if not specs:
            return False
        created = []
        for ns in specs:
            try:
                n = graph.add_db_node(
                    str(ns.get("db_type", "oracle")).lower(),
                    ns.get("name", "node"),
                    list(ns.get("tables", []) or []),
                    QPointF(float(ns.get("x", 0)), float(ns.get("y", 0))))
                if isinstance(getattr(n, "config", None), dict):
                    n.config.update(ns.get("config") or {})
                if ns.get("selected_tables") is not None:
                    n.selected_tables = list(ns["selected_tables"])
                created.append(n)
            except Exception:
                created.append(None)
        for es in (data.get("edges") or []):
            si, ti = es.get("source"), es.get("target")
            if (isinstance(si, int) and isinstance(ti, int)
                    and 0 <= si < len(created) and 0 <= ti < len(created)
                    and created[si] and created[ti]):
                try:
                    graph.connect_nodes(created[si], created[ti])
                except Exception:
                    pass
        return any(created)

    def _wizard(self) -> QWidget:
        bar = QFrame()
        bar.setFixedHeight(56)
        bar.setStyleSheet(f"background:{T.BG_HEADER}; border-bottom:1px solid {T.LINE};")
        row = QHBoxLayout(bar)
        row.setContentsMargins(22, 0, 22, 0)
        row.setSpacing(6)
        steps = [
            ("✓", "Connect sources", "done"),
            ("✓", "Assess schema", "done"),
            ("3", "Configure migration", "active"),
            ("4", "Migrate & CDC", "todo"),
            ("5", "Verify", "todo"),
        ]
        for i, (num, label, state) in enumerate(steps):
            row.addWidget(self._step(num, label, state))
            if i < len(steps) - 1:
                sep = QFrame()
                sep.setFixedSize(26, 1)
                sep.setStyleSheet(f"background:{T.LINE_STRONG};")
                row.addWidget(sep)
        row.addStretch(1)
        return bar

    def _step(self, num: str, label: str, state: str) -> QWidget:
        w = QFrame()
        w.setStyleSheet("background:transparent;")
        row = QHBoxLayout(w)
        row.setContentsMargins(10, 6, 10, 6)
        row.setSpacing(9)
        n = QLabel(num)
        n.setFixedSize(22, 22)
        n.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if state == "done":
            n.setStyleSheet(
                f"background:{T.GREEN}1f; border:1.5px solid {T.GREEN_DIM};"
                f"color:{T.GREEN}; border-radius:11px; font-size:11px; font-weight:700;")
            lc, lw = T.TEXT_SEC, "400"
        elif state == "active":
            n.setStyleSheet(
                f"background:{T.ACCENT}; border:1.5px solid {T.ACCENT}; color:#fff;"
                f"border-radius:11px; font-size:11px; font-weight:700;")
            lc, lw = "#ffffff", "600"
        else:
            n.setStyleSheet(
                f"background:transparent; border:1.5px solid {T.LINE_STRONG};"
                f"color:{T.TEXT_MUTED}; border-radius:11px; font-size:11px; font-weight:700;")
            lc, lw = T.TEXT_MUTED, "400"
        row.addWidget(n)
        lbl = QLabel(label)
        lbl.setStyleSheet(f"color:{lc}; font-size:12px; font-weight:{lw}; background:transparent;")
        row.addWidget(lbl)
        return w


# ═══════════════════════════════════════════════════════════════════════════
#  Inspector
# ═══════════════════════════════════════════════════════════════════════════

class _ClickLabel(QLabel):
    """A QLabel that emits `clicked` on a left mouse press (for inspector tabs)."""
    clicked = pyqtSignal()

    def mousePressEvent(self, e):  # noqa: N802
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(e)


class _TablesWorker(QThread):
    """Introspect a source connection's tables in the background."""
    done = pyqtSignal(bool, list, str)   # ok, tables, error

    def __init__(self, conn: dict) -> None:
        super().__init__()
        self._conn = conn or {}

    def run(self) -> None:
        try:
            from connectors import get_connector
            from connectors.base import ConnectionConfig
            c = self._conn
            cls = get_connector(str(c.get("db_type", "")).lower())
            cfg = ConnectionConfig(
                host=c.get("host", ""), port=int(c.get("port") or 0),
                database=c.get("database", ""), username=c.get("username", ""),
                password=c.get("password", ""), schema=c.get("schema", ""),
            )
            conn = cls(cfg)
            conn.connect()
            tables = conn.list_tables(c.get("schema") or None)
            try:
                conn.disconnect()
            except Exception:
                pass
            self.done.emit(True, list(tables or []), "")
        except Exception as exc:
            self.done.emit(False, [], str(exc))


class _Inspector(QScrollArea):
    """Node-bound inspector: edit/Test/Apply a node's connection, pick tables,
    view the run log. Binds to the canvas's selected node."""
    status = pyqtSignal(str, str)        # (text, color) → status bar
    applied = pyqtSignal(object)         # the node whose connection was applied

    _FIELD_KEYS = ["name", "host", "port", "database", "username", "password", "schema"]

    def __init__(self) -> None:
        super().__init__()
        self.setFixedWidth(340)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet(
            f"QScrollArea{{background:{T.BG_RAISED}; border:none;"
            f"border-left:1px solid {T.LINE};}}"
        )
        self._node = None
        self._fields: dict = {}
        self._tab_labels: list = []
        self._table_checks: list = []

        body = QWidget()
        body.setStyleSheet(f"background:{T.BG_RAISED};")
        self.setWidget(body)
        col = QVBoxLayout(body)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)

        col.addWidget(self._build_tabs())
        self._stack = QStackedWidget()
        self._stack.setStyleSheet("background:transparent;")
        col.addWidget(self._stack, 1)
        self._stack.addWidget(self._build_connection_page())  # 0
        self._stack.addWidget(self._build_tables_page())       # 1
        self._stack.addWidget(self._build_mapping_page())      # 2
        self._stack.addWidget(self._build_log_page())          # 3

        self._set_tab(0)
        self.bind_node(None)

    # ── tabs ────────────────────────────────────────────────────────────────
    def _build_tabs(self) -> QWidget:
        bar = QFrame()
        bar.setStyleSheet(f"background:{T.BG_RAISED}; border-bottom:1px solid {T.LINE};")
        row = QHBoxLayout(bar)
        row.setContentsMargins(14, 0, 14, 0)
        row.setSpacing(2)
        for i, name in enumerate(["Connection", "Tables", "Mapping", "Log"]):
            t = _ClickLabel(name)
            t.setCursor(Qt.CursorShape.PointingHandCursor)
            t.clicked.connect(lambda idx=i: self._set_tab(idx))
            self._tab_labels.append(t)
            row.addWidget(t)
        row.addStretch(1)
        return bar

    def _set_tab(self, idx: int) -> None:
        self._stack.setCurrentIndex(idx)
        for i, t in enumerate(self._tab_labels):
            active = i == idx
            t.setStyleSheet(
                f"color:{'#ffffff' if active else T.TEXT_MUTED}; font-size:13px;"
                f"padding:12px 10px; background:transparent;"
                + (f"border-bottom:2px solid {T.ACCENT};" if active else
                   "border-bottom:2px solid transparent;")
            )

    # ── connection page ──────────────────────────────────────────────────────
    def _build_connection_page(self) -> QWidget:
        page = QWidget()
        page.setStyleSheet("background:transparent;")
        form = QVBoxLayout(page)
        form.setContentsMargins(16, 16, 16, 16)
        form.setSpacing(0)

        head = QHBoxLayout()
        head.setSpacing(11)
        self._hdr_icon_holder = QHBoxLayout()
        head.addLayout(self._hdr_icon_holder)
        hb = QVBoxLayout()
        hb.setSpacing(2)
        self._hdr_name = QLabel("No source selected")
        self._hdr_name.setStyleSheet(f"color:{T.TEXT}; font-size:14px; font-weight:700; background:transparent;")
        self._hdr_desc = QLabel("Click a node on the canvas")
        self._hdr_desc.setStyleSheet(f"color:{T.TEXT_MUTED}; font-size:11px; background:transparent;")
        hb.addWidget(self._hdr_name)
        hb.addWidget(self._hdr_desc)
        head.addLayout(hb, 1)
        form.addLayout(head)
        form.addSpacing(18)

        form.addWidget(self._field("name", "Connection name"))
        form.addWidget(self._field("host", "Host", hint="Use IP, not hostname"))
        prow = QHBoxLayout()
        prow.setSpacing(10)
        prow.addWidget(self._field("port", "Port"), 1)
        prow.addWidget(self._field("database", "Service / DB"), 1)
        form.addLayout(prow)
        form.addWidget(self._field("username", "Username"))
        form.addWidget(self._field("password", "Password", password=True))
        form.addWidget(self._field("schema", "Schema"))
        form.addSpacing(8)

        arow = QHBoxLayout()
        arow.setSpacing(10)
        self._btn_test = QPushButton("Test")
        self._btn_test.setStyleSheet(
            f"QPushButton{{background:{T.BG_RAISED}; color:{T.TEXT};"
            f"border:1px solid {T.LINE_STRONG}; border-radius:8px; padding:8px;"
            f"font-size:13px; font-weight:600;}}"
            f"QPushButton:hover{{border-color:#3a4a6e; background:{T.BG_OVERLAY};}}"
            f"QPushButton:disabled{{color:{T.TEXT_DIM}; border-color:{T.LINE};}}"
        )
        self._btn_test.clicked.connect(self._on_test)
        self._btn_apply = QPushButton("Apply")
        self._btn_apply.setStyleSheet(
            f"QPushButton{{background: qlineargradient(x1:0,y1:0,x2:0,y2:1,"
            f"stop:0 {T.ACCENT_HI}, stop:1 {T.ACCENT}); color:#fff; border:none;"
            f"border-radius:8px; padding:8px; font-size:13px; font-weight:700;}}"
            f"QPushButton:hover{{background:{T.ACCENT_HI};}}"
            f"QPushButton:disabled{{background:{T.BG_RAISED}; color:{T.TEXT_DIM};}}"
        )
        self._btn_apply.clicked.connect(self._on_apply)
        arow.addWidget(self._btn_test, 1)
        arow.addWidget(self._btn_apply, 1)
        form.addLayout(arow)
        form.addStretch(1)
        return page

    # ── tables page ──────────────────────────────────────────────────────────
    def _build_tables_page(self) -> QWidget:
        page = QWidget()
        page.setStyleSheet("background:transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)
        top = QHBoxLayout()
        lbl = QLabel("Source tables")
        lbl.setStyleSheet(f"color:{T.TEXT_SEC}; font-size:12px; font-weight:600; background:transparent;")
        top.addWidget(lbl)
        top.addStretch(1)
        self._btn_load_tables = QPushButton("Load tables")
        self._btn_load_tables.setStyleSheet(
            f"QPushButton{{background:{T.BG_RAISED}; color:{T.TEXT}; border:1px solid {T.LINE_STRONG};"
            f"border-radius:7px; padding:5px 10px; font-size:12px;}}"
            f"QPushButton:hover{{background:{T.BG_OVERLAY}; border-color:#3a4a6e;}}"
            f"QPushButton:disabled{{color:{T.TEXT_DIM}; border-color:{T.LINE};}}"
        )
        self._btn_load_tables.clicked.connect(self._on_load_tables)
        top.addWidget(self._btn_load_tables)
        lay.addLayout(top)

        self._tables_box = QVBoxLayout()
        self._tables_box.setSpacing(2)
        holder = QWidget()
        holder.setStyleSheet("background:transparent;")
        holder.setLayout(self._tables_box)
        lay.addWidget(holder)
        self._tables_hint = QLabel("Select a source node, then Load tables.")
        self._tables_hint.setStyleSheet(f"color:{T.TEXT_DIM}; font-size:11px; background:transparent;")
        self._tables_box.addWidget(self._tables_hint)
        lay.addStretch(1)
        return page

    def _build_mapping_page(self) -> QWidget:
        page = QWidget()
        page.setStyleSheet("background:transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(16, 16, 16, 16)
        note = QLabel("Target tables and types are auto-mapped from the source by name.\n"
                      "Per-column overrides happen during the migration step.")
        note.setWordWrap(True)
        note.setStyleSheet(f"color:{T.TEXT_MUTED}; font-size:12px; background:transparent;")
        lay.addWidget(note)
        lay.addStretch(1)
        return page

    def _build_log_page(self) -> QWidget:
        page = QWidget()
        page.setStyleSheet("background:transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(12, 12, 12, 12)
        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setStyleSheet(
            f"QTextEdit{{background:{T.BG_INPUT}; color:{T.TEXT_SEC}; border:1px solid {T.LINE};"
            f"border-radius:8px; padding:8px; font-family:{T.FONT_MONO}; font-size:11px;}}"
        )
        self._log.setPlaceholderText("Migration log will stream here…")
        lay.addWidget(self._log)
        return page

    def append_log(self, line: str) -> None:
        self._log.append(line)

    # ── field helper ─────────────────────────────────────────────────────────
    def _field(self, key: str, label: str, hint: str = "", password: bool = False) -> QWidget:
        w = QWidget()
        w.setStyleSheet("background:transparent;")
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 0, 0, 13)
        col.setSpacing(5)
        lab = QLabel(label)
        lab.setStyleSheet(f"color:{T.TEXT_SEC}; font-size:11px; background:transparent;")
        col.addWidget(lab)
        inp = QLineEdit()
        if password:
            inp.setEchoMode(QLineEdit.EchoMode.Password)
        inp.setStyleSheet(
            f"QLineEdit{{background:{T.BG_INPUT}; border:1px solid {T.LINE};"
            f"border-radius:8px; padding:8px 10px; color:{T.TEXT};"
            f"font-family:{T.FONT_MONO}; font-size:12px;}}"
            f"QLineEdit:focus{{border-color:{T.ACCENT};}}"
        )
        col.addWidget(inp)
        self._fields[key] = inp
        if hint:
            h = QLabel(hint)
            h.setStyleSheet(f"color:{T.TEXT_DIM}; font-size:10px; background:transparent;")
            col.addWidget(h)
        return w

    # ── binding ──────────────────────────────────────────────────────────────
    def bind_node(self, node) -> None:
        """Load the selected node's connection into the form (or clear if None)."""
        self._node = node
        # refresh header icon
        while self._hdr_icon_holder.count():
            item = self._hdr_icon_holder.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        if node is None:
            self._hdr_name.setText("No source selected")
            self._hdr_desc.setText("Click a node on the canvas")
            for inp in self._fields.values():
                inp.clear()
            self._btn_test.setEnabled(False)
            self._btn_apply.setEnabled(False)
            self._btn_load_tables.setEnabled(False)
            return
        db_type = str(getattr(node, "db_type", "") or "").lower()
        letters, key = _DB_GLYPH.get(db_type, ("DB", db_type or "oracle"))
        self._hdr_icon_holder.addWidget(_icon_tile(letters, key, size=30, radius=8))
        cfg = getattr(node, "config", {}) or {}
        self._hdr_name.setText(getattr(node, "conn_name", "") or "(unnamed)")
        self._hdr_desc.setText(f"{db_type.title()} · {cfg.get('host') or 'not configured'}")
        self._fields["name"].setText(getattr(node, "conn_name", "") or "")
        self._fields["host"].setText(str(cfg.get("host", "")))
        self._fields["port"].setText(str(cfg.get("port", "")))
        self._fields["database"].setText(str(cfg.get("database", "")))
        self._fields["username"].setText(str(cfg.get("username", "")))
        self._fields["password"].setText(str(cfg.get("password", "")))
        self._fields["schema"].setText(str(cfg.get("schema", "")))
        for b in (self._btn_test, self._btn_apply, self._btn_load_tables):
            b.setEnabled(True)
        self._render_tables(getattr(node, "tables", []) or [],
                            set(getattr(node, "selected_tables", []) or []))

    def _current_conn(self) -> dict:
        f = self._fields
        return {
            "name": f["name"].text().strip(),
            "db_type": str(getattr(self._node, "db_type", "") or "").lower(),
            "host": f["host"].text().strip(),
            "port": f["port"].text().strip(),
            "database": f["database"].text().strip(),
            "username": f["username"].text().strip(),
            "password": f["password"].text(),
            "schema": f["schema"].text().strip(),
        }

    # ── actions ──────────────────────────────────────────────────────────────
    def _on_test(self) -> None:
        if self._node is None:
            return
        self.status.emit("● Testing connection…", T.BLUE)
        self._tw = _TestWorker(self._current_conn())
        self._tw.done.connect(self._on_test_done)
        self._tw.start()

    def _on_test_done(self, ok: bool, msg: str) -> None:
        if ok:
            self.status.emit("● Connection OK", T.GREEN)
        else:
            self.status.emit(f"● Test failed: {(msg or 'failed').splitlines()[0][:50]}", T.RED)

    def _on_apply(self) -> None:
        if self._node is None:
            return
        c = self._current_conn()
        cfg = getattr(self._node, "config", None)
        if isinstance(cfg, dict):
            for k in ("host", "port", "database", "username", "password", "schema"):
                cfg[k] = c[k]
        if c["name"]:
            self._node.conn_name = c["name"]
        try:
            self._node.update()      # repaint the node label
        except Exception:
            pass
        try:
            from ui import connection_store
            if c["name"]:
                connection_store.upsert(c)
        except Exception:
            pass
        self._hdr_name.setText(c["name"] or "(unnamed)")
        self._hdr_desc.setText(f"{c['db_type'].title()} · {c['host'] or 'not configured'}")
        self.status.emit(f"● Applied · {c['name'] or self._node.conn_name}", T.GREEN)
        self.applied.emit(self._node)

    def _on_load_tables(self) -> None:
        if self._node is None:
            return
        self.status.emit("● Loading tables…", T.BLUE)
        self._btn_load_tables.setEnabled(False)
        self._tbw = _TablesWorker(self._current_conn())
        self._tbw.done.connect(self._on_tables_loaded)
        self._tbw.start()

    def _on_tables_loaded(self, ok: bool, tables: list, err: str) -> None:
        self._btn_load_tables.setEnabled(True)
        if not ok:
            self.status.emit(f"● Load failed: {(err or 'error').splitlines()[0][:50]}", T.RED)
            return
        if self._node is not None:
            self._node.tables = list(tables)
            self._node.selected_tables = list(tables)
        self._render_tables(tables, set(tables))
        self.status.emit(f"● Loaded {len(tables)} tables", T.GREEN)

    def _render_tables(self, tables: list, selected: set) -> None:
        # clear existing rows
        while self._tables_box.count():
            item = self._tables_box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._table_checks = []
        if not tables:
            hint = QLabel("Select a source node, then Load tables.")
            hint.setStyleSheet(f"color:{T.TEXT_DIM}; font-size:11px; background:transparent;")
            self._tables_box.addWidget(hint)
            return
        for t in tables:
            cb = QCheckBox(str(t))
            cb.setChecked(t in selected)
            cb.setStyleSheet(f"color:{T.TEXT_SEC}; font-size:12px; background:transparent;")
            cb.toggled.connect(self._on_table_toggled)
            self._tables_box.addWidget(cb)
            self._table_checks.append(cb)

    def _on_table_toggled(self, *_args) -> None:
        if self._node is None:
            return
        self._node.selected_tables = [cb.text() for cb in self._table_checks if cb.isChecked()]


# ═══════════════════════════════════════════════════════════════════════════
#  Status bar
# ═══════════════════════════════════════════════════════════════════════════

class _StatusBar(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setFixedHeight(30)
        self.setStyleSheet(f"background:{T.BG_HEADER}; border-top:1px solid {T.LINE};")
        row = QHBoxLayout(self)
        row.setContentsMargins(18, 0, 18, 0)
        row.setSpacing(18)
        self._state = self._item("● Idle", T.GREEN)
        row.addWidget(self._state)
        # Counted from the canvas, not asserted. These were fixed strings
        # ("2 connections active"), which read as the user's own state and
        # were true only by coincidence.
        self._counts = self._item("", T.TEXT_MUTED)
        row.addWidget(self._counts)
        row.addStretch(1)
        from core.version import display_version

        row.addWidget(self._item(display_version(), T.TEXT_MUTED))
        row.addWidget(self._item("● Ready", T.GREEN))

    def set_node_count(self, count: int) -> None:
        """Report what is actually on the canvas."""
        if count:
            self._counts.setText(
                f"{count} connection{'s' if count != 1 else ''} on canvas")
        else:
            self._counts.setText("No connections yet")

    def _item(self, text: str, color: str) -> QLabel:
        lab = QLabel(text)
        lab.setStyleSheet(f"color:{color}; font-size:11px; background:transparent;")
        return lab

    def set_state(self, text: str, color: str) -> None:
        """Update the left status indicator (sub-bar action feedback)."""
        self._state.setText(text)
        self._state.setStyleSheet(f"color:{color}; font-size:11px; background:transparent;")


class _TestWorker(QThread):
    """Background connection test so the UI never blocks on a network call."""
    done = pyqtSignal(bool, str)

    def __init__(self, conn: dict) -> None:
        super().__init__()
        self._conn = conn or {}

    def run(self) -> None:  # noqa: D401
        try:
            from connectors import get_connector
            from connectors.base import ConnectionConfig
            c = self._conn
            cls = get_connector(str(c.get("db_type", "")).lower())
            cfg = ConnectionConfig(
                host=c.get("host", ""),
                port=int(c.get("port") or 0),
                database=c.get("database") or c.get("service") or "",
                username=c.get("username", ""),
                password=c.get("password", ""),
                schema=c.get("schema", ""),
            )
            ok, msg = cls(cfg).test_connection()
            self.done.emit(bool(ok), str(msg))
        except Exception as exc:
            self.done.emit(False, str(exc))


# ═══════════════════════════════════════════════════════════════════════════
#  Assembled view
# ═══════════════════════════════════════════════════════════════════════════

class MigrationBuilder(QWidget):
    """The full Migration Builder shell (top · sub · body · status)."""

    def __init__(self) -> None:
        super().__init__()
        self.setStyleSheet(f"background:{T.BG_DEEP};")
        col = QVBoxLayout(self)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        col.addWidget(_TopBar())
        self._subbar = _SubBar()
        col.addWidget(self._subbar)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        self._sidebar = _Sidebar()
        self._canvas = _Canvas()
        self._inspector = _Inspector()
        self._sidebar.source_clicked.connect(self._add_source_node)
        body.addWidget(self._sidebar)
        body.addWidget(self._canvas, 1)
        body.addWidget(self._inspector)
        body_w = QWidget()
        body_w.setLayout(body)
        col.addWidget(body_w, 1)

        self._status = _StatusBar()
        col.addWidget(self._status)

        # Node selection ↔ inspector binding
        graph = getattr(self._canvas, "graph", None)
        if graph is not None and hasattr(graph, "node_selected"):
            graph.node_selected.connect(self._inspector.bind_node)
        self._inspector.status.connect(self._status.set_state)
        self._refresh_node_count()

        # Sub-bar actions
        self._subbar.save_clicked.connect(self._on_save_draft)
        self._subbar.test_clicked.connect(self._on_test_pipeline)
        self._subbar.start_clicked.connect(self._on_start_migration)

    def _refresh_node_count(self) -> None:
        """Keep the status strip reporting the canvas rather than a constant."""
        graph = getattr(self._canvas, "graph", None)
        try:
            self._status.set_node_count(len(graph.nodes()) if graph else 0)
        except Exception:
            self._status.set_node_count(0)

    def _add_source_node(self, db_type: str) -> None:
        """Sidebar click → drop a new node of that DB type onto the canvas,
        staggered in the visible area (the view is centered on the scene origin).
        """
        graph = getattr(self._canvas, "graph", None)
        if graph is None or not hasattr(graph, "add_db_node"):
            return
        self._node_seq = getattr(self, "_node_seq", 0) + 1
        i = self._node_seq
        pos = QPointF(-140 + (i % 3) * 160, -60 + (i // 3) * 140)
        try:
            graph.add_db_node(db_type, f"{db_type}_{i}", None, pos)
        except Exception:
            pass

    # ── Sub-bar action handlers ─────────────────────────────────────────────
    def _on_save_draft(self) -> None:
        """Persist the canvas (nodes + edges + config + table selection) so it
        restores on next launch. The password is intentionally NOT written to the
        draft (it lives in connection_store / is re-entered)."""
        import json
        import pathlib
        graph = getattr(self._canvas, "graph", None)
        node_list = list(getattr(graph, "_nodes", None) or [])
        index = {id(n): i for i, n in enumerate(node_list)}
        nodes = []
        for n in node_list:
            try:
                cfg = {k: v for k, v in (getattr(n, "config", {}) or {}).items() if k != "password"}
                nodes.append({
                    "db_type": getattr(n, "db_type", ""),
                    "name": getattr(n, "conn_name", "") or "",
                    "x": float(n.pos().x()),
                    "y": float(n.pos().y()),
                    "config": cfg,
                    "tables": list(getattr(n, "tables", []) or []),
                    "selected_tables": list(getattr(n, "selected_tables", []) or []),
                })
            except Exception:
                continue
        edges = []
        for e in (getattr(graph, "_edges", None) or []):
            s, t = getattr(e, "source", None), getattr(e, "target", None)
            if id(s) in index and id(t) in index:
                edges.append({"source": index[id(s)], "target": index[id(t)]})
        try:
            p = pathlib.Path.home() / ".dbmigratepro" / "builder_draft.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"nodes": nodes, "edges": edges}, indent=2), encoding="utf-8")
            self._status.set_state(f"● Draft saved · {len(nodes)} nodes", T.GREEN)
        except Exception as exc:
            self._status.set_state(f"● Save failed: {exc}", T.RED)

    def _on_test_pipeline(self) -> None:
        """Test the source connection in the background (UI stays responsive)."""
        try:
            from ui import connection_store
            conns = connection_store.load_all()
        except Exception:
            conns = []
        if not conns:
            self._status.set_state("● No saved connection to test", T.AMBER)
            return
        self._status.set_state("● Testing connection…", T.BLUE)
        self._test_worker = _TestWorker(conns[0])   # kept on self so it isn't GC'd
        self._test_worker.done.connect(self._on_test_done)
        self._test_worker.start()

    def _on_test_done(self, ok: bool, msg: str) -> None:
        if ok:
            self._status.set_state("● Connection OK", T.GREEN)
        else:
            short = (msg or "failed").splitlines()[0][:60]
            self._status.set_state(f"● Test failed: {short}", T.RED)

    def _on_start_migration(self) -> None:
        """Run a real migration: source→target from the canvas edge, selected
        tables, via the tested MigrationWorker, streaming into the Log tab."""
        graph = getattr(self._canvas, "graph", None)
        edges = list(getattr(graph, "_edges", None) or [])
        src_node = tgt_node = None
        for e in edges:
            s, t = getattr(e, "source", None), getattr(e, "target", None)
            if s is not None and t is not None:
                src_node, tgt_node = s, t
                break
        if src_node is None or tgt_node is None:
            self._status.set_state("● Connect a source → target node first", T.AMBER)
            return
        src_cfg = getattr(src_node, "config", {}) or {}
        tgt_cfg = getattr(tgt_node, "config", {}) or {}
        if not src_cfg.get("host") or not tgt_cfg.get("host"):
            self._status.set_state("● Configure source & target connections first (Apply)", T.AMBER)
            self._inspector.bind_node(src_node)
            return
        src_tables = list(getattr(src_node, "selected_tables", None)
                          or getattr(src_node, "tables", None) or [])
        if not src_tables:
            self._status.set_state("● Load & select source tables first (Tables tab)", T.AMBER)
            return

        try:
            from connectors import get_connector
            from core.engine import MigrationConfig
            from ui.main_window import MigrationWorker
        except Exception as exc:
            self._status.set_state(f"● Engine unavailable: {exc}", T.RED)
            return

        def _safe_port(cfg, default):
            try:
                return int(cfg.get("port") or default)
            except (ValueError, TypeError):
                return default

        src_db = str(getattr(src_node, "db_type", "oracle")).lower()
        tgt_db = str(getattr(tgt_node, "db_type", "postgres")).lower()
        src_schema = src_cfg.get("schema", "")
        tgt_schema = tgt_cfg.get("schema", "") or "public"
        tgt_tables = [t.lower() for t in src_tables] if tgt_db == "postgres" else list(src_tables)

        try:
            base_config = MigrationConfig(
                source_connector_cls=get_connector(src_db),
                source_config={
                    "host": src_cfg.get("host", ""), "port": _safe_port(src_cfg, 1521 if src_db == "oracle" else 5432),
                    "database": src_cfg.get("database", ""), "username": src_cfg.get("username", ""),
                    "password": src_cfg.get("password", ""), "schema": src_schema,
                },
                source_schema=src_schema, source_table=src_tables[0],
                target_connector_cls=get_connector(tgt_db),
                target_config={
                    "host": tgt_cfg.get("host", ""), "port": _safe_port(tgt_cfg, 5432),
                    "database": tgt_cfg.get("database", ""), "username": tgt_cfg.get("username", ""),
                    "password": tgt_cfg.get("password", ""), "schema": tgt_schema,
                },
                target_schema=tgt_schema, target_table=tgt_tables[0],
                source_db_type=src_db, target_db_type=tgt_db,
                enable_validation=True,
            )
        except Exception as exc:
            self._status.set_state(f"● Config error: {exc}", T.RED)
            return

        self._mig_worker = MigrationWorker(base_config, src_tables, tgt_tables)
        self._mig_worker.log_line.connect(self._inspector.append_log)
        self._mig_worker.state_changed.connect(
            lambda s: self._status.set_state(
                f"● Migration {s}", T.BLUE if s in ("running", "paused") else T.GREEN))
        self._mig_worker.progress.connect(
            lambda d, t, rps, step: self._status.set_state(f"● {step} · {d}/{t} rows", T.BLUE))
        self._mig_worker.finished.connect(
            lambda m: (self._inspector.append_log(str(m)),
                       self._status.set_state("● Migration finished", T.GREEN)))
        self._inspector._set_tab(3)   # show the Log tab
        self._inspector.append_log(
            f"▶ Starting migration: {len(src_tables)} table(s)  {src_db} → {tgt_db}")
        self._mig_worker.start()
        self._status.set_state(f"● Migration started · {len(src_tables)} tables", T.BLUE)


def main() -> None:
    import sys
    from ui.theme import apply_theme

    app = QApplication(sys.argv)
    apply_theme(app)
    win = MigrationBuilder()
    win.setWindowTitle("DBMigrate Pro — Migration Builder")
    win.resize(1400, 880)
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
