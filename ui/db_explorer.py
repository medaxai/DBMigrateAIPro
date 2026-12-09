"""
DB Explorer — Open-book drag-and-drop object migrator.

┌──────────────────────────────┬──────────────────────────────┐
│       SOURCE DATABASE        ║       TARGET DATABASE        │
│  Connection ▾  [● Connect]   ║  Connection ▾  [● Connect]  │
│  ─────────────────────────   ║  ┌────────────────────────┐  │
│  ▸ PUBLIC                    ║  │  Drop objects here ↓   │  │
│      ▦ Tables (42)           ║  │                        │  │
│          EMPLOYEES  ::::     ║  │  ▦ PUBLIC.EMPLOYEES  ↻ │  │
│          DEPARTMENTS :::     ║  │  ◫ PUBLIC.EMP_VIEW   ✓ │  │
│      ◫ Views  (5)            ║  │  ⟳ PUBLIC.EMP_SEQ    ! │  │
│      ⟳ Sequences (3)        ║  └────────────────────────┘  │
│      ƒ Functions (8)         ║  [ ▶ Migrate ]  [ ✕ Clear ] │
└──────────────────────────────┴──────────────────────────────┘

Drag any leaf node from the left tree onto the right drop zone.
Click ▶ Migrate to push: metadata (DDL) first, then data.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field

from PyQt6.QtCore import (
    QMimeData, QPoint, Qt, QThread, pyqtSignal, QSize,
)
from PyQt6.QtGui import (
    QColor, QDrag, QFont, QPainter, QPen, QBrush,
)
from PyQt6.QtWidgets import (
    QAbstractItemView, QComboBox, QFrame, QHBoxLayout,
    QLabel, QProgressBar, QPushButton, QScrollArea,
    QSizePolicy, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
    QWidget, QMessageBox, QSpacerItem,
)

from ui.connection_store import load_all as _load_conns, to_node_config


# ── MIME drag type ─────────────────────────────────────────────────────────────
_MIME = "application/x-migret-dbobject"


# ── Helper: build a ConnectionConfig + connector from a cfg dict ───────────────
def _norm_cfg(cfg_dict: dict, db_type: str) -> dict:
    """
    Return a copy of cfg_dict with port converted to int.
    Suitable for  MigrationConfig(source_config=_norm_cfg(...))
    because the engine does  ConnectionConfig(**source_config).
    """
    _DEFAULT_PORTS = {
        "oracle": 1521, "postgres": 5432, "mysql": 3306,
        "mssql": 1433, "sybase": 5000, "mongodb": 27017,
    }
    default_port = _DEFAULT_PORTS.get(db_type.lower(), 5432)
    try:
        port = int(cfg_dict.get("port") or default_port)
    except (ValueError, TypeError):
        port = default_port
    return {
        "host":     cfg_dict.get("host", ""),
        "port":     port,
        "database": cfg_dict.get("database", ""),
        "username": cfg_dict.get("username", ""),
        "password": cfg_dict.get("password", ""),
        "schema":   cfg_dict.get("schema", ""),
    }


def _make_connector(cfg_dict: dict, db_type: str):
    """
    Return an (unconnected) connector instance built from a plain cfg dict.
    Handles the dict → ConnectionConfig conversion internally.
    """
    from connectors.base import ConnectionConfig
    from connectors import get_connector
    normed = _norm_cfg(cfg_dict, db_type)
    cc = ConnectionConfig(**normed)
    return get_connector(db_type)(cc)

# ── Object visual config ────────────────────────────────────────────────────────
_OBJ_ICON  = {"table": "▦", "view": "◫", "sequence": "⟳",
               "function": "ƒ", "procedure": "⚙", "trigger": "⚡"}
_OBJ_COLOR = {"table": "#f97316", "view": "#9d6fff", "sequence": "#f5a623",
               "function": "#2dba6e", "procedure": "#2dba6e", "trigger": "#e05c6a"}
_CAT_LABEL = {"table": "Tables", "view": "Views", "sequence": "Sequences",
               "function": "Functions", "procedure": "Procedures", "trigger": "Triggers"}

# ── Status colours ──────────────────────────────────────────────────────────────
_ST_COLOR = {
    "PENDING":  "#3a4560",
    "METADATA": "#f5a623",
    "DATA":     "#f97316",
    "DONE":     "#2dba6e",
    "FAILED":   "#e05c6a",
    "SKIPPED":  "#5a6480",
}
_ST_ICON = {
    "PENDING":  "○",
    "METADATA": "◎",
    "DATA":     "◉",
    "DONE":     "✓",
    "FAILED":   "✕",
    "SKIPPED":  "—",
}


# ── Queue item dataclass ────────────────────────────────────────────────────────
@dataclass
class _QItem:
    obj_type:  str
    schema:    str
    name:      str
    src_cfg:   dict        # full connection dict (host/port/db/user/pass/schema)
    src_dbtype: str        # "oracle" | "postgres"
    status:    str = "PENDING"
    error:     str = ""
    rows_done: int = 0
    rows_total: int = 0

    @property
    def key(self) -> str:
        return f"{self.schema}.{self.name}"

    def to_json(self) -> str:
        return json.dumps({
            "obj_type":  self.obj_type,
            "schema":    self.schema,
            "name":      self.name,
            "src_cfg":   self.src_cfg,
            "src_dbtype": self.src_dbtype,
        })

    @staticmethod
    def from_json(s: str) -> "_QItem":
        d = json.loads(s)
        return _QItem(
            obj_type   = d["obj_type"],
            schema     = d["schema"],
            name       = d["name"],
            src_cfg    = d["src_cfg"],
            src_dbtype = d["src_dbtype"],
        )


# ── Background thread: connect + enumerate objects ─────────────────────────────
class _LoadThread(QThread):
    # user_data, sys_data  — both {schema: {type: [name, ...]}}
    loaded   = pyqtSignal(dict, dict)
    failed   = pyqtSignal(str)
    progress = pyqtSignal(str)

    def __init__(self, conn: dict, parent=None):
        super().__init__(parent)
        self._conn = conn

    def run(self):
        try:
            user_data, sys_data = self._fetch()
            self.loaded.emit(user_data, sys_data)
        except Exception as exc:
            self.failed.emit(str(exc))

    # ── internal ──────────────────────────────────────────────────────────────

    def _connector(self):
        db_type = self._conn.get("db_type", "postgres").lower()
        cfg     = to_node_config(self._conn)
        return _make_connector(cfg, db_type), db_type

    # ── Oracle system schemas — excluded from main queries ─────────────────────
    # These are fetched separately and shown under a collapsed "System Schemas" node.
    _ORA_SYS = (
        "SYS", "SYSTEM", "OUTLN", "DBSNMP", "APPQOSSYS", "DBSFWUSER",
        "GGSYS", "ANONYMOUS", "CTXSYS", "DVSYS", "DVF", "GSMADMIN_INTERNAL",
        "MDSYS", "OJVMSYS", "OLAPSYS", "ORDDATA", "ORDSYS", "ORDPLUGINS",
        "SI_INFORMTN_SCHEMA", "WMSYS", "XDB", "XS$NULL", "LBACSYS",
        "MDDATA", "REMOTE_SCHEDULER_AGENT", "SYSBACKUP", "SYSDG",
        "SYSKM", "SYSRAC", "FLOWS_FILES", "APEX_PUBLIC_USER",
        "APEX_030200", "APEX_040000", "APEX_040200", "APEX_050000",
        "APEX_050100", "APEX_180200", "APEX_190100", "APEX_200100",
        "APEX_200200", "APEX_210100", "APEX_220100",
    )
    # Pre-built SQL fragment for tables/views/functions: WHERE owner NOT IN (...)
    _ORA_SYS_SQL = (
        "owner NOT IN (" +
        ",".join(f"'{s}'" for s in _ORA_SYS) +
        ")"
    )
    # Pre-built SQL fragment for sequences: WHERE sequence_owner NOT IN (...)
    _ORA_SEQ_SQL = (
        "sequence_owner NOT IN (" +
        ",".join(f"'{s}'" for s in _ORA_SYS) +
        ")"
    )
    _ORA_SYS_SET = frozenset(_ORA_SYS)

    _PG_SYS = frozenset({
        "pg_catalog", "information_schema", "pg_toast",
    })

    def _fetch(self) -> tuple[dict, dict]:
        """
        4 bulk queries, returns (user_data, sys_data).
        user_data: schemas not in the system list
        sys_data : system schemas (for lazy expand in the tree)
        """
        self.progress.emit("  Connecting to database…")
        conn_obj, db_type = self._connector()
        conn_obj.connect()
        self.progress.emit("  Connected  ·  loading objects…")
        try:
            if db_type == "oracle":
                return self._fetch_oracle(conn_obj)
            else:
                return self._fetch_postgres(conn_obj), {}
        finally:
            conn_obj.disconnect()

    # ── helpers ───────────────────────────────────────────────────────────────
    @staticmethod
    def _empty_types() -> dict:
        return {"table": [], "view": [], "sequence": [], "function": [], "procedure": []}

    def _fetch_oracle(self, conn_obj) -> tuple[dict, dict]:
        """
        4 bulk queries.  Each query tries the fast NOT-IN variant first;
        if that fails (older Oracle / privilege issue) falls back to fetching
        all rows and filtering in Python — so user schemas always appear.
        Results are split into user / sys_ buckets here in memory.
        """
        user: dict = {}
        sys_:  dict = {}
        sys_set  = self._ORA_SYS_SET
        excl_sql = self._ORA_SYS_SQL
        seq_sql  = self._ORA_SEQ_SQL

        def _add(schema, obj_type, name):
            bucket = sys_ if schema in sys_set else user
            if schema not in bucket:
                bucket[schema] = self._empty_types()
            bucket[schema][obj_type].append(name)

        def _safe_fetch(sql_filtered: str, sql_fallback: str, label: str):
            """Try fast query, fall back to full scan + Python filter."""
            try:
                rows = conn_obj.fetchall(sql_filtered)
                self.progress.emit(f"  {label}… {len(rows)} rows")
                return rows
            except Exception as ex:
                self.progress.emit(f"  {label}… (fallback — {ex!s:.50})")
                try:
                    return conn_obj.fetchall(sql_fallback)
                except Exception:
                    return []

        # 1 — tables
        self.progress.emit("  Loading tables…")
        rows = _safe_fetch(
            f"SELECT owner, table_name FROM all_tables "
            f"WHERE {excl_sql} ORDER BY owner, table_name",
            "SELECT owner, table_name FROM all_tables ORDER BY owner, table_name",
            "tables",
        )
        for owner, name in rows:
            _add(owner, "table", name)

        # 2 — views
        self.progress.emit("  Loading views…")
        rows = _safe_fetch(
            f"SELECT owner, view_name FROM all_views "
            f"WHERE {excl_sql} ORDER BY owner, view_name",
            "SELECT owner, view_name FROM all_views ORDER BY owner, view_name",
            "views",
        )
        for owner, name in rows:
            _add(owner, "view", name)

        # 3 — sequences
        self.progress.emit("  Loading sequences…")
        rows = _safe_fetch(
            f"SELECT sequence_owner, sequence_name FROM all_sequences "
            f"WHERE {seq_sql} ORDER BY sequence_owner, sequence_name",
            "SELECT sequence_owner, sequence_name "
            "FROM all_sequences ORDER BY sequence_owner, sequence_name",
            "sequences",
        )
        for owner, name in rows:
            _add(owner, "sequence", name)

        # 4 — functions + procedures
        self.progress.emit("  Loading functions & procedures…")
        rows = _safe_fetch(
            f"SELECT owner, object_name, object_type FROM all_objects "
            f"WHERE object_type IN ('FUNCTION','PROCEDURE') AND {excl_sql} "
            f"ORDER BY owner, object_name",
            "SELECT owner, object_name, object_type FROM all_objects "
            "WHERE object_type IN ('FUNCTION','PROCEDURE') "
            "ORDER BY owner, object_name",
            "functions",
        )
        for owner, name, otype in rows:
            _add(owner, otype.lower(), name)

        total_user = sum(len(n) for t in user.values() for n in t.values())
        total_sys  = sum(len(n) for t in sys_.values() for n in t.values())
        if not user and not sys_:
            self.progress.emit(
                "  ⚠  No objects returned — verify SELECT privilege on ALL_TABLES / ALL_VIEWS"
            )
        else:
            self.progress.emit(
                f"  Done · {len(user)} user schema(s) / {total_user} objects  ·  "
                f"{len(sys_)} system schema(s) / {total_sys} objects (hidden by default)"
            )
        return user, sys_

    def _fetch_postgres(self, conn_obj) -> dict:
        """4 queries, user schemas only (Postgres has no relevant sys schemas to show)."""
        sys_excl = self._PG_SYS
        result: dict = {}

        def _add(schema, obj_type, name):
            if schema in sys_excl or schema.startswith("pg_"):
                return
            if schema not in result:
                result[schema] = self._empty_types()
            result[schema][obj_type].append(name)

        self.progress.emit("  Loading tables…")
        try:
            rows = conn_obj.fetchall(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_type='BASE TABLE' "
                "AND table_schema NOT IN ('pg_catalog','information_schema','pg_toast') "
                "ORDER BY table_schema, table_name"
            )
            for s, n in rows: _add(s, "table", n)
        except Exception:
            pass

        self.progress.emit("  Loading views…")
        try:
            rows = conn_obj.fetchall(
                "SELECT table_schema, table_name FROM information_schema.views "
                "WHERE table_schema NOT IN ('pg_catalog','information_schema','pg_toast') "
                "ORDER BY table_schema, table_name"
            )
            for s, n in rows: _add(s, "view", n)
        except Exception:
            pass

        self.progress.emit("  Loading sequences…")
        try:
            rows = conn_obj.fetchall(
                "SELECT sequence_schema, sequence_name FROM information_schema.sequences "
                "WHERE sequence_schema NOT IN ('pg_catalog','information_schema') "
                "ORDER BY sequence_schema, sequence_name"
            )
            for s, n in rows: _add(s, "sequence", n)
        except Exception:
            pass

        self.progress.emit("  Loading functions & procedures…")
        try:
            rows = conn_obj.fetchall(
                "SELECT routine_schema, routine_name, routine_type "
                "FROM information_schema.routines "
                "WHERE routine_schema NOT IN ('pg_catalog','information_schema') "
                "ORDER BY routine_schema, routine_name"
            )
            for s, n, rt in rows: _add(s, rt.lower(), n)
        except Exception:
            pass

        if not result:
            result["public"] = self._empty_types()
        return result


# ── Background thread: migrate queued objects ──────────────────────────────────
class _MigrateWorker(QThread):
    """Processes each _QItem — metadata (DDL) then data."""
    item_status  = pyqtSignal(int, str, str)         # idx, status, error
    item_progress = pyqtSignal(int, int, int)         # idx, rows_done, rows_total
    finished     = pyqtSignal(str)                    # summary message

    def __init__(self, items: list[_QItem], tgt_conn: dict, parent=None):
        super().__init__(parent)
        self._items   = items
        self._tgt_conn = tgt_conn
        self._stop    = False

    def stop(self):
        self._stop = True

    def run(self):
        done = failed = 0
        for idx, item in enumerate(self._items):
            if self._stop:
                break
            try:
                self._migrate_one(idx, item)
                done += 1
            except Exception as exc:
                self.item_status.emit(idx, "FAILED", str(exc))
                failed += 1

        status = f"Migration complete — {done} succeeded"
        if failed:
            status += f", {failed} failed"
        self.finished.emit(status)

    # ── per-item dispatch ──────────────────────────────────────────────────────

    def _migrate_one(self, idx: int, item: _QItem):
        if item.obj_type == "table":
            self._migrate_table(idx, item)
        elif item.obj_type == "view":
            self._migrate_view(idx, item)
        elif item.obj_type == "sequence":
            self._migrate_sequence(idx, item)
        elif item.obj_type in ("function", "procedure"):
            self._migrate_routine(idx, item)
        else:
            self.item_status.emit(idx, "SKIPPED", f"Type '{item.obj_type}' not supported yet")

    # ── table ─────────────────────────────────────────────────────────────────

    def _migrate_table(self, idx: int, item: _QItem):
        from core.engine import FlashMigrationEngine, MigrationConfig
        from connectors.base import ConnectionConfig

        tgt_db  = self._tgt_conn.get("db_type", "postgres").lower()
        tgt_cfg = to_node_config(self._tgt_conn)

        # Both source_config and target_config must be dicts with port as int
        # because the engine does  ConnectionConfig(**source_config) internally.
        src_norm = _norm_cfg(item.src_cfg, item.src_dbtype)
        tgt_norm = _norm_cfg(tgt_cfg, tgt_db)

        tgt_schema = (tgt_norm.get("schema") or "public").lower() if tgt_db == "postgres" \
                     else (tgt_norm.get("schema") or "public")
        tgt_table  = item.name.lower() if tgt_db == "postgres" else item.name

        # Connector classes (engine instantiates them internally). Resolve via
        # the central registry so EVERY supported engine maps correctly — the
        # old oracle-or-postgres if/else silently routed mongodb/mysql/mssql
        # targets to the Postgres connector, which then dialed the wrong port
        # and died with "server closed the connection unexpectedly".
        from connectors import get_connector
        _SrcCls = get_connector(item.src_dbtype)
        _TgtCls = get_connector(tgt_db)

        cfg = MigrationConfig(
            source_connector_cls = _SrcCls,
            source_config        = src_norm,
            source_schema        = item.schema,
            source_table         = item.name,
            target_connector_cls = _TgtCls,
            target_config        = tgt_norm,
            target_schema        = tgt_schema,
            target_table         = tgt_table,
            source_db_type       = item.src_dbtype,
            target_db_type       = tgt_db,
        )

        self.item_status.emit(idx, "METADATA", "")

        def _progress(stats):
            self.item_progress.emit(idx, stats.rows_loaded, stats.total_rows)
            if stats.total_rows > 0:
                self.item_status.emit(idx, "DATA", "")

        engine = FlashMigrationEngine(cfg)
        engine.on_progress(_progress)
        stats = engine.run()

        if stats and stats.error:
            raise RuntimeError(stats.error)
        self.item_status.emit(idx, "DONE", "")

    # ── view ──────────────────────────────────────────────────────────────────

    def _migrate_view(self, idx: int, item: _QItem):
        self.item_status.emit(idx, "METADATA", "")
        src = _make_connector(item.src_cfg, item.src_dbtype)
        src.connect()
        try:
            view_def = self._get_view_def(src, item.src_dbtype, item.schema, item.name)
        finally:
            src.disconnect()

        tgt_db  = self._tgt_conn.get("db_type", "postgres").lower()
        tgt_cfg = to_node_config(self._tgt_conn)
        tgt_schema = (tgt_cfg.get("schema") or "public").lower() if tgt_db == "postgres" \
                     else (tgt_cfg.get("schema") or item.schema)
        tgt = _make_connector(tgt_cfg, tgt_db)
        tgt.connect()
        try:
            view_name = item.name.lower() if tgt_db == "postgres" else item.name
            ddl = f'CREATE OR REPLACE VIEW "{tgt_schema}"."{view_name}" AS\n{view_def}'
            tgt.execute(ddl)
        finally:
            tgt.disconnect()

        self.item_status.emit(idx, "DONE", "")

    @staticmethod
    def _get_view_def(conn_obj, db_type: str, schema: str, name: str) -> str:
        if db_type == "oracle":
            rows = conn_obj.fetchall(
                "SELECT text FROM all_views WHERE owner = :1 AND view_name = :2",
                [schema, name],
            )
            return rows[0][0] if rows else "SELECT 1 FROM dual"
        else:
            rows = conn_obj.fetchall(
                "SELECT view_definition FROM information_schema.views "
                "WHERE table_schema = %s AND table_name = %s",
                [schema, name],
            )
            return rows[0][0] if rows else "SELECT 1"

    # ── sequence ──────────────────────────────────────────────────────────────

    def _migrate_sequence(self, idx: int, item: _QItem):
        self.item_status.emit(idx, "METADATA", "")
        src = _make_connector(item.src_cfg, item.src_dbtype)
        src.connect()
        try:
            seq_info = self._get_seq_info(src, item.src_dbtype, item.schema, item.name)
        finally:
            src.disconnect()

        tgt_db  = self._tgt_conn.get("db_type", "postgres").lower()
        tgt_cfg = to_node_config(self._tgt_conn)
        tgt_schema = (tgt_cfg.get("schema") or "public").lower() if tgt_db == "postgres" \
                     else (tgt_cfg.get("schema") or item.schema)
        tgt = _make_connector(tgt_cfg, tgt_db)
        tgt.connect()
        try:
            seq_name = item.name.lower() if tgt_db == "postgres" else item.name
            start = seq_info.get("last_value", 1) or 1
            inc   = seq_info.get("increment_by", 1) or 1
            minv  = seq_info.get("min_value", 1) or 1
            maxv  = seq_info.get("max_value", 9999999999999999999)
            cycle = "CYCLE" if seq_info.get("cycle_flag") else "NO CYCLE"
            ddl   = (
                f'CREATE SEQUENCE IF NOT EXISTS "{tgt_schema}"."{seq_name}" '
                f'START WITH {start} INCREMENT BY {inc} '
                f'MINVALUE {minv} MAXVALUE {maxv} {cycle}'
            )
            tgt.execute(ddl)
        finally:
            tgt.disconnect()

        self.item_status.emit(idx, "DONE", "")

    @staticmethod
    def _get_seq_info(conn_obj, db_type: str, schema: str, name: str) -> dict:
        try:
            if db_type == "oracle":
                rows = conn_obj.fetchall(
                    "SELECT last_number, increment_by, min_value, max_value, cycle_flag "
                    "FROM all_sequences WHERE sequence_owner=:1 AND sequence_name=:2",
                    [schema, name],
                )
                if rows:
                    r = rows[0]
                    return {
                        "last_value":   r[0], "increment_by": r[1],
                        "min_value":    r[2], "max_value":    r[3],
                        "cycle_flag":   r[4] == "Y",
                    }
            else:
                rows = conn_obj.fetchall(
                    "SELECT start_value, increment, minimum_value, maximum_value, cycle_option "
                    "FROM information_schema.sequences "
                    "WHERE sequence_schema=%s AND sequence_name=%s",
                    [schema, name],
                )
                if rows:
                    r = rows[0]
                    return {
                        "last_value":   int(r[0]), "increment_by": int(r[1]),
                        "min_value":    int(r[2]), "max_value":    int(r[3]),
                        "cycle_flag":   r[4] == "YES",
                    }
        except Exception:
            pass
        return {}

    # ── function / procedure ──────────────────────────────────────────────────

    def _migrate_routine(self, idx: int, item: _QItem):
        self.item_status.emit(idx, "METADATA", "")
        src = _make_connector(item.src_cfg, item.src_dbtype)
        src.connect()
        try:
            ddl_src = self._get_routine_ddl(src, item.src_dbtype, item.schema, item.name, item.obj_type)
        finally:
            src.disconnect()

        if not ddl_src:
            self.item_status.emit(idx, "SKIPPED", "Could not retrieve DDL — apply manually")
            return

        tgt_db  = self._tgt_conn.get("db_type", "postgres").lower()
        tgt_cfg = to_node_config(self._tgt_conn)
        tgt = _make_connector(tgt_cfg, tgt_db)
        tgt.connect()
        try:
            tgt.execute(ddl_src)
        finally:
            tgt.disconnect()

        self.item_status.emit(idx, "DONE", "")

    @staticmethod
    def _get_routine_ddl(conn_obj, db_type: str, schema: str, name: str, obj_type: str) -> str:
        try:
            if db_type == "oracle":
                if hasattr(conn_obj, "get_ddl"):
                    return conn_obj.get_ddl(schema, name)
                rows = conn_obj.fetchall(
                    "SELECT text FROM all_source WHERE owner=:1 AND name=:2 ORDER BY line",
                    [schema, name],
                )
                return "CREATE OR REPLACE " + "".join(r[0] for r in rows) if rows else ""
            else:
                rows = conn_obj.fetchall(
                    "SELECT routine_definition FROM information_schema.routines "
                    "WHERE routine_schema=%s AND routine_name=%s",
                    [schema, name],
                )
                return rows[0][0] if rows else ""
        except Exception:
            return ""



# ── Draggable object tree ──────────────────────────────────────────────────────
class _ObjectTree(QTreeWidget):
    """Left-page tree widget. Leaf nodes (objects) are draggable."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._src_conn: dict | None = None
        self._drag_start: QPoint | None = None

        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setAnimated(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.itemExpanded.connect(self._on_item_expanded)
        self.setStyleSheet("""
            QTreeWidget {
                background: transparent;
                border: none;
                color: #dce6f8;
                font-size: 13px;
                font-weight: 600;
                outline: none;
            }
            QTreeWidget::item {
                height: 26px;
                padding-left: 2px;
                border-radius: 3px;
            }
            QTreeWidget::item:hover     { background: #131d2e; }
            QTreeWidget::item:selected  { background: #0d2040; color: #f97316; }
            QTreeWidget::branch { background: transparent; }

            /* ── checkboxes (bold, visible) ─────── */
            QTreeWidget::indicator {
                width: 14px;
                height: 14px;
                border-radius: 3px;
                border: 2px solid #3d5080;
                background: #090e1c;
            }
            QTreeWidget::indicator:unchecked         { background: #090e1c; }
            QTreeWidget::indicator:unchecked:hover   { border-color: #f97316; }
            QTreeWidget::indicator:checked {
                background: #f97316;
                border-color: #f97316;
                image: url(none);
            }
            QTreeWidget::indicator:indeterminate {
                background: #0a4080;
                border-color: #00b4ef;
            }
        """)

    def set_source_conn(self, conn: dict):
        self._src_conn = conn

    # ── tree population ────────────────────────────────────────────────────────

    def populate(self, user_data: dict, sys_data: dict = None):
        """
        Fill tree.
        user_data : {schema: {type: [names]}}   — shown immediately, expanded
        sys_data  : same structure               — shown under collapsed "System Schemas" node
        """
        self.clear()

        # ── user schemas ───────────────────────────────────────────────────────
        for schema, types in sorted(user_data.items()):
            if not any(names for names in types.values()):
                continue
            self._build_schema_item(self, schema, types, is_sys=False)

        # ── system schemas node (lazy) ─────────────────────────────────────────
        if sys_data:
            total_sys_obj = sum(len(n) for t in sys_data.values() for n in t.values())
            sys_root = QTreeWidgetItem(
                self,
                [f"  ⚙  Oracle System Schemas"
                 f"  ({len(sys_data)} schemas)"],
            )
            sys_root.setForeground(0, QColor("#5a6688"))
            sf = sys_root.font(0)
            sf.setItalic(True)
            sf.setBold(False)
            sf.setPointSize(10)
            sys_root.setFont(0, sf)
            sys_root.setToolTip(0,
                f"Oracle-maintained schemas ({total_sys_obj} objects total).\n"
                "Expand to browse — objects are draggable to the target panel.")
            sys_root.setData(0, Qt.ItemDataRole.UserRole, {
                "_type":    "sys_root",
                "_payload": sys_data,
                "_loaded":  False,
            })
            # placeholder so Qt shows the ▸ expand arrow
            QTreeWidgetItem(sys_root, [""])
            sys_root.setExpanded(False)

    def _build_schema_item(self, parent, schema: str, types: dict, *, is_sys: bool):
        """Add one schema branch under parent (QTreeWidget or QTreeWidgetItem)."""
        schema_color = "#566078" if is_sys else "#8ea4cc"
        schema_item  = QTreeWidgetItem(parent, [f"  {schema}"])
        schema_item.setForeground(0, QColor(schema_color))
        sf = schema_item.font(0)
        sf.setBold(True)
        sf.setPointSize(11)
        schema_item.setFont(0, sf)
        schema_item.setData(0, Qt.ItemDataRole.UserRole, {"_type": "schema"})

        for obj_type in ("table", "view", "sequence", "function", "procedure"):
            names = types.get(obj_type, [])
            if not names:
                continue
            icon       = _OBJ_ICON.get(obj_type, "○")
            obj_color  = _OBJ_COLOR.get(obj_type, "#b8c2d8")
            label      = _CAT_LABEL.get(obj_type, obj_type.title())

            cat_item = QTreeWidgetItem(schema_item,
                                       [f"  {icon}  {label}  ({len(names)})"])
            cat_item.setForeground(0, QColor(obj_color))
            cf = cat_item.font(0)
            cf.setBold(True)
            cf.setPointSize(10)
            cat_item.setFont(0, cf)
            cat_item.setData(0, Qt.ItemDataRole.UserRole,
                             {"_type": "category", "obj_type": obj_type})

            for name in sorted(names):
                leaf = QTreeWidgetItem(cat_item, [f"    {name}"])
                leaf.setForeground(0, QColor("#c0cce8"))
                lf = leaf.font(0)
                lf.setPointSize(10)
                leaf.setFont(0, lf)
                leaf.setData(0, Qt.ItemDataRole.UserRole, {
                    "_type":    "object",
                    "obj_type": obj_type,
                    "schema":   schema,
                    "name":     name,
                })

        schema_item.setExpanded(False)
        return schema_item

    def _on_item_expanded(self, item: QTreeWidgetItem):
        """Lazy-populate the System Schemas node on first expand."""
        d = item.data(0, Qt.ItemDataRole.UserRole) or {}
        if d.get("_type") != "sys_root" or d.get("_loaded"):
            return
        # Mark loaded first to avoid re-entry
        d["_loaded"] = True
        item.setData(0, Qt.ItemDataRole.UserRole, d)
        # Remove placeholder child
        item.takeChildren()
        # Populate all system schemas
        for schema, types in sorted(d["_payload"].items()):
            if any(names for names in types.values()):
                self._build_schema_item(item, schema, types, is_sys=True)

    # ── drag ──────────────────────────────────────────────────────────────────

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_start = event.position().toPoint()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (
            self._drag_start is not None
            and (event.position().toPoint() - self._drag_start).manhattanLength() > 8
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            items = [
                it for it in self.selectedItems()
                if it.data(0, Qt.ItemDataRole.UserRole)
                   and it.data(0, Qt.ItemDataRole.UserRole).get("_type") == "object"
            ]
            if not items and self.currentItem():
                d = self.currentItem().data(0, Qt.ItemDataRole.UserRole) or {}
                if d.get("_type") == "object":
                    items = [self.currentItem()]

            if items and self._src_conn:
                payloads = []
                for it in items:
                    d = it.data(0, Qt.ItemDataRole.UserRole)
                    qi = _QItem(
                        obj_type   = d["obj_type"],
                        schema     = d["schema"],
                        name       = d["name"],
                        src_cfg    = to_node_config(self._src_conn),
                        src_dbtype = self._src_conn.get("db_type", "postgres").lower(),
                    )
                    payloads.append(qi.to_json())

                mime = QMimeData()
                mime.setData(_MIME, "\n".join(payloads).encode())
                mime.setText(", ".join(
                    it.data(0, Qt.ItemDataRole.UserRole)["name"] for it in items
                ))

                drag = QDrag(self)
                drag.setMimeData(mime)
                drag.exec(Qt.DropAction.CopyAction)
                self._drag_start = None
                return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_start = None
        super().mouseReleaseEvent(event)


# ── Queue item widget (one row in the right panel) ─────────────────────────────
class _QueueRow(QFrame):
    """Single row showing one pending/running/done object."""

    remove_requested = pyqtSignal(object)   # emits self

    def __init__(self, item: _QItem, parent=None):
        super().__init__(parent)
        self.item = item
        self._build()

    def _build(self):
        self.setFixedHeight(42)
        self.setStyleSheet(
            "QFrame { background: #0d1320; border-bottom: 1px solid #0a0f1a; border-radius: 0px; }"
            "QFrame:hover { background: #111828; }"
        )
        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 0, 8, 0)
        lay.setSpacing(6)

        # type icon
        icon_lbl = QLabel(_OBJ_ICON.get(self.item.obj_type, "○"))
        icon_lbl.setFixedWidth(16)
        icon_lbl.setStyleSheet(
            f"color:{_OBJ_COLOR.get(self.item.obj_type, '#b8c2d8')}; font-size:13px;"
        )
        lay.addWidget(icon_lbl)

        # name
        name_lbl = QLabel(f"{self.item.schema}.{self.item.name}")
        name_lbl.setStyleSheet("color:#c8d4ee; font-size:12px; font-weight:600;")
        name_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        lay.addWidget(name_lbl)

        # mini progress bar (tables only, hidden otherwise)
        self._bar = QProgressBar()
        self._bar.setFixedHeight(3)
        self._bar.setFixedWidth(60)
        self._bar.setTextVisible(False)
        self._bar.setValue(0)
        self._bar.setStyleSheet(
            "QProgressBar { background:#1a2535; border:none; border-radius:1px; }"
            "QProgressBar::chunk { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "  stop:0 #f97316, stop:1 #9d6fff); border-radius:1px; }"
        )
        self._bar.setVisible(self.item.obj_type == "table")
        lay.addWidget(self._bar)

        # status badge
        self._badge = QLabel("PENDING")
        self._badge.setFixedWidth(62)
        self._badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._badge.setStyleSheet(
            "color:#4e5f80; font-size:10px; font-weight:700; letter-spacing:0.04em;"
        )
        lay.addWidget(self._badge)

        # remove ×  (only visible while PENDING)
        self._rm_btn = QPushButton("×")
        self._rm_btn.setFixedSize(18, 18)
        self._rm_btn.setStyleSheet(
            "QPushButton { background:transparent; color:#4e5f80; font-size:14px; border:none; }"
            "QPushButton:hover { color:#e05c6a; }"
        )
        self._rm_btn.clicked.connect(lambda: self.remove_requested.emit(self))
        lay.addWidget(self._rm_btn)

    def set_status(self, status: str, error: str = ""):
        self.item.status = status
        self.item.error  = error
        color = _ST_COLOR.get(status, "#3a4560")
        self._badge.setText(status)
        self._badge.setStyleSheet(
            f"color:{color}; font-size:10px; font-weight:700; letter-spacing:0.04em;"
        )
        self._rm_btn.setVisible(status == "PENDING")
        if error:
            self.setToolTip(f"Error: {error}")

    def set_progress(self, done: int, total: int):
        self.item.rows_done  = done
        self.item.rows_total = total
        if total > 0:
            self._bar.setValue(int(done / total * 100))


# ── Drop zone (right panel's scrollable queue area) ────────────────────────────
class _DropZone(QScrollArea):
    items_changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows: list[_QueueRow] = []

        self.setAcceptDrops(True)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet("""
            QScrollArea { background:#080c14; border:2px dashed #1a2535; border-radius:6px; }
            QScrollBar:vertical { background:#080c14; width:6px; }
            QScrollBar::handle:vertical { background:#1e2a3a; border-radius:3px; }
        """)

        self._container = QWidget()
        self._container.setStyleSheet("background:#080c14;")
        self._lay = QVBoxLayout(self._container)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(0)

        self._placeholder = QLabel("  Drop objects here  ↓\n\n  Drag tables, views,\n  sequences or functions\n  from the source tree")
        self._placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._placeholder.setStyleSheet(
            "color:#2e3d5a; font-size:13px; font-style:italic; background:transparent;"
        )
        self._lay.addWidget(self._placeholder)
        self._lay.addStretch(1)

        self.setWidget(self._container)

    # ── drop events ───────────────────────────────────────────────────────────

    def dragEnterEvent(self, event):
        if event.mimeData().hasFormat(_MIME):
            event.acceptProposedAction()
            self.setStyleSheet(self.styleSheet().replace(
                "1a2535", "00d4ff"
            ))

    def dragLeaveEvent(self, event):
        self.setStyleSheet(self.styleSheet().replace(
            "00d4ff", "1a2535"
        ))

    def dragMoveEvent(self, event):
        if event.mimeData().hasFormat(_MIME):
            event.acceptProposedAction()

    def dropEvent(self, event):
        self.setStyleSheet(self.styleSheet().replace(
            "00d4ff", "1a2535"
        ))
        if not event.mimeData().hasFormat(_MIME):
            return
        raw   = bytes(event.mimeData().data(_MIME)).decode()
        lines = [l.strip() for l in raw.strip().split("\n") if l.strip()]
        added = 0
        for line in lines:
            try:
                item = _QItem.from_json(line)
                if not any(r.item.key == item.key for r in self._rows):
                    self._add_row(item)
                    added += 1
            except Exception:
                pass
        if added:
            self.items_changed.emit()
        event.acceptProposedAction()

    # ── public ────────────────────────────────────────────────────────────────

    def queue_items(self) -> list[_QItem]:
        return [r.item for r in self._rows]

    def clear_all(self):
        for r in list(self._rows):
            self._remove_row(r)

    def clear_done(self):
        for r in [r for r in self._rows if r.item.status in ("DONE", "FAILED", "SKIPPED")]:
            self._remove_row(r)

    def get_row(self, idx: int) -> _QueueRow | None:
        return self._rows[idx] if 0 <= idx < len(self._rows) else None

    # ── private ───────────────────────────────────────────────────────────────

    def _add_row(self, item: _QItem):
        if self._placeholder.isVisible():
            self._placeholder.hide()
        row = _QueueRow(item)
        row.remove_requested.connect(self._remove_row)
        # Insert before the stretch spacer
        insert_pos = max(0, self._lay.count() - 1)
        self._lay.insertWidget(insert_pos, row)
        self._rows.append(row)

    def _remove_row(self, row: _QueueRow):
        if row not in self._rows:
            return
        self._rows.remove(row)
        self._lay.removeWidget(row)
        row.deleteLater()
        if not self._rows:
            self._placeholder.show()
        self.items_changed.emit()


# ── Source / Target panel (reusable) ──────────────────────────────────────────
_PANEL_SS = """
QWidget#page {{
    background: {bg};
    border-{side}: 1px solid #141e2e;
}}
"""


class _SourcePanel(QWidget):
    """Left page — connection picker + object tree."""

    connected = pyqtSignal(dict)   # emits full conn dict when connected

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("page")
        self._conn: dict | None = None
        self._thread: _LoadThread | None = None
        self._build()

    def _build(self):
        self.setStyleSheet("QWidget#page { background:#0b0f1a; }")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # ── page header ───────────────────────────────────────────────────────
        hdr = QFrame()
        hdr.setFixedHeight(36)
        hdr.setStyleSheet(
            "background:#09111d; border-bottom:1px solid #141e2e;"
        )
        h_lay = QHBoxLayout(hdr)
        h_lay.setContentsMargins(14, 0, 14, 0)
        title = QLabel("◁  SOURCE DATABASE")
        title.setStyleSheet(
            "color:#f97316; font-size:11px; font-weight:700; letter-spacing:0.10em;"
        )
        h_lay.addWidget(title)
        h_lay.addStretch()
        lay.addWidget(hdr)

        # ── connection selector ───────────────────────────────────────────────
        conn_bar = QFrame()
        conn_bar.setStyleSheet("background:#0a0e18; border-bottom:1px solid #111622;")
        conn_bar.setFixedHeight(50)
        c_lay = QHBoxLayout(conn_bar)
        c_lay.setContentsMargins(10, 6, 10, 6)
        c_lay.setSpacing(6)

        self._combo = QComboBox()
        self._combo.setStyleSheet("""
            QComboBox {
                background:#070b12; border:1px solid #1e2a3e; color:#c8d4ee;
                font-size:12px; font-weight:500; border-radius:5px;
                padding:0 10px; min-height:30px;
            }
            QComboBox::drop-down { border:none; width:20px; }
            QComboBox QAbstractItemView {
                background:#0d1320; color:#c8d4ee; selection-background-color:#0f2040;
                border:1px solid #1e2a3e; font-size:12px;
            }
        """)
        self._combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        c_lay.addWidget(self._combo)

        self._conn_btn = QPushButton("Connect")
        self._conn_btn.setFixedSize(82, 30)
        self._conn_btn.setStyleSheet(
            "QPushButton { background:#003a4a; border:1px solid #f9731677; color:#f97316;"
            " font-size:11px; font-weight:700; border-radius:5px; }"
            "QPushButton:hover { background:#005a6e; border-color:#f97316; color:#ffffff; }"
            "QPushButton:disabled { background:#0d1320; color:#3a4560; border-color:#1a2535; }"
        )
        self._conn_btn.clicked.connect(self._on_connect)
        c_lay.addWidget(self._conn_btn)
        lay.addWidget(conn_bar)

        # ── status bar ────────────────────────────────────────────────────────
        self._status = QLabel("  Select a connection above and click Connect")
        self._status.setFixedHeight(22)
        self._status.setStyleSheet(
            "color:#4e5f80; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )
        lay.addWidget(self._status)

        # ── object tree ───────────────────────────────────────────────────────
        self._tree = _ObjectTree()
        lay.addWidget(self._tree, 1)

        # populate combo
        self._refresh_combo()

    def _refresh_combo(self):
        self._combo.clear()
        self._combo.addItem("— select connection —", None)
        for c in _load_conns():
            label = f"{c.get('db_type','db').upper()}  {c.get('name','')}"
            self._combo.addItem(label, c)

    def _on_connect(self):
        conn = self._combo.currentData()
        if conn is None:
            return
        self._conn = conn
        self._conn_btn.setEnabled(False)
        self._conn_btn.setText("Loading…")
        self._status.setText("  Connecting…")
        self._status.setStyleSheet(
            "color:#f5a623; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )
        self._tree.set_source_conn(conn)

        self._thread = _LoadThread(conn, self)
        self._thread.progress.connect(self._on_load_progress)
        self._thread.loaded.connect(self._on_loaded)
        self._thread.failed.connect(self._on_load_failed)
        self._thread.start()

    def _on_load_progress(self, msg: str):
        self._status.setText(msg)
        self._status.setStyleSheet(
            "color:#f5a623; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )

    def _on_loaded(self, user_data: dict, sys_data: dict):
        self._tree.populate(user_data, sys_data)
        total   = sum(len(n) for t in user_data.values() for n in t.values())
        schemas = len(user_data)
        sys_ct  = len(sys_data)
        extra   = f"  +  {sys_ct} system schema(s) hidden" if sys_ct else ""
        self._status.setText(f"  ✓  {schemas} schema(s) · {total} objects loaded{extra}")
        self._status.setStyleSheet(
            "color:#2dba6e; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )
        self._conn_btn.setEnabled(True)
        self._conn_btn.setText("Refresh")
        self.connected.emit(self._conn)

    def _on_load_failed(self, err: str):
        self._status.setText(f"  ✕  {err}")
        self._status.setStyleSheet(
            "color:#e05c6a; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )
        self._conn_btn.setEnabled(True)
        self._conn_btn.setText("Connect")

    def refresh_connections(self):
        self._refresh_combo()


class _TargetPanel(QWidget):
    """Right page — connection picker + drop zone + migrate controls."""

    migrate_requested = pyqtSignal(list, dict)   # items, tgt_conn

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("page")
        self._tgt_conn: dict | None = None
        self._worker: _MigrateWorker | None = None
        self._build()

    def _build(self):
        self.setStyleSheet("QWidget#page { background:#090c16; }")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # ── page header ───────────────────────────────────────────────────────
        hdr = QFrame()
        hdr.setFixedHeight(36)
        hdr.setStyleSheet("background:#09111d; border-bottom:1px solid #141e2e;")
        h_lay = QHBoxLayout(hdr)
        h_lay.setContentsMargins(14, 0, 14, 0)
        title = QLabel("TARGET DATABASE  ▷")
        title.setStyleSheet(
            "color:#9d6fff; font-size:11px; font-weight:700; letter-spacing:0.10em;"
        )
        h_lay.addStretch()
        h_lay.addWidget(title)
        lay.addWidget(hdr)

        # ── connection selector ───────────────────────────────────────────────
        conn_bar = QFrame()
        conn_bar.setStyleSheet("background:#0a0e18; border-bottom:1px solid #111622;")
        conn_bar.setFixedHeight(50)
        c_lay = QHBoxLayout(conn_bar)
        c_lay.setContentsMargins(10, 6, 10, 6)
        c_lay.setSpacing(6)

        self._combo = QComboBox()
        self._combo.setStyleSheet("""
            QComboBox {
                background:#070b12; border:1px solid #1e2a3e; color:#c8d4ee;
                font-size:12px; font-weight:500; border-radius:5px;
                padding:0 10px; min-height:30px;
            }
            QComboBox::drop-down { border:none; width:20px; }
            QComboBox QAbstractItemView {
                background:#0d1320; color:#c8d4ee; selection-background-color:#0f2040;
                border:1px solid #1e2a3e; font-size:12px;
            }
        """)
        self._combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        c_lay.addWidget(self._combo)

        self._conn_btn = QPushButton("Set Target")
        self._conn_btn.setFixedSize(90, 30)
        self._conn_btn.setStyleSheet(
            "QPushButton { background:#1a0b3a; border:1px solid #9d6fff77; color:#9d6fff;"
            " font-size:11px; font-weight:700; border-radius:5px; }"
            "QPushButton:hover { background:#2e1560; border-color:#9d6fff; color:#ffffff; }"
            "QPushButton:disabled { background:#0d1320; color:#3a4560; border-color:#1a2535; }"
        )
        self._conn_btn.clicked.connect(self._on_set_target)
        c_lay.addWidget(self._conn_btn)
        lay.addWidget(conn_bar)

        # ── status ────────────────────────────────────────────────────────────
        self._status = QLabel("  Select a target connection above")
        self._status.setFixedHeight(22)
        self._status.setStyleSheet(
            "color:#4e5f80; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )
        lay.addWidget(self._status)

        # ── drop zone ─────────────────────────────────────────────────────────
        self._zone = _DropZone()
        self._zone.items_changed.connect(self._refresh_controls)
        lay.addWidget(self._zone, 1)

        # ── controls ──────────────────────────────────────────────────────────
        ctrl = QFrame()
        ctrl.setFixedHeight(52)
        ctrl.setStyleSheet(
            "background:#09111d; border-top:1px solid #1a2540;"
        )
        ct_lay = QHBoxLayout(ctrl)
        ct_lay.setContentsMargins(10, 8, 10, 8)
        ct_lay.setSpacing(10)

        self._migrate_btn = QPushButton("▶  Migrate")
        self._migrate_btn.setFixedHeight(34)
        self._migrate_btn.setMinimumWidth(120)
        self._migrate_btn.setEnabled(False)
        self._migrate_btn.setStyleSheet(
            "QPushButton { background:#003a1a; border:1px solid #2dba6e88; color:#2dba6e;"
            " font-size:12px; font-weight:700; border-radius:5px; }"
            "QPushButton:hover  { background:#005a28; border-color:#2dba6e; color:#ffffff; }"
            "QPushButton:disabled { background:#0d1320; color:#3a4560; border-color:#1a2535; }"
        )
        self._migrate_btn.clicked.connect(self._on_migrate)
        ct_lay.addWidget(self._migrate_btn)

        self._clear_btn = QPushButton("✕  Clear Done")
        self._clear_btn.setFixedHeight(34)
        self._clear_btn.setMinimumWidth(100)
        self._clear_btn.setEnabled(False)
        self._clear_btn.setStyleSheet(
            "QPushButton { background:#1a0a0d; border:1px solid #e05c6a88; color:#e05c6a;"
            " font-size:12px; font-weight:700; border-radius:5px; }"
            "QPushButton:hover  { background:#2e1015; border-color:#e05c6a; color:#ffffff; }"
            "QPushButton:disabled { background:#0d1320; color:#3a4560; border-color:#1a2535; }"
        )
        self._clear_btn.clicked.connect(self._zone.clear_done)
        ct_lay.addWidget(self._clear_btn)

        ct_lay.addStretch()

        self._summary = QLabel("")
        self._summary.setStyleSheet("color:#4e5f80; font-size:11px;")
        ct_lay.addWidget(self._summary)

        lay.addWidget(ctrl)

        self._refresh_combo()

    def _refresh_combo(self):
        self._combo.clear()
        self._combo.addItem("— select target —", None)
        for c in _load_conns():
            label = f"{c.get('db_type','db').upper()}  {c.get('name','')}"
            self._combo.addItem(label, c)

    def _on_set_target(self):
        conn = self._combo.currentData()
        if conn is None:
            return
        self._tgt_conn = conn
        name = conn.get("name", "")
        self._status.setText(f"  ✓  Target: {conn.get('db_type','').upper()} — {name}")
        self._status.setStyleSheet(
            "color:#9d6fff; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )
        self._refresh_controls()

    def _refresh_controls(self):
        items = self._zone.queue_items()
        pending = [i for i in items if i.status == "PENDING"]
        done    = [i for i in items if i.status in ("DONE", "FAILED", "SKIPPED")]
        self._migrate_btn.setEnabled(bool(pending) and self._tgt_conn is not None)
        self._clear_btn.setEnabled(bool(done))
        total = len(items)
        if total:
            d = sum(1 for i in items if i.status == "DONE")
            f = sum(1 for i in items if i.status == "FAILED")
            self._summary.setText(f"{total} queued · {d} done · {f} failed")
        else:
            self._summary.setText("")

    def _on_migrate(self):
        if not self._tgt_conn:
            QMessageBox.warning(self, "No Target", "Please select a target connection first.")
            return
        items = [i for i in self._zone.queue_items() if i.status == "PENDING"]
        if not items:
            return

        self._migrate_btn.setEnabled(False)
        self._migrate_btn.setText("⏳  Running…")
        self._status.setText(f"  Migrating {len(items)} object(s)…")
        self._status.setStyleSheet(
            "color:#f5a623; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )

        self._worker = _MigrateWorker(items, self._tgt_conn, self)
        self._worker.item_status.connect(self._on_item_status)
        self._worker.item_progress.connect(self._on_item_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.start()

    def _on_item_status(self, idx: int, status: str, error: str):
        row = self._zone.get_row(idx)
        if row:
            row.set_status(status, error)

    def _on_item_progress(self, idx: int, done: int, total: int):
        row = self._zone.get_row(idx)
        if row:
            row.set_progress(done, total)

    def _on_finished(self, summary: str):
        self._migrate_btn.setText("▶  Migrate")
        self._status.setText(f"  {summary}")
        ok = "failed" not in summary.lower()
        color = "#2dba6e" if ok else "#e05c6a"
        self._status.setStyleSheet(
            f"color:{color}; font-size:11px; background:#080c14;"
            " border-bottom:1px solid #0d1018; padding-left:10px;"
        )
        self._refresh_controls()

    def refresh_connections(self):
        self._refresh_combo()


# ── Book spine (centre divider) ────────────────────────────────────────────────
class _Spine(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedWidth(10)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("background: #080b11;")

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        # Draw a thin glowing vertical line (the spine)
        grad_pen = QPen(QColor("#1a2a40"), 1)
        p.setPen(grad_pen)
        cx = self.width() // 2
        p.drawLine(cx, 0, cx, self.height())
        # Glow overlay
        p.setPen(QPen(QColor("#f9731618"), 3))
        p.drawLine(cx, 0, cx, self.height())
        p.end()


# ── Main page ──────────────────────────────────────────────────────────────────
class DBExplorerPage(QWidget):
    """
    The DB Explorer page — open-book drag-and-drop object migrator.
    Add this as a tab in the main window without touching any existing code.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._build()

    def _build(self):
        self.setStyleSheet("background:#080b11;")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._src = _SourcePanel()
        self._tgt = _TargetPanel()
        self._spine = _Spine()

        lay.addWidget(self._src, 1)
        lay.addWidget(self._spine)
        lay.addWidget(self._tgt, 1)

    def refresh_connections(self):
        """Call when the EXPLORER tab becomes visible."""
        self._src.refresh_connections()
        self._tgt.refresh_connections()
