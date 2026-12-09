"""
ObjectBrowserPanel — self-contained object explorer for any saved connection.

Layout
------
  ┌─ CONNECTION ──────────────────────────┐
  │  [saved connection dropdown  ▾]  [↻]  │
  │  [⚡ Connect]                          │
  │  Connected: ORACLE · HR  (22 tables)  │
  ├───────────────────────────────────────┤
  │  [filter box…]              [↻ tree]  │
  │  [✓ Tables]  [✓ Views]  [✕ None]     │
  │  📋 TABLES  (18)                       │
  │    ☑ EMPLOYEES  [2.1M]                │
  │    ☐ DEPARTMENTS  [42]                │
  │  👁 VIEWS  (4)                         │
  │    ☐ V_EMP_DEPT                       │
  │  🔢 SEQUENCES  (6)                    │
  ├───────────────────────────────────────┤
  │  5 object(s) selected                 │
  │  MIGRATION MODE                       │
  │  [⚡ Initial Load  ▾]                  │
  │  hint text                            │
  │  [🚀 Start Migration]                 │
  └───────────────────────────────────────┘

Features
--------
- Dropdown lists ALL saved connections (same store as SAVED tab)
- "↻" next to dropdown refreshes the list without leaving the tab
- "⚡ Connect" button loads objects asynchronously (background thread)
- Row counts fetched in a second background thread, colour-coded by volume
- ✓ Tables / ✓ Views / ✕ None quick-select buttons
- Instant case-insensitive filter; auto-collapses empty categories
- Migration modes: Initial Load | Initial + CDC | CDC Only
- 🚀 Start Migration emits migration_requested(tables, mode)
- CDC status strip (events/sec, lag, current table, Stop button)
"""
from __future__ import annotations

from typing import Optional, TYPE_CHECKING

from PyQt6.QtCore import Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)
from PyQt6.QtGui import QBrush, QColor, QFont

if TYPE_CHECKING:
    from .nodes import DBNode


# ─────────────────────────────────────────────────────────────────────────────
# Background threads
# ─────────────────────────────────────────────────────────────────────────────

class _SchemaLoaderThread(QThread):
    """Lists tables, views and sequences from a connected database."""

    objects_ready = pyqtSignal(dict)
    load_error    = pyqtSignal(str)

    def __init__(self, connector_cls, config: dict, schema: str):
        super().__init__()
        self._cls    = connector_cls
        self._config = config
        self._schema = schema

    def run(self):
        try:
            from connectors.base import ConnectionConfig
            conn = self._cls(ConnectionConfig(**self._config))
            conn.connect()

            result: dict = {"tables": [], "views": [], "sequences": []}

            result["tables"] = conn.list_tables(self._schema)

            try:
                is_oracle = "oracle" in type(conn).__name__.lower()
                if is_oracle:
                    rows = conn.fetchall(
                        "SELECT view_name FROM all_views WHERE owner = :1",
                        (self._schema.upper(),),
                    )
                else:
                    rows = conn.fetchall(
                        "SELECT table_name FROM information_schema.views "
                        "WHERE table_schema = %s ORDER BY table_name",
                        (self._schema,),
                    )
                result["views"] = [r[0] for r in rows]
            except Exception:
                pass

            try:
                is_oracle = "oracle" in type(conn).__name__.lower()
                if is_oracle:
                    rows = conn.fetchall(
                        "SELECT sequence_name FROM all_sequences "
                        "WHERE sequence_owner = :1 ORDER BY sequence_name",
                        (self._schema.upper(),),
                    )
                else:
                    rows = conn.fetchall(
                        "SELECT sequence_name FROM information_schema.sequences "
                        "WHERE sequence_schema = %s ORDER BY sequence_name",
                        (self._schema,),
                    )
                result["sequences"] = [r[0] for r in rows]
            except Exception:
                pass

            conn.disconnect()
            self.objects_ready.emit(result)

        except Exception as exc:
            self.load_error.emit(str(exc))


class _RowCountThread(QThread):
    """Fetches estimated row counts for a table list."""

    counts_ready = pyqtSignal(dict)

    def __init__(self, connector_cls, config: dict, schema: str, tables: list[str]):
        super().__init__()
        self._cls    = connector_cls
        self._config = config
        self._schema = schema
        self._tables = tables

    def run(self):
        try:
            from connectors.base import ConnectionConfig
            conn = self._cls(ConnectionConfig(**self._config))
            conn.connect()
            counts: dict = {}
            for tbl in self._tables:
                try:
                    meta = conn.get_table_meta(self._schema, tbl)
                    counts[tbl] = meta.row_count
                except Exception:
                    counts[tbl] = -1
            conn.disconnect()
            self.counts_ready.emit(counts)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# DB type colour palette (matches SAVED tab)
# ─────────────────────────────────────────────────────────────────────────────

_DB_COLORS = {
    "oracle":    "#c0622d",
    "postgres":  "#336791",
    "mysql":     "#00758f",
    "mssql":     "#cc2222",
    "mongodb":   "#47a248",
    "snowflake": "#29b5e8",
    "bigquery":  "#4285f4",
    "redshift":  "#8c4fff",
}

_DB_ICONS = {
    "oracle":    "ORA",
    "postgres":  "PG",
    "mysql":     "MY",
    "mssql":     "SQL",
    "mongodb":   "MGO",
    "snowflake": "SF",
    "bigquery":  "BQ",
    "redshift":  "RS",
}


# ─────────────────────────────────────────────────────────────────────────────
# Main panel
# ─────────────────────────────────────────────────────────────────────────────

class ObjectBrowserPanel(QWidget):
    """
    Self-contained object browser panel.

    Users pick any saved connection from the dropdown and click Connect — the
    panel loads all DB objects without touching the right-side config panel or
    requiring a canvas node.

    Signals
    -------
    migration_requested(list[str], str)
        Emitted by 🚀 Start Migration.
        tables : list of selected object names
        mode   : "initial" | "initial+cdc" | "cdc" | "stop_cdc"
    """

    migration_requested = pyqtSignal(list, str)

    _PANEL_STYLE = """
        /* ── tree ────────────────────────────────────────────────────── */
        QTreeWidget {
            background: #07090f;
            border: 1px solid #1a2035;
            color: #dce6f8;
            font-size: 12px;
            font-weight: 600;
            border-radius: 4px;
            outline: none;
        }
        QTreeWidget::item {
            padding: 4px 4px;
            border-bottom: 1px solid #0d1018;
        }
        QTreeWidget::item:hover    { background: #121e30; }
        QTreeWidget::item:selected { background: rgba(249, 115, 22,0.14); color: #f97316; }

        /* ── checkboxes — white border, bold cyan tick ────────────────── */
        QTreeWidget::indicator {
            width: 15px;
            height: 15px;
            border-radius: 3px;
            border: 2px solid #4a5c80;
            background: #0a0f1c;
        }
        QTreeWidget::indicator:unchecked:hover {
            border-color: #f97316;
        }
        QTreeWidget::indicator:checked {
            background: #f97316;
            border-color: #f97316;
        }
        QTreeWidget::indicator:indeterminate {
            background: #0050a0;
            border-color: #00aaee;
        }

        /* ── buttons ─────────────────────────────────────────────────── */
        QPushButton {
            background: #121e30;
            border: 1px solid #2c3c58;
            color: #dce6f8;
            font-size: 11px;
            font-weight: 700;
            border-radius: 4px;
            padding: 4px 10px;
        }
        QPushButton:hover   { background: #1a2d48; border-color: #f97316; color: #ffffff; }
        QPushButton:pressed { background: #0d1a2c; }
        QPushButton:disabled{ color: #3a4560; border-color: #1a2035; }

        /* ── combo ───────────────────────────────────────────────────── */
        QComboBox {
            background: #0d1018;
            border: 1px solid #2c3c58;
            color: #dce6f8;
            font-size: 11px;
            font-weight: 600;
            border-radius: 4px;
            padding: 4px 8px;
        }
        QComboBox::drop-down { border: none; width: 20px; }
        QComboBox QAbstractItemView {
            background: #1a2035;
            border: 1px solid #2c3547;
            color: #dce6f8;
            font-size: 11px;
            selection-background-color: rgba(249, 115, 22,0.2);
        }
    """

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setStyleSheet(self._PANEL_STYLE)

        # Active connection state
        self._connector_cls         = None
        self._config:   dict        = {}
        self._schema:   str         = ""
        self._db_type:  str         = ""
        self._conn_name: str        = ""
        self._all_tables: list[str] = []

        # Background threads
        self._loader:     Optional[_SchemaLoaderThread] = None
        self._cnt_loader: Optional[_RowCountThread]     = None

        # Saved connections cache  [{name, db_type, host, ...}, ...]
        self._saved_conns: list[dict] = []

        #: What the last Start carried — tables, views, and the CDC split.
        #: Read by the caller after migration_requested, whose two-argument
        #: signature predates per-table CDC and is left unchanged.
        self.last_selection_plan: dict = {}

        self._build_ui()
        self._refresh_conn_list()   # populate dropdown on startup

    # ─────────────────────────────────────────────────────────────────────────
    # Public API  (called from main_window when a node refreshes its tables)
    # ─────────────────────────────────────────────────────────────────────────

    def load_source(
        self,
        node,
        connector_cls,
        config:  dict,
        schema:  str,
    ) -> None:
        """
        Populate from an already-connected canvas node.
        Called automatically by main_window after a successful table refresh.
        """
        self._connector_cls = connector_cls
        self._config        = dict(config)
        self._schema        = schema
        self._db_type       = getattr(node, "db_type", "")
        self._conn_name     = getattr(node, "conn_name", "")
        self._all_tables    = []

        self._set_status(
            f"Connected via canvas — {self._db_type.upper()}  ·  {schema}",
            color="#f97316",
        )
        self._tree.clear()
        _item = QTreeWidgetItem(self._tree, ["⏳  Loading objects…"])
        _item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self._start_btn.setEnabled(False)
        self._start_loader()

    def get_selected_tables(self) -> list[str]:
        """Return all checked table names — including filter-hidden ones."""
        root = self._cat_root("tables")
        if root is None:
            return []
        return [
            root.child(i).data(0, Qt.ItemDataRole.UserRole)
            for i in range(root.childCount())
            if root.child(i).checkState(0) == Qt.CheckState.Checked
        ]

    @staticmethod
    def _set_cdc_enabled(child, enabled: bool) -> None:
        """Grey the CDC box out until the table itself is selected.

        A table that is not being migrated cannot be captured, and a tickable
        box that silently does nothing is worse than a disabled one.
        """
        flags = child.flags()
        if enabled:
            child.setFlags(flags | Qt.ItemFlag.ItemIsUserCheckable)
            child.setForeground(1, QBrush(QColor("#dce6f8")))
        else:
            child.setCheckState(1, Qt.CheckState.Unchecked)
            child.setForeground(1, QBrush(QColor("#3a4560")))

    def get_cdc_tables(self) -> list[str]:
        """Tables marked for ongoing capture, not just the initial load."""
        root = self._cat_root("tables")
        if root is None:
            return []
        out = []
        for i in range(root.childCount()):
            child = root.child(i)
            if (child.checkState(0) == Qt.CheckState.Checked
                    and child.checkState(1) == Qt.CheckState.Checked):
                out.append(child.data(0, Qt.ItemDataRole.UserRole))
        return out

    def get_full_load_tables(self) -> list[str]:
        """Selected tables that get a one-time copy and no ongoing capture."""
        cdc = set(self.get_cdc_tables())
        return [t for t in self.get_selected_tables() if t not in cdc]

    def get_selection_plan(self) -> dict:
        """What was chosen, in the shape the migration needs.

        Keeping the split explicit means the caller never has to re-derive
        which tables were meant to stream — the question is answered where the
        user answered it.
        """
        return {
            "tables": self.get_selected_tables(),
            "views": self.get_selected_views(),
            "cdc_tables": self.get_cdc_tables(),
            "full_load_tables": self.get_full_load_tables(),
        }

    def get_selected_views(self) -> list[str]:
        """Return all checked view names — including filter-hidden ones."""
        root = self._cat_root("views")
        if root is None:
            return []
        return [
            root.child(i).data(0, Qt.ItemDataRole.UserRole)
            for i in range(root.childCount())
            if root.child(i).checkState(0) == Qt.CheckState.Checked
        ]

    def update_cdc_status(
        self,
        events_per_sec: float,
        lag_ms:         int,
        current_table:  str,
    ) -> None:
        self._cdc_strip.setVisible(True)
        self._cdc_events_lbl.setText(f"{events_per_sec:.0f} ev/s")
        self._cdc_lag_lbl.setText(f"Lag: {lag_ms} ms" if lag_ms >= 0 else "Lag: —")
        self._cdc_tbl_lbl.setText(current_table or "Listening…")

    def hide_cdc_status(self) -> None:
        self._cdc_strip.setVisible(False)

    # ─────────────────────────────────────────────────────────────────────────
    # UI construction
    # ─────────────────────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)

        # ── Section: CONNECTION ───────────────────────────────────────────
        conn_hdr = QLabel("CONNECTION")
        conn_hdr.setStyleSheet(
            "color:#8ea4cc; font-size:11px; font-weight:700; letter-spacing:0.08em;"
        )
        lay.addWidget(conn_hdr)

        # Saved-connection picker row
        picker_row = QHBoxLayout()
        picker_row.setSpacing(3)

        self._conn_combo = QComboBox()
        self._conn_combo.setFixedHeight(26)
        self._conn_combo.setToolTip("Pick a saved connection to browse")
        self._conn_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        picker_row.addWidget(self._conn_combo)

        reload_conns_btn = QPushButton("↻")
        reload_conns_btn.setFixedSize(24, 26)
        reload_conns_btn.setToolTip("Reload saved connections list")
        reload_conns_btn.setStyleSheet(
            "QPushButton { background:#121620; border:1px solid #232a38; "
            "color:#6b7591; font-size:11px; border-radius:4px; }"
            "QPushButton:hover { color:#dce3f0; border-color:#8e9ab5; }"
        )
        reload_conns_btn.clicked.connect(self._refresh_conn_list)
        picker_row.addWidget(reload_conns_btn)
        lay.addLayout(picker_row)

        # Connect button
        self._connect_btn = QPushButton("⚡  Connect")
        self._connect_btn.setFixedHeight(26)
        self._connect_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid rgba(249, 115, 22,0.55); "
            "color:#f97316; font-size:12px; font-weight:700; border-radius:5px; }"
            "QPushButton:hover { background:#0f2c52; border-color:#f97316; color:#ffffff; }"
            "QPushButton:disabled { background:#0d1018; color:#2c3547; border-color:#1a2035; }"
        )
        self._connect_btn.clicked.connect(self._on_connect_clicked)
        lay.addWidget(self._connect_btn)

        # Status label (shows connected info)
        self._status_lbl = QLabel("Select a connection above")
        self._status_lbl.setStyleSheet("color:#7080a0; font-size:11px;")
        self._status_lbl.setWordWrap(True)
        lay.addWidget(self._status_lbl)

        # ── Divider ───────────────────────────────────────────────────────
        lay.addWidget(self._divider())

        # ── Section: OBJECTS ──────────────────────────────────────────────
        obj_hdr = QLabel("OBJECTS")
        obj_hdr.setStyleSheet(
            "color:#8ea4cc; font-size:11px; font-weight:700; letter-spacing:0.08em;"
        )
        lay.addWidget(obj_hdr)

        # Filter row
        filter_row = QHBoxLayout()
        filter_row.setSpacing(3)

        self._filter = QLineEdit()
        self._filter.setPlaceholderText("Filter objects…")
        self._filter.setFixedHeight(22)
        self._filter.setStyleSheet(
            "QLineEdit { background:#07090f; border:1px solid #2a3550; "
            "color:#dce6f8; font-size:12px; font-weight:600; border-radius:4px; padding:3px 6px; }"
            "QLineEdit:focus { border-color: #f97316; }"
        )
        self._filter.textChanged.connect(self._apply_filter)
        filter_row.addWidget(self._filter)

        tree_refresh_btn = QPushButton("↻")
        tree_refresh_btn.setFixedSize(24, 22)
        tree_refresh_btn.setToolTip("Re-scan objects from database")
        tree_refresh_btn.setStyleSheet(
            "QPushButton { background:#121620; border:1px solid #232a38; "
            "color:#6b7591; font-size:11px; border-radius:4px; }"
            "QPushButton:hover { color:#dce3f0; }"
        )
        tree_refresh_btn.clicked.connect(self._reload_tree)
        filter_row.addWidget(tree_refresh_btn)
        lay.addLayout(filter_row)

        # Quick-select row
        qs_row = QHBoxLayout()
        qs_row.setSpacing(3)
        qs_row.addWidget(self._qs_btn(
            "✓ All", "#6ebc7a", "#0d1f16", "rgba(110,188,122,0.3)",
            self._check_all))
        qs_row.addWidget(self._qs_btn(
            "✓ Tables", "#f97316", "#0d1f3a", "rgba(249, 115, 22,0.3)",
            lambda: self._check_cat("tables", True)))
        qs_row.addWidget(self._qs_btn(
            "✓ Views", "#9d6fff", "#120f30", "rgba(157,111,255,0.3)",
            lambda: self._check_cat("views", True)))
        qs_row.addWidget(self._qs_btn(
            "✕ None", "#f85149", "#200808", "rgba(248,81,73,0.3)",
            self._clear_all))
        lay.addLayout(qs_row)

        # CDC quick-select. Separate row because it answers a different
        # question from "which objects" — it is "which of them keep streaming".
        cdc_row = QHBoxLayout()
        cdc_row.setSpacing(3)
        cdc_lbl = QLabel("CDC:")
        cdc_lbl.setStyleSheet("color:#6b7591; font-size:11px; font-weight:700;")
        cdc_row.addWidget(cdc_lbl)
        cdc_row.addWidget(self._qs_btn(
            "⚡ All selected", "#00c2b2", "#06201e", "rgba(0,194,178,0.3)",
            lambda: self._set_cdc_all(True)))
        cdc_row.addWidget(self._qs_btn(
            "✕ None", "#6b7591", "#12161f", "rgba(107,117,145,0.3)",
            lambda: self._set_cdc_all(False)))
        cdc_hint = QLabel("tables only · unticked = one-time full load")
        cdc_hint.setStyleSheet("color:#4a5570; font-size:10px;")
        cdc_row.addWidget(cdc_hint)
        cdc_row.addStretch(1)
        lay.addLayout(cdc_row)

        # Object tree
        self._tree = QTreeWidget()
        # Two columns: the object (with its migrate checkbox) and a per-table
        # CDC checkbox. CDC is a property of each table, not of the run — some
        # tables want continuous capture and others only a one-time load — so
        # it is chosen here, beside the table, rather than retyped into a
        # separate panel afterwards.
        self._tree.setColumnCount(2)
        self._tree.setHeaderLabels(["Object", "CDC"])
        self._tree.setHeaderHidden(False)
        _hdr = self._tree.header()
        _hdr.setStretchLastSection(False)
        # The object name takes whatever width is going; the CDC box needs a
        # fixed, narrow column. Without the explicit Stretch the name column
        # keeps its default width and table names render as "A…", "C…".
        _hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        _hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self._tree.setColumnWidth(1, 46)
        self._tree.setRootIsDecorated(True)
        self._tree.setUniformRowHeights(True)
        self._tree.setAnimated(True)
        self._tree.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._tree.itemChanged.connect(self._on_item_changed)
        lay.addWidget(self._tree, 1)

        # Selection count
        self._sel_count = QLabel("0 objects selected")
        self._sel_count.setStyleSheet("color:#6b7591; font-size:11px;")
        lay.addWidget(self._sel_count)

        # ── Divider ───────────────────────────────────────────────────────
        lay.addWidget(self._divider())

        # ── Section: MIGRATION ────────────────────────────────────────────
        mig_hdr = QLabel("MIGRATION MODE")
        mig_hdr.setStyleSheet(
            "color:#8ea4cc; font-size:11px; font-weight:700; letter-spacing:0.06em;"
        )
        lay.addWidget(mig_hdr)

        self._mode_combo = QComboBox()
        self._mode_combo.addItems([
            "⚡  Initial Load  (full copy)",
            "⚡ + 🔁  Initial Load + CDC",
            "📡  CDC Only  (live sync)",
        ])
        self._mode_combo.setFixedHeight(26)
        self._mode_combo.currentIndexChanged.connect(self._update_perf_hint)
        lay.addWidget(self._mode_combo)

        self._perf_hint = QLabel("")
        self._perf_hint.setStyleSheet("color:#3a9d5e; font-size:11px;")
        self._perf_hint.setWordWrap(True)
        lay.addWidget(self._perf_hint)

        self._start_btn = QPushButton("🚀  Start Migration")
        self._start_btn.setObjectName("flash_btn")
        self._start_btn.setFixedHeight(30)
        self._start_btn.setEnabled(False)
        self._start_btn.setStyleSheet(
            "QPushButton#flash_btn {"
            "  background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "    stop:0 #f97316, stop:1 #008fb3);"
            "  color:#080b11; font-weight:bold; border:none;"
            "  border-radius:6px; font-size:11px;"
            "}"
            "QPushButton#flash_btn:disabled {"
            "  background:#1a2035; color:#3a4560; border:1px solid #232a38;"
            "}"
            "QPushButton#flash_btn:hover { background:#f97316; }"
        )
        self._start_btn.clicked.connect(self._on_start_clicked)
        lay.addWidget(self._start_btn)

        # CDC status strip
        self._cdc_strip = self._build_cdc_strip()
        self._cdc_strip.setVisible(False)
        lay.addWidget(self._cdc_strip)

    # ─────────────────────────────────────────────────────────────────────────
    # Connection picker logic
    # ─────────────────────────────────────────────────────────────────────────

    def _refresh_conn_list(self) -> None:
        """Reload saved connections from disk and repopulate the combo."""
        try:
            from ui.connection_store import load_all
            self._saved_conns = load_all()
        except Exception:
            self._saved_conns = []

        self._conn_combo.blockSignals(True)
        self._conn_combo.clear()

        if not self._saved_conns:
            self._conn_combo.addItem("— no saved connections —")
            self._conn_combo.setEnabled(False)
            self._connect_btn.setEnabled(False)
        else:
            self._conn_combo.setEnabled(True)
            self._connect_btn.setEnabled(True)
            for c in self._saved_conns:
                db   = c.get("db_type", "db")
                name = c.get("name", "unnamed")
                host = c.get("host", "")
                icon = _DB_ICONS.get(db, "DB")
                self._conn_combo.addItem(f"[{icon}]  {name}  —  {host}")

        self._conn_combo.blockSignals(False)

    def _on_connect_clicked(self) -> None:
        """Build connector from selected saved connection and load objects."""
        idx = self._conn_combo.currentIndex()
        if idx < 0 or idx >= len(self._saved_conns):
            return

        conn_dict = self._saved_conns[idx]
        db_type   = conn_dict.get("db_type", "").lower()

        # Build connector class
        connector_cls = self._resolve_connector_cls(db_type)
        if connector_cls is None:
            self._set_status(
                f"⚠ No driver available for '{db_type}'", color="#f85149"
            )
            return

        # Resolve schema
        schema = (conn_dict.get("schema") or "").strip()
        if not schema:
            schema = {
                "postgres":  "public",
                "mysql":     conn_dict.get("database", ""),
                "mssql":     "dbo",
                "oracle":    conn_dict.get("username", "").upper(),
            }.get(db_type, conn_dict.get("database", ""))

        try:
            port = int(conn_dict.get("port") or self._default_port(db_type))
        except (ValueError, TypeError):
            port = self._default_port(db_type)

        config = {
            "host":     conn_dict.get("host", ""),
            "port":     port,
            "database": conn_dict.get("database", ""),
            "username": conn_dict.get("username", ""),
            "password": conn_dict.get("password", ""),
        }

        # Store state and start loading
        self._connector_cls = connector_cls
        self._config        = config
        self._schema        = schema
        self._db_type       = db_type
        self._conn_name     = conn_dict.get("name", "")
        self._all_tables    = []

        color = _DB_COLORS.get(db_type, "#334466")
        self._set_status(
            f"⏳ Connecting to {self._conn_name}…", color=color
        )
        self._connect_btn.setEnabled(False)
        self._connect_btn.setText("⏳  Connecting…")

        self._tree.clear()
        _item = QTreeWidgetItem(self._tree, ["⏳  Loading objects…"])
        _item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self._start_btn.setEnabled(False)
        self._start_loader()

    def _on_load_done(self) -> None:
        """Re-enable connect button after loading finishes (success or error)."""
        self._connect_btn.setEnabled(True)
        self._connect_btn.setText("⚡  Connect")

    # ─────────────────────────────────────────────────────────────────────────
    # Background loading
    # ─────────────────────────────────────────────────────────────────────────

    def _start_loader(self) -> None:
        if self._loader and self._loader.isRunning():
            self._loader.terminate()
            self._loader.wait()
        self._loader = _SchemaLoaderThread(
            self._connector_cls, self._config, self._schema
        )
        self._loader.objects_ready.connect(self._on_objects_ready)
        self._loader.load_error.connect(self._on_load_error)
        self._loader.start()

    def _reload_tree(self) -> None:
        """Re-scan objects from the currently connected DB."""
        if not self._connector_cls:
            return
        self._tree.clear()
        _item = QTreeWidgetItem(self._tree, ["⏳  Refreshing…"])
        _item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self._start_loader()

    @pyqtSlot(dict)
    def _on_objects_ready(self, objects: dict) -> None:
        self._all_tables = objects.get("tables", [])
        self._on_load_done()

        self._tree.blockSignals(True)
        self._tree.clear()

        bold_font = QFont()
        bold_font.setWeight(QFont.Weight.Bold)

        categories = [
            ("tables",    "📋  TABLES",    objects.get("tables",    []), True),
            ("views",     "👁  VIEWS",     objects.get("views",     []), False),
            ("sequences", "🔢  SEQUENCES", objects.get("sequences", []), False),
        ]

        for cat_key, cat_label, items, auto_expand in categories:
            if not items:
                continue
            root = QTreeWidgetItem(self._tree)
            root.setText(0, f"{cat_label}  ({len(items)})")
            root.setData(0, Qt.ItemDataRole.UserRole, f"__cat_{cat_key}")
            root.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsUserCheckable   # makes header checkbox clickable
                | Qt.ItemFlag.ItemIsAutoTristate    # ticks/unticks all children on click
            )
            root.setCheckState(0, Qt.CheckState.Unchecked)
            root.setFont(0, bold_font)
            root.setForeground(0, QBrush(QColor("#8ea8d8")))
            root.setExpanded(auto_expand)

            for name in items:
                child = QTreeWidgetItem(root)
                child.setText(0, name)
                child.setData(0, Qt.ItemDataRole.UserRole, name)
                child.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsUserCheckable
                    | Qt.ItemFlag.ItemIsSelectable
                )
                child.setCheckState(0, Qt.CheckState.Unchecked)
                child.setForeground(0, QBrush(QColor("#dce6f8")))

                # Only tables can be captured. Offering the box on a view or a
                # sequence would promise something CDC cannot deliver.
                if cat_key == "tables":
                    child.setCheckState(1, Qt.CheckState.Unchecked)
                    child.setToolTip(
                        1, "Capture ongoing changes to this table after the "
                           "initial load. Leave unticked for a one-time copy.")
                    self._set_cdc_enabled(child, False)

        self._tree.blockSignals(False)
        self._update_sel_count()
        self._start_btn.setEnabled(True)

        color = _DB_COLORS.get(self._db_type, "#334466")
        n_tables = len(objects.get("tables", []))
        n_views  = len(objects.get("views", []))
        n_seqs   = len(objects.get("sequences", []))
        parts = []
        if n_tables: parts.append(f"{n_tables} tables")
        if n_views:  parts.append(f"{n_views} views")
        if n_seqs:   parts.append(f"{n_seqs} sequences")
        summary = ",  ".join(parts) or "0 objects"
        self._set_status(
            f"✔  {self._db_type.upper()}  ·  {self._schema}  —  {summary}",
            color=color,
        )

        if self._all_tables:
            self._start_count_loader()

    @pyqtSlot(str)
    def _on_load_error(self, err: str) -> None:
        self._on_load_done()
        self._tree.clear()
        item = QTreeWidgetItem(self._tree, [f"⚠  {err}"])
        item.setForeground(0, QBrush(QColor("#f85149")))
        item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        self._set_status(f"⚠  {err[:80]}", color="#f85149")

    def _start_count_loader(self) -> None:
        if not self._connector_cls:
            return
        if self._cnt_loader and self._cnt_loader.isRunning():
            return
        self._cnt_loader = _RowCountThread(
            self._connector_cls, self._config,
            self._schema, self._all_tables[:300]
        )
        self._cnt_loader.counts_ready.connect(self._on_counts_ready)
        self._cnt_loader.start()

    @pyqtSlot(dict)
    def _on_counts_ready(self, counts: dict) -> None:
        root = self._cat_root("tables")
        if root is None:
            return
        self._tree.blockSignals(True)
        for i in range(root.childCount()):
            child = root.child(i)
            name  = child.data(0, Qt.ItemDataRole.UserRole)
            cnt   = counts.get(name, -1)
            if cnt >= 0:
                child.setText(0, f"{name}  {self._fmt_count(cnt)}")
                if cnt >= 1_000_000_000:
                    child.setForeground(0, QBrush(QColor("#ff6b35")))
                elif cnt >= 100_000_000:
                    child.setForeground(0, QBrush(QColor("#ffa500")))
                elif cnt >= 10_000_000:
                    child.setForeground(0, QBrush(QColor("#e3c07a")))
                else:
                    child.setForeground(0, QBrush(QColor("#dce6f8")))
        self._tree.blockSignals(False)
        self._update_perf_hint()

    # ─────────────────────────────────────────────────────────────────────────
    # Tree helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _cat_root(self, cat_key: str) -> Optional[QTreeWidgetItem]:
        key = f"__cat_{cat_key}"
        for i in range(self._tree.topLevelItemCount()):
            item = self._tree.topLevelItem(i)
            if item.data(0, Qt.ItemDataRole.UserRole) == key:
                return item
        return None

    def _check_all(self) -> None:
        """Check every item across all categories (regardless of active filter)."""
        self._tree.blockSignals(True)
        for i in range(self._tree.topLevelItemCount()):
            root = self._tree.topLevelItem(i)
            cat_data = root.data(0, Qt.ItemDataRole.UserRole) or ""
            # Only check tables and views — sequences have no row data to migrate
            if cat_data in ("__cat_tables", "__cat_views"):
                for j in range(root.childCount()):
                    child = root.child(j)
                    child.setCheckState(0, Qt.CheckState.Checked)
                    if cat_data == "__cat_tables":
                        self._set_cdc_enabled(child, True)
                root.setCheckState(0, Qt.CheckState.Checked)
        self._tree.blockSignals(False)
        self._update_sel_count()

    def _set_cdc_all(self, checked: bool) -> None:
        """Tick or clear CDC on every table that is selected for migration."""
        root = self._cat_root("tables")
        if root is None:
            return
        self._tree.blockSignals(True)
        for i in range(root.childCount()):
            child = root.child(i)
            if child.checkState(0) == Qt.CheckState.Checked:
                child.setCheckState(
                    1, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        self._tree.blockSignals(False)
        self._update_sel_count()

    def _check_cat(self, cat_key: str, checked: bool) -> None:
        """Check / uncheck all children of a category — including filter-hidden ones."""
        root = self._cat_root(cat_key)
        if root is None:
            return
        cs = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._tree.blockSignals(True)
        for i in range(root.childCount()):
            root.child(i).setCheckState(0, cs)   # includes hidden items
        root.setCheckState(0, cs)
        self._tree.blockSignals(False)
        self._update_sel_count()

    def _clear_all(self) -> None:
        self._tree.blockSignals(True)
        for i in range(self._tree.topLevelItemCount()):
            root = self._tree.topLevelItem(i)
            root.setCheckState(0, Qt.CheckState.Unchecked)
            for j in range(root.childCount()):
                root.child(j).setCheckState(0, Qt.CheckState.Unchecked)
        self._tree.blockSignals(False)
        self._update_sel_count()

    def _apply_filter(self, text: str) -> None:
        text = text.strip().lower()
        for i in range(self._tree.topLevelItemCount()):
            root     = self._tree.topLevelItem(i)
            cat_data = root.data(0, Qt.ItemDataRole.UserRole) or ""
            cat_name = cat_data.replace("__cat_", "").upper()
            visible = 0
            total   = root.childCount()
            for j in range(total):
                child = root.child(j)
                name  = (child.data(0, Qt.ItemDataRole.UserRole) or "").lower()
                show  = (not text) or (text in name)
                child.setHidden(not show)
                if show:
                    visible += 1
            root.setText(
                0,
                f"  {cat_name}  ({visible}/{total})"
                if text else f"  {cat_name}  ({total})"
            )
            root.setHidden(visible == 0 and bool(text))

    def _on_item_changed(self, item, _col) -> None:
        # When a category header is clicked Qt auto-propagates to children via
        # ItemIsAutoTristate — we must propagate manually here too because the
        # automatic propagation fires itemChanged only for the parent, not children.
        cat_data = item.data(0, Qt.ItemDataRole.UserRole) or ""
        if cat_data.startswith("__cat_"):
            cs = item.checkState(0)
            # A PartiallyChecked header is a *consequence* of its children —
            # ItemIsAutoTristate sets it whenever a subset is ticked — never a
            # user click, which always yields a definite state. Treating it as
            # a click and resolving it to Checked pushed the selection back
            # down to every child, so ticking one table silently selected them
            # all and the migration ran against objects nobody chose.
            if cs == Qt.CheckState.PartiallyChecked:
                self._update_sel_count()
                return
            self._tree.blockSignals(True)
            for i in range(item.childCount()):
                child = item.child(i)
                child.setCheckState(0, cs)
                if cat_data == "__cat_tables":
                    self._set_cdc_enabled(child, cs == Qt.CheckState.Checked)
            self._tree.blockSignals(False)
        elif item.parent() is not None:
            # A table row: its CDC box follows whether the table is selected.
            parent_key = item.parent().data(0, Qt.ItemDataRole.UserRole) or ""
            if parent_key == "__cat_tables":
                self._tree.blockSignals(True)
                self._set_cdc_enabled(
                    item, item.checkState(0) == Qt.CheckState.Checked)
                self._tree.blockSignals(False)
        self._update_sel_count()

    def _update_sel_count(self) -> None:
        n = len(self.get_selected_tables()) + len(self.get_selected_views())
        n_cdc = len(self.get_cdc_tables())
        if n > 0:
            # Name the split, so the choice is visible without re-reading the
            # tree — "12 selected" hides whether anything will stream.
            suffix = (f"  ·  {n_cdc} with CDC, {n - n_cdc} full load only"
                      if n_cdc else "  ·  full load only")
            self._sel_count.setText(f"{n} object(s) selected{suffix}")
            self._sel_count.setStyleSheet("color:#f97316; font-size:11px;")
        else:
            self._sel_count.setText("0 objects selected")
            self._sel_count.setStyleSheet("color:#6b7591; font-size:11px;")
        self._start_btn.setEnabled(n > 0 and bool(self._connector_cls))
        self._update_perf_hint()

    def _update_perf_hint(self, *_) -> None:
        n_tbls  = len(self.get_selected_tables())
        n_total = n_tbls + len(self.get_selected_views())
        if n_total == 0:
            self._perf_hint.setText("")
            return

        mode_idx   = self._mode_combo.currentIndex()
        total_rows = 0
        root = self._cat_root("tables")
        if root:
            for i in range(root.childCount()):
                child = root.child(i)
                if child.checkState(0) == Qt.CheckState.Checked:
                    total_rows += self._parse_count_from_label(child.text(0))

        if total_rows >= 1_000_000_000:
            size_hint  = f"~{total_rows/1e9:.1f}B rows → 256 workers"
            hint_color = "#ffa500"
        elif total_rows >= 100_000_000:
            size_hint  = f"~{total_rows/1e6:.0f}M rows → 128 workers"
            hint_color = "#e3c07a"
        elif total_rows > 0:
            size_hint  = f"~{total_rows:,} rows"
            hint_color = "#3a9d5e"
        else:
            size_hint  = f"{n_total} object(s)"
            hint_color = "#3a9d5e"

        hints = {
            0: f"⚡ Flash copy — {size_hint}",
            1: f"⚡ Copy + 🔁 CDC — {size_hint}",
            2: f"📡 CDC live sync — {n_total} table(s)",
        }
        self._perf_hint.setText(hints.get(mode_idx, ""))
        self._perf_hint.setStyleSheet(f"color:{hint_color}; font-size:11px;")

    def _on_start_clicked(self) -> None:
        tables  = self.get_selected_tables()
        views   = self.get_selected_views()
        all_obj = tables + views
        if not all_obj:
            return
        mode_map = {0: "initial", 1: "initial+cdc", 2: "cdc"}
        mode = mode_map.get(self._mode_combo.currentIndex(), "initial")

        # Per-table ticks win over the dropdown. If any table was marked for
        # capture, the run has a CDC phase whatever the mode says; if none
        # were, a mode asking for CDC has nothing to capture and would
        # otherwise start a stream over an empty table set.
        cdc_tables = self.get_cdc_tables()
        if cdc_tables and mode == "initial":
            mode = "initial+cdc"
        elif not cdc_tables and mode in ("initial+cdc", "cdc"):
            mode = "initial"

        # Carried alongside the signal rather than squeezed into it, so the
        # existing two-argument contract keeps working for every caller.
        self.last_selection_plan = self.get_selection_plan()
        self.migration_requested.emit(all_obj, mode)

    # ─────────────────────────────────────────────────────────────────────────
    # CDC strip
    # ─────────────────────────────────────────────────────────────────────────

    def _build_cdc_strip(self) -> QWidget:
        strip = QWidget()
        strip.setStyleSheet(
            "background:#061a0f; border:1px solid rgba(45,255,159,0.25);"
            "border-radius:4px;"
        )
        lay = QVBoxLayout(strip)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(2)

        title = QLabel("● CDC  ACTIVE")
        title.setStyleSheet(
            "color:#2dff9f; font-size:11px; font-weight:700; letter-spacing:0.1em;"
        )
        lay.addWidget(title)

        stats = QHBoxLayout()
        self._cdc_events_lbl = QLabel("— ev/s")
        self._cdc_events_lbl.setStyleSheet("color:#b8c2d8; font-size:11px;")
        stats.addWidget(self._cdc_events_lbl)

        self._cdc_lag_lbl = QLabel("Lag: —")
        self._cdc_lag_lbl.setStyleSheet("color:#8e9ab5; font-size:11px;")
        stats.addWidget(self._cdc_lag_lbl)
        lay.addLayout(stats)

        self._cdc_tbl_lbl = QLabel("Listening…")
        self._cdc_tbl_lbl.setStyleSheet("color:#3a4560; font-size:11px;")
        lay.addWidget(self._cdc_tbl_lbl)

        stop_btn = QPushButton("⏹ Stop CDC")
        stop_btn.setFixedHeight(20)
        stop_btn.setStyleSheet(
            "QPushButton { background:#0a1a0f; border:1px solid rgba(45,255,159,0.35);"
            "color:#2dff9f; font-size:11px; border-radius:3px; }"
            "QPushButton:hover { background:#112616; }"
        )
        stop_btn.clicked.connect(
            lambda: self.migration_requested.emit([], "stop_cdc")
        )
        lay.addWidget(stop_btn)
        return strip

    # ─────────────────────────────────────────────────────────────────────────
    # Utility helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _set_status(self, text: str, *, color: str = "#6b7591") -> None:
        self._status_lbl.setText(text)
        self._status_lbl.setStyleSheet(f"color:{color}; font-size:11px;")

    @staticmethod
    def _divider() -> QFrame:
        d = QFrame()
        d.setFrameShape(QFrame.Shape.HLine)
        d.setStyleSheet("color:#1a2035;")
        return d

    @staticmethod
    def _qs_btn(label, fg, bg, border, slot) -> QPushButton:
        b = QPushButton(label)
        b.setFixedHeight(24)
        b.setStyleSheet(
            f"QPushButton {{ background:{bg}; border:1px solid {border}; "
            f"color:{fg}; font-size:11px; font-weight:700; border-radius:4px; }}"
            f"QPushButton:hover {{ background:{bg}; border-color:{fg}; "
            f"color:#ffffff; }}"
        )
        b.clicked.connect(slot)
        return b

    @staticmethod
    def _resolve_connector_cls(db_type: str):
        try:
            dt = db_type.lower()
            if dt == "oracle":
                from connectors.oracle import OracleConnector
                return OracleConnector
            elif dt == "postgres":
                from connectors.postgres import PostgresConnector
                return PostgresConnector
            elif dt in ("mysql", "mariadb"):
                from connectors.mysql import MySQLConnector
                return MySQLConnector
            elif dt == "mssql":
                from connectors.mssql import MSSQLConnector
                return MSSQLConnector
            elif dt == "mongodb":
                from connectors.mongodb import MongoDBConnector
                return MongoDBConnector
            elif dt == "snowflake":
                from connectors.snowflake_conn import SnowflakeConnector
                return SnowflakeConnector
            elif dt == "bigquery":
                from connectors.bigquery_conn import BigQueryConnector
                return BigQueryConnector
        except (ImportError, Exception):
            pass
        return None

    @staticmethod
    def _default_port(db_type: str) -> int:
        return {
            "oracle": 1521, "postgres": 5432,
            "mysql": 3306,  "mariadb": 3306,
            "mssql": 1433,  "mongodb": 27017,
        }.get(db_type.lower(), 5432)

    @staticmethod
    def _fmt_count(n: int) -> str:
        if n >= 1_000_000_000: return f"[{n/1e9:.1f}B]"
        if n >= 1_000_000:     return f"[{n/1e6:.1f}M]"
        if n >= 1_000:         return f"[{n/1e3:.0f}K]"
        return f"[{n}]"

    @staticmethod
    def _parse_count_from_label(label: str) -> int:
        import re
        m = re.search(r"\[([\d.]+)([BbMmKk]?)\]", label)
        if not m:
            return 0
        val    = float(m.group(1))
        suffix = m.group(2).upper()
        return int(val * {"B": 1_000_000_000, "M": 1_000_000, "K": 1_000}.get(suffix, 1))
