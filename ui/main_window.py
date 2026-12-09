"""
DBMigrate Pro — Main Window.
Dark-themed PyQt6 application with:
  - Left sidebar: DB type palette (drag to canvas)
  - Center: Migration canvas (drag & drop pipeline builder)
  - Right panel: Connection config + table selector
  - Bottom bar: Live migration progress
"""
import threading

# Module level on purpose. This file imported loguru locally inside each
# function that needed it, and a logger.info() added to _on_flash_clicked
# without its own import raised NameError at the point the migration starts —
# only on the branch where CDC tables had been selected, so the feature broke
# on exactly the path it was built for. The local imports elsewhere still
# work; this makes the name available whether or not one is remembered.
from loguru import logger

from PyQt6.QtCore import QMimeData, QPointF, Qt, QThread, QTimer, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QDrag, QFont, QPalette, QPixmap
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
    QFormLayout, QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressBar,
    QPushButton, QSizePolicy, QSpinBox, QSplitter, QStackedWidget, QStatusBar,
    QTabWidget, QTextEdit, QTreeWidget, QVBoxLayout, QWidget,
)

from .object_browser import ObjectBrowserPanel
from .cdc_panel import CDCPanel
from .migration_panel import MigrationPanel
from .db_explorer import DBExplorerPage
from .autopilot_panel import AutoPilotPanel
from .migration_history_panel import MigrationHistoryPanel
from .performance_panel import PerformancePanel
from .advisor_panel import AdvisorPanel
from .diagnostics_panel import DiagnosticsPanel

from .task_panel import TaskPanel
from .scheduler_panel import SchedulerPanel
from .type_map_editor import TypeMapEditor
from .project_dialog import NewProjectDialog, OpenProjectDialog
from .email_settings_dialog import EmailSettingsDialog

from .canvas import MigrationCanvas
from .nodes import DB_ICONS, DBNode

from core.project_store import ProjectStore, ProjectMeta
from core.task_manager import TaskManager
from core.scheduler import MigrationScheduler


# ── Dark palette ──────────────────────────────────────────────
def apply_dark_theme(app: QApplication) -> None:
    """Apply the digital clean theme. All design tokens live in ui/theme.py."""
    from .theme import apply_theme
    apply_theme(app)


# ─────────────────────────────────────────────────────────────────────────────
# Safety wrapper — prevents app crashes on unhandled exceptions in UI handlers
# ─────────────────────────────────────────────────────────────────────────────

def _safe_handler(fn):
    """Decorator: catch exceptions in UI button handlers, show error dialog instead of crash."""
    from functools import wraps
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception as exc:
            import traceback
            tb = traceback.format_exc()
            from loguru import logger
            logger.error(f"UI handler {fn.__name__} failed:\n{tb}")
            try:
                QMessageBox.warning(
                    self if hasattr(self, 'windowTitle') else None,
                    f"Error in {fn.__name__}",
                    f"{type(exc).__name__}: {exc}\n\nThe application will continue.",
                )
            except Exception:
                pass
    return wrapper


# ─────────────────────────────────────────────────────────────────────────────
# Transform Rules Dialog
# ─────────────────────────────────────────────────────────────────────────────

class _TransformDialog(QDialog):
    """
    Dialog for configuring a Transform node placed between source and target.

    Rules
    ─────
    SQL Filter      WHERE clause appended to source SELECT — filters which rows
                    are extracted (e.g. "STATUS = 'ACTIVE' AND REGION = 'EU'").

    Column Rename   Map source column names → target column names.
                    Format: one "SOURCE_COL = TARGET_COL" per line.
                    Useful when source/target schemas differ in naming.

    Type Cast       Force a column to a specific target type.
                    Format: one "COLUMN_NAME = target_type" per line
                    (e.g. "AMOUNT = NUMERIC(18,4)" or "FLAGS = TEXT").

    Rules are stored on the TransformNode as `node.rules` dict and displayed
    as summary lines on the canvas node.  The migration engine reads them
    from the canvas edge context before building the extraction SQL.
    """

    _STYLE = """
        QDialog    { background:#0d1018; }
        QLabel     { color:#b8c2d8; font-size:10px; }
        QTextEdit  { background:#07090f; border:1px solid #1e2535;
                     color:#dce3f0; font-family:'Consolas','JetBrains Mono',monospace;
                     font-size:11px; border-radius:4px; }
        QTextEdit:focus { border-color:#f97316; }
        QGroupBox  { border:1px solid #1e2535; border-radius:6px;
                     margin-top:8px; color:#6b7591; font-size:9px; }
        QGroupBox::title { padding:0 4px; }
        QPushButton {
            background:#121620; border:1px solid #232a38;
            border-radius:5px; padding:5px 14px; color:#8e9ab5;
        }
        QPushButton:hover { background:#181d28; color:#dce3f0; }
        QPushButton#ok_btn {
            background:qlineargradient(x1:0,y1:0,x2:1,y2:0,
                stop:0 #f97316,stop:1 #008fb3);
            color:#080b11; font-weight:bold; border:none;
        }
        QPushButton#ok_btn:hover { background:#f97316; }
    """

    _CLIP_STYLE = (
        "QPushButton {{ background:{bg}; border:1px solid {bc}; "
        "color:{fg}; font-size:9px; font-weight:bold; border-radius:4px; "
        "padding:3px 8px; min-width:50px; }}"
        "QPushButton:hover {{ background:{bgh}; border-color:{fg}; }}"
    )

    def __init__(self, parent=None, existing_rules: dict = None):
        super().__init__(parent)
        self.setWindowTitle("Transform Rules — SQL Query Builder")
        self.setMinimumSize(750, 620)
        self.resize(850, 680)
        self.setStyleSheet(self._STYLE)
        self._build_ui()
        if existing_rules:
            self._filter_edit.setPlainText(existing_rules.get("sql_filter", ""))
            renames = existing_rules.get("col_rename", {})
            self._rename_edit.setPlainText(
                "\n".join(f"{s} = {d}" for s, d in renames.items())
            )
            casts = existing_rules.get("type_cast", {})
            self._cast_edit.setPlainText(
                "\n".join(f"{c} = {t}" for c, t in casts.items())
            )
            self._join_edit.setPlainText(existing_rules.get("join_clause", ""))
            self._subquery_edit.setPlainText(existing_rules.get("subquery", ""))

    def _insert_snippet(self, editor, text):
        """Insert a SQL snippet at the cursor position in the given editor."""
        cursor = editor.textCursor()
        cursor.insertText(text)
        editor.setFocus()

    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setSpacing(8)
        lay.setContentsMargins(16, 16, 16, 12)

        # ── Header ────────────────────────────────────────────────────────
        hdr = QLabel("SQL Transform Rules")
        hdr.setStyleSheet("color:#f97316; font-size:16px; font-weight:bold;")
        lay.addWidget(hdr)
        intro = QLabel(
            "Build extraction filters, joins, and subqueries. "
            "Click clause buttons to insert SQL snippets at the cursor."
        )
        intro.setStyleSheet("color:#6b7591; font-size:9px;")
        intro.setWordWrap(True)
        lay.addWidget(intro)

        # ══════════════════════════════════════════════════════════════════
        # SQL WHERE Filter — with clause buttons
        # ══════════════════════════════════════════════════════════════════
        grp1 = QGroupBox("SQL Row Filter  (WHERE clause)")
        g1l = QVBoxLayout(grp1)

        # Clause buttons row
        btn_row1 = QHBoxLayout()
        btn_row1.setSpacing(4)
        _cs = self._CLIP_STYLE
        clauses = [
            ("WHERE",    " WHERE ",           "#0d1f3a", "#1a56db55", "#79c0ff", "#0f2c52"),
            ("AND",      " AND ",             "#0d1f3a", "#1a56db55", "#79c0ff", "#0f2c52"),
            ("OR",       " OR ",              "#0d1f3a", "#1a56db55", "#79c0ff", "#0f2c52"),
            ("NOT",      " NOT ",             "#1a0d2a", "#9d6fff44", "#9d6fff", "#2a1540"),
            ("IN (...)",  " IN ()",           "#0d1f3a", "#1a56db55", "#79c0ff", "#0f2c52"),
            ("LIKE",     " LIKE '%%'",        "#1a1a0d", "#d2992244", "#d29922", "#2a2a15"),
            ("NOT LIKE", " NOT LIKE '%%'",    "#1a1a0d", "#d2992244", "#d29922", "#2a2a15"),
            ("BETWEEN",  " BETWEEN  AND ",    "#0d2a10", "#2dff9f44", "#2dff9f", "#153a18"),
            ("IS NULL",  " IS NULL",          "#1a0d0d", "#f8514944", "#f85149", "#2a1515"),
            ("IS NOT NULL"," IS NOT NULL",    "#1a0d0d", "#f8514944", "#f85149", "#2a1515"),
            ("EXISTS",   " EXISTS (SELECT 1 FROM  WHERE )", "#0d1f3a", "#1a56db55", "#79c0ff", "#0f2c52"),
        ]
        for label, snippet, bg, bc, fg, bgh in clauses:
            btn = QPushButton(label)
            btn.setFixedHeight(24)
            btn.setStyleSheet(_cs.format(bg=bg, bc=bc, fg=fg, bgh=bgh))
            btn.clicked.connect(lambda _, s=snippet: self._insert_snippet(self._filter_edit, s))
            btn_row1.addWidget(btn)
        btn_row1.addStretch()
        g1l.addLayout(btn_row1)

        # Comparison operators row
        btn_row2 = QHBoxLayout()
        btn_row2.setSpacing(4)
        ops = [
            ("=",  " = "),  ("!=", " != "), (">",  " > "),  ("<",  " < "),
            (">=", " >= "), ("<=", " <= "),
            ("( )", " () "),
        ]
        for label, snippet in ops:
            btn = QPushButton(label)
            btn.setFixedHeight(22)
            btn.setFixedWidth(36)
            btn.setStyleSheet(
                "QPushButton { background:#121620; border:1px solid #2c3547; "
                "color:#8e9ab5; font-size:10px; font-weight:bold; border-radius:3px; }"
                "QPushButton:hover { background:#1b2133; color:#f97316; }"
            )
            btn.clicked.connect(lambda _, s=snippet: self._insert_snippet(self._filter_edit, s))
            btn_row2.addWidget(btn)
        btn_row2.addStretch()
        g1l.addLayout(btn_row2)

        self._filter_edit = QTextEdit()
        self._filter_edit.setMinimumHeight(80)
        self._filter_edit.setPlaceholderText(
            "e.g.  status = 'ACTIVE' AND region IN ('US', 'EU')\n"
            "      AND created_at >= '2024-01-01'\n"
            "      AND product_id BETWEEN 100 AND 500\n"
            "      AND name LIKE '%corp%'"
        )
        g1l.addWidget(self._filter_edit)
        lay.addWidget(grp1)

        # ══════════════════════════════════════════════════════════════════
        # JOIN clause
        # ══════════════════════════════════════════════════════════════════
        grp_join = QGroupBox("JOIN Clause  (optional — join with other tables)")
        gjl = QVBoxLayout(grp_join)

        join_btns = QHBoxLayout()
        join_btns.setSpacing(4)
        joins = [
            ("INNER JOIN",       "INNER JOIN  ON . = ."),
            ("LEFT JOIN",        "LEFT JOIN  ON . = ."),
            ("RIGHT JOIN",       "RIGHT JOIN  ON . = ."),
            ("FULL OUTER JOIN",  "FULL OUTER JOIN  ON . = ."),
            ("CROSS JOIN",       "CROSS JOIN "),
        ]
        for label, snippet in joins:
            btn = QPushButton(label)
            btn.setFixedHeight(24)
            btn.setStyleSheet(_cs.format(
                bg="#0d2a10", bc="#2dff9f44", fg="#2dff9f", bgh="#153a18"))
            btn.clicked.connect(lambda _, s=snippet: self._insert_snippet(self._join_edit, s))
            join_btns.addWidget(btn)
        join_btns.addStretch()
        gjl.addLayout(join_btns)

        self._join_edit = QTextEdit()
        self._join_edit.setMinimumHeight(55)
        self._join_edit.setPlaceholderText(
            "e.g.  INNER JOIN departments d ON e.dept_id = d.id\n"
            "      LEFT JOIN managers m ON e.manager_id = m.id"
        )
        gjl.addWidget(self._join_edit)
        lay.addWidget(grp_join)

        # ══════════════════════════════════════════════════════════════════
        # Subquery / Inner Query
        # ══════════════════════════════════════════════════════════════════
        grp_sub = QGroupBox("Subquery / Inner Query  (optional)")
        gsl = QVBoxLayout(grp_sub)

        sub_btns = QHBoxLayout()
        sub_btns.setSpacing(4)
        subs = [
            ("IN (SELECT...)",  "IN (SELECT  FROM  WHERE )"),
            ("NOT IN (SELECT...)", "NOT IN (SELECT  FROM  WHERE )"),
            ("EXISTS (SELECT...)", "EXISTS (SELECT 1 FROM  WHERE )"),
            ("(SELECT...)",     "(SELECT  FROM  WHERE )"),
        ]
        for label, snippet in subs:
            btn = QPushButton(label)
            btn.setFixedHeight(24)
            btn.setStyleSheet(_cs.format(
                bg="#1a1a0d", bc="#d2992244", fg="#d29922", bgh="#2a2a15"))
            btn.clicked.connect(lambda _, s=snippet: self._insert_snippet(self._subquery_edit, s))
            sub_btns.addWidget(btn)
        sub_btns.addStretch()
        gsl.addLayout(sub_btns)

        self._subquery_edit = QTextEdit()
        self._subquery_edit.setMinimumHeight(50)
        self._subquery_edit.setPlaceholderText(
            "e.g.  product_id IN (SELECT id FROM products WHERE category = 'Electronics')"
        )
        gsl.addWidget(self._subquery_edit)
        lay.addWidget(grp_sub)

        # ══════════════════════════════════════════════════════════════════
        # Column Rename + Type Cast (side by side)
        # ══════════════════════════════════════════════════════════════════
        side_row = QHBoxLayout()
        side_row.setSpacing(8)

        # Column Rename
        grp2 = QGroupBox("Column Rename")
        g2l = QVBoxLayout(grp2)
        self._rename_edit = QTextEdit()
        self._rename_edit.setMinimumHeight(60)
        self._rename_edit.setPlaceholderText("EMPNO = employee_id\nDEPTNO = department_id")
        g2l.addWidget(self._rename_edit)
        side_row.addWidget(grp2)

        # Type Cast
        grp3 = QGroupBox("Type Cast")
        g3l = QVBoxLayout(grp3)
        self._cast_edit = QTextEdit()
        self._cast_edit.setMinimumHeight(60)
        self._cast_edit.setPlaceholderText("SALARY = NUMERIC(18,4)\nFLAGS = TEXT")
        g3l.addWidget(self._cast_edit)
        side_row.addWidget(grp3)

        lay.addLayout(side_row)

        # ── Buttons ────────────────────────────────────────────────────────
        btn_row = QHBoxLayout()
        clear_btn = QPushButton("Clear All")
        clear_btn.setStyleSheet("color:#f85149;")
        clear_btn.clicked.connect(self._clear_all)
        btn_row.addWidget(clear_btn)
        btn_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        ok_btn = QPushButton("Apply Transform")
        ok_btn.setObjectName("ok_btn")
        ok_btn.setDefault(True)
        ok_btn.clicked.connect(self.accept)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(ok_btn)
        lay.addLayout(btn_row)

    def _clear_all(self):
        self._filter_edit.clear()
        self._join_edit.clear()
        self._subquery_edit.clear()
        self._rename_edit.clear()
        self._cast_edit.clear()

    def get_rules(self) -> dict:
        """Return parsed transform rules dict."""
        sql_filter = self._filter_edit.toPlainText().strip()

        col_rename = {}
        for line in self._rename_edit.toPlainText().splitlines():
            line = line.strip()
            if "=" in line:
                src, _, dst = line.partition("=")
                src, dst = src.strip(), dst.strip()
                if src and dst:
                    col_rename[src] = dst

        type_cast = {}
        for line in self._cast_edit.toPlainText().splitlines():
            line = line.strip()
            if "=" in line:
                col, _, dtype = line.partition("=")
                col, dtype = col.strip(), dtype.strip()
                if col and dtype:
                    type_cast[col] = dtype

        join_clause = self._join_edit.toPlainText().strip()
        subquery = self._subquery_edit.toPlainText().strip()

        # Combine subquery into sql_filter if present
        if subquery:
            if sql_filter:
                sql_filter += " AND " + subquery
            else:
                sql_filter = subquery

        return {
            "sql_filter":   sql_filter,
            "join_clause":  join_clause,
            "subquery":     subquery,
            "col_rename":   col_rename,
            "type_cast":    type_cast,
        }


# ── Migration worker thread ───────────────────────────────────
class MigrationWorker(QThread):
    progress       = pyqtSignal(int, int, float, str)  # rows_done, rows_total, rows_per_sec, current_step
    finished       = pyqtSignal(str)                   # status message
    log_line       = pyqtSignal(str)                   # terminal log line
    state_changed  = pyqtSignal(str)                   # "running"|"paused"|"stopping"|"done"|"cancelled"
    # Per-table live update for MigrationPanel
    # (table_name, rows_done, rows_total, speed_rps, elapsed_sec, status, error_msg)
    table_progress = pyqtSignal(str, int, int, float, float, str, str)

    #: What a run migrates — chosen in the object picker.
    #:   "data"   — structure + rows (phases 1–4)
    #:   "schema" — structure only: tables created empty, then keys, indexes,
    #:              FKs, triggers, sequences and selected code (phases 1–4,
    #:              phase 1 without rows)
    #:   "code"   — PL/SQL → PL/pgSQL for the selected code objects only
    #:              (phase 4); no tables needed
    SCOPES = ("data", "schema", "code")

    def __init__(self, base_config, src_tables: list, tgt_tables: list,
                 embed_related: bool = False, recreate_tables=None,
                 scope: str = "data", verify_content: bool = False, ai_repair: bool = False,
                 native_division: bool = False):
        """
        base_config : MigrationConfig with source_table/target_table as placeholder.
        src_tables  : source table names in the original source-DB case
                      (Oracle UPPERCASE, PG lowercase).
        tgt_tables  : target table names normalised for the target DB
                      (PostgreSQL folds to lowercase).
        embed_related : document targets only — after the flat load, fold 1:N
                      child collections into their parent as nested arrays.
        Both lists are zipped together — they must have the same length.
        recreate_tables : target tables the user confirmed (in the object
                      picker) to drop and re-create; only these run with
                      drop_target_if_exists. Every other table keeps the
                      engine's refuse-to-duplicate guard.
        """
        super().__init__()
        self._base_config  = base_config
        self._recreate     = {t.lower() for t in (recreate_tables or [])}
        self._scope        = scope if scope in self.SCOPES else "data"
        # Read every loaded table back from both databases and compare each
        # row's fingerprint (core.content_verify) after the load phase.
        self._verify_content = bool(verify_content)
        # Failed code objects go to the AI repair agent (sandbox-tested
        # suggestions saved for review; nothing applied).
        self._ai_repair = bool(ai_repair)
        # "/" as PostgreSQL divides (faster) instead of Oracle's exact quotient
        # (ora_div; catalog SEM-20).
        self._native_division = bool(native_division)
        self._verify_queue: list = []          # (src_tbl, tgt_tbl) loaded OK
        self._src_tables   = src_tables
        self._tgt_tables   = tgt_tables
        self._embed_related = embed_related
        self._pause_event  = threading.Event()
        self._pause_event.set()   # not paused — event is "set" = running
        self._stop_flag    = False
        #: target table -> rows loaded, for the per-table summary
        self._table_rows: dict[str, int] = {}
        #: target table -> {"insert","update","delete"} applied by CDC, filled
        #: by the CDC side when a run has a capture phase
        self._table_cdc: dict[str, dict] = {}

    # ── Pause / resume / stop API (called from main thread) ──────
    def pause(self):
        """Block the worker before the next table starts."""
        self._pause_event.clear()
        self.state_changed.emit("paused")

    def resume(self):
        """Unblock the worker after a pause."""
        self._pause_event.set()
        self.state_changed.emit("running")

    def request_stop(self):
        """Ask the worker to stop gracefully after the current table finishes."""
        self._stop_flag = True
        self._pause_event.set()   # wake up if paused so it can see the stop flag
        self.state_changed.emit("stopping")

    def run(self):
        try:
            self._run_impl()
        except Exception as exc:
            import traceback
            self.log_line.emit(f"[FATAL] Migration crashed: {exc}")
            self.log_line.emit(traceback.format_exc()[:500])
            self.state_changed.emit("done")
            self.finished.emit(f"Migration failed: {exc}")

    def _run_impl(self):
        from core.engine import FlashMigrationEngine
        from dataclasses import replace as dc_replace
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import time as _time

        from connectors import is_document_target

        self.state_changed.emit("running")
        from schema.transpiler import set_division_mode
        set_division_mode("native" if self._native_division else "oracle")
        if self._native_division:
            self.log_line.emit("[CODE]  Division: PostgreSQL native (faster; quotients keep about 16-20 digits, Oracle keeps 38-40)")
        if self._scope == "code":
            self._run_code_only()
            return
        # Same engine on both sides: nothing to convert. The generic path maps
        # types and transpiles code for a *different* target — Oracle → Oracle
        # through it turned every column into TEXT and ran PL/pgSQL on Oracle.
        _fam = self._homogeneous_family()
        if _fam:
            self._run_homogeneous(_fam)
            return
        if (self._base_config.source_db_type == "oracle"
                and self._base_config.target_db_type.lower() == "postgres"):
            self._check_collation()
        total_rows    = 0
        errors        = []
        n_tables      = len(self._src_tables)
        stopped_early = False
        wall_t0       = _time.perf_counter()
        # Collected target CREATE TABLE DDLs — written to 02_tables.sql post-Phase 1
        # (see _save_table_ddls)
        table_ddls: list[tuple[str, str]] = []   # [(target_table, ddl), ...]

        # Document target (MongoDB): the engine builds collections + indexes and
        # validates the document count inline (Phase 1). The relational
        # Phases 2–4 (post-data DDL, sequence sync, PL/SQL transpilation) have
        # no meaning here and would fail against Mongo, so they're skipped.
        _doc_target = is_document_target(self._base_config.target_db_type)
        # [(target_collection, rows_loaded, target_row_count, count_match, indexes_created)]
        doc_verifications: list[tuple] = []

        # ── Per-table worker (runs in thread pool) ─────────────────────────
        def _run_one(idx: int, src_tbl: str, tgt_tbl: str):
            """Migrate a single table.  Returns MigrationStats or None if stopped."""
            import time as _t
            self._pause_event.wait()
            if self._stop_flag:
                return None

            recreate = tgt_tbl.lower() in self._recreate
            cfg = dc_replace(
                self._base_config,
                source_table=src_tbl,
                target_table=tgt_tbl,
                skip_post_data=True,   # deferred — applied in PHASE 2 after all data
                drop_target_if_exists=recreate or self._base_config.drop_target_if_exists,
                schema_only=self._scope == "schema",
            )
            engine = FlashMigrationEngine(cfg)
            label  = f"{src_tbl} → {tgt_tbl}" if src_tbl != tgt_tbl else src_tbl
            if recreate:
                self.log_line.emit(f"[RECREATE] {tgt_tbl}: dropping the existing target "
                                   f"table and re-creating it from the source")
            tbl_start = _t.perf_counter()

            # Signal: table is now RUNNING
            self.table_progress.emit(tgt_tbl, 0, 0, 0.0, 0.0, "RUNNING", "")
            self.log_line.emit(
                f"[START]  {label}"
            )

            def on_progress(stats):
                elapsed = _t.perf_counter() - tbl_start
                self.table_progress.emit(
                    tgt_tbl,
                    stats.rows_loaded,
                    stats.total_rows,
                    stats.throughput_rows_per_sec,
                    elapsed,
                    "RUNNING",
                    "",
                )
                self.progress.emit(
                    stats.rows_loaded,
                    stats.total_rows,
                    stats.throughput_rows_per_sec,
                    f"[{idx}/{n_tables}] {label}",
                )

            engine.on_progress(on_progress)
            return engine.run()

        # ══════════════════════════════════════════════════════════════════
        # PHASE 1 — Parallel data migration (post-data deferred)
        #   Each table's FKs / indexes / triggers are NOT applied yet.
        #   This lets the bulk-loader skip FK constraint checks entirely,
        #   giving maximum throughput and preventing FK violations when
        #   referenced tables are loaded in parallel.
        # ══════════════════════════════════════════════════════════════════
        parallel = min(n_tables, 4)
        pairs    = list(enumerate(zip(self._src_tables, self._tgt_tables), 1))

        if self._scope == "schema":
            self.log_line.emit(
                f"[PHASE 1/4]  Creating table structures — metadata only, no rows "
                f"({n_tables} table(s))"
            )
        else:
            self.log_line.emit(
                f"[PHASE 1/4]  Bulk data load  ({n_tables} table(s), "
                f"FK & trigger constraints deferred until all data is loaded)"
            )

        with ThreadPoolExecutor(max_workers=parallel,
                                thread_name_prefix="tbl_migrator") as pool:
            future_map = {
                pool.submit(_run_one, i, s, t): (i, s, t)
                for i, (s, t) in pairs
            }

            for fut in as_completed(future_map):
                i, src_tbl, tgt_tbl = future_map[fut]
                if self._stop_flag:
                    stopped_early = True
                    continue
                try:
                    stats = fut.result()
                    if stats is None:
                        stopped_early = True
                        self.table_progress.emit(tgt_tbl, 0, 0, 0.0, 0.0, "QUEUED", "")
                        continue
                    total_rows += stats.rows_loaded
                    # Per-table counts for the summary. A single grand total
                    # cannot tell you which table came up short, which is the
                    # question asked the moment the numbers look wrong.
                    self._table_rows[tgt_tbl] = stats.rows_loaded
                    if getattr(stats, "target_ddl", ""):
                        table_ddls.append((tgt_tbl, stats.target_ddl))
                    if stats.error:
                        err_msg = str(stats.error)
                        errors.append(f"{tgt_tbl}: {err_msg}")
                        self.table_progress.emit(
                            tgt_tbl, stats.rows_loaded, stats.total_rows,
                            0.0, stats.elapsed_sec, "FAILED", err_msg
                        )
                        self.log_line.emit(
                            f"[FAILED] {tgt_tbl}  {stats.rows_loaded:,} rows"
                            f"  {stats.elapsed_sec:.1f}s  —  {err_msg}"
                        )
                    else:
                        _detail = ""
                        if _doc_target:
                            _cm = getattr(stats, "count_match", None)
                            _trc = getattr(stats, "target_row_count", None)
                            _ixc = getattr(stats, "indexes_created", 0)
                            doc_verifications.append(
                                (tgt_tbl, stats.rows_loaded, _trc, _cm, _ixc)
                            )
                            if _cm is True:
                                _detail = f"✓ {_trc:,} docs match · {_ixc} index(es)"
                            elif _cm is False:
                                _detail = (
                                    f"⚠ count mismatch: loaded {stats.rows_loaded:,}, "
                                    f"collection has {_trc:,}"
                                )
                        else:
                            # Relational targets: show the row count check on the
                            # DONE line too. A mismatch now lands in stats.error
                            # and is reported as FAILED above, so reaching here
                            # with count_verified False means the check could not
                            # run — which must not read as a verified load.
                            _cv = getattr(stats, "count_verified", None)
                            _trc = getattr(stats, "target_row_count", None)
                            if self._scope == "schema":
                                _detail = "structure created — no data (metadata only)"
                            elif _cv is True and _trc is not None:
                                _detail = f"✓ {_trc:,} rows verified on both sides"
                            elif _cv is False:
                                _detail = "⚠ row count NOT verified — run validate-all"
                        # The denominator while loading is Oracle's
                        # ALL_TABLES.NUM_ROWS, an optimiser statistic rather
                        # than a count — stale until the next stats gather, and
                        # null on a table never analysed. On this schema it was
                        # six months old and wrong on four tables, so a finished
                        # load displayed "98K / 100K  DONE" and read as 2,000
                        # lost rows when every row was present. Once the row
                        # count has been verified, show the verified figure:
                        # the estimate has served its purpose and is now the
                        # least accurate number on screen.
                        _total = stats.total_rows
                        if (getattr(stats, "count_verified", None) is True
                                and getattr(stats, "source_row_count", None) is not None):
                            _total = stats.source_row_count
                        self.table_progress.emit(
                            tgt_tbl, stats.rows_loaded, _total,
                            stats.throughput_rows_per_sec, stats.elapsed_sec, "DONE", _detail
                        )
                        self.log_line.emit(
                            f"[DONE]   {tgt_tbl}  {stats.rows_loaded:,} rows"
                            f"  {stats.elapsed_sec:.1f}s"
                            f"  {stats.throughput_rows_per_sec:,.0f} rows/s"
                            + (f"  —  {_detail}" if _detail else "")
                        )
                        if not _doc_target and self._scope == "data":
                            self._verify_queue.append((src_tbl, tgt_tbl))
                except Exception as exc:
                    err_msg = str(exc)
                    errors.append(f"{tgt_tbl}: {err_msg}")
                    self.table_progress.emit(tgt_tbl, 0, 0, 0.0, 0.0, "FAILED", err_msg)
                    self.log_line.emit(f"[FAILED] {tgt_tbl}  {err_msg}")

        # ══════════════════════════════════════════════════════════════════
        # Save table CREATE DDLs collected from each engine.run() into
        # 02_schema_ddl/02_tables.sql.
        # Done before Phase 2 so a crash in post-data still leaves a
        # complete table-DDL artifact for the client handover.
        # ══════════════════════════════════════════════════════════════════
        self._save_table_ddls(table_ddls)

        if (self._verify_content and self._verify_queue and not self._stop_flag
                and self._base_config.source_db_type == "oracle"):
            errors.extend(self._verify_contents())

        if _doc_target:
            # Document target: indexes + count validation already ran inline
            # in the engine (Phase 1). Relational post-data / sequences / code
            # objects don't apply to MongoDB — skip Phases 2–4.
            _ok = sum(1 for v in doc_verifications if v[3] is True)
            _idx = sum(v[4] or 0 for v in doc_verifications)
            self.log_line.emit(
                f"[VERIFY]  Document target — {_ok}/{len(doc_verifications)} "
                f"collection(s) count-matched, {_idx} index(es) built. "
                f"Relational post-data (Phases 2–4) skipped."
            )
            for tbl, loaded, trc, cm, ixc in doc_verifications:
                if cm is False:
                    self.log_line.emit(
                        f"[VERIFY]  ⚠ {tbl}: loaded {loaded:,} but collection "
                        f"has {trc:,} — investigate rejected documents."
                    )
            # Optional post-load embedding: fold 1:N children into parents.
            if self._embed_related and not self._stop_flag:
                self._run_document_embedding()
        elif not self._stop_flag:
            # ══════════════════════════════════════════════════════════════
            # PHASE 2 — Apply post-data objects for ALL tables together
            #   Now all rows exist → FK references can be safely validated.
            #   This phase creates indexes, primary keys, foreign keys,
            #   triggers and comments on every target table.
            # ══════════════════════════════════════════════════════════════
            self.log_line.emit(
                f"[PHASE 2/4]  Applying indexes, foreign keys & triggers "
                f"for {n_tables} table(s)…"
            )
            self._apply_post_data_all()

            # ══════════════════════════════════════════════════════════════
            # PHASE 3 — Sequence synchronisation
            #   Set every target sequence's current value to ≥ the maximum
            #   already-loaded ID so that future INSERTs don't collide.
            # ══════════════════════════════════════════════════════════════
            self.log_line.emit("[PHASE 3/4]  Synchronising sequences…")
            self._sync_sequences()

            # ══════════════════════════════════════════════════════════════
            # PHASE 4 — Code objects (Oracle → PG transpilation)
            # ══════════════════════════════════════════════════════════════
            if not self._stop_flag and self._base_config.source_db_type == "oracle":
                self.log_line.emit(
                    "[PHASE 4/4]  Migrating stored procedures, functions & triggers…"
                )
                self._migrate_code_objects()

        # ══════════════════════════════════════════════════════════════════
        # Comparison report — generated regardless of stop/error state
        # ══════════════════════════════════════════════════════════════════
        self.log_line.emit("[REPORT]  Generating source-to-target comparison report…")
        report_path = self._generate_comparison_report()
        if report_path:
            self.log_line.emit(f"[REPORT]  Saved → {report_path}")

        # ══════════════════════════════════════════════════════════════════
        # Final summary — save comprehensive report to project directory
        # ══════════════════════════════════════════════════════════════════
        self._save_final_summary(
            n_tables, total_rows, errors,
            doc_verifications=doc_verifications if _doc_target else None,
        )

        # Wall-clock time covers all tables (parallel), not sum of each
        total_time = _time.perf_counter() - wall_t0

        speed = total_rows / total_time if total_time > 0 else 0
        if stopped_early:
            completed = sum(
                1 for fut in future_map
                if fut.done() and fut.exception() is None and fut.result() is not None
            )
            msg = (
                f"Stopped — {completed}/{n_tables} table(s) completed, "
                f"{total_rows:,} rows in {total_time:.1f}s "
                f"({speed:,.0f} rows/s)"
            )
        elif errors:
            msg = (
                f"Finished with errors ({len(errors)}/{n_tables} failed): "
                + "; ".join(errors)
            )
        else:
            msg = (
                f"Done: {n_tables} table(s), "
                f"{total_rows:,} rows in {total_time:.1f}s "
                f"({speed:,.0f} rows/s)"
            )

        # Log comprehensive migration summary
        self.log_line.emit("")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self.log_line.emit("  MIGRATION SUMMARY")
        self.log_line.emit("═══════════════════════════════════════════════════")
        if _doc_target:
            _ok = sum(1 for v in doc_verifications if v[3] is True)
            _idx = sum(v[4] or 0 for v in doc_verifications)
            _docs = sum((v[2] or 0) for v in doc_verifications)
            self.log_line.emit(f"  Target:          MongoDB (document)")
            self.log_line.emit(f"  Collections:     {n_tables}")
            self.log_line.emit(f"  Documents:       {_docs:,}")
            self.log_line.emit(f"  Count verified:  {_ok}/{len(doc_verifications)} matched")
            self.log_line.emit(f"  Indexes built:   {_idx}")
            self.log_line.emit(f"  Errors:          {len(errors)}")
            self.log_line.emit(f"  Time:            {total_time:.1f}s ({speed:,.0f} rows/s)")
        else:
            pdt = getattr(self, '_post_data_totals', {})
            cdt = getattr(self, '_code_totals', {})
            self.log_line.emit(f"  Tables:          {n_tables}")
            self.log_line.emit(f"  Rows migrated:   {total_rows:,}")
            self.log_line.emit(f"  Primary keys:    {pdt.get('pk', 0)}")
            self.log_line.emit(f"  Indexes:         {pdt.get('idx', 0)}")
            self.log_line.emit(f"  Unique:          {pdt.get('uq', 0)}")
            self.log_line.emit(f"  Check:           {pdt.get('ck', 0)}")
            self.log_line.emit(f"  Foreign keys:    {pdt.get('fk', 0)}")
            if pdt.get('trg_in_code'):
                self.log_line.emit("  Triggers:        with code migration (below)")
            else:
                self.log_line.emit(f"  Triggers:        {pdt.get('trg', 0)}")
            self.log_line.emit(f"  Sequences:       {pdt.get('seq', 0)}")
            self.log_line.emit(f"  Comments:        {pdt.get('cmt', 0)}")
            if pdt.get('failed', 0):
                self.log_line.emit(f"  Not created:     {pdt['failed']} (indexes / keys / "
                                   f"triggers — see [POST] lines)")
            self.log_line.emit(f"  Code applied:    {cdt.get('ok', 0)} + {cdt.get('pkg_ok', 0)} pkg")
            self.log_line.emit(f"  Code manual:     {cdt.get('skipped', 0)}")
            self.log_line.emit(f"  Errors:          {len(errors)}")
            self.log_line.emit(f"  Time:            {total_time:.1f}s ({speed:,.0f} rows/s)")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self._emit_per_table_breakdown()
        self.log_line.emit("")

        self.state_changed.emit("done")
        self.finished.emit(msg)

    # ── Homogeneous migrations (Oracle → Oracle, PostgreSQL → PostgreSQL) ──

    def _homogeneous_family(self) -> str:
        """'oracle' / 'postgres' when both sides are that engine, else ''."""
        from connectors import db_family
        fam = db_family(self._base_config.source_db_type)
        if fam in ("oracle", "postgres") and fam == db_family(self._base_config.target_db_type):
            return fam
        return ""

    def _run_homogeneous(self, family: str) -> None:
        """Copy a schema to the same engine natively: the source's own DDL
        (DBMS_METADATA / the PostgreSQL deparsers), exact values, every object
        kind, then a verification. See core.oracle_native_copy and
        core.pg_fast_copy."""
        import time as _time

        cfg = self._base_config
        t0 = _time.perf_counter()
        tables = list(self._src_tables) or None
        with_data = self._scope != "schema"
        self.log_line.emit(
            f"[NATIVE]  {family.upper()} → {family.upper()}: {cfg.source_schema} → "
            f"{cfg.target_schema} — same engine, copied natively (no conversion)"
            + ("" if with_data else ", structure only")
            + (f", rows WHERE {cfg.where_clause.strip()}"
               if with_data and (getattr(cfg, "where_clause", "") or "").strip() else ""))
        for t in self._tgt_tables:
            self.table_progress.emit(t, 0, 0, 0.0, 0.0, "QUEUED", "")
        try:
            if family == "postgres":
                res = self._run_pg_native(tables, with_data)
            else:
                res = self._run_oracle_native(tables, with_data)
        except Exception as e:
            logger.exception("[NATIVE] homogeneous copy failed")
            self.log_line.emit(f"[FAILED]  {e}")
            self.state_changed.emit("done")
            self.finished.emit(f"Finished with errors: {e}")
            return

        for e in res.errors:
            self.log_line.emit(f"[FAILED]  {e}")
        for x in res.not_copied:
            self.log_line.emit(f"[SKIP]  not copied: {x}")
        for w in getattr(res, "warnings", []):
            self.log_line.emit(f"[WARN]  {w}")
        invalid = getattr(res, "invalid_after", [])
        for x in invalid:
            self.log_line.emit(f"[WARN]  invalid on the target after recompile: {x}")
        verified = getattr(res, "verified", {})
        elapsed = _time.perf_counter() - t0
        self.log_line.emit("")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self.log_line.emit("  MIGRATION SUMMARY (native, same engine)")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self.log_line.emit(f"  Tables:          {res.tables_ok} ok, {res.tables_err} failed")
        self.log_line.emit(f"  Rows migrated:   {res.total_rows:,}")
        self.log_line.emit(f"  DDL not created: {res.ddl_failed}")
        if verified:
            ok = sum(1 for v in verified.values() if v)
            self.log_line.emit(f"  Content check:   {ok}/{len(verified)} tables identical")
        if family == "oracle":
            self.log_line.emit(f"  Invalid objects: {len(invalid)}")
        self.log_line.emit(f"  Not copied:      {len(res.not_copied)} (listed above)")
        self.log_line.emit(f"  Time:            {elapsed:.1f}s")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self.state_changed.emit("done")
        if self._stop_flag:
            msg = f"Stopped — {res.tables_ok} table(s) copied"
        elif res.errors:
            msg = (f"Finished with errors: {res.tables_ok} table(s) copied, "
                   f"{len(res.errors)} problem(s) — see the log")
        else:
            msg = (f"Done: {res.tables_ok} table(s), {res.total_rows:,} rows in "
                   f"{elapsed:.1f}s, every object copied")
        self.finished.emit(msg)

    def _run_pg_native(self, tables, with_data):
        from psycopg.conninfo import make_conninfo

        from core.pg_fast_copy import PgCopyConfig, PgFastCopyEngine

        cfg = self._base_config

        def dsn(c):
            return make_conninfo(host=c.get("host"), port=c.get("port") or 5432,
                                 dbname=c.get("database"),
                                 user=c.get("username") or c.get("user"),
                                 password=c.get("password"))

        engine = None

        def on_progress(ev):
            if self._stop_flag and engine is not None:
                engine.cancel()
            if ev.event == "table_start":
                self.table_progress.emit(ev.table, 0, 0, 0.0, 0.0, "RUNNING", "")
            elif ev.event == "table_done":
                rps = ev.rows_copied / ev.elapsed_s if ev.elapsed_s else 0.0
                self._table_rows[ev.table] = ev.rows_copied
                self.table_progress.emit(ev.table, ev.rows_copied, ev.rows_copied, rps,
                                         ev.elapsed_s, "DONE", "")
                self.log_line.emit(f"[DONE]  {ev.table}: {ev.rows_copied:,} rows")
            elif ev.event == "error":
                self.table_progress.emit(ev.table, 0, 0, 0.0, 0.0, "FAILED", ev.error)

        src_schema, tgt_schema = cfg.source_schema, cfg.target_schema or cfg.source_schema
        engine = PgFastCopyEngine(PgCopyConfig(
            src_dsn=dsn(cfg.source_config), tgt_dsn=dsn(cfg.target_config),
            schemas=[src_schema], tables=tables, workers=8,
            schema_map={src_schema: tgt_schema}, with_data=with_data,
            row_filter=(getattr(cfg, "where_clause", "") or "").strip(),
            on_progress=on_progress))
        return engine.run()

    def _run_oracle_native(self, tables, with_data):
        from connectors import get_connector
        from connectors.base import ConnectionConfig

        from core.oracle_native_copy import OracleNativeCopy

        cfg = self._base_config
        keys = ("host", "port", "database", "username", "password")
        src = get_connector("oracle")(ConnectionConfig(
            **{k: cfg.source_config.get(k) for k in keys}))
        tgt = get_connector("oracle")(ConnectionConfig(
            **{k: cfg.target_config.get(k) for k in keys}))
        src.connect()
        tgt.connect()

        def on_table(table, rows, status):
            ok = status == "OK"
            if ok:
                self._table_rows[table] = rows
            self.table_progress.emit(table, rows, rows, 0.0, 0.0,
                                     "DONE" if ok else "FAILED", "" if ok else status)
            self.log_line.emit(f"[DONE]  {table}: {rows:,} rows" if ok
                               else f"[FAILED]  {table}: {status}")
        try:
            return OracleNativeCopy(
                src._conn, tgt._conn, cfg.source_schema,
                cfg.target_schema or cfg.target_config.get("username") or cfg.source_schema,
                tables=tables, with_data=with_data,
                row_filter=(getattr(cfg, "where_clause", "") or "").strip(),
                log=self.log_line.emit, on_table=on_table).run()
        finally:
            src.disconnect()
            tgt.disconnect()

    #: Column widths for the per-table breakdown, so the header and every row
    #: line up in a proportional-font log view.
    _BRK = "  {name:<28}{initial:>13}{ins:>10}{upd:>10}{dele:>10}{total:>14}"

    def _emit_per_table_breakdown(self) -> None:
        """Per-table counts: what the load moved, and what CDC applied after.

        The summary above gives one grand total, which cannot answer the
        question people actually ask when a number looks wrong — *which*
        table. This breaks it down, and keeps the initial load separate from
        the changes applied on top of it, because a row that arrived in the
        load and a row that arrived as a later INSERT are different facts.
        """
        if not self._table_rows:
            return

        has_cdc = any(self._table_cdc.values())
        self.log_line.emit("")
        self.log_line.emit("  PER-TABLE BREAKDOWN")
        self.log_line.emit(self._BRK.format(
            name="TABLE", initial="INITIAL LOAD", ins="INSERT",
            upd="UPDATE", dele="DELETE", total="TOTAL ROWS"))
        self.log_line.emit("  " + "─" * 83)

        tot_init = tot_i = tot_u = tot_d = 0
        for name in sorted(self._table_rows):
            initial = self._table_rows.get(name, 0)
            cdc = self._table_cdc.get(name) or {}
            ins = int(cdc.get("insert", 0))
            upd = int(cdc.get("update", 0))
            dele = int(cdc.get("delete", 0))
            # Updates do not change the row count; inserts add and deletes
            # remove. Totalling all three would overstate the table.
            total = initial + ins - dele
            tot_init += initial
            tot_i += ins
            tot_u += upd
            tot_d += dele
            self.log_line.emit(self._BRK.format(
                name=name[:28],
                initial=f"{initial:,}",
                ins=f"{ins:,}" if has_cdc else "—",
                upd=f"{upd:,}" if has_cdc else "—",
                dele=f"{dele:,}" if has_cdc else "—",
                total=f"{total:,}"))

        self.log_line.emit("  " + "─" * 83)
        self.log_line.emit(self._BRK.format(
            name=f"{len(self._table_rows)} table(s)",
            initial=f"{tot_init:,}",
            ins=f"{tot_i:,}" if has_cdc else "—",
            upd=f"{tot_u:,}" if has_cdc else "—",
            dele=f"{tot_d:,}" if has_cdc else "—",
            total=f"{tot_init + tot_i - tot_d:,}"))
        if not has_cdc:
            self.log_line.emit(
                "  (no capture phase — INSERT/UPDATE/DELETE apply to CDC only)")

    def _run_code_only(self) -> None:
        """Scope "code": convert the selected PL/SQL objects to PL/pgSQL and
        apply them; no table is created or loaded. The tables they reference
        are expected on the target already (an earlier load, or a
        metadata-only run) — a body that references a missing table is
        reported per object, not hidden."""
        import time as _time
        t0 = _time.perf_counter()
        self.log_line.emit("[CODE ONLY]  Converting selected PL/SQL objects to "
                           "PostgreSQL-compatible PL/pgSQL — no tables are migrated")
        self._migrate_code_objects()
        cdt = getattr(self, "_code_totals", {}) or {}
        applied = cdt.get("ok", 0) + cdt.get("pkg_ok", 0)
        failed = cdt.get("failed", 0) + cdt.get("pkg_fail", 0)
        manual = cdt.get("skipped", 0)
        elapsed = _time.perf_counter() - t0
        self.log_line.emit("")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self.log_line.emit("  CODE MIGRATION SUMMARY")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self.log_line.emit(f"  Applied:         {cdt.get('ok', 0)} + {cdt.get('pkg_ok', 0)} pkg")
        self.log_line.emit(f"  Needs review:    {manual}")
        self.log_line.emit(f"  Failed:          {failed}")
        self.log_line.emit(f"  Time:            {elapsed:.1f}s")
        self.log_line.emit("═══════════════════════════════════════════════════")
        self.state_changed.emit("done")
        if self._stop_flag:
            msg = f"Stopped — {applied} code object(s) applied"
        elif failed:
            msg = (f"Code migration finished with errors: {applied} applied, "
                   f"{failed} failed, {manual} need review")
        else:
            msg = f"Code migration done: {applied} applied, {manual} need review"
        self.finished.emit(msg)

    def _migrate_code_objects(self) -> None:
        """
        After data migration, transpile and apply all PL/SQL code objects
        from source to target using the BatchTranspiler.
        """
        try:
            import re
            from connectors.base import ConnectionConfig

            self.log_line.emit("[CODE]  Starting code object migration…")

            # Build source connector
            src_cfg = self._base_config.source_config
            src_db  = self._base_config.source_db_type
            tgt_cfg = self._base_config.target_config
            tgt_db  = self._base_config.target_db_type

            if src_db not in ("oracle", "mysql", "mariadb"):
                self.log_line.emit(
                    f"[CODE]  Code migration from {src_db} not yet supported — skipped"
                )
                return

            src_cc = ConnectionConfig(**src_cfg)
            tgt_cc = ConnectionConfig(**tgt_cfg)

            from connectors import get_connector
            src_conn = get_connector(src_db)(src_cc)
            tgt_conn = get_connector(tgt_db)(tgt_cc)

            src_conn.connect()
            tgt_conn.connect()

            # Converted bodies refer to tables unqualified, exactly as the
            # Oracle source did, where the owning schema resolved them. On the
            # target that only works if the schema is on the search_path —
            # without it every package failed with
            # relation "ps_account" does not exist while that table was
            # sitting in the target schema, which reads as a conversion defect
            # and is not one.
            _tgt_schema = getattr(self._base_config, "target_schema", "") or ""
            if _tgt_schema:
                try:
                    # The compatibility pack too: PostgreSQL resolves parameter
                    # DEFAULT expressions (DEFAULT TRUNC(SYSDATE)) when the
                    # function is created, not when it runs.
                    from schema.compat_pack import search_path as _sp
                    tgt_conn.execute(f"SET search_path TO {_sp(_tgt_schema)}")
                except Exception as _exc:
                    logger.warning(
                        f"[CODE] could not set search_path to {_tgt_schema}: "
                        f"{_exc} — unqualified names in converted bodies will "
                        f"not resolve")

            schema = self._base_config.source_schema

            disabled_trgs: set = set()
            try:
                # Fetch all code objects — DB-specific queries
                if src_db == "oracle":
                    rows = src_conn.fetchall("""
                        SELECT name, type, text FROM all_source
                        WHERE owner = UPPER(:s)
                          AND type IN ('PROCEDURE','FUNCTION','TRIGGER',
                                       'PACKAGE','PACKAGE BODY',
                                       'TYPE','TYPE BODY')
                        ORDER BY name, type, line
                    """, {"s": schema})
                    # ALL_SOURCE carries no status, so a trigger disabled in
                    # Oracle was created ENABLED on the target and fired where
                    # the source never does. Keep it disabled instead.
                    try:
                        disabled_trgs = {r[0] for r in src_conn.fetchall(
                            "SELECT trigger_name FROM all_triggers "
                            "WHERE owner = UPPER(:s) AND status = 'DISABLED'",
                            {"s": schema})}
                    except Exception as _exc:
                        disabled_trgs = set()
                        logger.warning(f"[CODE] trigger status not readable ({_exc}) — "
                                       f"triggers disabled in Oracle will be created enabled")
                elif src_db in ("mysql", "mariadb"):
                    # MySQL: routines from INFORMATION_SCHEMA
                    rows = []
                    for rtype in ("PROCEDURE", "FUNCTION"):
                        r = src_conn.fetchall(
                            "SELECT ROUTINE_NAME, ROUTINE_TYPE, ROUTINE_DEFINITION "
                            "FROM INFORMATION_SCHEMA.ROUTINES "
                            "WHERE ROUTINE_SCHEMA=%s AND ROUTINE_TYPE=%s",
                            (schema, rtype),
                        )
                        for name, otype, body in r:
                            rows.append((name, otype, body or ""))
                    # MySQL triggers
                    tr = src_conn.fetchall(
                        "SELECT TRIGGER_NAME, 'TRIGGER', ACTION_STATEMENT "
                        "FROM INFORMATION_SCHEMA.TRIGGERS "
                        "WHERE TRIGGER_SCHEMA=%s",
                        (schema,),
                    )
                    rows.extend(tr)
                else:
                    rows = []

                # Group by (name, type)
                from collections import defaultdict
                src_map = defaultdict(list)
                for name, otype, text in rows:
                    src_map[(name, otype)].append(text)

                objects = {
                    (name, otype): "".join(lines)
                    for (name, otype), lines in src_map.items()
                }

                # Separate packages from standalone objects
                packages = {}   # {pkg_name: {"PACKAGE": src, "PACKAGE BODY": src}}
                standalone = {} # {(name, type): src}
                type_srcs = {}  # {type_name: {"TYPE": src, "TYPE BODY": src}}
                for (name, otype), src_text in objects.items():
                    if otype in ("PACKAGE", "PACKAGE BODY"):
                        packages.setdefault(name, {})[otype] = src_text
                    elif otype in ("TYPE", "TYPE BODY"):
                        type_srcs.setdefault(name, {})[otype] = src_text
                    else:
                        standalone[(name, otype)] = src_text

                # Every package's public routines, from its spec — before the
                # selection filter below, because a trigger calls a package
                # whether or not that package is in this run.
                from schema.package_calls import package_routines, rewrite_package_calls
                pkg_routines = {pname: package_routines(parts.get("PACKAGE", ""), parts.get("PACKAGE BODY", ""))
                                for pname, parts in packages.items()}
                _calls_schema = self._base_config.target_schema

                # The migrated tables' real column types, for the type-aware
                # repair of Oracle's implicit conversions (text into DATE
                # columns, NLS date literals compared with DATE columns).
                _col_types = {}
                if src_db == "oracle" and hasattr(tgt_conn, "_conn"):
                    try:
                        from schema.type_repair import load_column_types
                        _col_types = load_column_types(tgt_conn._conn.cursor(), _calls_schema)
                        tgt_conn._conn.commit()
                    except Exception as _exc:
                        logger.warning(f"[CODE] column types not read ({_exc}) — type-aware repair skipped")

                # Oracle global temporary tables: a routine that uses one first
                # creates this session's copy (schema/gtt.py, catalog DDL-04).
                _gtt_tables = {}
                if src_db == "oracle":
                    from schema.gtt import oracle_gtt_tables
                    _gtt_tables = oracle_gtt_tables(src_conn, schema)

                def _fix_calls(text: str) -> str:
                    # Each routine runs with its own schema and the Oracle
                    # compatibility pack on its search_path.
                    from schema.compat_pack import with_search_path
                    from schema.type_repair import repair as _type_repair
                    text = rewrite_package_calls(text, pkg_routines, _calls_schema)
                    if _col_types:
                        text, _ = _type_repair(text, _col_types)
                    # COMMIT inside a block with handlers (schema/txn_blocks.py)
                    from schema.txn_blocks import fix_transaction_control
                    text = fix_transaction_control(text)
                    # DBMS_PIPE / DBMS_ALERT / DBMS_AQ support only when this
                    # code uses it (and orafce does not already provide it).
                    if src_db == "oracle" and hasattr(tgt_conn, "_conn"):
                        try:
                            from schema.compat_pack import ensure_packages
                            for _p in ensure_packages(tgt_conn._conn.cursor(), text):
                                self.log_line.emit(f"[CODE]  ⚠ Oracle package support: {_p}")
                            tgt_conn._conn.commit()
                        except Exception as _exc:
                            logger.warning(f"[CODE] Oracle package support not installed: {_exc}")
                    return with_search_path(text, _calls_schema, _gtt_tables)

                # Filter by user selection (if object picker was used)
                extras = getattr(self, '_extra_objects', {})
                selected_procs = set(extras.get("procedures", []))
                selected_funcs = set(extras.get("functions", []))
                selected_pkgs  = set(extras.get("packages", []))
                selected_trgs  = set(extras.get("triggers", []))
                # A code-only run converts exactly what was ticked, triggers
                # included; a table run keeps every trigger with its tables.
                code_only = getattr(self, "_scope", "data") == "code"
                has_selection = bool(selected_procs or selected_funcs or selected_pkgs
                                     or (code_only and selected_trgs))

                all_packages = dict(packages)   # cross-package references see every spec
                if has_selection:
                    # Only migrate user-selected code objects
                    standalone = {
                        (name, otype): src
                        for (name, otype), src in standalone.items()
                        if (otype == "TRIGGER" and (name in selected_trgs or not code_only))
                        or (otype == "PROCEDURE" and name in selected_procs)
                        or (otype == "FUNCTION" and name in selected_funcs)
                    }
                    packages = {
                        pname: parts for pname, parts in packages.items()
                        if pname in selected_pkgs
                    }

                n_standalone = len(standalone)
                n_packages = len(packages)
                self.log_line.emit(
                    f"[CODE]  Found {n_standalone} standalone + "
                    f"{n_packages} package(s) to migrate"
                )

                # Use the right transpiler for the source DB
                type_catalog = {}
                _synonyms = []
                if src_db in ("mysql", "mariadb"):
                    from schema.mysql_transpiler import MySQLTranspiler
                    transpiler = MySQLTranspiler()
                else:
                    from schema.transpiler import PLSQLTranspiler
                    from schema.type_converter import build_catalog
                    type_catalog = build_catalog(type_srcs)
                    # Procedures that commit (or call one that does) become
                    # PROCEDUREs and are CALLed.
                    txn_procs = PLSQLTranspiler.txn_procedures(
                        {n: s for (n, o), s in standalone.items() if o == "PROCEDURE"})
                    transpiler = PLSQLTranspiler(type_catalog=type_catalog, txn_procedures=txn_procs)
                    # $IF resolved for the source's version and each unit's flags.
                    from schema.cond_compile import oracle_cc_settings
                    transpiler.oracle_version, _cc_flags = oracle_cc_settings(src_conn, schema)
                    # Synonyms (catalog SQL-10): code uses the objects they name.
                    try:
                        from schema.synonyms import code_map, read_synonyms
                        _synonyms = read_synonyms(src_conn, schema)
                        transpiler.synonyms = code_map(_synonyms)
                    except Exception as _exc:
                        logger.warning(f"[CODE] synonyms not read: {_exc}")
                    # Exceptions declared in package specs, raised and caught
                    # elsewhere as pkg.e_name: one SQLSTATE each, everywhere.
                    from schema.package_converter import PackageConverter as _PC
                    transpiler.package_exceptions = _PC.exceptions_by_package(
                        {n: p.get("PACKAGE", "") for n, p in all_packages.items()})
                    transpiler.package_types = _PC.types_by_package(
                        {n: p.get("PACKAGE", "") for n, p in all_packages.items()})
                    # pkg.c_const / pkg.g_var used outside their package, and
                    # t.c%TYPE elements of local collections.
                    from schema.package_types import make_column_resolver as _mcr
                    transpiler.column_resolver = _mcr(src_conn, schema)
                    transpiler.package_names = {n.upper() for n in all_packages}
                    transpiler.loopback_links = PLSQLTranspiler.loopback_links_of(src_conn, schema, src_cfg)
                    transpiler.pipelined = PLSQLTranspiler.pipelined_functions(
                        {**{n: s for (n, o), s in objects.items() if o == "FUNCTION"},
                         **{n: p.get("PACKAGE", "") for n, p in all_packages.items()}})
                    transpiler.package_state = _PC.state_by_package(
                        {n: p.get("PACKAGE", "") for n, p in all_packages.items()},
                        transpiler.column_resolver)

                pm = getattr(self, '_project_manager', None)
                ok = 0; skipped = 0; failed = 0; pkg_ok = 0; pkg_fail = 0

                # One row per object for the results dialog, and the converted text
                # saved even when PostgreSQL rejects it — the file is what someone
                # fixes by hand, so a failure must not leave nothing behind.
                self._code_results = []

                def _first_line(exc) -> str:
                    import re as _re
                    line = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
                    # A missing table/view is a dependency, not a defect in
                    # the conversion: say what to do about it.
                    if _re.search(r'relation ".+" does not exist', line):
                        line += (" — the table/view it uses is not on the target "
                                 "yet; migrate it first, then re-run this object")
                    elif _re.search(r'type "?t_\w+"? does not exist', line, _re.IGNORECASE):
                        line += (" — a package collection/record TYPE (TABLE OF, VARRAY, "
                                 "RECORD, REF CURSOR); define it as a PostgreSQL composite "
                                 "or array type, or rework the routine by hand")
                    return line

                def _record(obj, kind, status, reason=""):
                    self._code_results.append((obj, kind, status, reason))

                ai_queue = []      # (kind, name, converted, error) for the AI repair agent

                def _save_converted(kind, obj, text, error=None, warnings=None):
                    if error is not None and kind in ("procedure", "function", "packages") \
                            and not str(error).startswith("needs review"):
                        ai_queue.append((kind, obj, text, str(error)))
                    if not pm:
                        return
                    if error is not None:
                        msg = "\n".join("-- " + l for l in str(error).strip().splitlines())
                        text = ("-- NOT APPLIED — PostgreSQL rejected this conversion:\n"
                                f"{msg}\n-- Fix by hand, then run it against the target.\n\n{text}")
                    try:
                        pm.save_converted_code(kind, obj, text, warnings)
                    except Exception:
                        pass

                # Map source table name -> target table name, for binding
                # converted triggers to the right target table.
                tgt_schema_name = self._base_config.target_schema
                tgt_by_src = {
                    str(s).lower(): t
                    for s, t in zip(getattr(self, '_src_tables', []),
                                    getattr(self, '_tgt_tables', []))
                }

                # ── Oracle compatibility pack: DATE ± days, number/string
                # comparisons, oracle_instr(), ... — before any converted code.
                if src_db == "oracle" and hasattr(tgt_conn, "_conn"):
                    try:
                        from schema.compat_pack import install as _install_compat
                        _cur = tgt_conn._conn.cursor()
                        from schema.compat_pack import source_nls_date_format as _nls
                        _compat_fail = _install_compat(_cur, nls_date_format=_nls(src_conn))
                        tgt_conn._conn.commit()
                        self.log_line.emit(
                            "[CODE]  Oracle compatibility functions installed"
                            + (f" ({len(_compat_fail)} skipped: {_compat_fail[0]})" if _compat_fail else ""))
                    except Exception as e:
                        self.log_line.emit(f"[CODE]  ⚠ compatibility functions not installed: {e}")

                # ── Oracle object/collection types, before anything uses them ──
                # Every routine that declares, returns or builds one failed
                # with 'type "..." does not exist' while no type was migrated
                # (86 of SCOTT's 180 code failures).
                if type_srcs and src_db == "oracle":
                    from schema.type_converter import convert_oracle_types
                    for tname, tstmts, tnote in convert_oracle_types(type_srcs, tgt_schema_name):
                        if pm:
                            try:
                                pm.save_original_code("type", tname, "\n".join(
                                    v for v in type_srcs.get(tname, {}).values()))
                            except Exception:
                                pass
                        if not tstmts:
                            skipped += 1
                            _record(tname, "TYPE", "needs review", tnote or "")
                            self.log_line.emit(f"[CODE]  ~ {tname} (TYPE): {tnote}")
                            continue
                        try:
                            for st in tstmts:
                                tgt_conn.execute(st)
                            ok += 1
                            _record(tname, "TYPE", "applied", tnote or "")
                            self.log_line.emit(f"[CODE]  ✓ {tname} (TYPE)"
                                               + (f"  ⚠ {tnote}" if tnote else ""))
                            _save_converted("type", tname, ";\n\n".join(tstmts) + ";")
                        except Exception as e:
                            failed += 1
                            _record(tname, "TYPE", "failed", _first_line(e))
                            self.log_line.emit(f"[CODE]  ✕ {tname} (TYPE): {e}")
                            _save_converted("type", tname, ";\n\n".join(tstmts) + ";", e)

                # ── Views: before the routines and triggers (an INSTEAD OF
                # trigger needs its view); views that use a function not
                # created yet are retried after all code below.
                views_failed: set = set()
                # A code-only run limited to picked objects migrates just those.
                if src_db == "oracle" and hasattr(tgt_conn, "_conn") and not (code_only and has_selection):
                    try:
                        from schema.view_converter import migrate_views
                        _vcur = tgt_conn._conn.cursor()
                        for vr in migrate_views(src_conn, _vcur, schema, tgt_schema_name, transpiler):
                            if vr.status == "applied":
                                ok += 1
                                _record(vr.name, "VIEW", "applied", "; ".join(vr.warnings))
                                self.log_line.emit(f"[CODE]  ✓ {vr.name} (VIEW)")
                                _save_converted("view", vr.name, vr.ddl + ";")
                            else:
                                views_failed.add(vr.name)
                        tgt_conn._conn.commit()
                        from schema.compat_pack import search_path as _sp
                        _vcur.execute(f"SET search_path TO {_sp(tgt_schema_name)}")
                    except Exception as e:
                        self.log_line.emit(f"[CODE]  ⚠ views not migrated: {e}")

                # ── Standalone objects (procedures, functions, triggers) ──
                for (name, otype), src_text in standalone.items():
                    if self._stop_flag:
                        break
                    if pm:
                        try:
                            pm.save_original_code(otype.lower(), name, src_text)
                        except Exception:
                            pass

                    # Triggers need structural conversion (a trigger FUNCTION +
                    # CREATE TRIGGER), not a raw transpile: Oracle's ALL_SOURCE
                    # blob starts with "TRIGGER name", which PostgreSQL rejects
                    # with `syntax error at or near "TRIGGER"`. Route Oracle
                    # triggers through the dedicated converter.
                    if otype == "TRIGGER" and src_db == "oracle" and re.search(
                            r"\bCOMPOUND\s+TRIGGER\b", src_text, re.IGNORECASE):
                        # One trigger per timing point, the shared state carried
                        # between them (schema/compound_trigger.py). A shape the
                        # converter does not recognise is reported, not emitted.
                        from schema.compound_trigger import (
                            convert_compound_trigger, parse_compound,
                        )
                        pc_ = parse_compound(src_text)
                        c_table = tgt_by_src.get(pc_[2].lower(), pc_[2].lower()) if pc_ else ""
                        cstmts, cnotes = convert_compound_trigger(src_text, tgt_schema_name, c_table)
                        if cstmts is None:
                            skipped += 1
                            _record(name, "TRIGGER", "needs review", "; ".join(cnotes))
                            self.log_line.emit(f"[CODE]  ~ {name} (TRIGGER): {'; '.join(cnotes)}")
                            _save_converted("trigger", name, src_text,
                                            RuntimeError("needs review: compound trigger"))
                            continue
                        cstmts = [_fix_calls(st) for st in cstmts]
                        if name.upper() in disabled_trgs:       # left disabled, as in the source
                            cstmts += [f'ALTER TABLE "{tgt_schema_name}"."{c_table}" DISABLE TRIGGER '
                                       f'{m.group(1)}' for m in re.finditer(
                                           r'(?m)^CREATE TRIGGER ("[^"]+")', "\n".join(cstmts))]
                        text = ";\n\n".join(cstmts) + ";"
                        try:
                            if hasattr(tgt_conn, "execute_atomic"):
                                tgt_conn.execute_atomic(cstmts)
                            else:
                                for st in cstmts:
                                    tgt_conn.execute(st)
                            ok += 1
                            _record(name, "TRIGGER", "applied", "; ".join(cnotes))
                            self.log_line.emit(f"[CODE]  ✓ {name} (TRIGGER): {cnotes[0]}")
                            _save_converted("trigger", name, text)
                        except Exception as e:
                            failed += 1
                            _record(name, "TRIGGER", "failed", _first_line(e))
                            self.log_line.emit(f"[CODE]  ✕ {name} (TRIGGER): apply failed — {e}")
                            _save_converted("trigger", name, text, e)
                        continue

                    if otype == "TRIGGER" and src_db == "oracle":
                        try:
                            from schema.trigger_converter import (
                                convert_oracle_trigger, parse_oracle_trigger,
                            )
                            parsed = parse_oracle_trigger(src_text)
                            if parsed is None:
                                raise ValueError("unrecognised trigger source")
                            tgt_table = tgt_by_src.get(
                                parsed.table.lower(), parsed.table.lower())
                            stmts = [_fix_calls(st) for st in convert_oracle_trigger(
                                src_text, tgt_schema_name, tgt_table, transpiler)]
                            left_disabled = name.upper() in disabled_trgs
                            if left_disabled:
                                stmts.append(
                                    f'ALTER TABLE "{tgt_schema_name}"."{tgt_table}" '
                                    f'DISABLE TRIGGER "{parsed.name}"')
                            # All or nothing: function + trigger together.
                            if hasattr(tgt_conn, "execute_atomic"):
                                try:
                                    tgt_conn.execute_atomic(stmts)
                                except Exception as e:
                                    _save_converted("trigger", name,
                                                    ";\n\n".join(stmts) + ";", e)
                                    raise
                            else:
                                for stmt in stmts:
                                    tgt_conn.execute(stmt)
                            ok += 1
                            _record(name, "TRIGGER", "applied",
                                    "left disabled, as in the source" if left_disabled else "")
                            self.log_line.emit(
                                f"[CODE]  ✓ {name} (TRIGGER)"
                                + ("  — left disabled, as in the source" if left_disabled else ""))
                            _save_converted("trigger", name, ";\n\n".join(stmts) + ";")
                        except Exception as e:
                            failed += 1
                            _record(name, "TRIGGER", "failed", _first_line(e))
                            self.log_line.emit(
                                f"[CODE]  ✕ {name} (TRIGGER): apply failed — {e}")
                        continue

                    result = None
                    try:
                        if src_db == "oracle" and hasattr(transpiler, "ccflags") and _cc_flags:
                            transpiler.ccflags = _cc_flags.get(name.upper(), {})
                        if src_db == "oracle" and otype in ("PROCEDURE", "FUNCTION"):
                            # Local subprograms → routines of their own, created first.
                            from schema.local_subprograms import hoist as _hoist
                            src_text, _locals = _hoist(src_text, name.lower())
                            for _ln, _lsrc in _locals:
                                _lres = transpiler.transpile(_lsrc)
                                tgt_conn.execute(_fix_calls(_lres.converted))
                                self.log_line.emit(f"[CODE]  ✓ {name}.{_ln} (local subprogram)")
                        result = transpiler.transpile(src_text)
                        result.converted = _fix_calls(result.converted)
                        if result.success and result.converted.strip():
                            tgt_conn.execute(result.converted)
                            ok += 1
                            _record(name, otype, "applied",
                                    "; ".join(result.warnings) if result.warnings else "")
                            if result.warnings:
                                for w in result.warnings:
                                    self.log_line.emit(
                                        f"[CODE]  \u26a0 {name} ({otype}): {w}"
                                    )
                            else:
                                self.log_line.emit(
                                    f"[CODE]  \u2713 {name} ({otype})"
                                )
                            _save_converted(otype.lower(), name, result.converted,
                                            warnings=result.warnings or None)
                        else:
                            skipped += 1
                            _why = ("; ".join(getattr(result, "blockers", []) or [])
                                    or "the converter could not produce PL/pgSQL")
                            _record(name, otype, "needs review", _why)
                            if getattr(result, "converted", "").strip():
                                _save_converted(otype.lower(), name, result.converted,
                                                RuntimeError(f"needs review: {_why}"))
                            self.log_line.emit(
                                f"[CODE]  ~ {name} ({otype}): "
                                "needs manual migration"
                            )
                    except Exception as e:
                        failed += 1
                        _record(name, otype, "failed", _first_line(e))
                        if result is not None and getattr(result, "converted", ""):
                            _save_converted(otype.lower(), name, result.converted, e)
                        self.log_line.emit(
                            f"[CODE]  \u2715 {name} ({otype}): apply failed — {e}"
                        )

                # ── Package conversion ────────────────────────────────
                if packages:
                    try:
                        from schema.package_converter import PackageConverter
                        from schema.package_types import make_column_resolver
                        pkg_conv = PackageConverter()
                        _col_resolver = make_column_resolver(src_conn, schema)
                    except ImportError:
                        pkg_conv = None
                        self.log_line.emit(
                            "[CODE]  PackageConverter not available — "
                            "packages saved as original only"
                        )

                    tgt_schema = self._base_config.target_schema
                    for pkg_name, parts in packages.items():
                        if self._stop_flag:
                            break
                        spec = parts.get("PACKAGE", "")
                        body = parts.get("PACKAGE BODY", "")
                        # Save original
                        if pm:
                            try:
                                pm.save_original_code(
                                    "packages", pkg_name,
                                    f"-- PACKAGE SPEC\n{spec}\n\n"
                                    f"-- PACKAGE BODY\n{body}"
                                )
                            except Exception:
                                pass
                        if pkg_conv is None:
                            skipped += 1
                            continue
                        try:
                            result = pkg_conv.convert(
                                pkg_name, spec, body,
                                target_schema=tgt_schema,
                                type_catalog=type_catalog,
                                column_resolver=_col_resolver,
                                synonyms=getattr(transpiler, "synonyms", None),
                                package_exceptions=getattr(transpiler, "package_exceptions", None),
                                package_types=getattr(transpiler, "package_types", None),
                                package_state=getattr(transpiler, "package_state", None),
                                pipelined=getattr(transpiler, "pipelined", None),
                            )
                            routines = list(getattr(result, "routines", []) or [])
                            if not routines:
                                skipped += 1
                                _record(pkg_name, "PACKAGE", "needs review",
                                        "the converter could not produce PL/pgSQL")
                                self.log_line.emit(f"[CODE]  ~ PACKAGE {pkg_name}: needs manual migration")
                            else:
                                # Routine by routine, each all-or-nothing: one routine PostgreSQL
                                # rejects no longer sinks the rest — the ones that convert are
                                # applied (a trigger calling audit_now needs that one), and each
                                # failure is reported with its own reason.
                                _all_text, _n_ok = [], 0
                                for _rname, _rsql in routines:
                                    _rsql = _fix_calls(_rsql)
                                    _label = f"{pkg_name}.{_rname}"
                                    try:
                                        tgt_conn.execute(_rsql)
                                        _n_ok += 1
                                        _record(_label, "PACKAGE ROUTINE", "applied")
                                        self.log_line.emit(f"[CODE]  \u2713 {_label}")
                                        _all_text.append(_rsql)
                                    except Exception as e:
                                        pkg_fail += 1
                                        _record(_label, "PACKAGE ROUTINE", "failed", _first_line(e))
                                        self.log_line.emit(f"[CODE]  \u2715 {_label}: {e}")
                                        ai_queue.append(("package routine", _label, _rsql, str(e)))
                                        _all_text.append(
                                            "-- NOT APPLIED — PostgreSQL rejected this routine:\n"
                                            + "\n".join("-- " + l for l in str(e).strip().splitlines())
                                            + "\n" + _rsql)
                                for _ov in getattr(result, "overloaded", []) or []:
                                    skipped += 1
                                    _record(f"{pkg_name}.{_ov}", "PACKAGE ROUTINE", "needs review",
                                            "overload with the same PostgreSQL argument types as "
                                            "another version (e.g. DATE vs TIMESTAMP) — rename one by hand")
                                if _n_ok == len(routines):
                                    pkg_ok += 1
                                ok += _n_ok
                                _save_converted("packages", pkg_name, "\n\n".join(_all_text),
                                                warnings=getattr(result, "warnings", None))
                        except Exception as e:
                            pkg_fail += 1
                            _record(pkg_name, "PACKAGE", "failed", _first_line(e))
                            self.log_line.emit(
                                f"[CODE]  \u2715 PACKAGE {pkg_name}: {e}"
                            )

                # ── AI repair: failures the converter could not fix ──
                if self._ai_repair and ai_queue and not self._stop_flag:
                    self._run_ai_repair(ai_queue, objects, packages, tgt_conn, tgt_schema_name, pm)

                # ── Views that waited for a function created above ──
                if views_failed:
                    try:
                        from schema.view_converter import migrate_views
                        _vcur = tgt_conn._conn.cursor()
                        for vr in migrate_views(src_conn, _vcur, schema, tgt_schema_name, transpiler,
                                                only=views_failed):
                            if vr.status == "applied":
                                ok += 1
                                _record(vr.name, "VIEW", "applied", "; ".join(vr.warnings))
                                self.log_line.emit(f"[CODE]  ✓ {vr.name} (VIEW)")
                                _save_converted("view", vr.name, vr.ddl + ";")
                            else:
                                failed += 1
                                _record(vr.name, "VIEW", "failed", vr.error)
                                self.log_line.emit(f"[CODE]  ✕ {vr.name} (VIEW): {vr.error}")
                                _save_converted("view", vr.name, vr.ddl + ";", RuntimeError(vr.error))
                        tgt_conn._conn.commit()
                    except Exception as e:
                        self.log_line.emit(f"[CODE]  ⚠ views not migrated: {e}")

                # ── Materialized views: after views and functions they use ──
                if src_db == "oracle" and hasattr(tgt_conn, "_conn") and not (code_only and has_selection):
                    try:
                        from schema.view_converter import migrate_mviews
                        _mcur = tgt_conn._conn.cursor()
                        for vr in migrate_mviews(src_conn, _mcur, schema, tgt_schema_name, transpiler):
                            if vr.status == "applied":
                                ok += 1
                                _record(vr.name, "MATERIALIZED VIEW", "applied", "; ".join(vr.warnings))
                                self.log_line.emit(f"[CODE]  ✓ {vr.name} (MATERIALIZED VIEW)")
                                for w in vr.warnings:
                                    self.log_line.emit(f"[CODE]  ⚠ {vr.name} (MATERIALIZED VIEW): {w}")
                                _save_converted("mview", vr.name, vr.ddl + ";")
                            else:
                                failed += 1
                                _record(vr.name, "MATERIALIZED VIEW", "failed", vr.error)
                                self.log_line.emit(f"[CODE]  ✕ {vr.name} (MATERIALIZED VIEW): {vr.error}")
                                _save_converted("mview", vr.name, vr.ddl + ";", RuntimeError(vr.error))
                        tgt_conn._conn.commit()
                    except Exception as e:
                        self.log_line.emit(f"[CODE]  ⚠ materialized views not migrated: {e}")

                # Synonyms for tables / views -> views of the same name.
                if src_db == "oracle" and hasattr(tgt_conn, "_conn") and _synonyms:
                    try:
                        from schema.synonyms import apply as _apply_syn
                        _scur = tgt_conn._conn.cursor()
                        for _sn, _st, _msg in _apply_syn(_scur, _synonyms, schema, tgt_schema_name):
                            _record(_sn, "SYNONYM", "applied" if _st != "not converted" else "needs review", _msg)
                            mark = "✓" if _st == "applied" else ("→" if _st == "in code" else "⚠")
                            self.log_line.emit(f"[CODE]  {mark} {_sn} (SYNONYM): {_msg}")
                        tgt_conn._conn.commit()
                    except Exception as e:
                        self.log_line.emit(f"[CODE]  ⚠ synonyms not migrated: {e}")

                # Oracle scheduler jobs -> pg_cron (catalog DBMS-07): after the
                # routines, which the jobs call.
                if src_db == "oracle" and hasattr(tgt_conn, "_conn"):
                    try:
                        from schema import scheduler_jobs as _sj
                        _jobs = _sj.read_oracle_jobs(src_conn, schema)
                        if _jobs:
                            _jcur = tgt_conn._conn.cursor()
                            _plans = _sj.plan_jobs(_jobs, tgt_schema_name, schema, transpiler, pkg_routines)
                            for _jn, _st, _msg in _sj.apply(_jcur, _plans, tgt_schema_name):
                                _record(_jn, "JOB", "applied" if _st == "scheduled" else
                                        ("needs review" if _st == "not converted" else "script"), _msg)
                                mark = {"scheduled": "✓", "script": "→"}.get(_st, "⚠")
                                self.log_line.emit(f"[CODE]  {mark} {_jn} (JOB): {_st} — {_msg}")
                            tgt_conn._conn.commit()
                            _jcur.execute("SELECT current_database()")
                            if pm:
                                pm.save_text("03_code_objects/converted/jobs/pg_cron_jobs.sql",
                                             _sj.script(_plans, _jcur.fetchone()[0], _jcur))
                    except Exception as e:
                        self.log_line.emit(f"[CODE]  ⚠ scheduler jobs not migrated: {e}")

                self.log_line.emit(
                    f"[CODE]  Complete: {ok} standalone applied, "
                    f"{pkg_ok} packages converted, "
                    f"{skipped} need manual review, "
                    f"{failed + pkg_fail} failed"
                )
                self._code_totals = {
                    "ok": ok, "pkg_ok": pkg_ok,
                    "skipped": skipped, "failed": failed + pkg_fail,
                }

            finally:
                src_conn.disconnect()
                tgt_conn.disconnect()

        except Exception as exc:
            self.log_line.emit(f"[CODE]  Code migration error: {exc}")

    # ──────────────────────────────────────────────────────────────────────
    # Content verification: every loaded table read back from both sides.
    # ──────────────────────────────────────────────────────────────────────
    def _verify_contents(self) -> list:
        """Compare every row of each loaded table, Oracle vs PostgreSQL, by
        fingerprint. Returns error strings for tables that do not match (or
        could not be checked); writes 05_validation/content_verification.json."""
        import json
        from connectors.base import ConnectionConfig
        from core.content_verify import verify_table
        cfg = self._base_config
        n = len(self._verify_queue)
        self.log_line.emit(f"[VERIFY]  Comparing every row of {n} table(s): reading both "
                           f"databases back and fingerprinting each row…")
        errors, results = [], []
        src = tgt = None
        try:
            src = cfg.source_connector_cls(ConnectionConfig(**cfg.source_config)); src.connect()
            tgt = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config)); tgt.connect()
            for src_tbl, tgt_tbl in self._verify_queue:
                if self._stop_flag:
                    break
                try:
                    r = verify_table(src._conn, tgt._conn, cfg.source_schema, src_tbl,
                                     cfg.target_schema, tgt_tbl)
                except Exception as exc:
                    msg = f"content verification could not run: {str(exc).splitlines()[0]}"
                    self.log_line.emit(f"[VERIFY]  ✕ {tgt_tbl}: {msg}")
                    errors.append(f"{tgt_tbl}: {msg}")
                    continue
                results.append(r.to_dict())
                excl = (f"; not comparable: {', '.join(c for c, _ in r.columns_excluded)}"
                        if r.columns_excluded else "")
                if r.match:
                    self.log_line.emit(
                        f"[VERIFY]  ✓ {tgt_tbl}: every row identical — {r.rows_source:,} rows, "
                        f"{len(r.columns_compared)} columns ({r.elapsed_sec:.1f}s){excl}")
                else:
                    keys = ", ".join(f"{d['key']} {d['side']}" for d in r.differing_keys[:3])
                    self.log_line.emit(
                        f"[VERIFY]  ✕ {tgt_tbl}: CONTENT MISMATCH — source {r.rows_source:,} rows, "
                        f"target {r.rows_target:,}; {len(r.mismatched_buckets)} bucket(s) differ"
                        + (f"; e.g. {keys}" if keys else ""))
                    errors.append(f"{tgt_tbl}: content mismatch")
        except Exception as exc:
            msg = f"content verification could not connect: {str(exc).splitlines()[0]}"
            self.log_line.emit(f"[VERIFY]  ✕ {msg}")
            errors.append(msg)
        finally:
            for c in (src, tgt):
                try:
                    c and c.disconnect()
                except Exception:
                    pass
        ok = sum(1 for r in results if r["match"])
        self.log_line.emit(f"[VERIFY]  {ok} of {n} table(s) identical row for row")
        pm = getattr(self, "_project_manager", None)
        if pm and results:
            try:
                pm.save_text("05_validation/content_verification.json",
                             json.dumps({"tables": results, "identical": ok, "checked": n},
                                        indent=2, default=str))
            except Exception:
                pass
        return errors

    # ──────────────────────────────────────────────────────────────────────
    # Save CREATE TABLE DDLs to 02_schema_ddl/02_tables.sql.
    # ──────────────────────────────────────────────────────────────────────
    def _save_table_ddls(self, table_ddls: list[tuple[str, str]]) -> None:
        pm = getattr(self, "_project_manager", None)
        if pm is None or not table_ddls:
            return

        # Kept for the per-table files written after post-data.
        self._table_ddl_map = dict(table_ddls)
        cfg = self._base_config
        import datetime
        ts  = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        hdr = (
            f"-- Generated by DBMigrate Pro\n"
            f"-- Source: {cfg.source_db_type} / {cfg.source_schema}\n"
            f"-- Target: {cfg.target_db_type} / {cfg.target_schema}\n"
            f"-- Date: {ts}\n\n"
        )
        body = "\n\n".join(
            f"-- {tbl}\n{ddl.rstrip(';')};" for tbl, ddl in table_ddls
        )
        try:
            pm.save_text("02_schema_ddl/02_tables.sql", hdr + body + "\n")
            self.log_line.emit(
                f"[DDL]    Saved {len(table_ddls)} CREATE TABLE statement(s) "
                f"→ 02_schema_ddl/02_tables.sql"
            )
        except Exception as exc:
            self.log_line.emit(f"[DDL]    Could not save 02_tables.sql: {exc}")

    # Sections of a per-table file, in the order they are applied.
    _PER_TABLE_SECTIONS = (
        ("sequences", "Sequences"),
        ("primary_keys", "Primary key"),
        ("unique_constraints", "Unique constraints"),
        ("check_constraints", "Check constraints"),
        ("indexes", "Indexes"),
        ("foreign_keys", "Foreign keys"),
        ("triggers", "Triggers"),
        ("comments", "Comments"),
    )

    def _save_per_table_ddl(self, per_table: dict, triggers_here: bool) -> int:
        """One file per table — 02_schema_ddl/tables/<table>.sql — with the
        table's CREATE TABLE and every object that belongs to it, so a
        reviewer can read one table's complete target definition in one
        place. The combined 0N_*.sql files are written as before."""
        pm = getattr(self, "_project_manager", None)
        if pm is None or not per_table:
            return 0
        import datetime
        import re as _re
        cfg = self._base_config
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ddl_map = getattr(self, "_table_ddl_map", {}) or {}
        saved = 0
        for tbl, sql_dict in per_table.items():
            parts = [
                f"-- Table: {cfg.target_schema}.{tbl}",
                f"-- Source: {cfg.source_db_type} / {cfg.source_schema}   "
                f"Target: {cfg.target_db_type} / {cfg.target_schema}",
                f"-- Generated by DBMigrate Pro, {ts}",
                "",
                "-- == Table ==",
            ]
            ddl = ddl_map.get(tbl) or "\n".join(sql_dict.get("create_table", []))
            parts.append(f"{ddl.rstrip().rstrip(';')};" if ddl.strip()
                         else "-- (CREATE TABLE not captured for this table)")
            for key, title in self._PER_TABLE_SECTIONS:
                if key == "triggers" and not triggers_here and sql_dict.get("triggers"):
                    parts += ["", f"-- == {title} ==",
                              "-- Converted by code migration: see "
                              "03_code_objects/converted/triggers/"]
                    continue
                stmts = sql_dict.get(key) or []
                if stmts:
                    parts += ["", f"-- == {title} =="] + list(stmts)
            notes = sql_dict.get("notes") or []
            if notes:
                parts += ["", "-- == Notes =="] + [f"-- {n}" for n in notes]
            safe = _re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", tbl) or "table"
            try:
                pm.save_text(f"02_schema_ddl/tables/{safe}.sql", "\n".join(parts) + "\n")
                saved += 1
            except Exception as exc:
                self.log_line.emit(f"[POST]   Could not save tables/{safe}.sql: {exc}")
        return saved

    # ──────────────────────────────────────────────────────────────────────
    # PHASE 2: Apply post-data for ALL tables (indexes, FKs, triggers)
    # ──────────────────────────────────────────────────────────────────────
    def _run_document_embedding(self) -> None:
        """Document target only — fold 1:N child collections into their parents.

        Runs after every table has loaded as its own collection. Reuses the
        engine's connector classes/configs, plans the auto-detect 1:N embeddings
        from the source's foreign keys, and applies them on the MongoDB target.
        Best-effort: any failure is logged to the migration console, never fatal.
        """
        cfg = self._base_config
        self.log_line.emit(
            "[EMBED]  Folding related (1:N) tables into parent documents…"
        )

        # Adapt the engine helper's logger interface onto the UI log stream.
        _emit = self.log_line.emit
        class _LogShim:
            def info(self, m):    _emit(f"[EMBED]  {m}")
            def warning(self, m): _emit(f"[EMBED]  ⚠ {m}")

        src_conn = tgt_conn = None
        try:
            from connectors.base import ConnectionConfig
            from core.mongo_embed import embed_migrated_collections

            src_conn = cfg.source_connector_cls(ConnectionConfig(**cfg.source_config))
            tgt_conn = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config))
            src_conn.connect()
            tgt_conn.connect()

            result = embed_migrated_collections(
                src_conn, tgt_conn, list(self._src_tables),
                schema=cfg.source_schema, logger=_LogShim(),
            )
            plan = result["plan"]
            report = result["report"]
            n_embed = len(plan.embeddings)
            n_orphan = sum(r.get("orphaned", 0) for r in report.values())
            self.log_line.emit(
                f"[EMBED]  Done — {n_embed} collection(s) nested into parents, "
                f"{len(plan.standalone)} kept standalone"
                + (f", {n_orphan} orphan(s) retained" if n_orphan else "")
                + "."
            )
        except Exception as e:  # noqa: BLE001 — embedding must not fail the migration
            self.log_line.emit(f"[EMBED]  ⚠ Embedding skipped: {e}")
        finally:
            for _c in (src_conn, tgt_conn):
                try:
                    if _c is not None:
                        _c.disconnect()
                except Exception:
                    pass

    def _apply_post_data_all(self) -> None:
        """
        Connect to both source and target and call MetadataMigrator.apply_post_data
        for every table in the migration set.  Also collects all DDL SQL into
        categorised files and saves them to the project directory.
        """
        try:
            from schema.metadata_migrator import MetadataMigrator
            from core.type_mapper import TypeMapper
            from connectors.base import ConnectionConfig
            import datetime

            cfg      = self._base_config
            src_cc   = ConnectionConfig(**cfg.source_config)
            tgt_cc   = ConnectionConfig(**cfg.target_config)

            src_conn = cfg.source_connector_cls(src_cc)
            tgt_conn = cfg.target_connector_cls(tgt_cc)
            src_conn.connect()
            tgt_conn.connect()

            type_mapper = TypeMapper(cfg.source_db_type, cfg.target_db_type)
            # The Oracle compatibility pack is needed already here: an Oracle
            # virtual column's expression can use it (TO_CHAR(number), ...).
            if cfg.source_db_type == "oracle" and cfg.target_db_type == "postgres":
                try:
                    from schema.compat_pack import install as _install_compat, source_nls_date_format
                    _install_compat(tgt_conn._conn.cursor(), nls_date_format=source_nls_date_format(src_conn))
                    tgt_conn._conn.commit()
                except Exception as _e:
                    logger.warning(f"[POST] compatibility pack not installed: {_e}")
            migrator    = MetadataMigrator(
                source_conn    = src_conn,
                target_conn    = tgt_conn,
                source_db_type = cfg.source_db_type,
                target_db_type = cfg.target_db_type,
            )

            # ── Accumulators for SQL artifacts ────────────────────────
            all_sql = {
                "sequences": [], "create_table": [], "indexes": [],
                "primary_keys": [], "unique_constraints": [],
                "check_constraints": [], "foreign_keys": [],
                "triggers": [], "comments": [],
                "disable_triggers": [], "enable_triggers": [],
                "drop_table": [],
            }
            totals = {
                "pk": 0, "idx": 0, "uq": 0, "ck": 0,
                "fk": 0, "trg": 0, "cmt": 0, "seq": 0,
                "failed": 0, "notes": 0,
            }

            # Oracle runs convert triggers in Phase 4 with the dedicated
            # trigger converter (atomic apply, compound triggers flagged,
            # source-disabled triggers kept disabled). Creating them here as
            # well was a second, cruder path: its failures were misleading and
            # its successes left an extra function behind.
            triggers_here = cfg.source_db_type != "oracle"

            def _report(tgt_tbl, result):
                # Name every object that was not created, with PG's error.
                for kind, name, err in result.get("failed", []):
                    totals["failed"] += 1
                    self.log_line.emit(
                        f"[POST]   ✕ {tgt_tbl}: {kind} {name} not created — {err}")
                for note in result.get("notes", []):
                    totals["notes"] += 1
                    self.log_line.emit(f"[POST]   ⚠ {tgt_tbl}: {note}")

            # Pass 1: keys, indexes, checks, (triggers), comments — every
            # table. Pass 2: foreign keys, once every referenced key exists.
            totals["trg_in_code"] = not triggers_here
            metas = []
            per_table: dict = {}      # tgt_tbl → its SQL, for tables/<table>.sql
            ok = 0; failed = 0
            for src_tbl, tgt_tbl in zip(self._src_tables, self._tgt_tables):
                if self._stop_flag:
                    break
                try:
                    full_meta = src_conn.get_full_table_meta(
                        cfg.source_schema, src_tbl
                    )
                    # Apply post-data objects to target
                    result = migrator.apply_post_data(
                        full_meta     = full_meta,
                        target_schema = cfg.target_schema,
                        target_table  = tgt_tbl,
                        include_fks   = False,
                        include_triggers = triggers_here,
                    )
                    metas.append((tgt_tbl, full_meta))
                    ok += 1
                    totals["pk"]  += (1 if result.get("primary_key") else 0)
                    totals["idx"] += result.get("indexes", 0)
                    totals["uq"]  += result.get("unique_constraints", 0)
                    totals["ck"]  += result.get("check_constraints", 0)
                    totals["fk"]  += result.get("foreign_keys", 0)
                    totals["trg"] += result.get("triggers", 0)
                    totals["cmt"] += result.get("comments", 0)
                    totals["seq"] += len(full_meta.sequences)

                    self.log_line.emit(
                        f"[POST]   {tgt_tbl}  "
                        f"pk={1 if result.get('primary_key') else 0}  "
                        f"idx={result.get('indexes',0)}  "
                        + (f"trg={result.get('triggers',0)}  " if triggers_here else "")
                        + f"seq={len(full_meta.sequences)}"
                    )
                    _report(tgt_tbl, result)

                    # Collect SQL for artifact files (don't execute again)
                    sql_dict = migrator.collect_all_sql(
                        full_meta, cfg.target_schema, tgt_tbl
                    )
                    per_table[tgt_tbl] = sql_dict
                    for key in all_sql:
                        if key in sql_dict:
                            all_sql[key].extend(sql_dict[key])

                except Exception as exc:
                    failed += 1
                    self.log_line.emit(
                        f"[POST]   {tgt_tbl}  post-data error: {exc}"
                    )

            for tgt_tbl, full_meta in metas:
                if self._stop_flag:
                    break
                if not full_meta.foreign_keys:
                    continue
                fk_res = migrator.apply_foreign_keys(full_meta, cfg.target_schema, tgt_tbl)
                totals["fk"] += fk_res["foreign_keys"]
                self.log_line.emit(f"[POST]   {tgt_tbl}  fk={fk_res['foreign_keys']}")
                _report(tgt_tbl, fk_res)

            src_conn.disconnect()
            tgt_conn.disconnect()

            self.log_line.emit(
                f"[POST]   Summary: {totals['pk']} PKs, "
                f"{totals['idx']} indexes, {totals['uq']} unique, "
                f"{totals['ck']} check, {totals['fk']} FKs, "
                f"{totals['trg']} triggers, {totals['seq']} sequences, "
                f"{totals['cmt']} comments"
            )
            # "N tables OK, 0 warnings" was printed even when objects were not
            # created; count a table as OK only when nothing of it failed.
            self.log_line.emit(
                f"[POST]   Complete — {ok} table(s) processed, {failed} with a post-data error"
                + (f", {totals['failed']} object(s) not created" if totals["failed"] else "")
            )
            if totals["failed"]:
                self.log_line.emit(
                    f"[POST]   ✕ {totals['failed']} object(s) could not be created "
                    f"— each is listed above with PostgreSQL's reason")

            # ── Save SQL artifacts to project directory ────────
            pm = getattr(self, '_project_manager', None)
            if pm:
                ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                hdr = (
                    f"-- Generated by DBMigrate Pro\n"
                    f"-- Source: {cfg.source_db_type} / {cfg.source_schema}\n"
                    f"-- Target: {cfg.target_db_type} / {cfg.target_schema}\n"
                    f"-- Date: {ts}\n\n"
                )
                _files = {
                    "02_schema_ddl/01_sequences.sql":      all_sql["sequences"],
                    "02_schema_ddl/05_indexes.sql":        all_sql["indexes"],
                    "02_schema_ddl/06_constraints.sql":    (
                        all_sql["primary_keys"]
                        + all_sql["unique_constraints"]
                        + all_sql["check_constraints"]
                        + all_sql["foreign_keys"]
                    ),
                    "02_schema_ddl/07_triggers.sql":       all_sql["triggers"],
                    "02_schema_ddl/08_comments.sql":       all_sql["comments"],
                    "02_schema_ddl/disable_triggers.sql":  all_sql["disable_triggers"],
                    "02_schema_ddl/enable_triggers.sql":   all_sql["enable_triggers"],
                    "02_schema_ddl/00_rollback_drop_all.sql": all_sql["drop_table"],
                }
                saved = 0
                for fpath, sqls in _files.items():
                    if sqls:
                        try:
                            content = hdr + "\n".join(sqls) + "\n"
                            pm.save_text(fpath, content)
                            saved += 1
                        except Exception:
                            pass
                self.log_line.emit(f"[POST]   Saved {saved} SQL artifact files to project")
                n_tbl = self._save_per_table_ddl(per_table, triggers_here)
                if n_tbl:
                    self.log_line.emit(
                        f"[POST]   Saved {n_tbl} per-table file(s) → 02_schema_ddl/tables/")

            # Store totals for final summary
            self._post_data_totals = totals

        except Exception as exc:
            self.log_line.emit(f"[POST]   Phase 2 error: {exc}")

    # ──────────────────────────────────────────────────────────────────────
    # PHASE 3: Sequence synchronisation
    # ──────────────────────────────────────────────────────────────────────
    def _run_ai_repair(self, queue, objects, packages, tgt_conn, tgt_schema, pm) -> None:
        """Send code objects PostgreSQL rejected to the AI repair agent. A fix
        is compiled and run once in a rolled-back transaction on the target
        (nothing persists); passing fixes are saved to
        03_code_objects/ai_suggested for review — never applied here."""
        from ai.repair_agent import RepairAgent, pg_sandbox
        from schema.compat_pack import search_path
        try:
            from ai.copilot.config import load_copilot_config
            from ai.providers.registry import build_provider
            cfg = load_copilot_config()
            if cfg is None or cfg.provider in ("local", "dbmigrateai", "mock"):
                self.log_line.emit("[AI]    AI repair needs an AI provider with an API key — set one "
                                   "in the Copilot (/model); skipped")
                return
            provider = build_provider(cfg)
        except Exception as e:
            self.log_line.emit(f"[AI]    AI provider not available ({e}) — repair skipped")
            return
        try:
            from ai.copilot.kb import build_default_kb
            kb = build_default_kb()
        except Exception:
            kb = None
        agent = RepairAgent(provider, kb, max_attempts=3)
        sandbox = pg_sandbox(tgt_conn._conn.cursor(), search_path(tgt_schema))
        self.log_line.emit(f"[AI]    Asking {cfg.provider}/{cfg.model} to repair {len(queue)} object(s) "
                           f"— each fix is tested in a rolled-back sandbox")
        fixed = 0
        for kind, name, converted, error in queue:
            if self._stop_flag:
                break
            base = name.split(".")[0]
            src = (objects.get((base, kind.upper())) or objects.get((base, "PROCEDURE"))
                   or objects.get((base, "FUNCTION"))
                   or (packages.get(base, {}).get("PACKAGE BODY", "") if base in packages else ""))
            routine = name.split(".")[-1] if "." in name else name
            if kind == "package routine":
                routine = f"{base.lower()}__{routine.lower()}"
            try:
                res = agent.repair(routine, src, converted, error, sandbox)
            except Exception as e:
                self.log_line.emit(f"[AI]    ✕ {name}: {e}")
                continue
            if res.status == "repaired":
                fixed += 1
                self.log_line.emit(f"[AI]    ✓ {name}: fix passed the sandbox — saved for review "
                                   f"({res.explanation})")
                if pm:
                    cites = "\n".join(f"--   [{ev.id}] {ev.title}" for ev in res.evidence)
                    try:
                        pm.save_text(f"03_code_objects/ai_suggested/{name}.sql",
                                     f"-- AI-suggested fix for {name} — review before applying.\n"
                                     f"-- PostgreSQL error it fixes: {error.splitlines()[0]}\n"
                                     f"-- Why: {res.explanation}\n-- Evidence:\n{cites}\n"
                                     f"-- Compiled and run once in a rolled-back transaction: passed.\n\n"
                                     f"{res.sql.rstrip().rstrip(';')};\n")
                    except Exception:
                        pass
            else:
                self.log_line.emit(f"[AI]    ~ {name}: no validated fix ({res.status}"
                                   + (f": {res.explanation}" if res.explanation else "") + ")")
        try:
            tgt_conn._conn.rollback()
        except Exception:
            pass
        self.log_line.emit(f"[AI]    {fixed}/{len(queue)} object(s) have a sandbox-validated fix in "
                           f"03_code_objects/ai_suggested")

    def _create_oracle_sequences(self, tgt, tgt_schema: str) -> None:
        """Create the source schema's Oracle sequences on the target. They are
        standalone, so the owned-sequence sync below never saw them and
        converted triggers calling nextval() failed on the first INSERT."""
        from connectors.base import ConnectionConfig
        from schema.oracle_sequences import migrate_oracle_sequences

        cfg = self._base_config
        try:
            src = cfg.source_connector_cls(ConnectionConfig(**cfg.source_config))
            src.connect()
            try:
                res = migrate_oracle_sequences(src, tgt, cfg.source_schema, tgt_schema)
            finally:
                src.disconnect()
        except Exception as e:
            self.log_line.emit(f"[SEQ]    ✕ Oracle sequences not read — {e}")
            return
        for name, err in res.failed:
            self.log_line.emit(f"[SEQ]    ✕ {name} not created — {err}")
        self.log_line.emit(
            f"[SEQ]    {len(res.created)}/{len(res.created) + len(res.failed)} "
            f"Oracle sequence(s) created"
        )
        pm = getattr(self, '_project_manager', None)
        if pm and res.ddl:
            try:
                pm.save_text("02_schema_ddl/sequences.sql",
                             "-- Oracle sequences (start = Oracle LAST_NUMBER)\n\n"
                             + "\n".join(res.ddl) + "\n")
            except Exception:
                pass

    def _check_collation(self) -> None:
        """Warn before loading when the target database will sort text
        differently from Oracle (core/collation_check.py)."""
        from connectors.base import ConnectionConfig
        from core.collation_check import check
        cfg = self._base_config
        src = tgt = None
        try:
            src = cfg.source_connector_cls(ConnectionConfig(**cfg.source_config)); src.connect()
            tgt = cfg.target_connector_cls(ConnectionConfig(**cfg.target_config)); tgt.connect()
            msg = check(src, tgt)
            if msg:
                self.log_line.emit(f"[COLLATION] ⚠ {msg}")
        except Exception:
            pass                       # a check that cannot run never blocks a migration
        finally:
            for c in (src, tgt):
                try:
                    if c is not None:
                        c.disconnect()
                except Exception:
                    pass

    def _sync_sequences(self) -> None:
        """
        Set each target sequence's current value to ≥ max(id column) so that
        future INSERTs don't collide with already-migrated IDs.

        Supports:
          • PostgreSQL target: queries pg_sequences + setval()
          • Oracle  target:    ALTER SEQUENCE INCREMENT / NEXTVAL trick
        """
        try:
            from connectors.base import ConnectionConfig

            cfg    = self._base_config
            tgt_db = cfg.target_db_type.lower()
            tgt_cc = ConnectionConfig(**cfg.target_config)
            tgt    = cfg.target_connector_cls(tgt_cc)
            tgt.connect()
            schema = cfg.target_schema

            try:
                if tgt_db == "postgres" and cfg.source_db_type.lower() == "oracle":
                    self._create_oracle_sequences(tgt, schema)
                if tgt_db == "postgres":
                    # Find all sequences that are owned by a column (serial / GENERATED)
                    seq_rows = tgt.fetchall("""
                        SELECT seq.relname  AS seq_name,
                               tab.relname  AS table_name,
                               col.attname  AS col_name
                        FROM   pg_class        seq
                        JOIN   pg_depend       dep ON dep.objid       = seq.oid
                                                  AND dep.classid     = 'pg_class'::regclass
                                                  AND dep.deptype     = 'a'
                        JOIN   pg_class        tab ON tab.oid         = dep.refobjid
                                                  AND dep.refclassid  = 'pg_class'::regclass
                        JOIN   pg_attribute    col ON col.attrelid    = tab.oid
                                                  AND col.attnum      = dep.refobjsubid
                        JOIN   pg_namespace    ns  ON seq.relnamespace = ns.oid
                        WHERE  ns.nspname = %s
                          AND  seq.relkind = 'S'
                        ORDER  BY seq.relname
                    """, (schema,))

                    synced = 0
                    sync_sqls = []
                    for seq_name, table_name, col_name in seq_rows:
                        try:
                            val_row = tgt.fetchone(
                                f'SELECT MAX("{col_name}") '
                                f'FROM "{schema}"."{table_name}"'
                            )
                            max_val = val_row[0] if val_row and val_row[0] else 1
                            setval_sql = (
                                f"SELECT setval('{schema}.\"{seq_name}\"', "
                                f"{int(max_val)}, true);"
                            )
                            tgt.execute(
                                f"SELECT setval('{schema}.\"{seq_name}\"', %s, true)",
                                (int(max_val),)
                            )
                            synced += 1
                            sync_sqls.append(
                                f"-- {seq_name} for {table_name}.{col_name}\n"
                                f"{setval_sql}"
                            )
                            self.log_line.emit(
                                f"[SEQ]    {seq_name}  → next={int(max_val)+1}"
                            )
                        except Exception as e:
                            self.log_line.emit(
                                f"[SEQ]    {seq_name}  ⚠ {e}"
                            )

                    self.log_line.emit(
                        f"[SEQ]    {synced}/{len(seq_rows)} sequence(s) synchronised"
                    )

                    # Save sync SQL to project
                    pm = getattr(self, '_project_manager', None)
                    if pm and sync_sqls:
                        try:
                            pm.save_text(
                                "02_schema_ddl/sync_sequences.sql",
                                "-- Sequence synchronisation (setval to max ID)\n\n"
                                + "\n\n".join(sync_sqls) + "\n"
                            )
                        except Exception:
                            pass

                elif tgt_db == "oracle":
                    # Oracle: use ALTER SEQUENCE INCREMENT + NEXTVAL trick
                    seq_rows = tgt.fetchall(
                        "SELECT sequence_name, last_number "
                        "FROM user_sequences ORDER BY sequence_name"
                    )
                    self.log_line.emit(
                        f"[SEQ]    {len(seq_rows)} Oracle sequence(s) found "
                        "(manual sync may be needed)"
                    )
                else:
                    self.log_line.emit(
                        f"[SEQ]    Sequence sync not implemented for {tgt_db}"
                    )
            finally:
                tgt.disconnect()

        except Exception as exc:
            self.log_line.emit(f"[SEQ]    Sequence sync error: {exc}")

    # ──────────────────────────────────────────────────────────────────────
    # Comparison report
    # ──────────────────────────────────────────────────────────────────────
    def _save_final_summary(self, n_tables: int, total_rows: int, errors: list,
                            doc_verifications: list | None = None) -> None:
        """Save comprehensive migration summary to project directory."""
        pm = getattr(self, '_project_manager', None)
        if not pm:
            return
        try:
            import json, datetime
            pdt = getattr(self, '_post_data_totals', {})
            cdt = getattr(self, '_code_totals', {})
            summary = {
                "timestamp": datetime.datetime.now().isoformat(),
                "source": {
                    "db_type": self._base_config.source_db_type,
                    "schema": self._base_config.source_schema,
                },
                "target": {
                    "db_type": self._base_config.target_db_type,
                    "schema": self._base_config.target_schema,
                },
                "tables": n_tables,
                "rows_migrated": total_rows,
                "post_data": pdt,
                "code_objects": cdt,
                "errors": errors[:50],
            }

            # ── Document target (MongoDB): report collections/docs/verification
            #    instead of relational PK/FK/sequence metrics ────────────────
            if doc_verifications is not None:
                _ok = sum(1 for v in doc_verifications if v[3] is True)
                _idx = sum((v[4] or 0) for v in doc_verifications)
                _docs = sum((v[2] or 0) for v in doc_verifications)
                summary["document_target"] = {
                    "collections": n_tables,
                    "documents": _docs,
                    "count_matched": _ok,
                    "count_checked": len(doc_verifications),
                    "indexes_built": _idx,
                    "per_collection": [
                        {"collection": t, "loaded": ld, "target_count": tc,
                         "count_match": cm, "indexes": ix}
                        for (t, ld, tc, cm, ix) in doc_verifications
                    ],
                }
                pm.save_text(
                    "06_final_summary/migration_summary.json",
                    json.dumps(summary, indent=2, default=str)
                )
                _rows = "".join(
                    f'<tr><td>{t}</td><td class="val">{(tc or 0):,}</td>'
                    f'<td class="val">{"✓" if cm else "⚠"}</td>'
                    f'<td class="val">{ix}</td></tr>'
                    for (t, ld, tc, cm, ix) in doc_verifications
                )
                html = f"""<!DOCTYPE html>
<html><head><title>Migration Summary</title>
<style>
body {{ font-family: 'Segoe UI', sans-serif; background: #0d1117; color: #c9d1d9; padding: 40px; }}
h1 {{ color: #58a6ff; }}
table {{ border-collapse: collapse; width: 640px; }}
td, th {{ padding: 8px 16px; border: 1px solid #30363d; text-align: left; }}
th {{ background: #161b22; color: #8b949e; }}
td.val {{ color: #3fb950; font-weight: bold; text-align: right; }}
.err {{ color: #f85149; }}
</style></head><body>
<h1>Migration Summary</h1>
<p>{self._base_config.source_db_type.upper()} ({self._base_config.source_schema})
   &rarr; {self._base_config.target_db_type.upper()} (document target)</p>
<table>
<tr><th>Metric</th><th>Count</th></tr>
<tr><td>Collections</td><td class="val">{n_tables}</td></tr>
<tr><td>Documents</td><td class="val">{_docs:,}</td></tr>
<tr><td>Count verified</td><td class="val">{_ok}/{len(doc_verifications)}</td></tr>
<tr><td>Indexes built</td><td class="val">{_idx}</td></tr>
<tr><td class="err">Errors</td><td class="val err">{len(errors)}</td></tr>
</table>
<h2 style="color:#8b949e;margin-top:28px;">Per-collection verification</h2>
<table>
<tr><th>Collection</th><th>Documents</th><th>Count&nbsp;match</th><th>Indexes</th></tr>
{_rows}
</table>
<p style="color:#484f58; margin-top:20px;">Generated: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}</p>
</body></html>"""
                pm.save_text("06_final_summary/final_report.html", html)
                self.log_line.emit("[REPORT]  Final summary saved to project directory")
                return

            pm.save_text(
                "06_final_summary/migration_summary.json",
                json.dumps(summary, indent=2, default=str)
            )

            # HTML report
            html = f"""<!DOCTYPE html>
<html><head><title>Migration Summary</title>
<style>
body {{ font-family: 'Segoe UI', sans-serif; background: #0d1117; color: #c9d1d9; padding: 40px; }}
h1 {{ color: #58a6ff; }}
table {{ border-collapse: collapse; width: 500px; }}
td, th {{ padding: 8px 16px; border: 1px solid #30363d; text-align: left; }}
th {{ background: #161b22; color: #8b949e; }}
td.val {{ color: #3fb950; font-weight: bold; text-align: right; }}
.err {{ color: #f85149; }}
</style></head><body>
<h1>Migration Summary</h1>
<p>{self._base_config.source_db_type.upper()} ({self._base_config.source_schema})
   &rarr; {self._base_config.target_db_type.upper()} ({self._base_config.target_schema})</p>
<table>
<tr><th>Metric</th><th>Count</th></tr>
<tr><td>Tables</td><td class="val">{n_tables}</td></tr>
<tr><td>Rows migrated</td><td class="val">{total_rows:,}</td></tr>
<tr><td>Primary keys</td><td class="val">{pdt.get('pk',0)}</td></tr>
<tr><td>Indexes</td><td class="val">{pdt.get('idx',0)}</td></tr>
<tr><td>Unique constraints</td><td class="val">{pdt.get('uq',0)}</td></tr>
<tr><td>Check constraints</td><td class="val">{pdt.get('ck',0)}</td></tr>
<tr><td>Foreign keys</td><td class="val">{pdt.get('fk',0)}</td></tr>
<tr><td>Triggers</td><td class="val">{pdt.get('trg',0)}</td></tr>
<tr><td>Sequences</td><td class="val">{pdt.get('seq',0)}</td></tr>
<tr><td>Comments</td><td class="val">{pdt.get('cmt',0)}</td></tr>
<tr><td>Code objects applied</td><td class="val">{cdt.get('ok',0)} + {cdt.get('pkg_ok',0)} pkg</td></tr>
<tr><td>Code manual review</td><td class="val">{cdt.get('skipped',0)}</td></tr>
<tr><td class="err">Errors</td><td class="val err">{len(errors)}</td></tr>
</table>
<p style="color:#484f58; margin-top:20px;">Generated: {datetime.datetime.now():%Y-%m-%d %H:%M:%S}</p>
</body></html>"""
            pm.save_text("06_final_summary/final_report.html", html)
            self.log_line.emit("[REPORT]  Final summary saved to project directory")
        except Exception as e:
            self.log_line.emit(f"[REPORT]  Could not save final summary: {e}")

    def _generate_comparison_report(self) -> str | None:
        """
        Counts rows per table on both source and target, compares them,
        then saves a full HTML report and returns its path.
        """
        try:
            import html as _html
            from pathlib import Path
            from datetime import datetime
            from connectors.base import ConnectionConfig

            cfg      = self._base_config
            src_db   = cfg.source_db_type.lower()
            tgt_db   = cfg.target_db_type.lower()
            src_cc   = ConnectionConfig(**cfg.source_config)
            tgt_cc   = ConnectionConfig(**cfg.target_config)

            src = cfg.source_connector_cls(src_cc)
            tgt = cfg.target_connector_cls(tgt_cc)
            src.connect()
            tgt.connect()

            rows_data = []   # (src_tbl, tgt_tbl, src_cnt, tgt_cnt)

            try:
                for src_tbl, tgt_tbl in zip(self._src_tables, self._tgt_tables):
                    src_cnt = tgt_cnt = 0

                    # Source count — use correct quoting per DB type
                    try:
                        if src_db == "oracle":
                            # Oracle requires UPPERCASE schema and table names when quoted
                            r = src.fetchone(
                                f'SELECT COUNT(*) FROM "{cfg.source_schema.upper()}"."{src_tbl.upper()}"'
                            )
                        elif src_db in ("mysql", "mariadb"):
                            r = src.fetchone(
                                f"SELECT COUNT(*) FROM `{cfg.source_schema}`.`{src_tbl}`"
                            )
                        elif src_db == "mssql":
                            r = src.fetchone(
                                f"SELECT COUNT(*) FROM [{cfg.source_schema}].[{src_tbl}]"
                            )
                        else:
                            # PostgreSQL — lowercase names
                            s_tbl = src_tbl.lower()
                            s_sch = cfg.source_schema.lower()
                            r = src.fetchone(
                                f'SELECT COUNT(*) FROM "{s_sch}"."{s_tbl}"'
                            )
                        src_cnt = r[0] if r else 0
                    except Exception as _e:
                        src_cnt = -1

                    # Target count — same identifier-case rules as source
                    try:
                        if hasattr(tgt, "count_documents"):
                            # Document target (MongoDB): count the collection, not SQL.
                            tgt_cnt = tgt.count_documents(tgt_tbl)
                            rows_data.append((src_tbl, tgt_tbl, src_cnt, tgt_cnt))
                            self.log_line.emit(
                                f"[CMP]    {src_tbl}  src={src_cnt:,}  tgt={tgt_cnt:,}"
                                f"  {'✓ MATCH' if src_cnt == tgt_cnt else '✗ DIFF'}"
                            )
                            continue
                        if tgt_db in ("oracle", "snowflake"):
                            r = tgt.fetchone(
                                f'SELECT COUNT(*) FROM "{cfg.target_schema.upper()}"."{tgt_tbl.upper()}"'
                            )
                        elif tgt_db in ("mysql", "mariadb"):
                            r = tgt.fetchone(
                                f"SELECT COUNT(*) FROM `{cfg.target_schema}`.`{tgt_tbl}`"
                            )
                        elif tgt_db in ("mssql", "sybase"):
                            r = tgt.fetchone(
                                f"SELECT COUNT(*) FROM [{cfg.target_schema}].[{tgt_tbl}]"
                            )
                        else:
                            # postgres + everything else: quoted lowercase
                            r = tgt.fetchone(
                                f'SELECT COUNT(*) FROM "{cfg.target_schema.lower()}"."{tgt_tbl.lower()}"'
                            )
                        tgt_cnt = r[0] if r else 0
                    except Exception:
                        tgt_cnt = -1

                    rows_data.append((src_tbl, tgt_tbl, src_cnt, tgt_cnt))
                    self.log_line.emit(
                        f"[CMP]    {src_tbl}  src={src_cnt:,}  tgt={tgt_cnt:,}"
                        f"  {'✓ MATCH' if src_cnt == tgt_cnt else '✗ DIFF'}"
                    )
            finally:
                src.disconnect()
                tgt.disconnect()

            # ── Build HTML ────────────────────────────────────────────────
            matched = sum(1 for _, _, s, t in rows_data if s == t)
            mismatched = sum(1 for _, _, s, t in rows_data if s != t and s >= 0 and t >= 0)
            total_src = sum(s for _, _, s, t in rows_data if s >= 0)
            total_tgt = sum(t for _, _, s, t in rows_data if t >= 0)

            def _h(v): return _html.escape(str(v))

            row_html = ""
            for src_tbl, tgt_tbl, sc, tc in rows_data:
                if sc < 0 or tc < 0:
                    status = "⚠ ERROR"
                    cls, col = "row-err", "#f0883e"
                elif sc == tc:
                    status = "✓ MATCH"
                    cls, col = "row-ok",  "#3fb950"
                elif tc == 0:
                    status = "✗ EMPTY"
                    cls, col = "row-bad", "#f85149"
                else:
                    diff = tc - sc
                    pct  = round(tc / sc * 100, 2) if sc else 0
                    status = f"{'−' if diff < 0 else '+'}{abs(diff):,}  ({pct}%)"
                    cls, col = "row-warn", "#e3b341"

                sc_str = f"{sc:,}" if sc >= 0 else "ERR"
                tc_str = f"{tc:,}" if tc >= 0 else "ERR"
                row_html += f"""
                <tr class="{cls}">
                  <td class="tn">{_h(src_tbl)}</td>
                  <td class="tn dim">{_h(tgt_tbl)}</td>
                  <td class="num">{sc_str}</td>
                  <td class="num">{tc_str}</td>
                  <td style="color:{col};font-weight:700">{_h(status)}</td>
                </tr>"""

            ts  = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ts2 = datetime.now().strftime("%Y%m%d_%H%M%S")

            overall_color = "#3fb950" if mismatched == 0 else "#f85149"
            overall_label = "ALL TABLES MATCH ✓" if mismatched == 0 else f"{mismatched} TABLE(S) MISMATCH ✗"

            html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Migration Comparison Report</title>
  <style>
    *{{box-sizing:border-box}}
    body{{font-family:'Segoe UI',Arial,sans-serif;background:#0d1117;color:#c9d1d9;
         margin:0;padding:28px}}
    h1{{color:#58a6ff;margin-bottom:4px}}
    h2{{color:#79c0ff;border-bottom:1px solid #30363d;padding-bottom:6px;margin-top:30px}}
    .meta{{color:#8b949e;font-size:13px;margin-bottom:20px}}
    .banner{{background:{overall_color}22;border:2px solid {overall_color};
             border-radius:8px;padding:16px 24px;margin:20px 0;
             font-size:20px;font-weight:700;color:{overall_color};text-align:center}}
    .cards{{display:flex;gap:14px;flex-wrap:wrap;margin:16px 0 24px}}
    .card{{background:#161b22;border:1px solid #30363d;border-radius:8px;
           padding:14px 22px;text-align:center;min-width:130px}}
    .cv{{font-size:24px;font-weight:700}}
    .cl{{font-size:11px;color:#8b949e;margin-top:4px;text-transform:uppercase}}
    table{{width:100%;border-collapse:collapse;font-size:13px;margin:10px 0}}
    th{{background:#161b22;color:#8b949e;padding:8px 10px;border-bottom:2px solid #30363d;
        font-size:11px;text-transform:uppercase;text-align:left}}
    td{{padding:8px 10px;border-bottom:1px solid #21262d}}
    .num{{text-align:right;color:#79c0ff}}
    .tn{{font-family:monospace;color:#e3b341;font-weight:600}}
    .dim{{color:#6a7891}}
    .row-ok td{{background:#0d2a1a22}}
    .row-bad td{{background:#2a0d0d22}}
    .row-warn td{{background:#2a1f0022}}
    .row-err td{{background:#2a150022}}
    tr:hover td{{filter:brightness(1.15)}}
    .footer{{margin-top:40px;color:#484f58;font-size:12px;
             border-top:1px solid #21262d;padding-top:12px}}
    @media print{{body{{background:#fff;color:#000}}
      .banner{{border-width:1px}}
      th{{background:#f0f0f0;color:#000}}}}
  </style>
</head>
<body>
<h1>🔍 Migration Comparison Report</h1>
<div class="meta">
  Source: <b>{_h(cfg.source_db_type.upper())}</b>  ·  Schema: <b>{_h(cfg.source_schema)}</b>
  &nbsp;→&nbsp;
  Target: <b>{_h(cfg.target_db_type.upper())}</b>  ·  Schema: <b>{_h(cfg.target_schema)}</b>
  &nbsp;|&nbsp; Generated: <b>{_h(ts)}</b>
</div>

<div class="banner">{_h(overall_label)}</div>

<div class="cards">
  <div class="card"><div class="cv" style="color:#58a6ff">{len(rows_data)}</div>
    <div class="cl">Tables</div></div>
  <div class="card"><div class="cv" style="color:#3fb950">{matched}</div>
    <div class="cl">Matched</div></div>
  <div class="card"><div class="cv" style="color:#f85149">{mismatched}</div>
    <div class="cl">Mismatched</div></div>
  <div class="card"><div class="cv" style="color:#79c0ff">{total_src:,}</div>
    <div class="cl">Source Rows</div></div>
  <div class="card"><div class="cv" style="color:#79c0ff">{total_tgt:,}</div>
    <div class="cl">Target Rows</div></div>
</div>

<h2>📋 Table-by-Table Comparison</h2>
<table>
  <thead>
    <tr>
      <th>Source Table</th><th>Target Table</th>
      <th style="text-align:right">Source Rows</th>
      <th style="text-align:right">Target Rows</th>
      <th>Status</th>
    </tr>
  </thead>
  <tbody>{row_html}</tbody>
</table>

<div class="footer">
  Generated by DBMigrate Pro &nbsp;·&nbsp; {_h(ts)}
</div>
</body></html>"""

            reports_dir = Path("reports")
            reports_dir.mkdir(exist_ok=True)
            fname = reports_dir / f"comparison_{cfg.source_schema}_{ts2}.html"
            fname.write_text(html_doc, encoding="utf-8")

            # Also save to the active project folder
            pm = getattr(self, '_project_manager', None)
            if pm:
                try:
                    pm.save_artifact(
                        "comparison_report",
                        "04_data_migration/comparison_report.html",
                        html_doc,
                    )
                    pm.mark_phase_done("comparison_report")
                except Exception:
                    pass

            return str(fname)

        except Exception as exc:
            self.log_line.emit(f"[REPORT]  Error generating report: {exc}")
            return None


# ── DB Palette item (draggable) ───────────────────────────────
class DBPaletteItem(QFrame):
    """Draggable DB type tile from the left palette."""

    def __init__(self, db_type: str, label: str, parent=None):
        super().__init__(parent)
        self._db_type = db_type
        self.setFixedHeight(32)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setStyleSheet("""
            QFrame#paletteItem {
                background: #121620; border: 1px solid #232a38; border-radius: 7px;
            }
            QFrame#paletteItem:hover { background: #181d28; border-color: #2c3547; }
            QLabel { background: transparent; border: none; color: #8e9ab5; font-size: 11px; }
        """)
        self.setObjectName("paletteItem")
        # Brand logo + name: the vendor's own mark identifies the database
        # faster than a capitalised word (ui/db_logos.py).
        from .db_logos import logo_pixmap
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 0, 8, 0)
        row.setSpacing(9)
        logo = QLabel()
        logo.setPixmap(logo_pixmap(db_type, 18))
        logo.setFixedSize(18, 18)
        row.addWidget(logo)
        row.addWidget(QLabel(label), 1)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            drag = QDrag(self)
            mime = QMimeData()
            mime.setText(self._db_type)
            drag.setMimeData(mime)
            drag.exec(Qt.DropAction.CopyAction)


# ── Main Window ───────────────────────────────────────────────
#: Column types CDC cannot capture. A table carrying one can still be
#: captured; those columns simply will not keep up. (CLOB / NCLOB / BLOB are
#: captured: the reader re-reads them from the source — see LogMinerReader's
#: LOB lookup.)
_UNSTREAMABLE = {"BFILE", "LONG", "LONG RAW", "XMLTYPE", "ROWID", "UROWID"}


class MainWindow(QMainWindow):
    # Signal used to marshal background-thread callbacks onto the main thread
    _bg_callback = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        from core.version import display_version

        self.setWindowTitle(
            f"DBMigrate Pro {display_version()} — Flash Migration Platform"
        )
        # ── Auto-fit window to available screen ──────────────────
        # Honour user's screen size — pick 90% of available space, but
        # never smaller than 1024x680 or larger than 1600x1000.
        from PyQt6.QtWidgets import QApplication as _QApp
        _scr = _QApp.primaryScreen()
        if _scr:
            _avail = _scr.availableGeometry()
            _w = max(1024, min(1600, int(_avail.width()  * 0.9)))
            _h = max(680,  min(1000, int(_avail.height() * 0.9)))
            self.resize(_w, _h)
            # Centre on screen
            self.move(
                _avail.x() + (_avail.width()  - _w) // 2,
                _avail.y() + (_avail.height() - _h) // 2,
            )
        else:
            self.resize(1280, 800)
        # Allow shrinking to 14" laptops (1366x768) and below
        self.setMinimumSize(960, 600)
        self._worker: MigrationWorker = None
        self._selected_node = None        # currently selected DBNode
        self._cdc_worker    = None        # running CDCWorker (or None)
        self._pending_cdc_mode = "initial"  # set to "initial+cdc" before migration
        self._bg_callback.connect(self._run_bg_callback)

        # ── Log-file sink (loguru → logs/ directory) ──────────────────
        self._log_file_path = self._setup_log_file()

        self._build_ui()

    # ── UI construction ───────────────────────────
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Update-available banner sits above the topbar. Hidden by default;
        # the async update check fills it in if a newer version is published.
        self._update_banner = self._build_update_banner()
        root_layout.addWidget(self._update_banner)

        root_layout.addWidget(self._build_topbar())

        # Kick off the update check after the UI is built (non-blocking).
        # Imported lazily to avoid a hard dependency at module load.
        try:
            from core.update_checker import UpdateChecker, get_skipped_version
            self._skipped_update_version = get_skipped_version()
            UpdateChecker().check_async(self._on_update_check_result)
        except Exception as _e:
            from loguru import logger as _log
            _log.debug(f"update check skipped: {_e}")

        # ── Stacked widget: index 0 = classic UI, index 1 = AI panel ──────
        self._main_stack = QStackedWidget()

        # Page 0 — classic migration UI
        classic_page = QWidget()
        classic_layout = QVBoxLayout(classic_page)
        classic_layout.setContentsMargins(0, 0, 0, 0)
        classic_layout.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(self._build_left_palette())
        splitter.addWidget(self._build_canvas_area())
        splitter.addWidget(self._build_right_panel())
        splitter.setSizes([230, 700, 330])
        # Stretch factors: left=0 (fixed-ish), centre=1 (grows), right=0 (fixed-ish)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        # Allow user to collapse side panels if needed
        splitter.setChildrenCollapsible(True)
        classic_layout.addWidget(splitter, 1)

        # Migration progress opens in its own window (not docked below the
        # canvas). As a parentless top-level widget, show_panel() makes it a
        # separate window and finish/clear hides it.
        self._mig_panel = MigrationPanel(self)
        self._mig_panel.setWindowTitle("Migration Progress")
        self._mig_panel.setWindowFlags(Qt.WindowType.Window)
        self._mig_panel.resize(1000, 420)
        self._mig_panel.retry_requested.connect(self._on_retry_table)
        self._mig_panel.retry_multiple_requested.connect(self._on_retry_multiple_tables)
        classic_layout.addWidget(self._build_bottom_bar())

        # Page 1 — DBMigratePro AI (self-driving AutoPilot)
        self._autopilot_panel = AutoPilotPanel()
        self._autopilot_panel.migration_started.connect(self._on_migration_started)
        self._autopilot_panel.status_updated.connect(self._on_migration_status)

        self._main_stack.addWidget(classic_page)          # index 0
        self._main_stack.addWidget(self._autopilot_panel) # index 1

        # Page 2 — Migration History
        self._history_panel = MigrationHistoryPanel()
        self._main_stack.addWidget(self._history_panel)   # index 2

        # Page 3 — Performance Monitor
        self._perf_panel = PerformancePanel()
        self._main_stack.addWidget(self._perf_panel)      # index 3

        # Page 4 — AI Schema Advisor
        self._advisor_panel = AdvisorPanel()
        self._main_stack.addWidget(self._advisor_panel)   # index 4

        # Page 5 — Diagnostics Panel (Root Cause Analysis)
        self._diagnostics_panel = DiagnosticsPanel()
        self._main_stack.addWidget(self._diagnostics_panel)  # index 5

        # Page 6 — Task Panel (Kanban)
        self._task_panel = TaskPanel()
        self._main_stack.addWidget(self._task_panel)         # index 6

        # Page 7 — Scheduler Panel
        self._scheduler_panel = SchedulerPanel()
        self._main_stack.addWidget(self._scheduler_panel)    # index 7

        # Page 8 — Type Map Editor
        self._type_map_editor = TypeMapEditor()
        self._main_stack.addWidget(self._type_map_editor)    # index 8

        # Page 9 — PG → PG ultra-fast migration
        from ui.pg_to_pg_panel import PgToPgPanel
        self._pg_to_pg_panel = PgToPgPanel()
        self._main_stack.addWidget(self._pg_to_pg_panel)     # index 9

        # Page 10 — Migration Gap Report (95% / 5% honesty contract)
        from ui.migration_advisor_panel import MigrationAdvisorPanel
        self._gap_report_panel = MigrationAdvisorPanel()
        self._main_stack.addWidget(self._gap_report_panel)   # index 10

        # Page 11 — Merkle Verification (standalone verify without re-migrating)
        from ui.verification_panel import VerificationPanel
        self._verification_panel = VerificationPanel()
        self._main_stack.addWidget(self._verification_panel) # index 11

        # Page 12 — Migration Copilot (DBMigrateAIPro's own local AI chat)
        from ui.copilot_panel import CopilotChatPanel
        self._copilot_panel = CopilotChatPanel()
        self._main_stack.addWidget(self._copilot_panel)      # index 12

        # Cross-link from History panel: right-click "Open Verification" on
        # a completed run jumps to the Verification panel and preloads that
        # run's 05_validation/ folder.
        self._history_panel.open_verification_requested.connect(
            self._open_verification_from_history
        )

        # Project & scheduler infrastructure
        self._project_store = ProjectStore()
        self._scheduler = MigrationScheduler()
        self._active_project: ProjectMeta | None = None

        # Bind scheduler to panel so + New Schedule works
        try:
            project_names = [p.get("name", "") for p in self._project_store.list_projects()]
            self._scheduler_panel.bind_scheduler(self._scheduler, project_names)
        except Exception:
            pass

        # Bind task manager to panel so Tasks board works
        try:
            from core.task_manager import TaskManager
            from pathlib import Path
            tasks_dir = Path.home() / "DBMigratePro"
            tasks_dir.mkdir(parents=True, exist_ok=True)
            self._task_manager = TaskManager(tasks_dir / "tasks.json")
            self._task_panel.bind_project(self._task_manager)
        except Exception:
            pass

        # Load persisted CDC sessions into task panel
        try:
            from core.cdc_store import CDCSessionStore
            self._cdc_store = CDCSessionStore()
            self._task_panel.bind_cdc_store(self._cdc_store, self._restart_cdc_session)
        except Exception:
            pass

        root_layout.addWidget(self._main_stack, 1)

        # Self-driving wire — MigrationPanel publishes data.failed on the
        # engine event bus; DiagnosticsPanel turns each event into a visible
        # RCA card. This is the minimum live wire from the architecture in
        # docs/ARCHITECTURE_SELF_DRIVING.md; the full AIOrchestrator lands
        # post-launch.
        try:
            from core.event_bus import bus, EventKind
            bus().subscribe(
                EventKind.DATA_FAILED,
                lambda ev: self._diagnostics_panel.ingest_event(ev),
            )
        except Exception as _exc:  # noqa: BLE001
            from loguru import logger
            logger.warning(f"[MainWindow] event bus wire failed: {_exc}")

        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage("Ready — drag a DB from the palette to start")

        # Apply initial feature gating based on license
        self._apply_license_gates()

    def _apply_license_gates(self):
        """Licensing removed — every feature is free, so just make sure the
        formerly Pro-gated buttons are enabled with clean labels."""
        if hasattr(self, '_advisor_btn'):
            self._advisor_btn.setEnabled(True)
            self._advisor_btn.setText("AI Advisor")
            self._advisor_btn.setToolTip("")
        if hasattr(self, '_sched_btn'):
            self._sched_btn.setEnabled(True)
            self._sched_btn.setText("Scheduler")
            self._sched_btn.setToolTip("")

    # ── Update-available banner ───────────────────────────────────────────
    # Slim banner that appears above the topbar when the async update
    # check finds a newer release. Dismissible per-version via the ✕.

    def _build_update_banner(self) -> QWidget:
        bar = QWidget()
        bar.setVisible(False)
        bar.setFixedHeight(28)
        bar.setStyleSheet(
            "QWidget { background: qlineargradient("
            "x1:0, y1:0, x2:1, y2:0, stop:0 #0d2a30, stop:1 #102a3a); "
            "border-bottom: 1px solid #1f4858; }"
        )
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 0, 8, 0)
        layout.setSpacing(8)

        self._update_banner_label = QLabel("")
        self._update_banner_label.setStyleSheet(
            "color:#7fdbff; font-size:11px; font-weight:600; background:transparent;"
        )
        layout.addWidget(self._update_banner_label)
        layout.addStretch()

        _btn_style = (
            "QPushButton { background:transparent; color:#7fdbff; "
            "border:1px solid #2c5d6e; border-radius:4px; "
            "padding:2px 10px; font-size:10px; font-weight:600; }"
            "QPushButton:hover { background:#0e3540; border-color:#7fdbff; "
            "color:#bfeeff; }"
        )

        self._update_notes_btn = QPushButton("Release notes")
        self._update_notes_btn.setFixedHeight(20)
        self._update_notes_btn.setStyleSheet(_btn_style)
        self._update_notes_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_notes_btn.clicked.connect(self._on_update_notes_clicked)
        layout.addWidget(self._update_notes_btn)

        self._update_download_btn = QPushButton("Download")
        self._update_download_btn.setFixedHeight(20)
        self._update_download_btn.setStyleSheet(
            _btn_style + " QPushButton { color:#0d2a30; background:#7fdbff; "
            "border-color:#7fdbff; }"
            "QPushButton:hover { background:#bfeeff; }"
        )
        self._update_download_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._update_download_btn.clicked.connect(self._on_update_download_clicked)
        layout.addWidget(self._update_download_btn)

        dismiss_btn = QPushButton("✕")
        dismiss_btn.setFixedSize(20, 20)
        dismiss_btn.setStyleSheet(
            "QPushButton { background:transparent; color:#7fdbff; "
            "border:none; font-size:12px; font-weight:700; }"
            "QPushButton:hover { color:#bfeeff; }"
        )
        dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        dismiss_btn.setToolTip("Dismiss until next version")
        dismiss_btn.clicked.connect(self._on_update_dismiss_clicked)
        layout.addWidget(dismiss_btn)

        # State filled in by _on_update_check_result
        self._update_info = None   # type: Optional["UpdateInfo"]
        return bar

    def _on_update_check_result(self, info) -> None:
        """Slot for UpdateChecker.check_async — runs on the worker thread.

        We marshal back to the Qt main thread via QMetaObject.invokeMethod
        so that widget mutation happens on the UI thread.
        """
        from PyQt6.QtCore import QMetaObject, Qt as _Qt, Q_ARG
        # Stash the info; the actual UI update runs on the main thread.
        self._update_info = info
        QMetaObject.invokeMethod(
            self, "_apply_update_banner_state",
            _Qt.ConnectionType.QueuedConnection,
        )

    @pyqtSlot()
    def _apply_update_banner_state(self) -> None:
        info = getattr(self, "_update_info", None)
        if info is None or not info.update_available:
            return
        # Respect a per-version dismiss
        if info.latest and info.latest == getattr(self, "_skipped_update_version", ""):
            return

        prefix = "⚠  Critical update" if info.is_critical else "↑  Update available"
        msg = f"{prefix} — DBMigrate Pro v{info.latest} is out (you're on v{info.current})"
        if info.notes:
            short = info.notes if len(info.notes) <= 80 else info.notes[:77] + "…"
            msg = f"{msg}.  {short}"
        self._update_banner_label.setText(msg)
        self._update_banner.setVisible(True)

    def _on_update_notes_clicked(self) -> None:
        info = getattr(self, "_update_info", None)
        if not info:
            return
        url = info.release_notes_url or info.download_url
        if url:
            from PyQt6.QtGui import QDesktopServices
            from PyQt6.QtCore import QUrl
            QDesktopServices.openUrl(QUrl(url))

    def _on_update_download_clicked(self) -> None:
        info = getattr(self, "_update_info", None)
        if not info:
            return
        url = info.download_url
        if url:
            from PyQt6.QtGui import QDesktopServices
            from PyQt6.QtCore import QUrl
            QDesktopServices.openUrl(QUrl(url))

    def _on_update_dismiss_clicked(self) -> None:
        info = getattr(self, "_update_info", None)
        if info and info.latest:
            try:
                from core.update_checker import set_skipped_version
                set_skipped_version(info.latest)
            except Exception:
                pass
        self._update_banner.setVisible(False)

    def _build_topbar(self) -> QWidget:
        bar = QWidget()
        bar.setMinimumHeight(44)
        bar.setStyleSheet("background:#0d1018; border-bottom:1px solid #232a38;")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 0, 12, 0)

        # The brand mark: » on a blue→green tile (the light palette's two
        # colours; same mark as assets/dbmigratepro.ico).
        logo = QPushButton("»")
        logo.setFixedSize(32, 30)
        logo.setCursor(Qt.CursorShape.PointingHandCursor)
        logo.setToolTip("Go to Home — Classic Migration View")
        logo.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #2563eb,stop:1 #16a34a);
                color: #ffffff; font-weight: 900; font-size: 18px;
                border-radius: 8px; border: none; padding-bottom: 3px;
            }
            QPushButton:hover {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #3b82f6,stop:1 #22c55e);
            }
        """)
        logo.clicked.connect(self._on_home_clicked)
        layout.addWidget(logo)

        title = QPushButton("DBMigrate Pro")
        title.setCursor(Qt.CursorShape.PointingHandCursor)
        title.setToolTip("Go to Home — Classic Migration View")
        title.setStyleSheet(
            "QPushButton { color:#dce3f0; font-size:14px; font-weight:700; "
            "background:transparent; border:none; margin-left:4px; }"
            "QPushButton:hover { color:#f97316; }"
        )
        title.clicked.connect(self._on_home_clicked)
        layout.addWidget(title)

        from core.version import display_version

        ver = QLabel(display_version())
        ver.setStyleSheet("color:#6b7591; font-size:9px; margin-left:4px;")
        layout.addWidget(ver)

        # ── 🏠 Home button ────────────────────────────────────────────
        sep0 = QFrame()
        sep0.setFrameShape(QFrame.Shape.VLine)
        sep0.setStyleSheet("color:#232a38; margin: 8px 6px;")
        layout.addWidget(sep0)

        home_btn = QPushButton("🏠  Home")
        home_btn.setFixedHeight(28)
        home_btn.setMinimumWidth(60)
        home_btn.setToolTip(
            "Reset canvas to home view — centres and fits all nodes\n"
            "Shortcut: Space bar also resets zoom to 1:1"
        )
        home_btn.setStyleSheet("""
            QPushButton {
                background: #121620; border: 1px solid #2e3650;
                border-radius: 6px; padding: 3px 12px;
                color: #9aaac8; font-size: 11px;
            }
            QPushButton:hover {
                background: #1b2133; color: #f97316;
                border-color: #f97316;
            }
            QPushButton:pressed { background: #0d1018; }
        """)
        home_btn.clicked.connect(self._on_home_clicked)
        layout.addWidget(home_btn)

        # ── ⚙ Manage Pipeline — sits right next to Home ──────────────
        sep1 = QFrame()
        sep1.setFrameShape(QFrame.Shape.VLine)
        sep1.setStyleSheet("color:#232a38; margin: 8px 4px;")
        layout.addWidget(sep1)

        self._manage_btn = QPushButton("⚙  Manage  ▾")
        self._manage_btn.setObjectName("flash_btn")
        self._manage_btn.setFixedHeight(28)
        self._manage_btn.setMinimumWidth(120)
        self._manage_btn.setToolTip("Start, pause, resume, stop or cancel the active migration")

        # Build the popup menu (NOT attached via setMenu — that hides behind
        # custom stylesheets on Windows).  Instead, clicking the button manually
        # pops the menu right below the button, which works with any style.
        self._pipe_menu = QMenu(self)
        self._pipe_menu.setStyleSheet(
            "QMenu { background:#1a2035; border:1px solid #2c3547; "
            "color:#dce3f0; font-size:11px; padding:4px 0; }"
            "QMenu::item { padding:8px 24px 8px 16px; }"
            "QMenu::item:selected { background:rgba(249, 115, 22,0.18); color:#f97316; }"
            "QMenu::item:disabled { color:#3a4560; }"
            "QMenu::separator { background:#2c3547; height:1px; margin:4px 8px; }"
        )
        self._act_start  = self._pipe_menu.addAction("▶   Start Migration")
        self._pipe_menu.addSeparator()
        self._act_pause  = self._pipe_menu.addAction("⏸   Pause  (after current table)")
        self._act_resume = self._pipe_menu.addAction("▶   Resume")
        self._pipe_menu.addSeparator()
        self._act_stop   = self._pipe_menu.addAction("⏹   Stop  (finish current table)")
        self._act_cancel = self._pipe_menu.addAction("✕   Cancel  (force terminate)")

        self._act_start.triggered.connect(self._on_flash_clicked)
        self._act_pause.triggered.connect(self._on_pause_migration)
        self._act_resume.triggered.connect(self._on_resume_migration)
        self._act_stop.triggered.connect(self._on_stop_migration)
        self._act_cancel.triggered.connect(self._on_cancel_migration)

        # Show menu below the button on every click
        self._manage_btn.clicked.connect(self._show_pipe_menu)
        layout.addWidget(self._manage_btn)

        # ── 🤖 DBMigratePro AI button — RIGHT AFTER pipeline, always visible ─
        self._autopilot_btn = QPushButton("🤖  AI")
        self._autopilot_btn.setFixedHeight(30)
        self._autopilot_btn.setMinimumWidth(80)
        self._autopilot_btn.setCheckable(True)
        self._autopilot_btn.setToolTip(
            "DBMigratePro AI — Built-in Self-Driving Engine\n"
            "Auto-discovers · Auto-plans · Auto-migrates · Auto-fixes"
        )
        self._autopilot_btn.setStyleSheet("""
            QPushButton {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #0d2010, stop:1 #0a2a20);
                color: #2dff9f;
                border: 1px solid #2dff9f66;
                border-radius: 6px;
                padding: 3px 16px;
                font-size: 12px;
                font-weight: bold;
                letter-spacing: 0.3px;
            }
            QPushButton:hover {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #122a18, stop:1 #0d3525);
                border-color: #2dff9f;
                color: #5fffb8;
            }
            QPushButton:checked {
                background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #082010, stop:1 #062015);
                border-color: #2dff9f;
                border-width: 2px;
                color: #2dff9f;
            }
        """)
        self._autopilot_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._autopilot_btn.toggled.connect(self._on_autopilot_toggle)
        layout.addWidget(self._autopilot_btn)

        # ── Scrollable nav-buttons row ────────────────────────────────────
        # The 9 panel-switch buttons are wrapped in a horizontal QScrollArea
        # so they don't clip on narrow laptop screens. The scroll area takes
        # whatever horizontal space remains between the left-pinned buttons
        # (Home, Manage, AI) and the right-pinned widgets (Restart, plan badge).
        from PyQt6.QtWidgets import QScrollArea as _QSA
        nav_container = QWidget()
        nav_layout = QHBoxLayout(nav_container)
        nav_layout.setContentsMargins(0, 0, 0, 0)
        nav_layout.setSpacing(4)

        # Brand-orange nav styling (rebrand 2026-06 to match the new design).
        # Flat tabs (2026-10, client feedback "look and feel not good"): a row
        # of fifteen boxed buttons read as clutter. Text-only until hovered;
        # the active page gets a soft tint and an accent underline.
        _nav_style = """
            QPushButton {
                background: transparent; border: 1px solid transparent;
                border-radius: 6px; padding: 3px 10px;
                color: #c2cadb; font-size: 11px; font-weight: 500;
            }
            QPushButton:hover { background: #1a2336; color: #e5ebf5; }
            QPushButton:checked {
                background: rgba(249,115,22,0.10); color: #fb8540;
                border-bottom: 2px solid #f97316; font-weight: 600;
            }
        """
        # Every nav button carries a tooltip so when the scrollable nav
        # collapses items off-screen on narrow windows, hovering still
        # reveals what each tab does — the "list all options on hover"
        # behavior requested 2026-05-23.
        # New redesigned workspace — opens the Migration Builder (full window).
        # Non-checkable: it launches a window rather than swapping a stack page.
        self._mbuilder_btn = QPushButton("✨ Migration Builder")
        self._mbuilder_btn.setFixedHeight(28)
        self._mbuilder_btn.setStyleSheet(_nav_style)
        self._mbuilder_btn.setToolTip(
            "Migration Builder (new) — the redesigned single-screen workspace: "
            "sources sidebar · node canvas · inspector."
        )
        self._mbuilder_btn.clicked.connect(self._open_migration_builder)
        nav_layout.addWidget(self._mbuilder_btn)

        self._history_btn = QPushButton("History")
        self._history_btn.setFixedHeight(28)
        self._history_btn.setCheckable(True)
        self._history_btn.setStyleSheet(_nav_style)
        self._history_btn.setToolTip(
            "Migration History — every past run with row counts, elapsed time, "
            "errors, and a link to the verification report."
        )
        self._history_btn.toggled.connect(lambda c: self._switch_panel(2, c, self._history_btn))
        nav_layout.addWidget(self._history_btn)

        self._perf_nav_btn = QPushButton("Performance")
        self._perf_nav_btn.setFixedHeight(28)
        self._perf_nav_btn.setCheckable(True)
        self._perf_nav_btn.setStyleSheet(_nav_style)
        self._perf_nav_btn.setToolTip(
            "Live Performance — real-time CPU, memory, rows/sec, MB/sec, "
            "and worker-pool utilization during a running migration."
        )
        self._perf_nav_btn.toggled.connect(lambda c: self._switch_panel(3, c, self._perf_nav_btn))
        nav_layout.addWidget(self._perf_nav_btn)

        self._advisor_btn = QPushButton("AI Advisor")
        self._advisor_btn.setFixedHeight(28)
        self._advisor_btn.setCheckable(True)
        self._advisor_btn.setStyleSheet(_nav_style)
        self._advisor_btn.setToolTip(
            "AI Advisor — LLM-backed Q&A about your schema, plan, and conversion "
            "gaps."
        )
        self._advisor_btn.toggled.connect(lambda c: self._switch_panel(4, c, self._advisor_btn))
        nav_layout.addWidget(self._advisor_btn)

        self._diag_btn = QPushButton("Diagnostics")
        self._diag_btn.setFixedHeight(28)
        self._diag_btn.setCheckable(True)
        self._diag_btn.setStyleSheet(_nav_style)
        self._diag_btn.setToolTip(
            "Diagnostics — engine event stream with root-cause analysis for "
            "any failed or slow chunk.  Useful when a migration misbehaves."
        )
        self._diag_btn.toggled.connect(lambda c: self._switch_panel(5, c, self._diag_btn))
        nav_layout.addWidget(self._diag_btn)

        self._tasks_btn = QPushButton("Tasks")
        self._tasks_btn.setFixedHeight(28)
        self._tasks_btn.setCheckable(True)
        self._tasks_btn.setStyleSheet(_nav_style)
        self._tasks_btn.setToolTip(
            "Tasks — running and recently-completed background jobs "
            "(extracts, validation runs, CDC streams)."
        )
        self._tasks_btn.toggled.connect(lambda c: self._switch_panel(6, c, self._tasks_btn))
        nav_layout.addWidget(self._tasks_btn)

        self._sched_btn = QPushButton("Scheduler")
        self._sched_btn.setFixedHeight(28)
        self._sched_btn.setCheckable(True)
        self._sched_btn.setStyleSheet(_nav_style)
        self._sched_btn.setToolTip(
            "Scheduler — run migrations on a cron-like schedule (off-hours bulk loads, "
            "weekly CDC catchup)."
        )
        self._sched_btn.toggled.connect(lambda c: self._switch_panel(7, c, self._sched_btn))
        nav_layout.addWidget(self._sched_btn)

        self._typemap_btn = QPushButton("Type Map")
        self._typemap_btn.setFixedHeight(28)
        self._typemap_btn.setCheckable(True)
        self._typemap_btn.setStyleSheet(_nav_style)
        self._typemap_btn.setToolTip(
            "Type Map — view and override how source types convert to target "
            "types (e.g. Oracle NUMBER(p,s) → PG NUMERIC(p,s) | BIGINT | INTEGER)."
        )
        self._typemap_btn.toggled.connect(lambda c: self._switch_panel(8, c, self._typemap_btn))
        nav_layout.addWidget(self._typemap_btn)

        _pg_pg_style = _nav_style + "QPushButton { color:#22d3ee; font-weight:700; }"
        self._pg_pg_btn = QPushButton("⚡ PG→PG")
        self._pg_pg_btn.setFixedHeight(28)
        self._pg_pg_btn.setCheckable(True)
        self._pg_pg_btn.setStyleSheet(_pg_pg_style)
        self._pg_pg_btn.setToolTip(
            "PostgreSQL → PostgreSQL ultra-fast migration\n"
            "Binary COPY direct pipe · ctid chunking · 64 workers\n"
            "Target: 1 TB in ≈ 2 minutes on NVMe or 100 Gbps"
        )
        self._pg_pg_btn.toggled.connect(lambda c: self._switch_panel(9, c, self._pg_pg_btn))
        nav_layout.addWidget(self._pg_pg_btn)

        self._gap_report_btn = QPushButton("Gap Report")
        self._gap_report_btn.setFixedHeight(28)
        self._gap_report_btn.setCheckable(True)
        self._gap_report_btn.setStyleSheet(_nav_style)
        self._gap_report_btn.setToolTip(
            "Migration Advisor — load Oracle SQL files and see exactly which "
            "constructs auto-translate (95%) and which need human review (5%)."
        )
        self._gap_report_btn.toggled.connect(
            lambda c: self._switch_panel(10, c, self._gap_report_btn)
        )
        nav_layout.addWidget(self._gap_report_btn)

        _verify_style = (
            _nav_style
            + "QPushButton { color:#9d6fff; font-weight:700; }"
            + "QPushButton:checked { color:#c4b5fd; background:#1a0f38; "
            "  border-left:2px solid #7c3aed; }"
        )
        self._verify_btn = QPushButton("✦ Verify")
        self._verify_btn.setFixedHeight(28)
        self._verify_btn.setCheckable(True)
        self._verify_btn.setStyleSheet(_verify_style)
        self._verify_btn.setToolTip(
            "Merkle Verification — load a previous migration's 05_validation/ folder "
            "and confirm cryptographic partition-level data integrity without re-migrating."
        )
        self._verify_btn.toggled.connect(
            lambda c: self._switch_panel(11, c, self._verify_btn)
        )
        nav_layout.addWidget(self._verify_btn)

        _copilot_style = (
            _nav_style
            + "QPushButton { color:#f97316; font-weight:700; }"
            + "QPushButton:checked { color:#fb8540; background:#04222b; "
            "  border-left:2px solid #f97316; }"
        )
        self._copilot_btn = QPushButton("🤖 Copilot")
        self._copilot_btn.setFixedHeight(28)
        self._copilot_btn.setCheckable(True)
        self._copilot_btn.setStyleSheet(_copilot_style)
        self._copilot_btn.setToolTip(
            "Migration Copilot — DBMigrateAIPro's own AI, running locally. "
            "Chat to assess, plan, convert, validate, and run your migration. "
            "No API key, no cloud; destructive actions ask first."
        )
        self._copilot_btn.toggled.connect(
            lambda c: self._switch_panel(12, c, self._copilot_btn)
        )
        nav_layout.addWidget(self._copilot_btn)

        nav_layout.addStretch()

        nav_scroll = _QSA()
        nav_scroll.setWidget(nav_container)
        nav_scroll.setWidgetResizable(True)
        nav_scroll.setFrameShape(QFrame.Shape.NoFrame)
        nav_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        nav_scroll.setMinimumHeight(36)
        nav_scroll.setStyleSheet(
            "QScrollArea { background:transparent; border:none; }"
            "QScrollBar:horizontal { background:#0d1018; height:5px; border:none; }"
            "QScrollBar::handle:horizontal { background:#2c3547; border-radius:2px; min-width:20px; }"
            "QScrollBar::handle:horizontal:hover { background:#3a4560; }"
            "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; height:0; }"
            "QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background:transparent; }"
        )
        layout.addWidget(nav_scroll, 1)

        sep_ai = QFrame()
        sep_ai.setFrameShape(QFrame.Shape.VLine)
        sep_ai.setStyleSheet("color:#232a38; margin: 8px 6px;")
        layout.addWidget(sep_ai)

        # ── Restart button ───────────────────────────────────────────────
        self._restart_btn = QPushButton("🔄 Restart")
        self._restart_btn.setFixedHeight(28)
        self._restart_btn.setToolTip("Restart the application")
        self._restart_btn.setStyleSheet("""
            QPushButton {
                background: #1a1020; color: #ff9f43;
                border: 1px solid #ff9f4355; border-radius: 6px;
                padding: 3px 12px; font-size: 11px; font-weight: bold;
            }
            QPushButton:hover {
                background: #2a1a30; color: #ffb366;
                border-color: #ff9f43;
            }
            QPushButton:pressed { background: #0d0810; }
        """)
        self._restart_btn.clicked.connect(self._restart_app)
        layout.addWidget(self._restart_btn)

        # (Licensing removed — the tool is free with all features unlocked, so
        # there is no plan badge or license manager.)

        status_dot = QLabel("●")
        status_dot.setStyleSheet("color:#2dff9f; font-size:8px;")
        layout.addWidget(status_dot)

        self._status_label = QLabel("Ready")
        self._status_label.setStyleSheet("color:#6b7591; font-size:10px; margin-right:4px;")
        layout.addWidget(self._status_label)

        # Initial state — only Start is enabled until a migration is running
        self._update_pipe_state("idle")

        return bar

    def _restart_app(self):
        """Restart the entire application."""
        import sys
        import os
        from PyQt6.QtWidgets import QApplication

        # Stop any running monitors
        if hasattr(self, '_live_resource_monitor') and self._live_resource_monitor:
            try:
                self._live_resource_monitor.stop()
            except Exception:
                pass
        # Restart the process
        QApplication.quit()
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def _on_autopilot_toggle(self, checked: bool):
        """Switch between Classic UI and DBMigratePro AI panel."""
        if checked:
            self._uncheck_nav_buttons(exclude=self._autopilot_btn)
            self._main_stack.setCurrentIndex(1)
            self._autopilot_btn.setText("← Back to Classic")
            self.statusBar().showMessage(
                "DBMigratePro AI — connect source & target, then press START"
            )
        else:
            self._main_stack.setCurrentIndex(0)
            self._autopilot_btn.setText("🤖  AI")
            self.statusBar().showMessage("Ready — drag a DB from the palette to start")

    def _switch_panel(self, index: int, checked: bool, sender_btn):
        """Generic helper to switch the main stack page.

        Licensing was removed — every panel is freely accessible, so there is
        no gating here any more.
        """
        _labels = {
            2: "Migration History", 3: "Performance Monitor",
            4: "AI Schema Advisor", 5: "Diagnostics",
            6: "Tasks", 7: "Scheduler", 8: "Type Mapping",
            9:  "PG → PG Ultra-fast Migration",
            10: "Migration Gap Report (95% / 5%)",
            11: "Merkle Verification",
            12: "Migration Copilot",
        }

        if checked:
            self._uncheck_nav_buttons(exclude=sender_btn)
            self._main_stack.setCurrentIndex(index)
            self.statusBar().showMessage(_labels.get(index, ""))
        else:
            self._main_stack.setCurrentIndex(0)
            self.statusBar().showMessage("Ready — drag a DB from the palette to start")

    def _open_migration_builder(self) -> None:
        """Show the redesigned Migration Builder workspace embedded in the main
        window (not a separate window) so the migration — and its live progress
        — stays on the tool's main page. Lazily added to the main stack on first
        use and reused thereafter.
        """
        from ui.migration_builder import MigrationBuilder
        widget = getattr(self, "_mbuilder_widget", None)
        if widget is None:
            widget = MigrationBuilder()
            self._main_stack.addWidget(widget)
            self._mbuilder_widget = widget
        self._uncheck_nav_buttons(exclude=None)
        self._main_stack.setCurrentWidget(widget)
        self.statusBar().showMessage("Migration Builder")

    def _open_verification_from_history(self, project_path: str) -> None:
        """Cross-link from History panel: open Verification with the given
        run's 05_validation/ folder preloaded.

        Triggered by right-clicking a completed run in MigrationHistoryPanel
        and choosing 'Open Verification'. Saves the user from manually
        navigating to the Verification tab and browsing to the folder.
        """
        from pathlib import Path
        validation_dir = Path(project_path) / "05_validation"
        if not validation_dir.exists():
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.information(
                self,
                "No Verification Report",
                f"This run does not have a Merkle verification report.\n\n"
                f"Looked for: {validation_dir}\n\n"
                f"To produce one, re-run the migration with --merkle "
                f"(CLI) or enable Merkle Verification in the Migration panel.",
            )
            return

        # Switch to page 11 (Verification), update nav toggle state, preload
        # the folder via the panel's public method.
        self._main_stack.setCurrentIndex(11)
        self._uncheck_nav_buttons(exclude=getattr(self, "_verify_btn", None))
        if hasattr(self, "_verify_btn"):
            self._verify_btn.setChecked(True)
        self._verification_panel._load_folder(validation_dir)
        self.statusBar().showMessage(
            f"Loaded verification report from {validation_dir}"
        )

    def _uncheck_nav_buttons(self, exclude=None):
        """Uncheck all nav toggle buttons except the given one."""
        nav_btns = [
            getattr(self, "_autopilot_btn", None),
            getattr(self, "_history_btn",   None),
            getattr(self, "_perf_nav_btn",  None),
            getattr(self, "_advisor_btn",   None),
            getattr(self, "_diag_btn",     None),
            getattr(self, "_tasks_btn",    None),
            getattr(self, "_sched_btn",    None),
            getattr(self, "_typemap_btn",     None),
            getattr(self, "_pg_pg_btn",       None),
            getattr(self, "_gap_report_btn",  None),
            getattr(self, "_verify_btn",      None),
            getattr(self, "_copilot_btn",     None),
        ]
        for btn in nav_btns:
            if btn is not None and btn is not exclude and btn.isChecked():
                btn.blockSignals(True)
                btn.setChecked(False)
                btn.blockSignals(False)
                # Reset autopilot label
                if btn is getattr(self, "_autopilot_btn", None):
                    btn.setText("🤖  AI")

    # ── Migration session wiring ────────────────────────────────────────

    def _on_migration_started(self, src_conn, tgt_conn, src_type, tgt_type, src_schema, tgt_schema):
        """Called when AutoPilot starts — bind ALL panels to the live session."""
        from loguru import logger
        logger.info(f"[MainWindow] Migration started: {src_type}.{src_schema} → {tgt_type}.{tgt_schema}")

        # 1. Bind Advisor Panel → live schema analysis (auto-triggers analysis)
        try:
            self._advisor_panel.bind_session(src_conn, tgt_conn, src_type, tgt_type, src_schema)
            logger.info("[MainWindow] Advisor panel bound to live session")
        except Exception as e:
            logger.warning(f"[MainWindow] Failed to bind advisor: {e}")

        # 2. Bind Performance Panel → live resource monitoring + table tracking
        try:
            from core.resource_monitor import ResourceMonitor
            monitor = ResourceMonitor(interval_sec=2.0)
            monitor.start()
            self._live_resource_monitor = monitor

            # Discover tables for progress tracking
            try:
                tables = src_conn.list_tables(src_schema)
            except Exception:
                tables = []
            total_rows = 0
            for t in tables:
                try:
                    meta = src_conn.get_table_meta(src_schema, t)
                    total_rows += meta.row_count
                except Exception:
                    pass

            self._perf_panel.start_monitoring(
                tables=tables,
                total_rows=total_rows or 1,
                max_workers=8,
            )
            self._perf_panel.bind_migration(resource_monitor=monitor)
            logger.info(f"[MainWindow] Performance panel: {len(tables)} tables, {total_rows:,} rows")
        except Exception as e:
            logger.warning(f"[MainWindow] Failed to bind performance: {e}")

        # 3. Bind History Panel → project history (create DB if needed)
        try:
            if self._active_project:
                project_path = self._project_store.get_project_path(self._active_project.name)
                self._history_panel.bind_project(str(project_path))
            else:
                # No project — use default location
                import pathlib
                default_path = pathlib.Path.home() / "DBMigratePro" / "history"
                default_path.mkdir(parents=True, exist_ok=True)
                self._history_panel.bind_project(str(default_path))
            logger.info("[MainWindow] History panel bound")
        except Exception as e:
            logger.warning(f"[MainWindow] Failed to bind history: {e}")

        # 4. Bind Migration Copilot → enable live discover/assess/plan/execute tools
        try:
            def _cfg_dict(conn):
                cfg = getattr(conn, "config", None) or getattr(conn, "_config", None)
                if cfg is None:
                    return {}
                return dict(cfg.__dict__) if hasattr(cfg, "__dict__") else dict(cfg)

            self._copilot_panel.bind_connectors(
                source_connector=src_conn,
                target_connector=tgt_conn,
                source_db_type=src_type,
                target_db_type=tgt_type,
                source_schema=src_schema,
                target_schema=tgt_schema,
                source_connector_cls=type(src_conn),
                target_connector_cls=type(tgt_conn),
                source_config=_cfg_dict(src_conn),
                target_config=_cfg_dict(tgt_conn),
            )
            logger.info("[MainWindow] Copilot panel bound to live session")
        except Exception as e:
            logger.warning(f"[MainWindow] Failed to bind copilot: {e}")

        self.statusBar().showMessage(f"Migrating: {src_type}.{src_schema} → {tgt_type}.{tgt_schema}")

    def _on_migration_status(self, status):
        """Forward every AutoPilot status update to all interested panels."""
        # 1. Performance Panel — update per-table progress + throughput sparkline
        try:
            for tr in getattr(status, 'table_results', []):
                table = tr.table_name
                rows_done = tr.rows_done
                rows_total = tr.rows_total
                pct = (rows_done / rows_total * 100) if rows_total > 0 else 0
                self._perf_panel.update_table_progress(table, pct, rows_done, rows_total)

            # Update throughput sparkline
            throughput = getattr(status, 'throughput', 0)
            if throughput > 0 and hasattr(self._perf_panel, '_sparkline_tp'):
                self._perf_panel._sparkline_tp.push(throughput)

            # Update overall progress
            if hasattr(self._perf_panel, '_overall_bar'):
                self._perf_panel._overall_bar.setValue(int(status.progress_pct))

            # Update KPI cards
            if hasattr(self._perf_panel, '_kpi_throughput'):
                self._perf_panel._kpi_throughput.setText(
                    f"{throughput / 1000:.1f}K r/s" if throughput < 1_000_000
                    else f"{throughput / 1_000_000:.1f}M r/s"
                )
            if hasattr(self._perf_panel, '_kpi_rows'):
                rd = status.rows_done
                self._perf_panel._kpi_rows.setText(
                    f"{rd / 1_000_000:.1f}M" if rd >= 1_000_000
                    else f"{rd / 1000:.0f}K" if rd >= 1000
                    else str(rd)
                )
            if hasattr(self._perf_panel, '_kpi_tables'):
                self._perf_panel._kpi_tables.setText(
                    f"{status.tables_done}/{status.tables_total}"
                )
        except Exception:
            pass

        # 2. Diagnostics Panel
        try:
            self._diagnostics_panel.update_status(status)
        except Exception:
            pass

        # 3. Migration Panel (bottom bar) — update per-table rows
        try:
            for tr in getattr(status, 'table_results', []):
                self._mig_panel.update_table(
                    table=tr.table_name,
                    rows_done=tr.rows_done,
                    rows_total=tr.rows_total,
                    speed_rps=tr.throughput,
                    elapsed_sec=tr.elapsed_sec,
                    status=tr.status.value,
                    error=tr.error_msg,
                )
        except Exception:
            pass

    def _build_left_palette(self) -> QWidget:
        panel = QWidget()
        panel.setMinimumWidth(200)   # resizable — user can widen for object browser
        panel.setStyleSheet("background:#0d1018; border-right:1px solid #232a38;")
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        tabs = QTabWidget()
        tabs.setStyleSheet("""
            QTabWidget::pane { border:none; background:#0d1018; }
            QTabBar::tab {
                background:#080b11; color:#6b7591;
                padding:5px 7px; font-size:9px; font-weight:600;
                border-bottom:2px solid transparent;
            }
            QTabBar::tab:selected { color:#f97316; border-bottom-color:#f97316; background:#0d1018; }
        """)
        tabs.addTab(self._build_palette_tab(), "PALETTE")
        tabs.addTab(self._build_saved_tab(),   "SAVED")

        # ── Object Browser tab ────────────────────────────────────────────
        self._obj_browser = ObjectBrowserPanel()
        self._obj_browser.migration_requested.connect(
            self._on_browser_migration_requested
        )
        tabs.addTab(self._obj_browser, "OBJECTS")

        # ── DB Explorer tab ───────────────────────────────────────────────
        self._db_explorer = DBExplorerPage()
        tabs.addTab(self._db_explorer, "🗂 EXPLORER")

        # Refresh dropdowns whenever the relevant tabs become visible
        def _on_tab_changed(idx: int):
            label = tabs.tabText(idx)
            if label == "OBJECTS":
                self._obj_browser._refresh_conn_list()
            elif label == "🗂 EXPLORER":
                self._db_explorer.refresh_connections()

        tabs.currentChanged.connect(_on_tab_changed)

        outer.addWidget(tabs)
        return panel

    def _build_palette_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(8, 10, 8, 8)
        layout.setSpacing(4)

        dbs = [
            ("oracle",    "Oracle"),
            ("postgres",  "PostgreSQL"),
            ("mysql",     "MySQL"),
            ("mssql",     "SQL Server"),
            ("sybase",    "SAP ASE (Sybase)"),
            ("mongodb",   "MongoDB"),
            ("snowflake", "Snowflake"),
            ("bigquery",  "BigQuery"),
            ("db2",       "IBM Db2"),
        ]
        for db_type, short in dbs:
            layout.addWidget(DBPaletteItem(db_type, short))

        # ── Cloud section ─────────────────────────────────────────
        cloud_lbl = QLabel("CLOUD")
        cloud_lbl.setStyleSheet(
            "color:#ff9900; font-size:9px; font-weight:700; "
            "letter-spacing:0.08em; padding:8px 0 2px 8px; border-top:1px solid #232a38;"
        )
        layout.addWidget(cloud_lbl)

        cloud_dbs = [
            ("aws_rds_pg",        "AWS RDS PG"),
            ("aws_rds_mysql",     "AWS RDS MySQL"),
            ("aws_aurora_pg",     "AWS Aurora PG"),
            ("aws_aurora_mysql",  "AWS Aurora MySQL"),
            ("azure_sql",         "Azure SQL"),
            ("azure_pg",          "Azure PG"),
            ("gcp_cloudsql_pg",   "GCP Cloud SQL PG"),
            ("gcp_cloudsql_mysql","GCP Cloud SQL MySQL"),
            ("oci_oracle",        "OCI Oracle"),
            ("oci_pg",            "OCI PostgreSQL"),
        ]
        for db_type, short in cloud_dbs:
            layout.addWidget(DBPaletteItem(db_type, short))

        layout.addStretch()
        hint = QLabel("Drag onto canvas  ->")
        hint.setStyleSheet("color:#3a4560; font-size:8px;")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(hint)
        return w

    def _build_saved_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(6)

        # Search box
        self._conn_search = QLineEdit()
        self._conn_search.setPlaceholderText("Search connections...")
        self._conn_search.setFixedHeight(24)
        self._conn_search.setStyleSheet(
            "QLineEdit { background:#080b11; border:1px solid #232a38; "
            "color:#b8c2d8; font-size:9px; border-radius:3px; padding:0 4px; }"
        )
        self._conn_search.textChanged.connect(self._filter_saved_connections)
        layout.addWidget(self._conn_search)

        # Connections list
        self._saved_list = QListWidget()
        self._saved_list.setStyleSheet("""
            QListWidget {
                background:#080b11; border:1px solid #1a2035;
                font-size:9px; color:#b8c2d8;
            }
            QListWidget::item { padding:6px 4px; border-bottom:1px solid #141820; }
            QListWidget::item:selected { background:rgba(249, 115, 22,.12); color:#f97316; }
            QListWidget::item:hover { background:#121820; }
        """)
        self._saved_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._saved_list.customContextMenuRequested.connect(self._saved_context_menu)
        self._saved_list.itemDoubleClicked.connect(self._load_saved_connection)
        layout.addWidget(self._saved_list)

        # Action buttons
        btn_row = QWidget()
        br = QHBoxLayout(btn_row)
        br.setContentsMargins(0, 0, 0, 0)
        br.setSpacing(4)

        load_btn = QPushButton("Load")
        load_btn.setFixedHeight(24)
        load_btn.setToolTip("Load selected connection into active node")
        load_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid #1a56db55; "
            "color:#f97316; font-size:9px; border-radius:4px; }"
            "QPushButton:hover { background:#0f2c52; }"
        )
        load_btn.clicked.connect(lambda: self._load_saved_connection(
            self._saved_list.currentItem()
        ))
        br.addWidget(load_btn)

        del_btn = QPushButton("Delete")
        del_btn.setFixedHeight(24)
        del_btn.setStyleSheet(
            "QPushButton { background:#200808; border:1px solid #f8514944; "
            "color:#f85149; font-size:9px; border-radius:4px; }"
            "QPushButton:hover { background:#2d0909; }"
        )
        del_btn.clicked.connect(self._delete_saved_connection)
        br.addWidget(del_btn)
        layout.addWidget(btn_row)

        # Store path hint
        from ui.connection_store import STORE_PATH
        hint = QLabel(f"Stored: {STORE_PATH}")
        hint.setStyleSheet("color:#2c3547; font-size:7px;")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # Load from disk
        self._reload_saved_list()
        return w

    def _build_canvas_area(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Canvas toolbar — 2 rows: pipeline builder (top) + actions (bottom)
        toolbar = QWidget()
        toolbar.setMinimumHeight(62)
        toolbar.setStyleSheet("background:#0d1018; border-bottom:1px solid #232a38;")
        toolbar_vbox = QVBoxLayout(toolbar)
        toolbar_vbox.setContentsMargins(4, 2, 4, 2)
        toolbar_vbox.setSpacing(2)

        # Row 1: pipeline builder
        row1 = QWidget()
        tbar_layout = QHBoxLayout(row1)
        tbar_layout.setContentsMargins(4, 0, 4, 0)
        tbar_layout.setSpacing(3)

        # ── + Source ▾ (DB type picker) ──────────────────────────────────
        src_btn = QPushButton("+ Source  ▾")
        src_btn.setFixedHeight(24)
        src_btn.setToolTip("Add a source database node — choose DB type from menu")
        src_btn.clicked.connect(lambda: self._show_add_node_menu(src_btn, "SOURCE"))
        tbar_layout.addWidget(src_btn)

        # ── + Target ▾ (DB type picker) ──────────────────────────────────
        tgt_btn = QPushButton("+ Target  ▾")
        tgt_btn.setFixedHeight(24)
        tgt_btn.setToolTip("Add a target database node — choose DB type from menu")
        tgt_btn.clicked.connect(lambda: self._show_add_node_menu(tgt_btn, "TARGET"))
        tbar_layout.addWidget(tgt_btn)

        # ── ✏ Transform ───────────────────────────────────────────────────
        tfm_btn = QPushButton("✏ Transform")
        tfm_btn.setFixedHeight(24)
        tfm_btn.setToolTip(
            "Add a Transform block between source and target.\n"
            "Configure: SQL row filter, column renames, type casts."
        )
        tfm_btn.clicked.connect(self._on_add_transform_clicked)
        tbar_layout.addWidget(tfm_btn)

        # ── 🗑 Clear (with confirmation) ──────────────────────────────────
        clr_btn = QPushButton("🗑 Clear")
        clr_btn.setFixedHeight(24)
        clr_btn.setToolTip("Remove all nodes and edges from the canvas")
        clr_btn.clicked.connect(self._on_clear_canvas_clicked)
        tbar_layout.addWidget(clr_btn)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.VLine)
        sep.setStyleSheet("color:#232a38;")
        tbar_layout.addWidget(sep)

        # ── 💾 Save ▾ (Quick Save + Save As) ─────────────────────────────
        save_btn = QPushButton("💾 Save  ▾")
        save_btn.setFixedHeight(24)
        save_btn.setToolTip("Save pipeline session")
        save_btn.clicked.connect(lambda: self._show_save_menu(save_btn))
        tbar_layout.addWidget(save_btn)

        # ── 📂 Load ▾ (Last Session + Open File) ─────────────────────────
        load_btn = QPushButton("📂 Load  ▾")
        load_btn.setFixedHeight(24)
        load_btn.setToolTip("Load a pipeline session")
        load_btn.clicked.connect(lambda: self._show_load_menu(load_btn))
        tbar_layout.addWidget(load_btn)
        tbar_layout.addStretch()

        # Right side of row 1: 🏠 ⟳ 🔄 − +
        _icon_style = (
            "QPushButton { background:#121620; border:1px solid #2e3650; "
            "border-radius:3px; font-size:12px; }"
            "QPushButton:hover { background:#1b2133; border-color:#f97316; }"
        )
        for icon, tip, handler in [
            ("🏠", "Reset canvas view", self._on_home_clicked),
            ("⟳",  "Refresh tables from DB", self._on_refresh_tables),
            ("🔄", "Restart application", self._restart_app),
        ]:
            btn = QPushButton(icon)
            btn.setFixedSize(24, 22)
            btn.setToolTip(tip)
            btn.setStyleSheet(_icon_style)
            btn.clicked.connect(handler)
            tbar_layout.addWidget(btn)

        zoom_out = QPushButton("−")
        zoom_in  = QPushButton("+")
        zoom_out.setFixedSize(22, 22)
        zoom_in.setFixedSize(22, 22)
        zoom_out.clicked.connect(lambda: self.canvas.scale(1/1.2, 1/1.2))
        zoom_in.clicked.connect(lambda: self.canvas.scale(1.2, 1.2))
        tbar_layout.addWidget(zoom_out)
        tbar_layout.addWidget(zoom_in)

        toolbar_vbox.addWidget(row1)

        # Row 2: action buttons (CDC, Due Diligence, Assess, Migrate, Validate, Report)
        row2 = QWidget()
        row2.setStyleSheet("border-top:1px solid #1a2035;")
        tbar2 = QHBoxLayout(row2)
        tbar2.setContentsMargins(4, 0, 4, 0)
        tbar2.setSpacing(3)

        # Style: compact colored buttons
        _as = (
            "QPushButton {{ background:{bg}; border:1px solid {bc}; "
            "color:{fg}; font-size:9px; font-weight:bold; border-radius:4px; "
            "padding:0 8px; }}"
            "QPushButton:hover {{ background:{bgh}; border-color:{fg}; }}"
        )
        _actions = [
            ("📡 CDC",       "Change Data Capture — bulk load + real-time replication",
             "#1a0d2a", "#9d6fff44", "#9d6fff", "#2a1540", self._on_tb_cdc_clicked),
            ("🔬 Due Diligence", "Due Diligence — DB size, encryption, PII, target sizing",
             "#2a1a0d", "#ff990044", "#ff9900", "#3a2515", self._on_due_diligence_clicked),
            ("📊 Assessment",  "Generate 12-section assessment report",
             "#0d1f3a", "#1a56db55", "#79c0ff", "#0f2c52", self._on_assess_schema),
            ("⚡ Migrate",   "Start migration for selected tables",
             "#003040", "#00809955", "#f97316", "#004858", self._on_flash_clicked),
            ("✅ Validate",  "Post-migration validation (row counts)",
             "#0d2a10", "#2dff9f44", "#2dff9f", "#153a18", self._on_validate_clicked),
            ("📋 Report",    "Open latest migration/assessment report",
             "#1a1a0d", "#d2992244", "#d29922", "#2a2a15", self._on_open_report_clicked),
            ("🔧 Migration Engine", "Migration + CDC configurations and settings",
             "#0d2a1a", "#3fb95044", "#3fb950", "#153a20", self._open_migration_engine),
            # ETL toolbar entry removed for v1.0 — feature descoped from launch
            # (kept _open_etl_panel + ui/etl_panel.py in the tree to re-enable later)
            ("📊 Live Metrics", "Real-time metrics during migration (throughput, latency, workers)",
             "#0d1a2a", "#58a6ff44", "#58a6ff", "#0f2540", self._open_monitoring_panel),
        ]
        for label, tip, bg, bc, fg, bgh, handler in _actions:
            btn = QPushButton(label)
            btn.setFixedHeight(22)
            btn.setToolTip(tip)
            btn.setStyleSheet(_as.format(bg=bg, bc=bc, fg=fg, bgh=bgh))
            btn.clicked.connect(handler)
            tbar2.addWidget(btn)
            if "Migrate" in label: self._tb_migrate_btn = btn
            elif "Assessment" in label: self._tb_assess_btn = btn
            elif "Validate" in label: self._tb_validate_btn = btn
            elif "Report" in label: self._tb_report_btn = btn
            elif "CDC" in label: self._tb_cdc_btn = btn
            elif "Due" in label: self._tb_dd_btn = btn

        tbar2.addStretch()
        # Wrap row 2 in horizontal scroll so narrow windows don't clip buttons
        from PyQt6.QtWidgets import QScrollArea as _QSA
        _row2_scroll = _QSA()
        _row2_scroll.setWidget(row2)
        _row2_scroll.setWidgetResizable(True)
        _row2_scroll.setFrameShape(QFrame.Shape.NoFrame)
        _row2_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        _row2_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        _row2_scroll.setFixedHeight(28)
        _row2_scroll.setStyleSheet("QScrollArea { background:transparent; border:none; }")
        toolbar_vbox.addWidget(_row2_scroll)

        layout.addWidget(toolbar)

        self.canvas = MigrationCanvas()
        self.canvas.setAcceptDrops(True)
        self.canvas.migration_requested.connect(self._on_flash_clicked)
        self.canvas.node_selected.connect(self._on_node_selected)
        self.canvas.transform_edit_requested.connect(self._on_edit_transform)
        layout.addWidget(self.canvas, 1)

        # Restore last session; fall back to demo if no session file exists
        if not self._load_session(silent=True):
            self._populate_demo()

        return container

    def _build_right_panel(self) -> QWidget:
        panel = QWidget()
        # Resizable instead of fixed — allows splitter to shrink on narrow screens
        panel.setMinimumWidth(280)
        panel.setMaximumWidth(420)
        panel.setStyleSheet("background:#0d1018; border-left:1px solid #232a38;")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 12, 10, 10)
        layout.setSpacing(10)

        # Node selector label at top
        self._node_label = QLabel("No node selected")
        self._node_label.setStyleSheet(
            "color:#6b7591; font-size:10px; padding:6px 8px;"
            "background:#121620; border:1px solid #232a38; border-radius:6px;"
        )
        self._node_label.setWordWrap(True)
        layout.addWidget(self._node_label)

        self._right_tabs = QTabWidget()
        # ── Tab 1: connection credentials + action buttons ─────────────────
        self._right_tabs.addTab(self._build_conn_tab(),   "Actions")
        # ── Tab 2: table picker + migrate/assess ───────────────────────────
        self._right_tabs.addTab(self._build_tables_tab(), "📋 Tables")
        self._right_tabs.addTab(self._build_perf_tab(),   "📊 Perf")
        self._log_tab_widget = self._build_log_tab()
        self._right_tabs.addTab(self._log_tab_widget,     "📝 Log")
        # Double-click the Log tab → the live log opens in its own maximized
        # window (and back again) — readable while a migration is running.
        self._right_tabs.tabBarDoubleClicked.connect(self._on_right_tab_double_clicked)
        self._right_tabs.setTabToolTip(self._right_tabs.indexOf(self._log_tab_widget),
                                       "Double-click to open the log full screen")

        # ── CDC management tab ────────────────────────────────────────────
        self._cdc_panel = CDCPanel()
        self._cdc_panel.start_cdc_requested.connect(self._on_cdc_panel_start)
        self._cdc_panel.stop_cdc_requested.connect(self._stop_cdc_worker)
        self._cdc_panel.pause_cdc_requested.connect(self._on_cdc_panel_pause)
        self._cdc_panel.prereqs_fix_requested.connect(self._on_prereqs_fix_requested)
        self._right_tabs.addTab(self._cdc_panel, "📡 CDC")

        layout.addWidget(self._right_tabs)

        return panel

    def _build_conn_tab(self) -> QWidget:
        """
        Actions tab — credentials + action buttons.
        Contains: connection name + 6 DB fields + Test / Apply / Save buttons.
        Kept deliberately short so nothing overflows.
        """
        from PyQt6.QtWidgets import QScrollArea, QCheckBox

        # Scrollable inner widget so it still works if the window is very small
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setSpacing(4)
        layout.setContentsMargins(8, 8, 8, 8)

        self._conn_fields = {}

        # ── helper: add a labelled field ─────────────────────────────
        def _field(key, lbl_text, placeholder, password=False):
            lbl = QLabel(lbl_text.upper())
            lbl.setStyleSheet(
                "color:#6b7591; font-size:9px; letter-spacing:0.04em; margin-top:3px;")
            layout.addWidget(lbl)
            fld = QLineEdit()
            fld.setPlaceholderText(placeholder)
            fld.setFixedHeight(26)
            if password:
                fld.setEchoMode(QLineEdit.EchoMode.Password)
            fld.setStyleSheet(
                "QLineEdit { background:#080e1a; border:1px solid #1e2d45; "
                "border-radius:4px; padding:0 7px; color:#dce3f0; font-size:10px; }"
                "QLineEdit:focus { border-color:#f97316; }"
            )
            fld.textChanged.connect(lambda t, k=key: self._on_field_changed(k, t))
            layout.addWidget(fld)
            self._conn_fields[key] = fld

        # ── Connection name ───────────────────────────────────────────
        lbl_cn = QLabel("CONNECTION NAME")
        lbl_cn.setStyleSheet(
            "color:#f97316; font-size:9px; font-weight:700; letter-spacing:0.05em;")
        layout.addWidget(lbl_cn)
        self._conn_name_field = QLineEdit()
        self._conn_name_field.setPlaceholderText("e.g. PROD_ORACLE_HR")
        self._conn_name_field.setFixedHeight(28)
        self._conn_name_field.setStyleSheet(
            "QLineEdit { border:1px solid #1a56db66; background:#0d1f3a; color:#dce3f0; "
            "border-radius:4px; padding:0 7px; font-weight:600; font-size:10px; }"
            "QLineEdit:focus { border-color:#f97316; }"
        )
        layout.addWidget(self._conn_name_field)

        # thin rule
        div = QFrame(); div.setFrameShape(QFrame.Shape.HLine)
        div.setStyleSheet("color:#1a2035; margin-top:4px; margin-bottom:2px;")
        layout.addWidget(div)

        # ── DB fields ────────────────────────────────────────────────
        _field("host",     "Host",     "127.0.0.1  (use IP, not hostname)")
        _field("port",     "Port",     "e.g.  1521  /  5432  /  3306")
        _field("database", "Database", "e.g.  ORCL  /  mydb")
        _field("username", "Username", "e.g.  hr_user")
        _field("password", "Password", "",  password=True)
        _field("schema",   "Schema",   "e.g.  public  /  HR")

        # save password checkbox
        self._save_pwd_chk = QCheckBox("Save password")
        self._save_pwd_chk.setChecked(True)
        self._save_pwd_chk.setStyleSheet(
            "QCheckBox { color:#6b7591; font-size:9px; margin-top:4px; }"
            "QCheckBox::indicator { width:13px; height:13px; }"
        )
        layout.addWidget(self._save_pwd_chk)

        # ── thin rule before buttons ──────────────────────────────────
        div2 = QFrame(); div2.setFrameShape(QFrame.Shape.HLine)
        div2.setStyleSheet("color:#1a2035; margin-top:6px; margin-bottom:4px;")
        layout.addWidget(div2)

        # ── Test + Apply (side by side) ───────────────────────────────
        row1 = QWidget()
        r1   = QHBoxLayout(row1)
        r1.setContentsMargins(0, 0, 0, 0); r1.setSpacing(6)

        test_btn = QPushButton("🔌  Test Connection")
        test_btn.setFixedHeight(28)
        test_btn.setToolTip("Test credentials and load the table list into the Tables tab")
        test_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid #1a56db55; "
            "color:#79c0ff; font-size:9px; border-radius:5px; }"
            "QPushButton:hover { background:#0f2c52; border-color:#58a6ff; color:#58a6ff; }"
        )
        test_btn.clicked.connect(self._on_test_connection)
        r1.addWidget(test_btn)

        apply_btn = QPushButton("✔  Apply")
        apply_btn.setFixedHeight(28)
        apply_btn.setToolTip("Save config + selected tables back onto this canvas node")
        apply_btn.setStyleSheet(
            "QPushButton { background:#0e3a1a; border:1px solid #2dff9f44; "
            "color:#2dff9f; font-size:9px; border-radius:5px; }"
            "QPushButton:hover { background:#154d25; border-color:#2dff9f; }"
        )
        apply_btn.clicked.connect(self._on_apply_conn)
        r1.addWidget(apply_btn)
        layout.addWidget(row1)

        # ── Save Connection (full width) ──────────────────────────────
        save_btn = QPushButton("💾  Save Connection")
        save_btn.setFixedHeight(30)
        save_btn.setToolTip("Save to Saved Connections list (left sidebar › SAVED tab)")
        save_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid #1a56db; "
            "color:#f97316; font-size:10px; font-weight:600; border-radius:6px; }"
            "QPushButton:hover { background:#0f2c52; border-color:#f97316; }"
        )
        save_btn.clicked.connect(self._on_save_connection)
        layout.addWidget(save_btn)

        # ── Separator ─────────────────────────────────────────────────
        div_act = QFrame(); div_act.setFrameShape(QFrame.Shape.HLine)
        div_act.setStyleSheet("color:#1a2035; margin:6px 0;")
        layout.addWidget(div_act)

        # ── ⚡ Migrate Now ────────────────────────────────────────────
        self._migrate_now_btn = QPushButton("⚡  Migrate Now")
        self._migrate_now_btn.setObjectName("flash_btn")
        self._migrate_now_btn.setFixedHeight(36)
        self._migrate_now_btn.setToolTip("Start migration: source → target for all selected tables")
        self._migrate_now_btn.setStyleSheet(
            "QPushButton {"
            "  background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "    stop:0 #f97316, stop:1 #008fb3);"
            "  color:#080b11; font-weight:bold; font-size:12px;"
            "  border:none; border-radius:7px;"
            "}"
            "QPushButton:hover { background:#f97316; }"
            "QPushButton:disabled {"
            "  background:#1a2035; color:#3a4560; border:1px solid #232a38;"
            "}"
        )
        self._migrate_now_btn.clicked.connect(self._on_flash_clicked)
        layout.addWidget(self._migrate_now_btn)

        # ── 🔍 Assess Schema ─────────────────────────────────────────
        assess_btn = QPushButton("🔍  Assess Schema")
        assess_btn.setFixedHeight(28)
        assess_btn.setToolTip("Scan source schema and generate a 12-section HTML assessment report")
        assess_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid #1a56db; "
            "color:#79c0ff; font-size:10px; border-radius:6px; }"
            "QPushButton:hover { background:#0f2c52; border-color:#58a6ff; color:#58a6ff; }"
        )
        assess_btn.clicked.connect(self._on_assess_schema)
        layout.addWidget(assess_btn)

        # ── 📊 Generate Report ────────────────────────────────────────
        report_btn = QPushButton("📊  Generate Report")
        report_btn.setFixedHeight(28)
        report_btn.setToolTip("Open the latest assessment or migration report")
        report_btn.setStyleSheet(
            "QPushButton { background:#1a1a0d; border:1px solid #d2992244; "
            "color:#d29922; font-size:10px; border-radius:6px; }"
            "QPushButton:hover { background:#2a2a15; border-color:#d29922; color:#e3b341; }"
        )
        report_btn.clicked.connect(self._on_open_report_clicked)
        layout.addWidget(report_btn)

        # ── 📊 Live Metrics ─────────────────────────────────────────────
        mon_btn = QPushButton("📊  Live Metrics")
        mon_btn.setFixedHeight(28)
        mon_btn.setToolTip("Real-time metrics during migration — throughput, latency, worker pool, system resources")
        mon_btn.setStyleSheet(
            "QPushButton { background:#0d1a2a; border:1px solid #58a6ff44; "
            "color:#58a6ff; font-size:10px; border-radius:6px; }"
            "QPushButton:hover { background:#0f2540; border-color:#58a6ff; color:#f97316; }"
        )
        mon_btn.clicked.connect(self._open_monitoring_panel)
        layout.addWidget(mon_btn)

        # ── 🔧 Migration Engine ────────────────────────────────────────
        eng_btn = QPushButton("🔧  Migration Engine")
        eng_btn.setFixedHeight(28)
        eng_btn.setToolTip("Migration + CDC configurations and settings")
        eng_btn.setStyleSheet(
            "QPushButton { background:#0d2a1a; border:1px solid #3fb95044; "
            "color:#3fb950; font-size:10px; border-radius:6px; }"
            "QPushButton:hover { background:#153a20; border-color:#3fb950; color:#2dff9f; }"
        )
        eng_btn.clicked.connect(self._open_migration_engine)
        layout.addWidget(eng_btn)

        # ── ✅ Validate ────────────────────────────────────────────────
        val_btn = QPushButton("✅  Validate")
        val_btn.setFixedHeight(28)
        val_btn.setToolTip("Post-migration validation — row counts + checksums")
        val_btn.setStyleSheet(
            "QPushButton { background:#0d2a10; border:1px solid #2dff9f44; "
            "color:#2dff9f; font-size:10px; border-radius:6px; }"
            "QPushButton:hover { background:#153a18; border-color:#2dff9f; }"
        )
        val_btn.clicked.connect(self._on_validate_clicked)
        layout.addWidget(val_btn)

        layout.addStretch()

        # Wrap in scroll area so very small window heights still work
        scroll = QScrollArea()
        scroll.setWidget(inner)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setStyleSheet(
            "QScrollArea { background:#0d1018; border:none; }"
            "QScrollBar:vertical { background:#080b11; width:6px; border-radius:3px; }"
            "QScrollBar::handle:vertical { background:#2c3547; border-radius:3px; }"
        )
        return scroll

    def _build_tables_tab(self) -> QWidget:
        """
        📋 Tables tab — table picker + all action buttons.
        Full vertical space is given to the table list which grows to fill.
        """
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setSpacing(5)
        layout.setContentsMargins(8, 8, 8, 8)

        # ── TABLES header: label + count + Refresh ────────────────────
        hdr = QWidget()
        hl  = QHBoxLayout(hdr)
        hl.setContentsMargins(0, 0, 0, 0); hl.setSpacing(4)

        tbl_lbl = QLabel("TABLES")
        tbl_lbl.setStyleSheet(
            "color:#f97316; font-size:9px; font-weight:700; letter-spacing:0.05em;")
        hl.addWidget(tbl_lbl)

        self._table_status = QLabel("")
        self._table_status.setStyleSheet("color:#6b7591; font-size:9px;")
        hl.addWidget(self._table_status, 1)

        refresh_btn = QPushButton("⟳  Refresh")
        refresh_btn.setFixedHeight(22)
        refresh_btn.setFixedWidth(70)
        refresh_btn.setToolTip("Connect and reload table list from database")
        refresh_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid #1a56db55; "
            "color:#f97316; font-size:9px; border-radius:4px; }"
            "QPushButton:hover { background:#0f2c52; border-color:#f97316; }"
            "QPushButton:disabled { color:#333d50; border-color:#232a38; }"
        )
        refresh_btn.clicked.connect(self._on_refresh_tables)
        self._refresh_btn = refresh_btn
        hl.addWidget(refresh_btn)
        layout.addWidget(hdr)

        # ── Filter box ────────────────────────────────────────────────
        self._table_search = QLineEdit()
        self._table_search.setPlaceholderText("Filter tables…")
        self._table_search.setFixedHeight(24)
        self._table_search.setStyleSheet(
            "QLineEdit { background:#080b11; border:1px solid #232a38; "
            "color:#b8c2d8; font-size:9px; border-radius:4px; padding:0 6px; }"
            "QLineEdit:focus { border-color:#f97316; }"
        )
        self._table_search.textChanged.connect(self._on_table_filter_changed)
        layout.addWidget(self._table_search)

        # ── Table list — takes all remaining vertical space ───────────
        self._table_list = QListWidget()
        self._table_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self._table_list.setStyleSheet(
            "QListWidget { background:#080b11; border:1px solid #232a38; "
            "font-size:10px; border-radius:4px; }"
            "QListWidget::item { padding:3px 6px; }"
            "QListWidget::item:hover { background:#1a2035; }"
            "QListWidget::item:selected { background:rgba(249, 115, 22,0.15); color:#f97316; }"
        )
        self._table_list.itemSelectionChanged.connect(self._on_table_selection_changed)
        layout.addWidget(self._table_list, 1)   # stretch factor 1 = fills space

        # ── Select All / Clear row ────────────────────────────────────
        sel_row = QWidget()
        sl = QHBoxLayout(sel_row)
        sl.setContentsMargins(0, 2, 0, 2); sl.setSpacing(6)
        sel_all_btn = QPushButton("Select All")
        sel_all_btn.setFixedHeight(22)
        sel_all_btn.setStyleSheet("font-size:9px;")
        sel_all_btn.clicked.connect(self._table_list.selectAll)
        sl.addWidget(sel_all_btn)
        clr_btn = QPushButton("Clear")
        clr_btn.setFixedHeight(22)
        clr_btn.setStyleSheet("font-size:9px;")
        clr_btn.clicked.connect(self._table_list.clearSelection)
        sl.addWidget(clr_btn)
        layout.addWidget(sel_row)

        return w

    # ── Node selection -> right panel sync ─────────
    def _on_node_selected(self, node) -> None:
        """Called when user clicks a canvas node. Populate the right panel."""
        self._selected_node = node
        if node is None:
            self._node_label.setText("No node selected — click a node to configure")
            # Clear fields
            for field in self._conn_fields.values():
                field.blockSignals(True)
                field.clear()
                field.blockSignals(False)
            self._table_list.clear()
            return

        icon = getattr(node, "_icon", "🗄")
        self._node_label.setText(
            f"{icon}  <b style='color:#dce3f0'>{node.conn_name}</b>"
            f"<br><span style='color:#6b7591'>{node.db_type.upper()}</span>"
            f"  <span style='color:#2c3547'>— click fields to edit</span>"
        )
        self._node_label.setTextFormat(Qt.TextFormat.RichText)

        # Fill connection name field
        if hasattr(self, "_conn_name_field"):
            self._conn_name_field.setText(node.conn_name)

        # Populate fields from node.config (block signals to avoid feedback loop)
        cfg = node.config
        for key, field in self._conn_fields.items():
            field.blockSignals(True)
            field.setText(cfg.get(key, ""))
            field.blockSignals(False)

        # Populate table list — blockSignals to prevent _on_table_selection_changed
        # from wiping node.selected_tables while we rebuild the list
        self._populate_table_list(node)

        # Switch to Connection tab
        self._right_tabs.setCurrentIndex(0)

    def _on_field_changed(self, key: str, text: str) -> None:
        """Live-save field changes back into the selected node's config."""
        if self._selected_node:
            self._selected_node.config[key] = text

        # Warn immediately if user types a Windows machine name as the host
        if key == "host" and text:
            import socket
            machine = socket.gethostname()
            text_lower = text.strip().lower()
            is_machine_name = (
                text_lower == machine.lower()
                or text_lower == machine.split(".")[0].lower()
                or (text_lower.startswith("desktop-") or text_lower.startswith("laptop-"))
            )
            not_loopback = text_lower not in ("localhost", "127.0.0.1", "::1")
            if is_machine_name and not_loopback:
                self._log("WARN",
                    f"Host '{text}' is your local machine name. "
                    f"PostgreSQL (and most DBs) listen on 127.0.0.1 by default — "
                    f"using the machine name resolves to network IPs and times out. "
                    f"Use  127.0.0.1  instead."
                )
                self._status_label.setText(f"Use 127.0.0.1 instead of '{text}'")
            elif text_lower.startswith("desktop-") and not_loopback:
                self._log("WARN",
                    f"'{text}' looks like a Windows machine name. "
                    f"Use 127.0.0.1 for local connections."
                )

    def _on_table_selection_changed(self) -> None:
        """Sync table selection back to node.selected_tables and update Migrate button."""
        if self._selected_node:
            self._selected_node.selected_tables = [
                item.data(Qt.ItemDataRole.UserRole)
                for item in self._table_list.selectedItems()
            ]
            self._selected_node.update()  # repaint node

        # Update Migrate Now button label to show count
        if hasattr(self, "_migrate_now_btn"):
            n = len(self._table_list.selectedItems())
            if n == 0:
                self._migrate_now_btn.setText("⚡  Migrate Now")
            elif n == 1:
                tbl = self._table_list.selectedItems()[0].data(Qt.ItemDataRole.UserRole)
                self._migrate_now_btn.setText(f"⚡  Migrate  {tbl}")
            else:
                self._migrate_now_btn.setText(f"⚡  Migrate  {n} tables")

    @_safe_handler
    def _on_apply_conn(self, *_args) -> None:
        """
        Flush the right-panel form into node.config, refresh the node label,
        and confirm selected tables — WITHOUT rebuilding the table list widget
        (which would wipe the selection via itemSelectionChanged).
        """
        if not self._selected_node:
            self._status_label.setText("Select a node first")
            return
        node = self._selected_node

        # Flush every form field explicitly (belt-and-suspenders on top of live sync)
        for key, field in self._conn_fields.items():
            node.config[key] = field.text().strip()

        # Flush currently selected tables from the widget into the node
        selected = [
            item.data(Qt.ItemDataRole.UserRole)
            for item in self._table_list.selectedItems()
        ]
        if selected:                    # keep existing selection if list is empty
            node.selected_tables = selected

        # Rename canvas label from config
        host = node.config.get("host", "")
        db   = node.config.get("database", "")
        if host:
            node.conn_name = f"{node.db_type.upper()}@{host}"
            if db:
                node.conn_name += f"/{db}"

        # Redraw the canvas node (label change) without touching the right panel
        node.update()

        # Update the header label above the right panel only
        icon = getattr(node, "_icon", "🗄")
        self._node_label.setText(
            f"{icon}  <b style='color:#dce3f0'>{node.conn_name}</b>"
            f"<br><span style='color:#6b7591'>{node.db_type.upper()}</span>"
            f"  <span style='color:#2dff9f'>✔ config applied</span>"
        )
        self._node_label.setTextFormat(Qt.TextFormat.RichText)
        if hasattr(self, "_conn_name_field"):
            self._conn_name_field.setText(node.conn_name)

        n_sel = len(node.selected_tables)
        self._status_label.setText(
            f"Config applied — {node.conn_name} — {n_sel} table(s) selected"
        )
        self._log("OK", f"Config applied — '{node.conn_name}', "
                  f"{n_sel} table(s): {node.selected_tables}")

    @_safe_handler
    def _on_test_connection(self, *_args) -> None:
        """Test connection using the real DB connector, then auto-refresh tables."""
        if not self._selected_node:
            self._status_label.setText("Select a node first")
            return
        node = self._selected_node
        cfg  = node.config
        host = cfg.get("host", "").strip()
        if not host:
            self._status_label.setText("Enter a Host to test")
            return
        self._status_label.setText(f"Connecting to {host}…")
        self._table_status.setText("connecting…")
        self._refresh_btn.setEnabled(False)

        node_name = node.conn_name
        self._log("INFO", f"Testing connection to {node.db_type.upper()} @ {cfg.get('host','')}:{cfg.get('port','')}", node=node_name)

        def _run():
            ok, msg, etype = self._try_connector_test(node)
            def _done():
                if ok:
                    self._status_label.setText(f"[OK] {node_name} — connected")
                    self._log("OK", "Connection test passed", node=node_name)
                    self._on_refresh_tables()
                else:
                    self._status_label.setText(f"[FAIL] {msg[:60]}")
                    self._log("ERR", msg, node=node_name)
                    # Extra hints for specific error types
                    if etype == "missing_driver":
                        self._log("WARN",
                            f"Install the driver:  {self._driver_name(node.db_type)}",
                            node=node_name)
                        self._table_status.setText("driver missing")
                    elif etype == "instant_client":
                        self._log("WARN",
                            "Download Oracle Instant Client from oracle.com and add to PATH",
                            node=node_name)
                        self._log("WARN",
                            "Windows: set PATH=C:\\oracle\\instantclient_21_12;%PATH%",
                            node=node_name)
                        self._log("WARN",
                            "Linux:   export LD_LIBRARY_PATH=/opt/oracle/instantclient_21_12:$LD_LIBRARY_PATH",
                            node=node_name)
                        self._table_status.setText("client missing")
                    elif etype == "auth":
                        self._log("WARN", "Check Username and Password fields", node=node_name)
                        self._table_status.setText("auth failed")
                    elif etype == "network":
                        self._log("WARN", "Check Host, Port and firewall rules", node=node_name)
                        self._table_status.setText("unreachable")
                    else:
                        self._table_status.setText("failed")
                    self._refresh_btn.setEnabled(True)
            self._bg_callback.emit(_done)
        threading.Thread(target=_run, daemon=True).start()

    @_safe_handler
    def _on_refresh_tables(self, *_args) -> None:
        """Connect to the DB and load its table list into the panel and node."""
        if not self._selected_node:
            self._status_label.setText("Select a node first")
            return
        node = self._selected_node
        cfg  = node.config
        host = cfg.get("host", "").strip()
        if not host:
            self._status_label.setText("Enter connection details first")
            return

        self._table_status.setText("loading…")
        self._refresh_btn.setEnabled(False)

        node_name = node.conn_name
        self._log("INFO", f"Fetching tables from {node.db_type.upper()} (schema: {cfg.get('schema','') or 'auto'})", node=node_name)

        def _run():
            tables, err, schema_used = self._fetch_tables_from_db(node)
            def _done():
                self._refresh_btn.setEnabled(True)
                if err:
                    self._table_status.setText("Error")
                    self._log("ERR", f"Failed to load tables: {err}", node=node_name)
                    if "not installed" in err or "Driver" in err:
                        self._log("WARN", self._driver_name(node.db_type), node=node_name)
                    elif "Instant Client" in err or "instant_client" in err:
                        self._log("WARN", "Install Oracle Instant Client and add to PATH", node=node_name)
                else:
                    node.tables = tables
                    if not node.selected_tables:
                        node.selected_tables = list(tables)
                    else:
                        node.selected_tables = [t for t in node.selected_tables if t in tables]
                    node.update()
                    self._populate_table_list(node)
                    self._table_status.setText(f"{len(tables)} table(s)")
                    self._status_label.setText(
                        f"[OK] {node.db_type.upper()}@{cfg.get('host','')} — {len(tables)} tables"
                    )
                    self._log("OK",
                        f"Loaded {len(tables)} table(s) from schema '{schema_used}'",
                        node=node_name)

                    # ── Populate Object Browser tab ───────────────────────
                    conn_cls = self._get_connector_cls(node.db_type)
                    if conn_cls is not None and hasattr(self, "_obj_browser"):
                        _browser_cfg = {
                            "host":     cfg.get("host", ""),
                            "port":     int(cfg.get("port") or (
                                1521 if node.db_type == "oracle" else 5432
                            )),
                            "database": cfg.get("database", ""),
                            "username": cfg.get("username", ""),
                            "password": cfg.get("password", ""),
                        }
                        self._obj_browser.load_source(
                            node, conn_cls, _browser_cfg, schema_used
                        )
            self._bg_callback.emit(_done)
        threading.Thread(target=_run, daemon=True).start()

    def _on_table_filter_changed(self, text: str) -> None:
        """Show/hide table list items matching the search string."""
        text = text.strip().lower()
        for i in range(self._table_list.count()):
            item = self._table_list.item(i)
            tbl = item.data(Qt.ItemDataRole.UserRole) or ""
            item.setHidden(bool(text) and text not in tbl.lower())

    def _populate_table_list(self, node) -> None:
        """Reload the table list widget from node.tables / node.selected_tables."""
        self._table_list.blockSignals(True)
        self._table_list.clear()
        for tbl in node.tables:
            item = QListWidgetItem(f"  {tbl}")
            item.setData(Qt.ItemDataRole.UserRole, tbl)
            self._table_list.addItem(item)
            if tbl in node.selected_tables:
                item.setSelected(True)
        self._table_list.blockSignals(False)
        # Re-apply current filter
        self._on_table_filter_changed(self._table_search.text())

    # ── Background worker helpers ──────────────────
    def _driver_name(self, db_type: str) -> str:
        """Return pip install hint for a DB type."""
        return {
            "oracle":    "oracledb              ->  pip install oracledb   (cx_Oracle is discontinued)",
            "postgres":  "psycopg              ->  pip install \"psycopg[binary]\"",
            "mysql":     "pymysql              ->  pip install pymysql",
            "mssql":     "pyodbc + ODBC 18     ->  pip install pyodbc  (then install MS ODBC Driver 18)",
            "snowflake": "snowflake-connector  ->  pip install snowflake-connector-python",
            "bigquery":  "google-cloud-bq      ->  pip install google-cloud-bigquery",
            "mongodb":   "pymongo              ->  pip install pymongo",
        }.get(db_type, f"driver for {db_type}")

    def _classify_error(self, exc: Exception, db_type: str) -> tuple[str, str]:
        """
        Given an exception, return (error_type, human_friendly_message).
        error_type: missing_driver | instant_client | auth | network | schema | unknown
        """
        msg = str(exc)
        # Missing Python driver (cx_Oracle or oracledb not installed)
        if isinstance(exc, (ImportError, ModuleNotFoundError)):
            return "missing_driver", f"Driver not installed — {self._driver_name(db_type)}"
        if isinstance(exc, RuntimeError) and (
            "not installed" in msg or "pip install" in msg
            or "cx_Oracle" in msg
        ):
            return "missing_driver", f"Driver not installed — {self._driver_name(db_type)}"
        # Oracle Instant Client
        if any(k in msg for k in ("DPI-1047", "Instant Client", "Oracle Client library", "libclntsh")):
            return "instant_client", (
                "Oracle Instant Client not found in PATH.  "
                "Download from oracle.com/database/technologies/instant-client "
                "and add the folder to PATH (Windows) or LD_LIBRARY_PATH (Linux)."
            )
        # Authentication
        if any(k in msg for k in (
            "ORA-01017", "ORA-28000", "password", "Authentication failed",
            "Access denied", "Login failed", "28P01", "password authentication failed",
        )):
            return "auth", f"Authentication failed — check username / password. Detail: {msg[:120]}"
        # Network / connectivity
        if any(k in msg for k in (
            "Connection refused", "timed out", "No route to host",
            "Name or service not known", "getaddrinfo", "WinError 10061",
            "WinError 10060", "Cannot assign", "Network unreachable",
        )):
            return "network", f"Cannot reach host — check host/port/firewall. Detail: {msg[:120]}"
        # Schema / object not found
        if any(k in msg for k in ("ORA-00942", "does not exist", "Unknown database", "Invalid object")):
            return "schema", f"Schema or object not found. Detail: {msg[:120]}"
        return "unknown", msg

    def _try_connector_test(self, node) -> tuple[bool, str, str]:
        """
        Run in background thread.
        Returns (ok, human_message, error_type).
        error_type is empty string on success.
        """
        try:
            conn_cls = self._get_connector_cls(node.db_type)
            if conn_cls is None:
                return False, f"Driver not installed — {self._driver_name(node.db_type)}", "missing_driver"

            cfg_obj = self._build_conn_config(node)
            connector = conn_cls(cfg_obj)
            connector.connect()
            # Ping query
            ping = "SELECT 1 FROM DUAL" if node.db_type == "oracle" else "SELECT 1"
            try:
                connector.fetchone(ping)
            except Exception:
                pass  # some DBs don't support SELECT 1 — connection itself is enough
            connector.disconnect()
            return True, "Connection successful", ""
        except Exception as exc:
            etype, emsg = self._classify_error(exc, node.db_type)
            return False, emsg, etype

    def _fetch_tables_from_db(self, node) -> tuple[list[str], str, str]:
        """
        Run in background thread.
        Returns (tables_list, error_message, schema_used).
        On success error_message is empty.
        """
        schema_used = ""
        try:
            conn_cls = self._get_connector_cls(node.db_type)
            if conn_cls is None:
                return [], f"Driver not installed — {self._driver_name(node.db_type)}", ""

            cfg_obj = self._build_conn_config(node)
            connector = conn_cls(cfg_obj)
            connector.connect()

            schema = (node.config.get("schema") or "").strip()
            if not schema:
                schema = {
                    "postgres":  "public",
                    "mysql":     node.config.get("database", ""),
                    "mssql":     "dbo",
                    "oracle":    node.config.get("username", "").upper(),
                    "mongodb":   node.config.get("database", ""),
                    "snowflake": "PUBLIC",
                    "bigquery":  node.config.get("database", ""),
                }.get(node.db_type, "public")
            schema_used = schema

            tables = connector.list_tables(schema)
            connector.disconnect()
            return sorted(tables), "", schema_used
        except Exception as exc:
            _, emsg = self._classify_error(exc, node.db_type)
            return [], emsg, schema_used

    def _build_conn_config(self, node):
        """Build a ConnectionConfig dataclass from node.config dict."""
        from connectors.base import ConnectionConfig
        cfg = node.config
        port_str = cfg.get("port", "")
        port = int(port_str) if str(port_str).isdigit() else 0
        return ConnectionConfig(
            host     = cfg.get("host", ""),
            port     = port,
            database = cfg.get("database", ""),
            username = cfg.get("username", ""),
            password = cfg.get("password", ""),
            schema   = cfg.get("schema", ""),
        )

    def _get_connector_cls(self, db_type: str):
        """Return connector class or None if import fails."""
        try:
            from connectors import get_connector
            return get_connector(db_type)
        except Exception:
            return None

    @pyqtSlot(object)
    def _run_bg_callback(self, fn) -> None:
        """Slot connected to _bg_callback signal — safely calls fn() on main thread."""
        fn()

    # ── Saved Connections ──────────────────────────
    def _on_save_connection(self, *_args) -> None:
        """Save current form values to the connections store."""
        if not self._selected_node:
            self._status_label.setText("Select a node first")
            return
        node = self._selected_node
        name = self._conn_name_field.text().strip()
        if not name:
            # Auto-name from db_type + host
            host = node.config.get("host", "host")
            name = f"{node.db_type.upper()}_{host}".replace(".", "_")
            self._conn_name_field.setText(name)

        save_pwd = self._save_pwd_chk.isChecked()
        conn_dict = {
            "name":     name,
            "db_type":  node.db_type,
            "host":     node.config.get("host", ""),
            "port":     node.config.get("port", ""),
            "database": node.config.get("database", ""),
            "username": node.config.get("username", ""),
            "password": node.config.get("password", "") if save_pwd else "",
            "schema":   node.config.get("schema", ""),
            "save_password": save_pwd,
        }

        from ui.connection_store import upsert, STORE_PATH
        upsert(conn_dict)
        self._reload_saved_list()
        self._status_label.setText(f"Saved '{name}' to connections")
        self._log("OK", f"Connection '{name}' saved to {STORE_PATH}", node=node.conn_name)

    def _reload_saved_list(self) -> None:
        """Reload the left-sidebar Saved Connections list from disk."""
        if not hasattr(self, "_saved_list"):
            return
        from ui.connection_store import load_all
        conns = load_all()
        self._saved_list.clear()
        _TYPE_COLORS = {
            "oracle": "#c0622d", "postgres": "#336791", "mysql": "#00758f",
            "mssql": "#cc2222", "mongodb": "#47a248", "snowflake": "#29b5e8",
            "bigquery": "#4285f4", "redshift": "#8c4fff",
        }
        for c in conns:
            db = c.get("db_type", "db")
            name = c.get("name", "unnamed")
            host = c.get("host", "")
            port = c.get("port", "")
            db_name = c.get("database", "")
            color = _TYPE_COLORS.get(db, "#334466")

            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, c)

            # Two-line display
            item.setText(f"{name}\n{db.upper()}  {host}:{port}/{db_name}")
            item.setToolTip(
                f"Name:     {name}\n"
                f"Type:     {db}\n"
                f"Host:     {host}:{port}\n"
                f"Database: {db_name}\n"
                f"Username: {c.get('username','')}\n"
                f"Schema:   {c.get('schema','')}\n"
                f"Password: {'(saved)' if c.get('password') else '(not saved)'}"
            )
            self._saved_list.addItem(item)

        count = len(conns)
        if hasattr(self, "_conn_search"):
            self._conn_search.setPlaceholderText(
                f"Search {count} connection{'s' if count != 1 else ''}..."
            )

    def _filter_saved_connections(self, text: str) -> None:
        """Filter saved connections list by search text."""
        text = text.strip().lower()
        for i in range(self._saved_list.count()):
            item = self._saved_list.item(i)
            conn = item.data(Qt.ItemDataRole.UserRole) or {}
            visible = (
                not text or
                text in item.text().lower() or
                text in conn.get("host", "").lower() or
                text in conn.get("db_type", "").lower()
            )
            item.setHidden(not visible)

    def _load_saved_connection(self, item) -> None:
        """
        Load a saved connection onto the canvas as a BRAND-NEW node.
        Each double-click always creates a fresh node so building a two-node
        pipeline (source + target) works correctly: you double-click source,
        then double-click target — two separate nodes appear.
        """
        if item is None:
            return
        conn = item.data(Qt.ItemDataRole.UserRole)
        if not conn:
            return

        # Always create a new node — never mutate the currently selected one
        offset = len(self.canvas._nodes) * 260
        from PyQt6.QtCore import QPointF
        pos = QPointF(60 + offset, 140)
        node = self.canvas.add_db_node(
            conn.get("db_type", "postgres"),
            conn.get("name", "DB"),
            [],
            pos,
        )

        # Apply saved config — keep saved password only if it was actually stored;
        # an empty saved password means the user had "Save password" unchecked at
        # save time, so we leave the field blank rather than wiping a typed value.
        from ui.connection_store import to_node_config
        cfg = to_node_config(conn)
        saved_pwd = cfg.get("password", "")
        node.config.update(cfg)
        node.update()

        # Select the new node so the right panel shows its details
        self.canvas.node_selected.emit(node)
        self._conn_name_field.setText(conn.get("name", ""))

        # Restore the "Save password" checkbox state from when it was saved
        was_saved = conn.get("save_password", False) or bool(saved_pwd)
        self._save_pwd_chk.setChecked(was_saved)

        # Populate password field — only if a password was actually stored
        if saved_pwd and hasattr(self, "_conn_fields"):
            pwd_field = self._conn_fields.get("password")
            if pwd_field:
                pwd_field.blockSignals(True)
                pwd_field.setText(saved_pwd)
                pwd_field.blockSignals(False)
                node.config["password"] = saved_pwd

        self._status_label.setText(f"Added '{conn.get('name','')}' to canvas")
        self._log("INFO", f"Loaded saved connection '{conn.get('name','')}' as new node",
                  node=node.conn_name)

    def _delete_saved_connection(self) -> None:
        """Delete the selected saved connection after confirmation."""
        item = self._saved_list.currentItem()
        if item is None:
            return
        conn = item.data(Qt.ItemDataRole.UserRole) or {}
        name = conn.get("name", "")
        reply = QMessageBox.question(
            self, "Delete Connection",
            f"Delete saved connection '{name}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            from ui.connection_store import delete
            delete(name)
            self._reload_saved_list()
            self._log("WARN", f"Deleted saved connection '{name}'")
            self._status_label.setText(f"Deleted '{name}'")

    def _saved_context_menu(self, pos) -> None:
        """Right-click context menu on the saved connections list."""
        item = self._saved_list.itemAt(pos)
        if not item:
            return
        conn = item.data(Qt.ItemDataRole.UserRole) or {}
        name = conn.get("name", "")
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1a2035; border:1px solid #2c3547; color:#b8c2d8; font-size:10px; }"
            "QMenu::item:selected { background:rgba(249, 115, 22,0.15); color:#f97316; }"
        )
        load_act   = menu.addAction(f"Load '{name}' into node")
        menu.addSeparator()
        del_act    = menu.addAction(f"Delete '{name}'")
        chosen = menu.exec(self._saved_list.mapToGlobal(pos))
        if chosen == load_act:
            self._load_saved_connection(item)
        elif chosen == del_act:
            self._saved_list.setCurrentItem(item)
            self._delete_saved_connection()

    # ── Node selection sync (update name field) ────
    def _build_perf_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setSpacing(6)
        layout.setContentsMargins(8, 8, 8, 8)

        hdr = QLabel("PERFORMANCE")
        hdr.setStyleSheet("color:#f97316; font-size:9px; font-weight:700; letter-spacing:0.05em;")
        layout.addWidget(hdr)

        _lbl_style = "color:#6b7591; font-size:9px; letter-spacing:0.04em; margin-top:3px;"
        _spin_style = (
            "QSpinBox { background:#080e1a; border:1px solid #1e2d45; "
            "border-radius:4px; padding:3px 7px; color:#dce3f0; font-size:10px; }"
            "QSpinBox:focus { border-color:#f97316; }"
        )

        # Licensing removed — no worker cap.
        _max_workers = 64

        settings = [
            ("PARALLEL TABLES", "Tables migrated simultaneously", min(4, _max_workers), 1, _max_workers, "parallel_tables"),
            ("PIPE WORKERS PER TABLE", "COPY streams per table (0=Auto)", 0, 0, 256, "pipe_workers"),
            ("BATCH SIZE (ROWS)", "Rows per COPY batch (0=Auto)", 0, 0, 1000000, "batch_size"),
        ]
        self._perf_spins = {}
        for label, tip, default, min_v, max_v, key in settings:
            lbl = QLabel(label)
            lbl.setStyleSheet(_lbl_style)
            lbl.setToolTip(tip)
            layout.addWidget(lbl)
            spin = QSpinBox()
            spin.setRange(min_v, max_v)
            spin.setValue(default)
            spin.setToolTip(tip)
            spin.setFixedHeight(26)
            if min_v == 0:
                spin.setSpecialValueText("Auto")
            spin.setStyleSheet(_spin_style)
            if key == "batch_size":
                spin.setSingleStep(10000)
            layout.addWidget(spin)
            self._perf_spins[key] = spin

        layout.addStretch()
        return w

    def _build_log_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(4)

        # ── Header: title + level filter + actions ──
        header = QWidget()
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(2, 0, 2, 0)
        h_layout.setSpacing(3)

        title = QLabel("MONITOR & LOG")
        title.setStyleSheet("color:#6b7591; font-size:9px; letter-spacing:.06em; font-weight:600;")
        h_layout.addWidget(title)
        h_layout.addStretch()

        # Level filter toggle buttons
        self._log_filter_btns = {}
        for level, color in [("ALL","#6b7591"),("OK","#3fb950"),("WARN","#d29922"),("ERR","#f85149")]:
            btn = QPushButton(level)
            btn.setFixedSize(32, 18)
            btn.setCheckable(True)
            btn.setChecked(level == "ALL")
            btn.setStyleSheet(
                f"QPushButton {{ background:#0d1117; border:1px solid #2c3547; "
                f"color:{color}; font-size:8px; border-radius:3px; }}"
                f"QPushButton:checked {{ background:#1a2035; border-color:{color}; }}"
            )
            btn.clicked.connect(lambda _, l=level: self._set_log_filter(l))
            h_layout.addWidget(btn)
            self._log_filter_btns[level] = btn

        copy_btn = QPushButton("Copy")
        copy_btn.setFixedSize(34, 18)
        copy_btn.setStyleSheet("font-size:8px; color:#6b7591;")
        copy_btn.setToolTip("Copy log to clipboard")
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(
            self._log_view.toPlainText()
        ))
        h_layout.addWidget(copy_btn)

        open_log_btn = QPushButton("📂 Log File")
        open_log_btn.setFixedSize(60, 18)
        open_log_btn.setStyleSheet(
            "QPushButton { font-size:8px; color:#79c0ff; background:#0d1f3a; "
            "border:1px solid #1a56db44; border-radius:3px; }"
            "QPushButton:hover { color:#58a6ff; border-color:#1a56db; }"
        )
        open_log_btn.setToolTip("Open the current log file in your default text editor")
        open_log_btn.clicked.connect(self._open_log_file)
        h_layout.addWidget(open_log_btn)

        clr_btn = QPushButton("Clear")
        clr_btn.setFixedSize(34, 18)
        clr_btn.setStyleSheet("font-size:8px; color:#6b7591;")
        clr_btn.clicked.connect(self._clear_log)
        h_layout.addWidget(clr_btn)

        self._log_full_btn = QPushButton("⛶")
        self._log_full_btn.setFixedSize(22, 18)
        self._log_full_btn.setStyleSheet("font-size:10px; color:#6b7591;")
        self._log_full_btn.setToolTip("Open the log full screen (or double-click the Log tab)")
        self._log_full_btn.clicked.connect(self._toggle_log_fullscreen)
        h_layout.addWidget(self._log_full_btn)
        layout.addWidget(header)

        # ── Log text area ──
        self._log_view = QTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setStyleSheet(
            "QTextEdit { background:#030508; border:1px solid #1a2035; "
            "font-family:'JetBrains Mono','Consolas',monospace; font-size:9px; color:#8e9ab5; }"
        )
        self._log_view.setAcceptRichText(True)
        # Word-wrap so long error messages never expand the panel beyond monitor width
        self._log_view.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self._log_view.setWordWrapMode(
            __import__("PyQt6.QtGui", fromlist=["QTextOption"]).QTextOption.WrapMode.WrapAnywhere
        )
        layout.addWidget(self._log_view)

        # ── Stats footer ──
        self._log_stats = QLabel("OK: 0   WARN: 0   ERR: 0   INFO: 0")
        self._log_stats.setStyleSheet("color:#4a556a; font-size:8px; padding:2px 4px; "
                                      "border-top:1px solid #1a2035;")
        layout.addWidget(self._log_stats)

        # Internal counters
        self._log_counts = {"OK": 0, "WARN": 0, "ERR": 0, "INFO": 0}
        self._log_filter_level = "ALL"

        # Startup message
        self._log("INFO", "DBMigrate Pro ready — select a node and click Test + Load")
        return w

    # ── Log / Monitor helpers ──────────────────────
    def _log(self, level: str, message: str, node: str = "") -> None:
        """
        Append a color-coded log line. level: OK | INFO | WARN | ERR
        Thread-safe — can be called from background threads via _bg_callback.
        """
        import datetime
        ts = datetime.datetime.now().strftime("%H:%M:%S")

        _STYLES = {
            "OK":   ("#3fb950", "#071a0e"),
            "INFO": ("#f97316", "#071520"),
            "WARN": ("#d29922", "#1a1100"),
            "ERR":  ("#f85149", "#200808"),
        }
        txt_color, bg_color = _STYLES.get(level, ("#8e9ab5", "#0d1117"))
        node_html = (
            f"<span style='color:#4a90d9;font-weight:600'>[{node}]</span> "
            if node else ""
        )
        # Truncate very long messages (e.g. full tracebacks) — show first 400 chars
        # then a collapsed "… [N more chars]" note so the log stays readable
        _MAX = 400
        display_msg = message if len(message) <= _MAX else (
            message[:_MAX] + f"… [{len(message) - _MAX} more chars]"
        )
        msg_escaped = (display_msg
                       .replace("&", "&amp;")
                       .replace("<", "&lt;")
                       .replace(">", "&gt;")
                       .replace("\n", "<br>")   # multi-line messages render inline
                       )
        html = (
            f"<div style='background:{bg_color};padding:2px 6px;"
            f"margin:1px 0;border-radius:3px;border-left:3px solid {txt_color}'>"
            f"<span style='color:#3a4560'>{ts}</span>&nbsp;"
            f"<span style='color:{txt_color};font-weight:700'>[{level}]</span>&nbsp;"
            f"{node_html}"
            f"<span style='color:#c0cce0'>{msg_escaped}</span>"
            f"</div>"
        )

        if not hasattr(self, "_log_view"):
            return  # called before UI is built

        # Append and auto-scroll
        self._log_view.append(html)
        sb = self._log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

        # Update counters & stats bar
        if level in self._log_counts:
            self._log_counts[level] += 1
        self._log_stats.setText(
            f"<span style='color:#3fb950'>OK: {self._log_counts['OK']}</span>"
            f"&nbsp;&nbsp;"
            f"<span style='color:#d29922'>WARN: {self._log_counts['WARN']}</span>"
            f"&nbsp;&nbsp;"
            f"<span style='color:#f85149'>ERR: {self._log_counts['ERR']}</span>"
            f"&nbsp;&nbsp;"
            f"<span style='color:#f97316'>INFO: {self._log_counts['INFO']}</span>"
        )
        self._log_stats.setTextFormat(Qt.TextFormat.RichText)

        # Switch to the Log tab to show the error automatically. (A fixed
        # index 2 pointed at the Perf tab.) Not while the log is full screen —
        # it is already in front of the user.
        if (level in ("ERR", "WARN") and hasattr(self, "_right_tabs")
                and getattr(self, "_log_full_dlg", None) is None
                and hasattr(self, "_log_tab_widget")):
            idx = self._right_tabs.indexOf(self._log_tab_widget)
            if idx >= 0:
                self._right_tabs.setCurrentIndex(idx)

    # ── Full-screen log ─────────────────────────────
    # The log widget itself moves into a maximized window and back — no copy
    # to keep in sync, so every line a running migration writes appears there.

    _LOG_FONT_NORMAL = "font-size:9px;"
    _LOG_FONT_LARGE = "font-size:13px;"

    def _on_right_tab_double_clicked(self, index: int) -> None:
        page = self._right_tabs.widget(index)
        if page is getattr(self, "_log_tab_widget", None) or \
                page is getattr(self, "_log_placeholder", None):
            self._toggle_log_fullscreen()

    def _toggle_log_fullscreen(self) -> None:
        if getattr(self, "_log_full_dlg", None) is None:
            self._open_log_fullscreen()
        else:
            self._log_full_dlg.close()

    def _open_log_fullscreen(self) -> None:
        from PyQt6.QtWidgets import QDialog
        from PyQt6.QtGui import QKeySequence, QShortcut

        idx = self._right_tabs.indexOf(self._log_tab_widget)
        if idx < 0:
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("DBMigrate Pro — Migration Log   (Esc or double-click "
                           "the Log tab to return · F11 full screen)")
        dlg.setWindowFlags(Qt.WindowType.Window)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(10, 10, 10, 10)

        # Leave a placeholder in the tab so the tab bar stays as it was.
        self._log_placeholder = QLabel(
            "The log is open in its own window.\n\n"
            "Double-click this tab or press Esc in that window to bring it back.")
        self._log_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._log_placeholder.setWordWrap(True)
        self._log_placeholder.setStyleSheet("color:#6b7591; font-size:11px;")
        was_current = self._right_tabs.currentIndex() == idx
        self._right_tabs.removeTab(idx)
        self._right_tabs.insertTab(idx, self._log_placeholder, "📝 Log")
        if was_current:
            self._right_tabs.setCurrentIndex(idx)

        lay.addWidget(self._log_tab_widget)
        self._log_tab_widget.show()
        self._log_view.setStyleSheet(
            self._log_view.styleSheet().replace(self._LOG_FONT_NORMAL, self._LOG_FONT_LARGE))
        self._log_full_btn.setToolTip("Return the log to the side panel (Esc)")

        def _toggle_fs():
            dlg.showMaximized() if dlg.isFullScreen() else dlg.showFullScreen()
        QShortcut(QKeySequence("F11"), dlg, activated=_toggle_fs)

        dlg.finished.connect(self._close_log_fullscreen)
        self._log_full_dlg = dlg
        dlg.showMaximized()
        sb = self._log_view.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _close_log_fullscreen(self, *_args) -> None:
        dlg = getattr(self, "_log_full_dlg", None)
        if dlg is None:
            return
        self._log_full_dlg = None
        self._log_view.setStyleSheet(
            self._log_view.styleSheet().replace(self._LOG_FONT_LARGE, self._LOG_FONT_NORMAL))
        idx = self._right_tabs.indexOf(self._log_placeholder)
        if idx >= 0:
            was_current = self._right_tabs.currentIndex() == idx
            self._right_tabs.removeTab(idx)
            self._right_tabs.insertTab(idx, self._log_tab_widget, "📝 Log")
            self._right_tabs.setTabToolTip(idx, "Double-click to open the log full screen")
            if was_current:
                self._right_tabs.setCurrentIndex(idx)
        self._log_placeholder.deleteLater()
        self._log_placeholder = None
        self._log_full_btn.setToolTip("Open the log full screen (or double-click the Log tab)")
        sb = self._log_view.verticalScrollBar()
        sb.setValue(sb.maximum())
        dlg.deleteLater()

    def _clear_log(self) -> None:
        self._log_view.clear()
        self._log_counts = {"OK": 0, "WARN": 0, "ERR": 0, "INFO": 0}
        self._log_stats.setText("OK: 0   WARN: 0   ERR: 0   INFO: 0")

    def _set_log_filter(self, level: str) -> None:
        """Toggle which level is shown (stub — full impl hides rows by level)."""
        self._log_filter_level = level
        # Uncheck all, check selected
        for lv, btn in self._log_filter_btns.items():
            btn.setChecked(lv == level)

    def _build_bottom_bar(self) -> QWidget:
        bar = QWidget()
        bar.setFixedHeight(52)
        bar.setStyleSheet("background:#0d1018; border-top:1px solid #232a38;")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 6, 12, 6)

        # Pipeline state pill (idle / running / paused / stopping)
        self._pipe_state_label = QLabel("● IDLE")
        self._pipe_state_label.setFixedWidth(90)
        self._pipe_state_label.setStyleSheet(
            "color:#3a4560; font-size:9px; font-weight:700; "
            "background:#121620; border:1px solid #232a38; border-radius:4px; "
            "padding:2px 6px;"
        )
        layout.addWidget(self._pipe_state_label)

        self._step_label = QLabel("Ready")
        self._step_label.setStyleSheet(
            "color:#f97316; font-size:10px; font-weight:600; min-width:220px;"
        )
        layout.addWidget(self._step_label)

        self._prog_label = QLabel("No migration running")
        self._prog_label.setStyleSheet("color:#6b7591; font-size:10px;")
        layout.addWidget(self._prog_label)

        layout.addStretch()

        self._prog_bar = QProgressBar()
        self._prog_bar.setFixedWidth(320)
        self._prog_bar.setFixedHeight(6)
        self._prog_bar.setValue(0)
        layout.addWidget(self._prog_bar)

        self._speed_label = QLabel("—")
        self._speed_label.setStyleSheet("color:#f97316; font-size:10px; min-width:100px;")
        layout.addWidget(self._speed_label)

        return bar

    # ── Session save / load ───────────────────────
    _SESSION_PATH_STR = "~/.dbmigrate_pro/session.json"

    def _session_path(self):
        from pathlib import Path
        p = Path.home() / ".dbmigrate_pro" / "session.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _save_session(self) -> None:
        """Serialise the entire canvas (all nodes + edges + positions) to disk."""
        import json
        try:
            data = self.canvas.serialize()
            path = self._session_path()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            n_nodes = len(data.get("nodes", []))
            n_edges = len(data.get("edges", []))
            self._status_label.setText(
                f"Session saved — {n_nodes} node(s), {n_edges} edge(s)"
            )
            self._log("OK", f"Session saved to {path} "
                      f"({n_nodes} nodes, {n_edges} edges)")
        except Exception as e:
            self._log("ERR", f"Session save failed: {e}")

    def _load_session(self, silent: bool = False) -> bool:
        """
        Restore canvas from the last saved session file.
        Returns True if a session was found and loaded, False if none exists.
        Pass silent=True to suppress status messages (used on startup).
        """
        import json
        path = self._session_path()
        if not path.exists():
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not data.get("nodes"):
                return False
            self.canvas.deserialize(data)
            n_nodes = len(data.get("nodes", []))
            n_edges = len(data.get("edges", []))
            if not silent:
                self._status_label.setText(
                    f"Session loaded — {n_nodes} node(s), {n_edges} edge(s)"
                )
                self._log("INFO", f"Session loaded from {path} "
                          f"({n_nodes} nodes, {n_edges} edges)")
            return True
        except Exception as e:
            if not silent:
                self._log("ERR", f"Session load failed: {e}")
            return False

    def closeEvent(self, event) -> None:
        """Auto-save session on window close."""
        self._save_session()
        event.accept()

    # ── Canvas helpers ────────────────────────────
    def _populate_demo(self):
        src = self.canvas.add_db_node(
            "oracle", "PROD_ORACLE_HR",
            ["EMPLOYEES", "DEPARTMENTS", "SALARY_HISTORY", "CONTRACTS_CLOB"],
            QPointF(60, 120),
        )
        tgt = self.canvas.add_db_node(
            "postgres", "PG_TARGET",
            ["employees", "departments"],
            QPointF(420, 120),
        )
        self.canvas.connect_nodes(src, tgt)

    # ── + Source / + Target popup menus ──────────────────────────────────────

    _DB_TYPE_MENU = [
        ("oracle",    "ORA",  "#c0622d", "Oracle"),
        ("postgres",  "PG",   "#336791", "PostgreSQL"),
        ("mysql",     "MY",   "#00758f", "MySQL"),
        ("mssql",     "SQL",  "#cc2222", "SQL Server"),
        ("mongodb",   "MGO",  "#47a248", "MongoDB"),
        ("snowflake", "SF",   "#29b5e8", "Snowflake"),
        ("bigquery",  "BQ",   "#4285f4", "BigQuery"),
        ("redshift",  "RS",   "#8c4fff", "Redshift"),
    ]

    def _show_add_node_menu(self, btn: QPushButton, role: str) -> None:
        """Show DB-type picker below btn; add chosen node to canvas."""
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1a2035; border:1px solid #2c3547; "
            "color:#dce3f0; font-size:11px; padding:4px 0; }"
            "QMenu::item { padding:7px 20px 7px 12px; }"
            "QMenu::item:selected { background:rgba(249, 115, 22,0.18); color:#f97316; }"
        )
        for db_type, icon, color, label in self._DB_TYPE_MENU:
            action = menu.addAction(f"[{icon}]  {label}")
            action.setData((db_type, label))

        chosen = menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        if chosen:
            db_type, label = chosen.data()
            node_name = f"{role}_{db_type.upper()}"
            # Place new nodes offset from each other to avoid stacking
            existing = len(self.canvas.nodes())
            pos = QPointF(80 + existing * 30, 120 + existing * 20)
            node = self.canvas.add_db_node(db_type, node_name, [], pos)
            self.canvas.node_selected.emit(node)   # open right panel for it
            self._log("OK",
                f"Added {role} node: {label}  ({node_name})  — "
                f"fill in connection details on the right."
            )

    def _add_node(self, db_type, name):
        """Legacy helper — kept for any internal callers."""
        existing = len(self.canvas.nodes())
        pos = QPointF(80 + existing * 30, 120 + existing * 20)
        return self.canvas.add_db_node(db_type, name, [], pos)

    # ── ✏ Transform ───────────────────────────────────────────────────────────

    def _on_add_transform_clicked(self, *_args) -> None:
        """Open the Transform Rules dialog; place a configured node if accepted."""
        dlg = _TransformDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        rules = dlg.get_rules()

        # Build display lines for the node label
        lines = []
        if rules["sql_filter"]:
            lines.append(f"WHERE {rules['sql_filter'][:28]}…"
                         if len(rules["sql_filter"]) > 30
                         else f"WHERE {rules['sql_filter']}")
        for src_col, dst_col in list(rules["col_rename"].items())[:2]:
            lines.append(f"{src_col} → {dst_col}")
        for col, dtype in list(rules["type_cast"].items())[:2]:
            lines.append(f"{col}::{dtype}")
        if not lines:
            lines = ["(no rules)"]

        # Place the transform node
        existing = len(self.canvas.nodes())
        pos = QPointF(240 + existing * 20, 140)
        tfm = self.canvas.add_transform_node(pos)
        tfm.transforms = lines
        tfm.rules      = rules   # store structured rules for engine access
        tfm.update()

        self._log("OK",
            f"Transform node added: "
            f"filter={'YES' if rules['sql_filter'] else 'no'}  "
            f"renames={len(rules['col_rename'])}  "
            f"casts={len(rules['type_cast'])}"
        )

    @_safe_handler
    def _on_edit_transform(self, tfm_node) -> None:
        """Double-click on a TransformNode — open dialog pre-filled with existing rules."""
        existing_rules = getattr(tfm_node, 'rules', None) or {}
        dlg = _TransformDialog(self, existing_rules=existing_rules)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        rules = dlg.get_rules()

        # Update display lines
        lines = []
        if rules["sql_filter"]:
            lines.append(f"WHERE {rules['sql_filter'][:28]}…"
                         if len(rules["sql_filter"]) > 30
                         else f"WHERE {rules['sql_filter']}")
        for src_col, dst_col in list(rules["col_rename"].items())[:2]:
            lines.append(f"{src_col} → {dst_col}")
        for col, dtype in list(rules["type_cast"].items())[:2]:
            lines.append(f"{col}::{dtype}")
        if not lines:
            lines = ["(no rules)"]

        tfm_node.transforms = lines
        tfm_node.rules = rules
        tfm_node.update()

        self._log("OK",
            f"Transform updated: "
            f"filter={'YES' if rules['sql_filter'] else 'no'}  "
            f"renames={len(rules['col_rename'])}  "
            f"casts={len(rules['type_cast'])}"
        )

    # ── 🗑 Clear canvas ───────────────────────────────────────────────────────

    def _on_home_clicked(self, *_args) -> None:
        """
        Go to the classic migration canvas view:
        - Switch main stack to index 0 (classic page)
        - Uncheck all nav buttons
        - Zoom to fit all nodes (or reset if empty)
        """
        # Switch to classic view
        self._main_stack.setCurrentIndex(0)
        self._uncheck_nav_buttons()
        # Also uncheck autopilot if checked
        if hasattr(self, '_autopilot_btn') and self._autopilot_btn.isChecked():
            self._autopilot_btn.blockSignals(True)
            self._autopilot_btn.setChecked(False)
            self._autopilot_btn.blockSignals(False)
            self._autopilot_btn.setText("🤖  AI")
        self.statusBar().showMessage("Ready — drag a DB from the palette to start")

        # Dismiss any lingering welcome overlay
        if hasattr(self.canvas, '_overlay') and self.canvas._overlay:
            self.canvas._overlay.hide()

        items = [
            item for item in self.canvas._scene.items()
            if hasattr(item, 'output_port_pos')   # only DBNode / TransformNode
        ]

        if items:
            # Build bounding rect over all nodes and fit view with margin
            from PyQt6.QtCore import QRectF
            rect = items[0].sceneBoundingRect()
            for item in items[1:]:
                rect = rect.united(item.sceneBoundingRect())
            # Add 15% padding around nodes
            margin_x = rect.width()  * 0.15
            margin_y = rect.height() * 0.15
            padded = rect.adjusted(-margin_x, -margin_y, margin_x, margin_y)
            self.canvas.fitInView(padded, Qt.AspectRatioMode.KeepAspectRatio)
        else:
            # Nothing on canvas — reset to 1:1 centred on origin
            self.canvas.resetTransform()
            self.canvas.centerOn(0, 0)

        self.statusBar().showMessage("Canvas reset to home view", 2000)

    def _on_clear_canvas_clicked(self, *_args) -> None:
        from .nodes import DBNode, TransformNode

        # Find what is currently selected on the canvas
        selected = [
            item for item in self.canvas._scene.selectedItems()
            if isinstance(item, (DBNode, TransformNode))
        ]

        if selected:
            # ── Delete only the selected node(s) ──────────────────────────
            names = [
                getattr(n, "conn_name", None) or getattr(n, "db_type", "node")
                for n in selected
            ]
            label = (
                f'"{names[0]}"' if len(names) == 1
                else f"{len(names)} selected nodes"
            )
            reply = QMessageBox.question(
                self, "Remove Node",
                f"Remove {label} and its connections?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Yes:
                removed = self.canvas.remove_selected_nodes()
                self._log("INFO", f"Removed: {', '.join(removed)}")
                self._status_label.setText(
                    f"Removed {len(removed)} node(s)"
                )
        else:
            # ── Nothing selected → offer to clear the whole canvas ─────────
            n = len(self.canvas.nodes())
            if n == 0:
                return   # nothing to do
            reply = QMessageBox.question(
                self, "Clear Canvas",
                f"No node selected.\n\n"
                f"Remove ALL {n} node(s) and their connections?\n"
                "Tip: click a node first to remove just that one.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Yes:
                self.canvas.clear_canvas()
                self._log("INFO", "Canvas cleared.")
                self._status_label.setText("Canvas cleared")

    # ── 💾 Save menu ──────────────────────────────────────────────────────────

    def _show_save_menu(self, btn: QPushButton) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1a2035; border:1px solid #2c3547; "
            "color:#dce3f0; font-size:11px; padding:4px 0; }"
            "QMenu::item { padding:8px 20px 8px 14px; }"
            "QMenu::item:selected { background:rgba(249, 115, 22,0.18); color:#f97316; }"
            "QMenu::separator { background:#2c3547; height:1px; margin:4px 8px; }"
        )
        act_quick  = menu.addAction("💾  Quick Save")
        act_quick.setToolTip("Save to the default auto-save location")
        menu.addSeparator()
        act_saveas = menu.addAction("📄  Save As…")
        act_saveas.setToolTip("Choose where to save the pipeline JSON file")

        chosen = menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        if chosen == act_quick:
            self._save_session()
        elif chosen == act_saveas:
            self._save_session_as()

    def _save_session_as(self) -> None:
        """Save pipeline to a user-chosen JSON file."""
        import json
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Pipeline Session",
            str(self._session_path().parent),
            "Pipeline JSON (*.json);;All Files (*)",
        )
        if not path:
            return
        try:
            data = self.canvas.serialize()
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            n_nodes = len(data.get("nodes", []))
            n_edges = len(data.get("edges", []))
            self._log("OK",
                f"Session saved to {path}  ({n_nodes} nodes, {n_edges} edges)")
            self._status_label.setText(f"Saved → {path}")
        except Exception as exc:
            self._log("ERR", f"Save As failed: {exc}")

    # ── 📂 Load menu ──────────────────────────────────────────────────────────

    def _show_load_menu(self, btn: QPushButton) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1a2035; border:1px solid #2c3547; "
            "color:#dce3f0; font-size:11px; padding:4px 0; }"
            "QMenu::item { padding:8px 20px 8px 14px; }"
            "QMenu::item:selected { background:rgba(249, 115, 22,0.18); color:#f97316; }"
            "QMenu::separator { background:#2c3547; height:1px; margin:4px 8px; }"
        )
        default_path = self._session_path()
        act_last = menu.addAction(
            f"🕐  Last Session  "
            f"({'exists' if default_path.exists() else 'none'})"
        )
        act_last.setEnabled(default_path.exists())
        menu.addSeparator()
        act_open = menu.addAction("📂  Open File…")
        act_open.setToolTip("Load a pipeline JSON file from anywhere on disk")

        chosen = menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        if chosen == act_last:
            self._load_session()
        elif chosen == act_open:
            self._load_session_from_file()

    def _load_session_from_file(self) -> None:
        """Load pipeline from a user-chosen JSON file."""
        import json
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Load Pipeline Session",
            str(self._session_path().parent),
            "Pipeline JSON (*.json);;All Files (*)",
        )
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not data.get("nodes"):
                QMessageBox.warning(self, "Empty Session",
                                    "The selected file contains no pipeline nodes.")
                return
            # Confirm if canvas already has content
            if self.canvas.nodes():
                reply = QMessageBox.question(
                    self, "Replace Canvas",
                    "Loading will replace the current canvas.\nContinue?",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                if reply != QMessageBox.StandardButton.Yes:
                    return
            self.canvas.deserialize(data)
            n_nodes = len(data.get("nodes", []))
            n_edges = len(data.get("edges", []))
            self._log("OK",
                f"Session loaded from {path}  ({n_nodes} nodes, {n_edges} edges)")
            self._status_label.setText(f"Loaded ← {path}")
        except Exception as exc:
            self._log("ERR", f"Load failed: {exc}")

    # ── Pipeline state management ─────────────────
    def _show_pipe_menu(self) -> None:
        """Pop the Manage Pipeline menu directly below the button."""
        btn = self._manage_btn
        pos = btn.mapToGlobal(btn.rect().bottomLeft())
        self._pipe_menu.popup(pos)

    def _update_pipe_state(self, state: str) -> None:
        """
        Update the Manage Pipeline menu actions and state pill to reflect the
        current migration state.
        state: "idle" | "running" | "paused" | "stopping" | "done"
        """
        _configs = {
            #  state       pill text    pill style                         start  pause  resume  stop   cancel
            "idle":     ("● IDLE",     "color:#3a4560;background:#121620;border:1px solid #232a38;", True,  False, False, False, False),
            "running":  ("▶ RUNNING",  "color:#2dff9f;background:#071a0e;border:1px solid #2dff9f44;", False, True,  False, True,  True),
            "paused":   ("⏸ PAUSED",   "color:#d29922;background:#1a1100;border:1px solid #d2992244;", False, False, True,  True,  True),
            "stopping": ("⏹ STOPPING", "color:#f85149;background:#200808;border:1px solid #f8514944;", False, False, False, False, True),
            "done":     ("● IDLE",     "color:#3a4560;background:#121620;border:1px solid #232a38;", True,  False, False, False, False),
        }
        pill, pill_style, en_start, en_pause, en_resume, en_stop, en_cancel = _configs.get(
            state, _configs["idle"]
        )

        if hasattr(self, "_pipe_state_label"):
            self._pipe_state_label.setText(pill)
            self._pipe_state_label.setStyleSheet(
                f"font-size:9px; font-weight:700; border-radius:4px; "
                f"padding:2px 6px; {pill_style}"
            )

        if hasattr(self, "_act_start"):
            self._act_start.setEnabled(en_start)
            self._act_pause.setEnabled(en_pause)
            self._act_resume.setEnabled(en_resume)
            self._act_stop.setEnabled(en_stop)
            self._act_cancel.setEnabled(en_cancel)

    def _on_pause_migration(self) -> None:
        """Pause the migration after the current table finishes."""
        if self._worker and self._worker.isRunning():
            self._worker.pause()
            self._step_label.setText("⏸ Paused — waiting for resume…")
            self._status_label.setText("Migration paused")
            self._log("WARN", "Migration paused — will resume after current batch completes")
        self._update_pipe_state("paused")

    def _on_resume_migration(self) -> None:
        """Resume a paused migration."""
        if self._worker and self._worker.isRunning():
            self._worker.resume()
            self._step_label.setText("▶ Resuming…")
            self._status_label.setText("Migration resumed")
            self._log("INFO", "Migration resumed")
        self._update_pipe_state("running")

    def _on_stop_migration(self) -> None:
        """Request a graceful stop (finish current table then halt)."""
        if self._worker and self._worker.isRunning():
            self._worker.request_stop()
            self._step_label.setText("⏹ Stopping after current table…")
            self._status_label.setText("Stopping migration…")
            self._log("WARN", "Stop requested — migration will halt after the current table completes")
        self._update_pipe_state("stopping")

    def _on_cancel_migration(self) -> None:
        """Force-terminate the migration thread immediately."""
        if self._worker and self._worker.isRunning():
            self._worker.terminate()
            self._worker.wait(2000)
            # terminate() skips finished signal — mark the project ABORTED
            # so it doesn't sit in CREATED state forever.
            if hasattr(self, "_project") and self._project is not None:
                try:
                    self._project.update_status("ABORTED")
                except Exception:
                    pass
            self.canvas.set_edge_active(False)
            self._step_label.setText("Cancelled")
            self._prog_label.setText("Migration cancelled by user")
            self._status_label.setText("Migration cancelled")
            self._log("ERR", "Migration cancelled by user (force terminate)")
            self._mig_panel.finish_panel("Migration cancelled")
        # Clear floating badge on the active edge
        edge = getattr(self, "_mig_edge", None)
        if edge is not None:
            edge.clear_migration_status()
        self._mig_edge = None
        self._update_pipe_state("idle")

    # ── Log file sink ─────────────────────────────
    @staticmethod
    def _setup_log_file() -> "Path":
        """Add a loguru file sink and return the log path."""
        import datetime
        from pathlib import Path
        from loguru import logger
        logs_dir = Path(__file__).parent.parent / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        log_path = logs_dir / f"migration_{ts}.log"
        logger.add(
            str(log_path),
            level="DEBUG",
            rotation="20 MB",
            retention=10,          # keep last 10 log files
            format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | {name}:{function}:{line} - {message}",
            encoding="utf-8",
        )
        return log_path

    def _open_log_file(self) -> None:
        """Open the current session log file in the OS default text editor."""
        import os, sys
        from pathlib import Path
        path = getattr(self, "_log_file_path", None)
        if not path or not Path(path).exists():
            # Fallback: open the logs directory
            logs_dir = Path(__file__).parent.parent / "logs"
            path = logs_dir
        try:
            if sys.platform == "win32":
                os.startfile(str(path))
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", str(path)])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", str(path)])
            self._log("INFO", f"Opened log file: {path}")
        except Exception as e:
            self._log("ERR", f"Could not open log file: {e}")

    # ── Schema Assessment ─────────────────────────
    @_safe_handler
    def _on_assess_schema(self, checked: bool = False) -> None:
        """Run a full schema assessment on the pipeline's source node."""
        from .nodes import DBNode
        from connectors import db_family
        # The pipeline's source, whatever is selected. Taking the selected
        # node meant that after clicking the PostgreSQL target (to configure
        # it, say) the assessment scanned the *target*, labelled it as the
        # source and mapped it to PostgreSQL: PostgreSQL type names mapped to
        # PostgreSQL in a report for an Oracle migration.
        pipe_src, pipe_tgt = self._find_pipeline_db_nodes()
        node = pipe_src if isinstance(pipe_src, DBNode) else self._selected_node
        target_db = (db_family(pipe_tgt.db_type) if isinstance(pipe_tgt, DBNode)
                     else "postgres")
        if pipe_src is not None and self._selected_node is pipe_tgt:
            self._log("INFO", f"Assessing the source {pipe_src.conn_name}, not the "
                              f"selected target {pipe_tgt.conn_name}")
        if not isinstance(node, DBNode):
            for item in self.canvas.scene().items():
                if isinstance(item, DBNode):
                    node = item
                    break
        if node is None:
            QMessageBox.warning(self, "No Node Selected",
                                "Please click a source DB node on the canvas first.")
            return

        cfg = node.config
        if not cfg.get("host") or not cfg.get("database"):
            QMessageBox.warning(self, "Node Not Configured",
                                "Please fill in the connection details and click Apply first.")
            return

        schema = cfg.get("schema") or cfg.get("database") or ""
        if not schema:
            QMessageBox.warning(self, "Schema Required",
                                "Please specify a Schema in the connection settings.")
            return

        # Build connector
        try:
            connector = self._build_connector_for_node(node)
            connector.connect()
        except Exception as e:
            QMessageBox.critical(self, "Connection Failed", str(e))
            return

        # Run assessment in a background thread
        from PyQt6.QtWidgets import QProgressDialog
        from PyQt6.QtCore import QThread, pyqtSignal as Signal

        class AssessWorker(QThread):
            done = Signal(object, str)   # (AssessmentReport, html_path)
            progress = Signal(str, int)
            failed = Signal(str)

            def __init__(self, conn, db_type, schema_, target_db="postgres"):
                super().__init__()
                self._conn = conn
                self._db_type = db_type
                self._schema = schema_
                self._target_db = target_db

            def run(self):
                try:
                    from schema.assessor import SchemaAssessor
                    assessor = SchemaAssessor(self._conn, self._db_type, self._schema)
                    rpt = assessor.run(
                        target_db_type=self._target_db,
                        progress_cb=lambda step, pct: self.progress.emit(step, pct),
                    )
                    html_path = str(assessor.save_html(rpt))
                    self.done.emit(rpt, html_path)
                except Exception as e:
                    import traceback
                    self.failed.emit(f"{e}\n{traceback.format_exc()}")
                finally:
                    try:
                        self._conn.disconnect()
                    except Exception:
                        pass

        prog = QProgressDialog("Scanning schema…", "Cancel", 0, 100, self)
        prog.setWindowTitle("Schema Assessment")
        prog.setMinimumWidth(360)
        prog.setModal(True)
        prog.show()

        worker = AssessWorker(connector, node.db_type, schema, target_db)
        worker.progress.connect(lambda step, pct: (
            prog.setLabelText(step), prog.setValue(pct)
        ))

        def _on_done(rpt, html_path):
            prog.close()
            self._log("OK", f"Assessment complete: {len(rpt.tables)} tables, "
                      f"{rpt.total_rows:,} rows, {rpt.total_size_gb:.2f} GB "
                      f"— report saved to {html_path}")
            # Open in browser
            import webbrowser
            try:
                webbrowser.open(f"file:///{html_path.replace(chr(92), '/')}")
            except Exception:
                pass
            # Show summary dialog
            self._show_assessment_summary(rpt, html_path)

        def _on_fail(err):
            prog.close()
            self._log("ERR", f"Assessment failed: {err}")
            QMessageBox.critical(self, "Assessment Failed", err[:500])

        worker.done.connect(_on_done)
        worker.failed.connect(_on_fail)
        worker.start()
        self._assess_worker = worker   # keep reference

    def _show_assessment_summary(self, rpt, html_path: str) -> None:
        """Show a compact summary dialog with key stats and link to report."""
        from PyQt6.QtWidgets import QDialog, QVBoxLayout, QTextEdit, QPushButton, QHBoxLayout
        dlg = QDialog(self)
        dlg.setWindowTitle("📊 Assessment Summary")
        dlg.setMinimumSize(500, 360)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(16, 16, 16, 16)

        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setStyleSheet(
            "QTextEdit { background:#07090f; border:1px solid #1a2035; "
            "font-family:'JetBrains Mono','Consolas',monospace; font-size:10px; color:#c9d1d9; }"
        )
        issues_html = "".join(f"<li>{i}</li>" for i in rpt.issues[:10])
        if len(rpt.issues) > 10:
            issues_html += f"<li><i>…and {len(rpt.issues)-10} more (see full report)</i></li>"

        txt.setHtml(f"""
        <h3 style='color:#58a6ff'>Schema: {rpt.schema} &nbsp;·&nbsp;
        {rpt.source_db_type.upper()} @ {rpt.source_host}</h3>
        <table cellpadding=4>
          <tr><td style='color:#8b949e'>Tables</td>
              <td style='color:#e3b341;font-weight:700'>{len(rpt.tables)}</td>
              <td style='color:#8b949e'>Total Rows</td>
              <td style='color:#3fb950;font-weight:700'>{rpt.total_rows:,}</td></tr>
          <tr><td style='color:#8b949e'>Views</td>
              <td style='color:#e3b341'>{len(rpt.views)}</td>
              <td style='color:#8b949e'>Total Size</td>
              <td style='color:#3fb950'>{rpt.total_size_gb:.2f} GB</td></tr>
          <tr><td style='color:#8b949e'>Procedures</td>
              <td style='color:#e3b341'>{len(rpt.procedures)}</td>
              <td style='color:#8b949e'>Functions</td>
              <td style='color:#e3b341'>{len(rpt.functions)}</td></tr>
          <tr><td style='color:#8b949e'>Sequences</td>
              <td style='color:#e3b341'>{len(rpt.sequences)}</td>
              <td style='color:#8b949e'>Triggers</td>
              <td style='color:#e3b341'>{len(rpt.triggers)}</td></tr>
          <tr><td style='color:#8b949e'>Packages</td>
              <td style='color:#e3b341'>{len(rpt.packages)}</td>
              <td style='color:#8b949e'>Synonyms</td>
              <td style='color:#e3b341'>{len(rpt.synonyms)}</td></tr>
          <tr><td style='color:#8b949e'>Scan time</td>
              <td style='color:#79c0ff'>{rpt.elapsed_sec:.1f}s</td></tr>
        </table>
        {'<h4 style="color:#f85149">⚠ Issues</h4><ul>' + issues_html + '</ul>' if rpt.issues else
         '<p style="color:#3fb950">✓ No critical issues.</p>'}
        <p style='color:#484f58; font-size:9px'>Full report: {html_path}</p>
        """)
        layout.addWidget(txt)

        btn_row = QHBoxLayout()
        open_btn = QPushButton("Open Full Report")
        open_btn.setStyleSheet(
            "QPushButton { background:#0d1f3a; border:1px solid #1a56db; "
            "color:#f97316; padding:4px 12px; border-radius:5px; }"
            "QPushButton:hover { background:#0f2c52; }")
        import webbrowser
        open_btn.clicked.connect(
            lambda: webbrowser.open(f"file:///{html_path.replace(chr(92), '/')}")
        )
        btn_row.addWidget(open_btn)
        btn_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.setStyleSheet("color:#8e9ab5;")
        close_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)
        dlg.exec()

    def _build_connector_for_node(self, node):
        """Build and return an unconnected connector for the given canvas node."""
        from connectors.base import ConnectionConfig
        cfg = node.config
        db_type = node.db_type.lower()

        def _port(default):
            try:
                return int(cfg.get("port") or default)
            except (ValueError, TypeError):
                return default

        if db_type == "oracle":
            from connectors.oracle import OracleConnector
            return OracleConnector(ConnectionConfig(
                host=cfg.get("host", ""), port=_port(1521),
                database=cfg.get("database", ""), username=cfg.get("username", ""),
                password=cfg.get("password", ""),
            ))
        elif db_type == "postgres":
            from connectors.postgres import PostgresConnector
            return PostgresConnector(ConnectionConfig(
                host=cfg.get("host", ""), port=_port(5432),
                database=cfg.get("database", ""), username=cfg.get("username", ""),
                password=cfg.get("password", ""),
            ))
        elif db_type in ("mysql", "mariadb"):
            from connectors.mysql import MySQLConnector
            return MySQLConnector(ConnectionConfig(
                host=cfg.get("host", ""), port=_port(3306),
                database=cfg.get("database", ""), username=cfg.get("username", ""),
                password=cfg.get("password", ""),
            ))
        else:
            raise ValueError(f"Unsupported DB type for assessment: {db_type}")

    # ── Validate button handler ───────────────────────────────────
    @_safe_handler
    def _on_validate_clicked(self, *_args) -> None:
        """Run post-migration validation (row count comparison)."""
        from .nodes import DBNode

        edges = getattr(self.canvas, '_edges', [])
        if not edges:
            QMessageBox.information(
                self, "No Pipeline",
                "No migration pipeline found.\n\n"
                "Set up source → target and run a migration first, then validate.")
            return

        # Walk edges to find actual DBNodes (skip TransformNodes)
        src_node = None
        tgt_node = None
        for edge in edges:
            if isinstance(edge.source, DBNode) and src_node is None:
                src_node = edge.source
            if isinstance(edge.target, DBNode):
                tgt_node = edge.target

        if not src_node or not tgt_node:
            QMessageBox.warning(self, "Invalid Pipeline",
                                "Could not find source and target database nodes.")
            return

        src_cfg = src_node.config
        tgt_cfg = tgt_node.config

        if not src_cfg.get("host") or not tgt_cfg.get("host"):
            QMessageBox.warning(self, "Not Configured",
                                "Please configure both source and target connections first.")
            return

        src_schema = src_cfg.get("schema") or "public"
        tgt_schema = tgt_cfg.get("schema") or "public"
        src_tables = list(src_node.selected_tables or src_node.tables)

        if not src_tables:
            QMessageBox.warning(self, "No Tables",
                                "No tables found. Run a migration first, then validate.")
            return

        self._log("OK", "Starting post-migration validation…")
        self._right_tabs.setCurrentIndex(3)  # Switch to Log tab

        # Run validation in background thread
        from PyQt6.QtCore import QThread, pyqtSignal as Signal

        class ValidateWorker(QThread):
            log_line = Signal(str)
            finished = Signal(str)

            def __init__(self, src_node_, tgt_node_, tables_, src_schema_, tgt_schema_):
                super().__init__()
                self._src_node = src_node_
                self._tgt_node = tgt_node_
                self._tables = tables_
                self._src_schema = src_schema_
                self._tgt_schema = tgt_schema_

            def run(self):
                try:
                    from connectors.base import ConnectionConfig
                    parent = self

                    def _make_conn(node_):
                        cfg_ = node_.config
                        dt = node_.db_type.lower()
                        def _port(default):
                            try: return int(cfg_.get("port") or default)
                            except: return default
                        if dt == "oracle":
                            from connectors.oracle import OracleConnector
                            return OracleConnector(ConnectionConfig(
                                host=cfg_.get("host",""), port=_port(1521),
                                database=cfg_.get("database",""),
                                username=cfg_.get("username",""), password=cfg_.get("password","")))
                        elif dt == "postgres":
                            from connectors.postgres import PostgresConnector
                            return PostgresConnector(ConnectionConfig(
                                host=cfg_.get("host",""), port=_port(5432),
                                database=cfg_.get("database",""),
                                username=cfg_.get("username",""), password=cfg_.get("password","")))
                        elif dt in ("mysql", "mariadb"):
                            from connectors.mysql import MySQLConnector
                            return MySQLConnector(ConnectionConfig(
                                host=cfg_.get("host",""), port=_port(3306),
                                database=cfg_.get("database",""),
                                username=cfg_.get("username",""), password=cfg_.get("password","")))
                        else:
                            raise ValueError(f"Unsupported: {dt}")

                    src_conn = _make_conn(self._src_node)
                    tgt_conn = _make_conn(self._tgt_node)
                    src_conn.connect()
                    tgt_conn.connect()

                    # Identifiers are case-sensitive when quoted. Each DB has
                    # its own unquoted-default behavior:
                    #   • Oracle / Snowflake → unquoted == UPPERCASE
                    #   • Postgres / MySQL  → unquoted == lowercase
                    # When migrating across these conventions the source and
                    # target tables typically diverge in case (Oracle ERAS →
                    # PG eras). Quote each side using the identifier its DB
                    # actually stores, otherwise COUNT(*) hits ORA-00942 /
                    # "relation does not exist".
                    def _qident(db_type: str, schema: str, table: str) -> str:
                        db = (db_type or "").lower()
                        if db in ("oracle", "snowflake"):
                            return f'"{schema.upper()}"."{table.upper()}"'
                        if db in ("mssql", "sybase"):
                            return f'[{schema}].[{table}]'
                        if db in ("mysql", "mariadb"):
                            return f'`{schema.lower()}`.`{table.lower()}`'
                        # postgres + everything else: quoted lowercase
                        return f'"{schema.lower()}"."{table.lower()}"'

                    passed = 0
                    failed = 0
                    for tbl in self._tables:
                        src_q = _qident(self._src_node.db_type, self._src_schema, tbl)
                        tgt_q = _qident(self._tgt_node.db_type, self._tgt_schema, tbl)
                        try:
                            src_row = src_conn.fetchone(
                                f'SELECT COUNT(*) FROM {src_q}')
                            src_count = src_row[0] if src_row else 0
                        except Exception as e:
                            self.log_line.emit(
                                f"  <span style='color:#f85149'>WARN</span> {tbl}: "
                                f"source count failed — {e}")
                            failed += 1
                            continue
                        try:
                            tgt_row = tgt_conn.fetchone(
                                f'SELECT COUNT(*) FROM {tgt_q}')
                            tgt_count = tgt_row[0] if tgt_row else 0
                        except Exception as e:
                            self.log_line.emit(
                                f"  <span style='color:#f85149'>FAIL</span>  {tbl}: "
                                f"target table missing — {e}")
                            failed += 1
                            continue

                        if src_count == tgt_count:
                            self.log_line.emit(
                                f"  <span style='color:#3fb950'>PASS</span>  {tbl}: "
                                f"{src_count:,} == {tgt_count:,}")
                            passed += 1
                        else:
                            self.log_line.emit(
                                f"  <span style='color:#f85149'>FAIL</span>  {tbl}: "
                                f"source={src_count:,}  target={tgt_count:,}  "
                                f"diff={src_count - tgt_count:,}")
                            failed += 1

                    src_conn.disconnect()
                    tgt_conn.disconnect()

                    self.finished.emit(
                        f"Validation complete: {passed} passed, {failed} failed "
                        f"out of {len(self._tables)} tables")
                except Exception as e:
                    import traceback
                    self.finished.emit(f"Validation error: {e}")

        worker = ValidateWorker(src_node, tgt_node, src_tables, src_schema, tgt_schema)
        worker.log_line.connect(lambda line: self._log_view.append(line))
        worker.finished.connect(lambda msg: self._log("OK", msg))
        worker.start()
        self._validate_worker = worker

    @_safe_handler
    def _on_due_diligence_clicked(self, *_args) -> None:
        """Run Due Diligence analysis on source database in a separate window."""
        from .nodes import DBNode

        # Try pipeline edges first, then selected node, then any node on canvas
        src_node, _ = self._find_pipeline_db_nodes()
        if not src_node:
            # Check if a node is currently selected
            sel = getattr(self, '_selected_node', None)
            if isinstance(sel, DBNode):
                src_node = sel
        if not src_node:
            # Last resort: find any DBNode on the canvas
            for item in self.canvas.scene().items():
                if isinstance(item, DBNode):
                    src_node = item
                    break
        if not src_node:
            QMessageBox.warning(self, "No Source", "Please set up a source database node first.")
            return

        cfg = src_node.config
        if not cfg.get("host") or not cfg.get("database"):
            QMessageBox.warning(self, "Not Configured", "Please configure and test the source connection first.")
            return

        schema = cfg.get("schema") or cfg.get("database") or "public"

        try:
            connector = self._build_connector_for_node(src_node)
            connector.connect()
        except Exception as e:
            QMessageBox.critical(self, "Connection Failed", str(e))
            return

        # Run in background thread, show results in a dialog
        from PyQt6.QtWidgets import QProgressDialog, QDialog, QVBoxLayout, QTextEdit, QPushButton, QHBoxLayout
        from PyQt6.QtCore import QThread, pyqtSignal as Signal

        class DDWorker(QThread):
            done = Signal(object)
            progress = Signal(str, int)
            failed = Signal(str)

            def __init__(self, conn, db_type, schema_, host):
                super().__init__()
                self._conn = conn
                self._db_type = db_type
                self._schema = schema_
                self._host = host

            def run(self):
                try:
                    from ai.due_diligence import DueDiligenceEngine
                    engine = DueDiligenceEngine(self._conn, self._db_type, self._schema, self._host)
                    report = engine.run(progress_cb=lambda s, p: self.progress.emit(s, p))
                    self.done.emit(report)
                except Exception as e:
                    import traceback
                    self.failed.emit(f"{e}\n{traceback.format_exc()}")
                finally:
                    try:
                        self._conn.disconnect()
                    except Exception:
                        pass

        prog = QProgressDialog("Running Due Diligence analysis...", "Cancel", 0, 100, self)
        prog.setWindowTitle("Due Diligence")
        prog.setMinimumWidth(400)
        prog.setModal(True)
        prog.show()

        worker = DDWorker(connector, src_node.db_type, schema, cfg.get("host", ""))
        worker.progress.connect(lambda s, p: (prog.setLabelText(s), prog.setValue(p)))

        def _on_done(report):
            prog.close()
            self._show_due_diligence_report(report)

        def _on_fail(err):
            prog.close()
            QMessageBox.critical(self, "Due Diligence Failed", err[:500])

        worker.done.connect(_on_done)
        worker.failed.connect(_on_fail)
        worker.start()
        self._dd_worker = worker

    def _show_due_diligence_report(self, report) -> None:
        """Display Due Diligence report in a separate window."""
        from PyQt6.QtWidgets import QDialog, QVBoxLayout, QTextEdit, QPushButton, QHBoxLayout, QLabel
        import webbrowser, json

        dlg = QDialog(self)
        dlg.setWindowTitle(f"Due Diligence Report — {report.source_db_type.upper()}.{report.source_schema}")
        dlg.setMinimumSize(800, 600)
        dlg.resize(950, 700)
        dlg.setStyleSheet("QDialog { background:#0d1117; }")
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(16, 16, 16, 12)

        # Header
        hdr = QLabel(f"Due Diligence: {report.source_db_type.upper()} — {report.source_schema}")
        hdr.setStyleSheet("color:#ff9900; font-size:16px; font-weight:bold;")
        layout.addWidget(hdr)

        # Risk score
        risk_color = {"CRITICAL": "#f85149", "HIGH": "#e3b341", "MEDIUM": "#d29922", "LOW": "#3fb950"}.get(report.risk_level, "#8b949e")
        risk_lbl = QLabel(f"Risk: {report.risk_level} ({report.risk_score}/100)  |  "
                          f"Size: {report.total_size_gb:.2f} GB  |  "
                          f"Tables: {report.total_tables}  |  Rows: {report.total_rows:,}  |  "
                          f"PII: {report.pii_columns}  |  Hot Tables: {report.hot_tables}")
        risk_lbl.setStyleSheet(f"color:{risk_color}; font-size:11px; font-weight:bold; padding:6px 0;")
        layout.addWidget(risk_lbl)

        # Sizing summary
        if report.sizing:
            s = report.sizing
            sizing_lbl = QLabel(
                f"Target Sizing: {s.cpu_cores} CPU  |  {s.ram_gb} GB RAM  |  "
                f"{s.storage_gb} GB {s.storage_type}  |  {s.cloud_instance}"
            )
            sizing_lbl.setStyleSheet("color:#f97316; font-size:11px; padding:4px 0;")
            layout.addWidget(sizing_lbl)

        # Findings
        txt = QTextEdit()
        txt.setReadOnly(True)
        txt.setStyleSheet(
            "QTextEdit { background:#07090f; border:1px solid #1a2035; "
            "font-family:'Consolas','JetBrains Mono',monospace; font-size:10px; color:#c9d1d9; }"
        )

        _sev_colors = {"critical": "#f85149", "warning": "#e3b341", "info": "#79c0ff", "ok": "#3fb950"}
        html_parts = []

        # Group by category
        from collections import defaultdict
        by_cat = defaultdict(list)
        for f in report.findings:
            by_cat[f.category.value].append(f)

        for cat_name, findings in by_cat.items():
            html_parts.append(f"<h3 style='color:#ff9900; border-bottom:1px solid #21262d; padding-bottom:4px;'>{cat_name}</h3>")
            for f in findings:
                sc = _sev_colors.get(f.severity.value, "#8b949e")
                html_parts.append(
                    f"<div style='margin:6px 0; padding:8px; background:#0d1018; border-left:3px solid {sc}; border-radius:4px;'>"
                    f"<span style='color:{sc}; font-weight:bold;'>[{f.severity.value.upper()}]</span> "
                    f"<span style='color:#e6edf3; font-weight:bold;'>{f.title}</span>"
                    f"<br><span style='color:#3fb950; font-weight:bold;'>{f.value}</span>"
                    f"<br><span style='color:#8b949e;'>{f.description}</span>"
                )
                if f.recommendation:
                    html_parts.append(f"<br><span style='color:#79c0ff;'>Recommendation: {f.recommendation}</span>")
                html_parts.append("</div>")

        txt.setHtml("".join(html_parts))
        layout.addWidget(txt, 1)

        # Buttons
        btn_row = QHBoxLayout()
        export_btn = QPushButton("Export JSON")
        export_btn.setStyleSheet("color:#79c0ff; background:#0d1f3a; border:1px solid #1a56db55; border-radius:5px; padding:5px 12px;")
        def _export():
            from PyQt6.QtWidgets import QFileDialog
            path, _ = QFileDialog.getSaveFileName(dlg, "Save Report", "due_diligence_report.json", "JSON (*.json)")
            if path:
                data = {
                    "source": f"{report.source_db_type}/{report.source_schema}",
                    "risk": report.risk_level, "risk_score": report.risk_score,
                    "size_gb": report.total_size_gb, "tables": report.total_tables,
                    "rows": report.total_rows, "pii_columns": report.pii_columns,
                    "findings": [{"category": f.category.value, "severity": f.severity.value,
                                  "title": f.title, "value": f.value, "description": f.description,
                                  "recommendation": f.recommendation} for f in report.findings],
                }
                if report.sizing:
                    data["target_sizing"] = {
                        "cpu": report.sizing.cpu_cores, "ram_gb": report.sizing.ram_gb,
                        "storage_gb": report.sizing.storage_gb, "instance": report.sizing.cloud_instance,
                        "pg_config": report.sizing.pg_shared_buffers,
                    }
                with open(path, "w") as fp:
                    json.dump(data, fp, indent=2, default=str)
                self._log("OK", f"Due diligence report exported: {path}")
        export_btn.clicked.connect(_export)
        btn_row.addWidget(export_btn)

        # Save to project
        save_btn = QPushButton("Save to Project")
        save_btn.setStyleSheet("color:#2dff9f; background:#0d2a10; border:1px solid #2dff9f44; border-radius:5px; padding:5px 12px;")
        def _save_project():
            pm = getattr(self, '_project', None)
            if pm:
                data = json.dumps({
                    "source": f"{report.source_db_type}/{report.source_schema}",
                    "risk": report.risk_level, "size_gb": report.total_size_gb,
                    "tables": report.total_tables, "rows": report.total_rows,
                    "pii_columns": report.pii_columns,
                    "findings_count": len(report.findings),
                }, indent=2, default=str)
                pm.save_text("01_assessment/due_diligence.json", data)
                self._log("OK", "Due diligence saved to project 01_assessment/")
            else:
                self._log("WARN", "No active project — run a migration first to create a project")
        save_btn.clicked.connect(_save_project)
        btn_row.addWidget(save_btn)

        btn_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.setStyleSheet("color:#8b949e;")
        close_btn.clicked.connect(dlg.accept)
        btn_row.addWidget(close_btn)
        layout.addLayout(btn_row)

        dlg.show()
        self._log("OK", f"Due Diligence complete: {len(report.findings)} findings, risk={report.risk_level}")

    @_safe_handler
    # ── Migration Engine / ETL / Monitoring popup windows ──────────────────────

    def _open_migration_engine(self, *_args):
        """Open Migration+CDC Engine panel as a floating window."""
        if hasattr(self, '_mig_eng_win') and self._mig_eng_win and self._mig_eng_win.isVisible():
            self._mig_eng_win.raise_(); self._mig_eng_win.activateWindow(); return
        from PyQt6.QtWidgets import QDialog, QVBoxLayout
        from .migrate_cdc_panel import MigrateCDCPanel
        dlg = QDialog(self)
        dlg.setWindowTitle("Migration Engine — Migration + CDC + ETL")
        dlg.setMinimumSize(800, 550)
        dlg.resize(950, 650)
        dlg.setStyleSheet("QDialog { background:#0d1117; }")
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(0, 0, 0, 0)
        panel = MigrateCDCPanel()
        panel.start_requested.connect(self._on_mcdc_panel_start)
        panel.stop_requested.connect(self._on_mcdc_panel_stop)
        layout.addWidget(panel)
        self._mig_eng_win = dlg
        self._mcdc_panel = panel
        dlg.show()

    def _on_mcdc_panel_start(self, settings: dict):
        """Handle Start from Migrate+CDC panel."""
        tables = []
        if hasattr(self, "_obj_browser"):
            tables = self._obj_browser.get_selected_tables()
        if not tables:
            edges = getattr(self.canvas, '_edges', [])
            for edge in edges:
                src = getattr(edge, 'source', None)
                if src and hasattr(src, 'selected_tables'):
                    tables = list(src.selected_tables or getattr(src, 'tables', []))
                    break
        if not tables:
            from PyQt6.QtWidgets import QMessageBox
            QMessageBox.warning(self, "No Tables", "Select tables in the OBJECTS tab first.")
            return
        edges = getattr(self.canvas, '_edges', [])
        if edges:
            self._on_flash_clicked(edges[0].source, edges[0].target)

    def _on_mcdc_panel_stop(self):
        """Handle Stop from Migrate+CDC panel."""
        if hasattr(self, '_worker') and self._worker and self._worker.isRunning():
            self._worker.request_stop()
        self._stop_cdc_worker()

    def _open_etl_panel(self, *_args):
        """Open ETL panel as a floating window."""
        if hasattr(self, '_etl_win') and self._etl_win and self._etl_win.isVisible():
            self._etl_win.raise_(); self._etl_win.activateWindow(); return
        from PyQt6.QtWidgets import QDialog, QVBoxLayout
        from .etl_panel import ETLPanel
        dlg = QDialog(self)
        dlg.setWindowTitle("ETL — Transformations & Streaming")
        dlg.setMinimumSize(750, 500)
        dlg.resize(900, 600)
        dlg.setStyleSheet("QDialog { background:#0d1117; }")
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(0, 0, 0, 0)
        panel = ETLPanel()
        layout.addWidget(panel)
        self._etl_win = dlg
        dlg.show()

    def _open_monitoring_panel(self, *_args):
        """Open the Digital HUD — translucent live monitoring overlay."""
        if hasattr(self, '_hud') and self._hud and self._hud.isVisible():
            self._hud.raise_(); self._hud.activateWindow(); return
        from .digital_hud import DigitalHUD
        hud = DigitalHUD(parent=self)
        # Position near top-right of main window
        try:
            geo = self.geometry()
            hud.move(
                geo.x() + geo.width() - hud.width() - 40,
                geo.y() + 80,
            )
        except Exception:
            pass
        hud.closed.connect(lambda: setattr(self, '_hud', None))
        self._hud = hud
        hud.show()
        # Seed current state into HUD if migration is live
        try:
            w = getattr(self, '_worker', None)
            if w and w.isRunning():
                hud.start_session("MIGRATION")
            cdc = getattr(self, '_cdc_worker', None)
            if cdc and cdc.isRunning():
                hud.start_session("CDC REPLICATION")
        except Exception:
            pass

    def _hud_log(self, message: str, level: str = "info"):
        """Safely log an event to the HUD if it's open."""
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                h.log_event(message, level)
        except Exception:
            pass

    def _hud_start(self, kind: str = "MIGRATION"):
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                h.start_session(kind)
        except Exception:
            pass

    def _hud_stop(self):
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                h.stop_session()
        except Exception:
            pass

    def _hud_error(self, message: str):
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                h.notify_error(message)
        except Exception:
            pass

    def _hud_throughput(self, rows_per_sec: float, tables_done: int = None,
                        tables_total: int = None, events: int = None):
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                h.update_throughput(rows_per_sec)
                if tables_done is not None and tables_total is not None:
                    h.update_tables(tables_done, tables_total)
                if events is not None:
                    h.update_events(events)
        except Exception:
            pass

    def _on_tb_cdc_clicked(self, *_args) -> None:
        """Open CDC panel in a separate resizable window with source/target context."""
        # Licensing removed — CDC is freely available.
        from PyQt6.QtWidgets import QDialog, QVBoxLayout
        from .cdc_panel import CDCPanel
        from .nodes import DBNode

        # Reuse existing window if open
        if hasattr(self, '_cdc_window') and self._cdc_window and self._cdc_window.isVisible():
            self._cdc_window.raise_()
            self._cdc_window.activateWindow()
            return

        dlg = QDialog(self)
        dlg.setWindowTitle("CDC — Change Data Capture")
        dlg.setMinimumSize(700, 520)
        dlg.resize(850, 600)
        dlg.setStyleSheet("QDialog { background:#0d1117; }")
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(0, 0, 0, 0)

        cdc = CDCPanel()
        cdc.start_cdc_requested.connect(self._on_cdc_panel_start)
        cdc.stop_cdc_requested.connect(self._stop_cdc_worker)
        cdc.pause_cdc_requested.connect(self._on_cdc_panel_pause)
        cdc.prereqs_fix_requested.connect(self._on_prereqs_fix_requested)
        layout.addWidget(cdc)

        # Auto-bind source/target context from canvas
        src_node, tgt_node = self._find_pipeline_db_nodes()
        if not src_node:
            # Try any node on canvas
            for item in self.canvas.scene().items():
                if isinstance(item, DBNode):
                    if src_node is None:
                        src_node = item
                    elif tgt_node is None:
                        tgt_node = item
        if src_node:
            tables = list(getattr(src_node, 'selected_tables', []) or getattr(src_node, 'tables', []))
            cdc.set_context(src_node, tgt_node, tables)

        self._cdc_window = dlg
        self._cdc_window_panel = cdc
        dlg.show()
        self._log("INFO", "CDC window opened" + (f" — source: {src_node.conn_name}" if src_node else ""))

    @_safe_handler
    def _on_open_report_clicked(self, *_args) -> None:
        """Open the latest assessment or migration report."""
        import os, glob, webbrowser
        report_dirs = [
            os.path.join(os.getcwd(), "reports"),
            os.path.join(os.getcwd(), "projects"),
        ]
        # Find the most recent HTML report
        html_files = []
        for d in report_dirs:
            if os.path.isdir(d):
                html_files.extend(glob.glob(os.path.join(d, "**", "*.html"), recursive=True))

        if not html_files:
            QMessageBox.information(
                self, "No Reports",
                "No reports found yet.\n\n"
                "Run an Assessment or Migration first to generate a report.")
            return

        # Sort by modification time, newest first
        html_files.sort(key=os.path.getmtime, reverse=True)
        latest = html_files[0]

        self._log("OK", f"Opening report: {latest}")
        try:
            webbrowser.open(f"file:///{latest.replace(chr(92), '/')}")
        except Exception as e:
            QMessageBox.warning(self, "Cannot Open", f"Failed to open report:\n{e}")

    # ── Object Browser → Migration handler ───────────────────────
    def _on_browser_migration_requested(self, tables: list, mode: str) -> None:
        """
        Called when the user clicks 🚀 Start Migration in the Object Browser tab.

        modes
        -----
        "initial"     — full bulk copy only
        "initial+cdc" — bulk copy, then start CDC replication
        "cdc"         — CDC replication only (no initial copy)
        "stop_cdc"    — stop a running CDC worker
        """
        if mode == "stop_cdc":
            self._stop_cdc_worker()
            return

        if not tables:
            self._status_label.setText("No objects selected in Object Browser")
            return

        # Find the source node (first node with a valid source config)
        src_node = None
        tgt_node = None
        for edge in self.canvas.edges():
            if hasattr(edge, "source_node") and hasattr(edge, "target_node"):
                src_node = edge.source_node
                tgt_node = edge.target_node
                break

        # Fallback: pick from canvas nodes directly
        if src_node is None:
            nodes = self.canvas.nodes()
            if len(nodes) >= 2:
                src_node, tgt_node = nodes[0], nodes[1]
            elif len(nodes) == 1:
                src_node = nodes[0]

        if src_node is None:
            self._log("WARN",
                "Object Browser: no pipeline edge found. "
                "Connect a source → target node on the canvas first."
            )
            return

        # Override selected tables from the browser selection
        src_node.selected_tables = list(tables)
        src_node.update()

        if mode in ("initial", "initial+cdc"):
            # Run the standard flash migration
            self._pending_cdc_mode = mode   # remembered for _on_finished
            self._on_flash_clicked(src_node, tgt_node)
        elif mode == "cdc":
            if tgt_node is None:
                self._log("WARN", "CDC: no target node found.")
                return
            self._start_cdc_worker(src_node, tgt_node, tables)

    def _start_cdc_worker(self, src_node, tgt_node, tables: list) -> None:
        """Spin up a CDCWorker for the given source/target pair."""
        from .cdc_worker import CDCWorker

        self._stop_cdc_worker()   # stop any existing CDC first

        src_cfg    = src_node.config
        tgt_cfg    = tgt_node.config
        src_schema = src_cfg.get("schema", "") or src_cfg.get("username", "").upper()
        tgt_schema = (
            tgt_cfg.get("schema", "") or "public"
        ).lower() if tgt_node.db_type == "postgres" else tgt_cfg.get("schema", "")

        # Build table map  {SOURCE_TABLE → target_table}
        if tgt_node.db_type == "postgres":
            table_map = {t: t.lower() for t in tables}
        else:
            table_map = {t: t for t in tables}

        def _safe_port(cfg, default):
            try:
                return int(cfg.get("port") or default)
            except (ValueError, TypeError):
                return default

        src_conn_cfg = {
            "host":     src_cfg.get("host", ""),
            "port":     _safe_port(src_cfg, 1521 if src_node.db_type == "oracle" else 3306),
            "database": src_cfg.get("database", ""),
            "service":  src_cfg.get("service", src_cfg.get("database", "")),
            "username": src_cfg.get("username", ""),
            "user":     src_cfg.get("username", ""),
            "password": src_cfg.get("password", ""),
            "schema":   src_schema,
        }
        tgt_conn_cfg = {
            "host":     tgt_cfg.get("host", ""),
            "port":     _safe_port(tgt_cfg, 5432),
            "database": tgt_cfg.get("database", ""),
            "username": tgt_cfg.get("username", ""),
            "user":     tgt_cfg.get("username", ""),
            "password": tgt_cfg.get("password", ""),
            "schema":   tgt_schema,
        }

        self._cdc_worker = CDCWorker(
            source_config  = src_conn_cfg,
            source_db_type = src_node.db_type,
            target_config  = tgt_conn_cfg,
            target_db_type = tgt_node.db_type,
            table_map      = table_map,
            source_schema  = src_schema,
            initial_load   = True,    # Always do bulk load first, then CDC
        )
        self._cdc_worker.cdc_status.connect(self._on_cdc_status)
        self._cdc_worker.cdc_stats.connect(self._on_cdc_stats)
        self._cdc_worker.cdc_error.connect(self._on_cdc_error)
        self._cdc_worker.cdc_stopped.connect(self._on_cdc_stopped)
        self._cdc_worker.bulk_progress.connect(self._on_cdc_bulk_progress)
        self._cdc_worker.start()
        # Auto-notify Digital HUD
        self._hud_start("CDC REPLICATION")
        self._hud_log("▶ CDC replication started", "ok")

        # ── Update CDC panel context ──────────────────────────────────────
        if hasattr(self, "_cdc_panel"):
            self._cdc_panel.set_context(src_node, tgt_node, tables)
            self._cdc_panel._set_state("running")
        if hasattr(self, "_cdc_window_panel") and self._cdc_window_panel:
            self._cdc_window_panel.set_context(src_node, tgt_node, tables)
            self._cdc_window_panel._set_state("running")

        self._log("OK",
            f"CDC started: {src_node.db_type.upper()} → {tgt_node.db_type.upper()}  "
            f"({len(tables)} table(s)) — Phase 1: Bulk Load, then Phase 2: Real-time CDC"
        )
        self._status_label.setText("CDC: bulk load + replication…")

        # Persist CDC session as RUNNING
        self._on_cdc_started_persist()

    def _stop_cdc_worker(self) -> None:
        worker = getattr(self, "_cdc_worker", None)
        if worker and worker.isRunning():
            worker.stop()
            worker.wait(5000)

    def _on_cdc_bulk_progress(self, tbl: str, done: int, total: int) -> None:
        """Forward bulk load progress to main log and CDC panels' Process Log."""
        if tbl == "complete":
            msg = f"CDC Bulk Load: complete ({total} tables)"
        else:
            msg = f"CDC Bulk Load: [{done}/{total}] {tbl}"
        self._log("INFO", msg)

        # Forward to CDC panels' process log
        if hasattr(self, "_cdc_panel"):
            self._cdc_panel.append_process_log(msg)
        if hasattr(self, "_cdc_window_panel") and self._cdc_window_panel:
            self._cdc_window_panel.append_process_log(msg)

    @pyqtSlot(float, int, str)
    def _on_cdc_status(self, events_per_sec: float, lag_ms: int, table: str) -> None:
        if hasattr(self, "_obj_browser"):
            self._obj_browser.update_cdc_status(events_per_sec, lag_ms, table)
        if hasattr(self, "_cdc_panel"):
            self._cdc_panel.update_status(events_per_sec, lag_ms, table)
        # Also update the CDC window panel if it exists
        if hasattr(self, "_cdc_window_panel") and self._cdc_window_panel:
            self._cdc_window_panel.update_status(events_per_sec, lag_ms, table)
        # Feed the Digital HUD
        self._hud_throughput(events_per_sec)
        if table:
            self._hud_log(f"⚡ {table} · {events_per_sec:.1f} ev/s · lag {lag_ms}ms", "info")

    @pyqtSlot(dict)
    def _on_cdc_stats(self, stats: dict) -> None:
        """Route exact aggregated CDC stats (total/ins/upd/del/diff) to the panels."""
        if hasattr(self, "_cdc_panel"):
            self._cdc_panel.update_stats(stats)
        if hasattr(self, "_cdc_window_panel") and self._cdc_window_panel:
            self._cdc_window_panel.update_stats(stats)

    @pyqtSlot(str)
    def _on_cdc_error(self, err: str) -> None:
        self._log("ERR", f"CDC error: {err}")
        self._status_label.setText("CDC error — see log")
        # Auto-open HUD on errors and flag it
        self._auto_open_hud_on_error()
        self._hud_error(f"CDC: {err}")
        if hasattr(self, "_obj_browser"):
            self._obj_browser.hide_cdc_status()
        if hasattr(self, "_cdc_panel"):
            self._cdc_panel.show_error(err)
        # Persist error state
        try:
            from core.cdc_store import CDCSessionStatus
            store = getattr(self, '_cdc_store', None)
            sid = getattr(self, '_active_cdc_session_id', None)
            if store and sid:
                store.update_status(sid, CDCSessionStatus.ERROR, error_message=err)
        except Exception:
            pass
        if hasattr(self, "_cdc_window_panel") and self._cdc_window_panel:
            self._cdc_window_panel.show_error(err)

    @pyqtSlot()
    def _on_cdc_stopped(self) -> None:
        self._log("OK", "CDC replication stopped")
        self._status_label.setText("CDC stopped")
        self._hud_stop()
        if hasattr(self, "_obj_browser"):
            self._obj_browser.hide_cdc_status()
        if hasattr(self, "_cdc_panel"):
            self._cdc_panel.show_stopped()
        if hasattr(self, "_cdc_window_panel") and self._cdc_window_panel:
            self._cdc_window_panel.show_stopped()

        # Auto-save CDC session to Tasks panel
        self._save_cdc_to_tasks()

    def _save_cdc_to_tasks(self):
        """Save the CDC session to the persistent CDC store for restart/resume."""
        try:
            from core.cdc_store import CDCSessionStatus
            store = getattr(self, '_cdc_store', None)
            if store is None:
                return

            src_node, tgt_node = self._find_pipeline_db_nodes()
            src_name = getattr(src_node, 'conn_name', '?') if src_node else '?'
            tgt_name = getattr(tgt_node, 'conn_name', '?') if tgt_node else '?'
            src_cfg = getattr(src_node, 'config', {}) if src_node else {}
            tgt_cfg = getattr(tgt_node, 'config', {}) if tgt_node else {}
            src_type = getattr(src_node, 'db_type', '?') if src_node else '?'
            tgt_type = getattr(tgt_node, 'db_type', '?') if tgt_node else '?'
            src_schema = src_cfg.get("schema", "") or src_cfg.get("username", "")
            tgt_schema = tgt_cfg.get("schema", "public")

            tables = []
            if hasattr(self, '_cdc_window_panel') and self._cdc_window_panel:
                tables = self._cdc_window_panel.get_tables()
            if not tables and hasattr(self, '_cdc_panel'):
                tables = self._cdc_panel.get_tables()
            table_map = {t: t.lower() if tgt_type == "postgres" else t for t in tables}

            session_id = getattr(self, '_active_cdc_session_id', None)
            session = store.save_session(
                name=f"{src_name} ({src_type.upper()}) → {tgt_name} ({tgt_type.upper()})",
                source_db_type=src_type,
                target_db_type=tgt_type,
                source_config=src_cfg,
                target_config=tgt_cfg,
                source_schema=src_schema,
                target_schema=tgt_schema,
                table_map=table_map,
                status=CDCSessionStatus.STOPPED,
                session_id=session_id,
            )
            self._active_cdc_session_id = session.id

            self._log("OK", f"CDC session saved: {session.name}  (ID: {session.id})")

            # Refresh task panel CDC section
            if hasattr(self, '_task_panel'):
                self._task_panel.refresh_cdc_sessions()

        except Exception as e:
            self._log("WARN", f"Failed to save CDC session: {e}")

    def _on_cdc_started_persist(self) -> None:
        """Persist CDC session as RUNNING when CDC worker starts."""
        try:
            from core.cdc_store import CDCSessionStatus
            store = getattr(self, '_cdc_store', None)
            if store is None:
                return

            src_node, tgt_node = self._find_pipeline_db_nodes()
            src_name = getattr(src_node, 'conn_name', '?') if src_node else '?'
            tgt_name = getattr(tgt_node, 'conn_name', '?') if tgt_node else '?'
            src_cfg = getattr(src_node, 'config', {}) if src_node else {}
            tgt_cfg = getattr(tgt_node, 'config', {}) if tgt_node else {}
            src_type = getattr(src_node, 'db_type', '?') if src_node else '?'
            tgt_type = getattr(tgt_node, 'db_type', '?') if tgt_node else '?'
            src_schema = src_cfg.get("schema", "") or src_cfg.get("username", "")
            tgt_schema = tgt_cfg.get("schema", "public")

            tables = []
            if hasattr(self, '_cdc_window_panel') and self._cdc_window_panel:
                tables = self._cdc_window_panel.get_tables()
            if not tables and hasattr(self, '_cdc_panel'):
                tables = self._cdc_panel.get_tables()
            table_map = {t: t.lower() if tgt_type == "postgres" else t for t in tables}

            session = store.save_session(
                name=f"{src_name} ({src_type.upper()}) → {tgt_name} ({tgt_type.upper()})",
                source_db_type=src_type,
                target_db_type=tgt_type,
                source_config=src_cfg,
                target_config=tgt_cfg,
                source_schema=src_schema,
                target_schema=tgt_schema,
                table_map=table_map,
                status=CDCSessionStatus.RUNNING,
            )
            self._active_cdc_session_id = session.id

            if hasattr(self, '_task_panel'):
                self._task_panel.refresh_cdc_sessions()

        except Exception:
            pass

    def _restart_cdc_session(self, session_id: str) -> None:
        """Restart a previously saved CDC session from the Tasks panel."""
        try:
            from core.cdc_store import CDCSessionStatus
            store = getattr(self, '_cdc_store', None)
            if store is None:
                self._log("WARN", "CDC store not available")
                return

            session = store.get_session(session_id)
            if session is None:
                self._log("WARN", f"CDC session not found: {session_id}")
                return

            # Prompt for password since we don't persist it
            from PyQt6.QtWidgets import QInputDialog
            src_pw, ok1 = QInputDialog.getText(
                self, "Source Password",
                f"Enter password for {session.source_db_type.upper()} source:",
                echo=2,  # Password mode
            )
            if not ok1:
                return
            tgt_pw, ok2 = QInputDialog.getText(
                self, "Target Password",
                f"Enter password for {session.target_db_type.upper()} target:",
                echo=2,
            )
            if not ok2:
                return

            # Rebuild connection configs with real passwords
            src_cfg = dict(session.source_config)
            src_cfg["password"] = src_pw
            tgt_cfg = dict(session.target_config)
            tgt_cfg["password"] = tgt_pw

            # Build CDCWorker
            from .cdc_worker import CDCWorker
            self._stop_cdc_worker()

            self._cdc_worker = CDCWorker(
                source_config=src_cfg,
                source_db_type=session.source_db_type,
                target_config=tgt_cfg,
                target_db_type=session.target_db_type,
                table_map=session.table_map,
                source_schema=session.source_schema,
                initial_load=True,
            )
            self._cdc_worker.cdc_status.connect(self._on_cdc_status)
            self._cdc_worker.cdc_stats.connect(self._on_cdc_stats)
            self._cdc_worker.cdc_error.connect(self._on_cdc_error)
            self._cdc_worker.cdc_stopped.connect(self._on_cdc_stopped)
            self._cdc_worker.bulk_progress.connect(
                lambda tbl, done, total: self._log("INFO",
                    f"CDC Bulk Load: [{done}/{total}] {tbl}" if tbl != "complete"
                    else f"CDC Bulk Load: complete ({total} tables)")
            )

            self._active_cdc_session_id = session_id
            store.update_status(session_id, CDCSessionStatus.RUNNING)
            self._cdc_worker.start()

            self._log("OK",
                f"CDC restarted: {session.name}  "
                f"({len(session.table_map)} tables)")
            self._status_label.setText("CDC restarted — bulk load + replication…")

            # Update panels
            if hasattr(self, '_cdc_panel'):
                self._cdc_panel._set_state("running")
            if hasattr(self, '_cdc_window_panel') and self._cdc_window_panel:
                self._cdc_window_panel._set_state("running")
            if hasattr(self, '_task_panel'):
                self._task_panel.refresh_cdc_sessions()

        except Exception as e:
            self._log("ERR", f"Failed to restart CDC session: {e}")

    # ── CDC panel button handlers ─────────────────────────────────────────────

    @pyqtSlot()
    def _find_pipeline_db_nodes(self):
        """Walk canvas edges and return (src_DBNode, tgt_DBNode) skipping TransformNodes."""
        from .nodes import DBNode
        edges = getattr(self.canvas, '_edges', [])
        src, tgt = None, None
        for edge in edges:
            if isinstance(edge.source, DBNode) and src is None:
                src = edge.source
            if isinstance(edge.target, DBNode):
                tgt = edge.target
        return src, tgt

    @_safe_handler
    def _on_cdc_panel_start(self) -> None:
        """
        User clicked ▶ Start in the CDC panel.
        Find the canvas edge nodes and start CDC replication.
        """
        # Look for an existing canvas edge to determine src/tgt nodes
        src_node, tgt_node = self._find_pipeline_db_nodes()
        if not src_node or not tgt_node:
            self._log("WARN", "CDC: no pipeline found — "
                              "connect a source node to a target node first.")
            return

        # Prefer tables from the CDC window panel, then sidebar panel, then node
        tables = []
        if hasattr(self, '_cdc_window_panel') and self._cdc_window_panel:
            tables = self._cdc_window_panel.get_tables()
        if not tables:
            tables = self._cdc_panel.get_tables()
        if not tables and hasattr(self, "_obj_browser"):
            tables = self._obj_browser.get_selected_tables()
        if not tables:
            tables = list(getattr(src_node, "selected_tables", []) or getattr(src_node, "tables", []))

        if not tables:
            self._log("WARN", "CDC: no tables selected — choose tables in the "
                              "CDC ▸ Configuration tab or from the OBJECTS panel.")
            return

        self._start_cdc_worker(src_node, tgt_node, tables)

    @pyqtSlot()
    def _on_cdc_panel_pause(self) -> None:
        """Toggle pause on the running CDC worker (best-effort)."""
        worker = getattr(self, "_cdc_worker", None)
        if worker and worker.isRunning():
            # CDCWorker doesn't have native pause yet — log a note
            self._log("INFO", "CDC pause/resume: pipeline will continue streaming; "
                              "pause is noted for future implementation.")

    @pyqtSlot(list)
    def _on_prereqs_fix_requested(self, tables: list) -> None:
        """
        Enable supplemental logging on the listed tables.
        Runs ALTER TABLE statements directly via the source connection.
        """
        src_node, _ = self._find_pipeline_db_nodes()
        if not src_node:
            self._log("WARN", "Prereqs fix: no source node found.")
            return

        src_cfg  = src_node.config

        if src_node.db_type.lower() != "oracle":
            self._log("WARN", "Supplemental logging fix is Oracle-only.")
            return

        from connectors.oracle import OracleConnector
        from connectors.base import ConnectionConfig

        try:
            conn = OracleConnector(ConnectionConfig(**src_cfg))
            conn.connect()
            applied = []
            for tbl in tables:
                sql = (
                    f"ALTER TABLE {tbl} ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS"
                )
                try:
                    conn._conn.cursor().execute(sql)
                    applied.append(tbl)
                    self._log("OK", f"Supplemental logging enabled: {tbl}")
                except Exception as exc:
                    self._log("ERR", f"ALTER TABLE failed on {tbl}: {exc}")
            conn.disconnect()
            if hasattr(self, "_cdc_panel"):
                self._cdc_panel._append_event_log(
                    f"⚡ Supplemental logging enabled on {len(applied)} table(s). "
                    f"Re-run prerequisite check to verify."
                )
        except Exception as exc:
            self._log("ERR", f"Could not connect to Oracle to fix supplemental logging: {exc}")

    # ── Flash migration ───────────────────────────
    @staticmethod
    def _table_lacks_pk(name: str, table_meta: dict) -> bool:
        """True when CDC cannot address this table's rows.

        Without a primary key an UPDATE or DELETE has nothing to match on, so
        the table can be loaded but not captured.
        """
        meta = table_meta.get(name)
        if meta is None:
            return False        # unknown: let the preflight make the call
        return not any(getattr(c, "is_primary_key", False) for c in meta.columns)

    def _show_object_picker(self, src_node, src_schema: str, tgt_db_type: str,
                            tgt_node=None, tgt_schema: str = ""):
        """
        Connect to source, discover all schema objects, show a picker dialog.
        Returns dict with selected objects, or None if cancelled.

        Return format::

            {
                "tables":       ["STUDENTS", "CLASSES", ...],
                "extra_objects": {
                    "views":      ["V_STUDENT_SUMMARY", ...],
                    "procedures": ["PROC_ENROLL", ...],
                    "functions":  ["FN_GET_GPA", ...],
                    "packages":   ["PKG_ADMIN", ...],
                    "sequences":  ["SEQ_STUDENT_ID", ...],   # standalone only
                    "synonyms":   ["SYN_STUDENTS", ...],
                },
            }

        Dependent objects (indexes, triggers, FK-referenced sequences)
        are auto-included when their parent table is selected — the user
        does NOT need to tick them separately.
        """
        from PyQt6.QtWidgets import (
            QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
            QTreeWidget, QTreeWidgetItem, QHeaderView, QProgressDialog,
            QApplication, QCheckBox, QLineEdit,
        )
        from PyQt6.QtCore import Qt

        # ── 1. Connect and discover objects ──────────────────────
        try:
            connector = self._build_connector_for_node(src_node)
            connector.connect()
        except Exception as e:
            QMessageBox.critical(self, "Connection Failed", str(e))
            return None

        prog = QProgressDialog("Discovering schema objects…", "Cancel", 0, 0, self)
        prog.setWindowTitle("Schema Discovery")
        prog.setMinimumWidth(320)
        prog.setModal(True)
        prog.show()
        QApplication.processEvents()

        schema = src_schema
        db_type = src_node.db_type.lower()
        objects = {
            "tables": [], "views": [], "procedures": [], "functions": [],
            "packages": [], "sequences": [], "triggers": [], "synonyms": [],
        }

        try:
            # Tables (always needed)
            objects["tables"] = connector.list_tables(schema)

            # Other objects via ALL_OBJECTS / information_schema
            if db_type == "oracle":
                try:
                    rows = connector.fetchall("""
                        SELECT OBJECT_NAME, OBJECT_TYPE FROM ALL_OBJECTS
                        WHERE OWNER = UPPER(:s)
                          AND OBJECT_TYPE IN (
                              'VIEW','PROCEDURE','FUNCTION','PACKAGE',
                              'SEQUENCE','SYNONYM','TRIGGER'
                          )
                        ORDER BY OBJECT_TYPE, OBJECT_NAME
                    """, {"s": schema})
                    _type_map = {
                        "VIEW": "views", "PROCEDURE": "procedures",
                        "FUNCTION": "functions", "PACKAGE": "packages",
                        "SEQUENCE": "sequences", "SYNONYM": "synonyms",
                        "TRIGGER": "triggers",
                    }
                    for name, otype in rows:
                        key = _type_map.get(otype)
                        if key:
                            objects[key].append(name)
                except Exception:
                    pass
            elif db_type == "postgres":
                try:
                    # Views
                    rows = connector.fetchall(
                        "SELECT table_name FROM information_schema.views "
                        "WHERE table_schema = %s ORDER BY table_name",
                        (schema,)
                    )
                    objects["views"] = [r[0] for r in rows]
                    # Functions
                    rows = connector.fetchall(
                        "SELECT routine_name FROM information_schema.routines "
                        "WHERE routine_schema = %s AND routine_type = 'FUNCTION' "
                        "ORDER BY routine_name", (schema,)
                    )
                    objects["functions"] = [r[0] for r in rows]
                    # Procedures
                    rows = connector.fetchall(
                        "SELECT routine_name FROM information_schema.routines "
                        "WHERE routine_schema = %s AND routine_type = 'PROCEDURE' "
                        "ORDER BY routine_name", (schema,)
                    )
                    objects["procedures"] = [r[0] for r in rows]
                    # Sequences
                    rows = connector.fetchall(
                        "SELECT sequence_name FROM information_schema.sequences "
                        "WHERE sequence_schema = %s ORDER BY sequence_name",
                        (schema,)
                    )
                    objects["sequences"] = [r[0] for r in rows]
                except Exception:
                    pass

            # Get table metadata for dependency info (row counts, triggers, indexes)
            table_meta = {}
            for tbl in objects["tables"]:
                try:
                    meta = connector.get_table_meta(schema, tbl)
                    table_meta[tbl] = meta
                except Exception:
                    pass

        except Exception as e:
            prog.close()
            connector.disconnect()
            QMessageBox.critical(self, "Discovery Failed", str(e))
            return None

        # ── 1b. What already exists on the target ────────────────
        # Shown per table so "keep or drop and re-create" is decided here,
        # not discovered when the engine refuses to append onto a table that
        # already holds rows. Catalogue estimates only — no COUNT(*).
        on_target: dict = {}           # source table -> est. rows (None = unknown)
        tgt_label = f"{(tgt_db_type or '').upper()}.{tgt_schema}" if tgt_schema else ""
        if tgt_node is not None and tgt_schema:
            prog.setLabelText("Checking what already exists on the target…")
            QApplication.processEvents()
            tconn = None
            try:
                from core.target_inventory import existing_tables, match_existing
                _tschema = tgt_schema.lower() if (tgt_db_type or "").lower() == "postgres" else tgt_schema
                tconn = self._build_connector_for_node(tgt_node)
                tconn.connect()
                on_target = match_existing(
                    objects["tables"], existing_tables(tconn, tgt_db_type, _tschema),
                    tgt_db_type)
            except Exception as e:
                logger.warning(f"Picker: target inventory unavailable: {e}")
            finally:
                try:
                    if tconn is not None:
                        tconn.disconnect()
                except Exception:
                    pass

        prog.close()
        connector.disconnect()

        # ── 2. Build the picker dialog ───────────────────────────
        dlg = QDialog(self)
        dlg.setWindowTitle(f"Select Objects — {src_node.db_type.upper()}.{schema}")
        dlg.setMinimumSize(620, 520)
        dlg.setStyleSheet(
            "QDialog { background:#0d1117; }"
            "QLabel { color:#c9d1d9; }"
            "QTreeWidget { background:#0d1018; border:1px solid #21262d; "
            "  color:#e6edf3; font-size:11px; }"
            "QTreeWidget::item { padding:3px 0; }"
            "QTreeWidget::item:hover { background:#161b22; }"
            "QHeaderView::section { background:#161b22; color:#8b949e; "
            "  border:1px solid #21262d; padding:4px 8px; font-size:10px; }"
            "QLineEdit { background:#0d1018; border:1px solid #30363d; "
            "  border-radius:4px; padding:4px 8px; color:#e6edf3; font-size:10px; }"
            "QLineEdit:focus { border-color:#f97316; }"
            "QPushButton { background:#161b22; border:1px solid #30363d; "
            "  border-radius:5px; padding:5px 12px; color:#c9d1d9; font-size:11px; }"
            "QPushButton:hover { background:#1f2937; border-color:#f97316; color:#f97316; }"
        )
        layout = QVBoxLayout(dlg)
        layout.setSpacing(8)
        layout.setContentsMargins(16, 16, 16, 12)

        # Header
        hdr = QLabel(
            f"Schema: {schema}  |  "
            f"{len(objects['tables'])} tables, "
            f"{len(objects['views'])} views, "
            f"{len(objects['procedures'])} procedures, "
            f"{len(objects['functions'])} functions, "
            f"{len(objects['packages'])} packages, "
            f"{len(objects['sequences'])} sequences"
        )
        hdr.setStyleSheet("color:#8b949e; font-size:10px; padding-bottom:4px;")
        hdr.setWordWrap(True)
        layout.addWidget(hdr)

        # An empty grid looks the same whether the schema holds nothing or
        # discovery quietly failed, and the header's "0 tables" is easy to
        # read past — the dialog otherwise offers a filter box and a Continue
        # button as though there were something to choose. Say which it is,
        # and name the schema that was searched: the usual causes are a
        # connection pointing at a different schema than intended, and a
        # schema that has since been dropped.
        _total = sum(len(v) for v in objects.values())
        if _total == 0:
            info = QLabel(
                f"Nothing to select: schema <b>{schema}</b> on "
                f"{src_node.db_type.upper()} contains no tables, views, "
                f"routines or sequences.<br>"
                f"The connection reached the database and the schema came "
                f"back empty — check that it names the schema you meant, and "
                f"that the schema still exists."
            )
            info.setStyleSheet(
                "color:#f85149; font-size:10px; padding-bottom:6px;"
            )
        else:
            info = QLabel(
                "Select tables to migrate. Dependent objects (indexes, triggers, "
                "sequences, FKs) are auto-included. Optionally select standalone "
                "procedures, functions, packages, and views."
            )
            info.setStyleSheet("color:#58a6ff; font-size:10px; padding-bottom:6px;")
        info.setWordWrap(True)
        layout.addWidget(info)

        # Filter
        filter_edit = QLineEdit()
        filter_edit.setPlaceholderText("Filter objects…")
        layout.addWidget(filter_edit)

        # Tree widget
        tree = QTreeWidget()
        # The CDC column sits beside each table because capture is a property
        # of the table, not of the run: some tables keep streaming after the
        # load and others only need the one-time copy. Choosing it here, next
        # to the table, is what keeps the migrated set and the captured set
        # from drifting apart.
        # Column 5 shows whether the table is already on the target; its tick
        # means "drop it there and re-create it from the source".
        tree.setHeaderLabels(["Object", "Type", "Rows", "CDC", "Details",
                              "On target  ·  re-create"])
        tree.setColumnWidth(0, 240)
        tree.setColumnWidth(1, 60)
        tree.setColumnWidth(2, 80)
        tree.setColumnWidth(3, 46)
        tree.setColumnWidth(4, 190)
        tree.header().setStretchLastSection(True)
        dlg.setMinimumSize(860, 560)
        layout.addWidget(tree, 1)

        # Icon mapping
        _icons = {
            "tables": "TBL", "views": "VW", "procedures": "PRC",
            "functions": "FN", "packages": "PKG",
            "sequences": "SEQ", "synonyms": "SYN", "triggers": "TRG",
        }
        _colors = {
            "tables": "#3fb950", "views": "#79c0ff", "procedures": "#d2a8ff",
            "functions": "#d2a8ff", "packages": "#f0883e",
            "sequences": "#e3b341", "synonyms": "#8b949e", "triggers": "#f85149",
        }

        # Build tree
        category_items = {}
        for cat, names in objects.items():
            if not names:
                continue
            parent = QTreeWidgetItem(tree)
            parent.setText(0, f"{cat.upper()} ({len(names)})")
            parent.setText(1, _icons.get(cat, ""))
            parent.setFlags(parent.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
            # Auto-check tables by default
            parent.setCheckState(0, Qt.CheckState.Checked if cat == "tables" else Qt.CheckState.Unchecked)
            category_items[cat] = parent

            for name in sorted(names):
                child = QTreeWidgetItem(parent)
                child.setText(0, name)
                child.setText(1, _icons.get(cat, ""))
                child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                child.setCheckState(0, Qt.CheckState.Checked if cat == "tables" else Qt.CheckState.Unchecked)

                # Add details for tables
                if cat == "tables" and name in table_meta:
                    meta = table_meta[name]
                    child.setText(2, f"{meta.row_count:,}" if meta.row_count else "0")

                    # Columns CDC cannot capture (LONG, XMLTYPE, BFILE, ROWID):
                    # a table carrying one can still be captured, but those
                    # columns will not keep up, so say so here rather than let
                    # it be discovered during reconciliation.
                    lob_cols = [c.name for c in meta.columns
                                if (c.data_type or "").upper() in _UNSTREAMABLE]
                    has_pk = any(getattr(c, "is_primary_key", False)
                                 for c in meta.columns)

                    detail = f"{len(meta.columns)} cols"
                    if lob_cols:
                        detail += f"  ·  not captured: {', '.join(lob_cols[:2])}"
                        if len(lob_cols) > 2:
                            detail += f" +{len(lob_cols) - 2}"
                    if not has_pk:
                        detail += "  ·  no PK"
                    child.setText(4, detail)

                    child.setCheckState(3, Qt.CheckState.Unchecked)
                    if not has_pk:
                        # Without a row key, UPDATE and DELETE cannot be
                        # addressed on the target, so capture is not available
                        # at all — not merely inadvisable.
                        # `&` binds tighter than `|`, so clearing the bit and
                        # then OR-ing it back was a no-op: the box stayed
                        # tickable, the user ticked it, the header counted it
                        # as "with CDC", and the result builder below dropped
                        # it again for having no key. A table was reported as
                        # captured and silently was not.
                        child.setFlags(
                            child.flags() & ~Qt.ItemFlag.ItemIsUserCheckable
                        )
                        child.setData(3, Qt.ItemDataRole.UserRole, "no_pk")
                        child.setToolTip(
                            3, "No primary key — CDC cannot address rows for "
                               "UPDATE or DELETE. Full load only.")
                    elif lob_cols:
                        child.setData(3, Qt.ItemDataRole.UserRole, "lob")
                        child.setToolTip(
                            3, f"Capturable, but {', '.join(lob_cols)} will not "
                               f"stream usable values — re-sync those columns "
                               f"at cutover.")
                    else:
                        child.setToolTip(
                            3, "Keep this table streaming after the initial "
                               "load. Unticked = one-time copy.")

                child.setData(0, Qt.ItemDataRole.UserRole, (cat, name))

                if cat == "tables" and tgt_label:
                    if name in on_target:
                        est = on_target[name]
                        if est is None:
                            txt = "exists"
                        elif est == 0:
                            txt = "exists · empty"
                        else:
                            txt = f"exists · ~{est:,} rows"
                        child.setText(5, txt)
                        child.setCheckState(5, Qt.CheckState.Unchecked)
                        child.setData(5, Qt.ItemDataRole.UserRole, est)
                        child.setForeground(5, QColor("#ffb547" if est else "#8b949e"))
                        child.setToolTip(
                            5, f"Already in {tgt_label}. Tick to DROP it there "
                               f"(CASCADE) and re-create it from the source. "
                               f"Left unticked, a table that holds rows is "
                               f"refused rather than loaded twice.")
                    else:
                        child.setText(5, "new")
                        child.setForeground(5, QColor("#2dd4a7"))
                        child.setToolTip(5, f"Not in {tgt_label} yet — it will be created.")

        tree.expandAll()

        # Filter handler
        def _apply_filter(text):
            text = text.strip().upper()
            for i in range(tree.topLevelItemCount()):
                parent = tree.topLevelItem(i)
                any_visible = False
                for j in range(parent.childCount()):
                    child = parent.child(j)
                    visible = not text or text in child.text(0).upper()
                    child.setHidden(not visible)
                    if visible:
                        any_visible = True
                parent.setHidden(not any_visible)
        filter_edit.textChanged.connect(_apply_filter)

        # Buttons row
        btn_row = QHBoxLayout()

        sel_all_btn = QPushButton("Select All Tables")
        sel_all_btn.setFixedHeight(28)
        def _select_all_tables():
            if "tables" in category_items:
                p = category_items["tables"]
                p.setCheckState(0, Qt.CheckState.Checked)
        sel_all_btn.clicked.connect(_select_all_tables)
        btn_row.addWidget(sel_all_btn)

        clear_btn = QPushButton("Clear All")
        clear_btn.setFixedHeight(28)
        def _clear_all():
            for i in range(tree.topLevelItemCount()):
                tree.topLevelItem(i).setCheckState(0, Qt.CheckState.Unchecked)
        clear_btn.clicked.connect(_clear_all)
        btn_row.addWidget(clear_btn)

        btn_row.addStretch()

        # Selection count label
        count_label = QLabel("")
        count_label.setStyleSheet("color:#8b949e; font-size:10px;")
        btn_row.addWidget(count_label)
        layout.addLayout(btn_row)

        def _update_count():
            n = n_cdc = 0
            if "tables" in category_items:
                p = category_items["tables"]
                for j in range(p.childCount()):
                    child = p.child(j)
                    selected = child.checkState(0) == Qt.CheckState.Checked
                    if selected:
                        n += 1
                    # A table that is not being migrated cannot be captured,
                    # so clear a tick left behind by deselecting it.
                    if not selected and child.checkState(3) == Qt.CheckState.Checked:
                        child.setCheckState(3, Qt.CheckState.Unchecked)
                    elif selected and child.checkState(3) == Qt.CheckState.Checked:
                        n_cdc += 1
            suffix = (f"  ·  {n_cdc} with CDC, {n - n_cdc} full load only"
                      if n_cdc else "")
            count_label.setText(f"{n} table(s) selected{suffix}")

        def _on_item_changed(item, col):
            # Ticking any table turns the run into one that has a CDC phase,
            # and clearing them all turns it back — so the radio follows the
            # ticks rather than contradicting them.
            if col == 3 and item.checkState(3) == Qt.CheckState.Checked \
                    and rb_initial.isChecked():
                rb_both.setChecked(True)
            _update_count()

        tree.itemChanged.connect(_on_item_changed)
        _update_count()

        def _set_cdc_all(checked: bool):
            if "tables" not in category_items:
                return
            p = category_items["tables"]
            state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            for j in range(p.childCount()):
                child = p.child(j)
                if child.checkState(0) != Qt.CheckState.Checked:
                    continue
                if checked and child.data(3, Qt.ItemDataRole.UserRole) == "no_pk":
                    continue    # cannot be captured at all
                child.setCheckState(3, state)
            _update_count()

        cdc_all_btn = QPushButton("CDC: all selected")
        cdc_all_btn.setFixedHeight(28)
        cdc_all_btn.setToolTip("Tick CDC for every selected table that has a "
                               "primary key.")
        cdc_all_btn.clicked.connect(lambda: _set_cdc_all(True))
        btn_row.insertWidget(2, cdc_all_btn)

        cdc_none_btn = QPushButton("CDC: none")
        cdc_none_btn.setFixedHeight(28)
        cdc_none_btn.clicked.connect(lambda: _set_cdc_all(False))
        btn_row.insertWidget(3, cdc_none_btn)

        # ── Already on the target: keep, or drop and re-create ───
        target_note = QLabel("")
        target_note.setWordWrap(True)
        target_note.setVisible(bool(on_target))
        layout.insertWidget(layout.indexOf(tree) + 1, target_note)

        def _existing_children():
            p = category_items.get("tables")
            if p is None:
                return []
            return [p.child(j) for j in range(p.childCount())
                    if p.child(j).data(0, Qt.ItemDataRole.UserRole)
                    and p.child(j).data(0, Qt.ItemDataRole.UserRole)[1] in on_target]

        def _update_target_note():
            sel = [c for c in _existing_children() if c.checkState(0) == Qt.CheckState.Checked]
            if not sel:
                target_note.setVisible(False)
                return
            recreate = [c for c in sel if c.checkState(5) == Qt.CheckState.Checked]
            kept_full = [c for c in sel if c.checkState(5) != Qt.CheckState.Checked
                         and c.data(5, Qt.ItemDataRole.UserRole)]
            msg = (f"{len(sel)} selected table(s) already exist in {tgt_label}. "
                   f"{len(recreate)} will be dropped and re-created.")
            if kept_full:
                msg += (f"  {len(kept_full)} hold data and are kept — those will be "
                        f"refused rather than loaded twice; tick “re-create” to reload them.")
                target_note.setStyleSheet("color:#ffb547; font-size:10px; padding:2px 0;")
            else:
                target_note.setStyleSheet("color:#8b949e; font-size:10px; padding:2px 0;")
            target_note.setText(msg)
            target_note.setVisible(True)

        def _set_recreate_all(on: bool):
            state = Qt.CheckState.Checked if on else Qt.CheckState.Unchecked
            for c in _existing_children():
                if c.checkState(0) == Qt.CheckState.Checked or not on:
                    c.setCheckState(5, state)
            _update_target_note()

        if on_target:
            rc_all_btn = QPushButton("Re-create all existing")
            rc_all_btn.setFixedHeight(28)
            rc_all_btn.setToolTip(f"Tick re-create for every selected table already in {tgt_label}.")
            rc_all_btn.clicked.connect(lambda: _set_recreate_all(True))
            btn_row.insertWidget(4, rc_all_btn)
            keep_btn = QPushButton("Keep existing")
            keep_btn.setFixedHeight(28)
            keep_btn.clicked.connect(lambda: _set_recreate_all(False))
            btn_row.insertWidget(5, keep_btn)

        def _on_target_item_changed(item, col):
            # Re-create only means something for a table being migrated.
            if col == 0 and item.checkState(0) != Qt.CheckState.Checked \
                    and item.checkState(5) == Qt.CheckState.Checked:
                item.setCheckState(5, Qt.CheckState.Unchecked)
            if col in (0, 5):
                _update_target_note()

        tree.itemChanged.connect(_on_target_item_changed)
        _update_target_note()

        # ── Migration mode ───────────────────────────────────────
        from PyQt6.QtWidgets import (
            QButtonGroup, QCheckBox, QGroupBox, QRadioButton, QSpinBox,
        )

        # ── What to migrate ──────────────────────────────────────
        scope_box = QGroupBox("What to migrate")
        scope_lay = QVBoxLayout(scope_box)
        scope_lay.setSpacing(2)
        rb_data   = QRadioButton("Metadata + data — create the schema objects and load every row")
        rb_schema = QRadioButton("Metadata only — tables, keys, indexes, FKs, sequences and "
                                 "selected code; no rows")
        rb_code   = QRadioButton("PL/SQL code only — convert the ticked procedures, functions, "
                                 "packages and triggers to PostgreSQL PL/pgSQL; no tables")
        rb_data.setChecked(True)
        scope_group = QButtonGroup(dlg)
        for i, rb in enumerate((rb_data, rb_schema, rb_code)):
            scope_group.addButton(rb, i)
            scope_lay.addWidget(rb)
        if db_type not in ("oracle", "mysql", "mariadb"):
            rb_code.setEnabled(False)
            rb_code.setToolTip(f"Code conversion from {db_type} is not supported yet.")
        scope_note = QLabel("")
        scope_note.setWordWrap(True)
        scope_note.setStyleSheet("color:#8b949e; font-size:10px; padding:2px 0 0 22px;")
        scope_lay.addWidget(scope_note)
        layout.addWidget(scope_box)

        mode_box = QGroupBox("Migration mode")
        mode_box.setStyleSheet(
            "QGroupBox { color:#8b949e; font-size:10px; border:1px solid #21262d;"
            "  border-radius:5px; margin-top:8px; padding:8px; }"
            "QGroupBox::title { subcontrol-origin: margin; left:8px; padding:0 4px; }"
            "QRadioButton { color:#c9d1d9; font-size:11px; padding:2px 0; }"
            "QCheckBox { color:#c9d1d9; font-size:11px; }"
        )
        mode_lay = QVBoxLayout(mode_box)
        mode_lay.setSpacing(2)
        rb_initial = QRadioButton("Initial load only — one-time full copy")
        rb_both    = QRadioButton("Initial load + CDC — copy, then keep streaming")
        rb_cdc     = QRadioButton("CDC only — stream onto an existing load")
        rb_initial.setChecked(True)
        mode_group = QButtonGroup(dlg)
        for i, rb in enumerate((rb_initial, rb_both, rb_cdc)):
            mode_group.addButton(rb, i)
            mode_lay.addWidget(rb)
        chk_verify = QCheckBox("Verify every row after the load — read both databases back "
                               "and compare each row's fingerprint")
        chk_verify.setChecked(True)
        chk_verify.setToolTip(
            "Row counts are always checked. This also compares content: every row "
            "of every table, read from Oracle and from PostgreSQL. It reads the "
            "data a second time, so large LOB tables take longer.")
        mode_lay.addWidget(chk_verify)
        chk_ai_repair = QCheckBox("Ask the AI to repair code objects that fail — each fix is tested "
                                  "in a sandbox and saved for review, never applied automatically")
        chk_ai_repair.setChecked(False)
        chk_ai_repair.setToolTip(
            "Uses the AI provider configured in the Copilot (needs an API key). For every "
            "procedure, function or trigger PostgreSQL rejects, the AI proposes a fix grounded "
            "in the conversion knowledge base; the fix is compiled and run once inside a "
            "rolled-back transaction and, if it passes, saved to 03_code_objects/ai_suggested.")
        mode_lay.addWidget(chk_ai_repair)
        chk_native_div = QCheckBox("Use PostgreSQL's native division (faster) instead of Oracle's exact "
                                   "38-40 digit quotients")
        chk_native_div.setChecked(False)
        chk_native_div.setToolTip(
            "Off (default): every / in converted code returns exactly what Oracle returns "
            "(ora_div; 1/3 has 40 digits), at about 2-3 microseconds per division. On: PostgreSQL's "
            "own division, about 10x faster on division-heavy views, with quotients rounded after "
            "16-20 digits (ROUND(x, 2) results are the same in practice).")
        mode_lay.addWidget(chk_native_div)
        layout.addWidget(mode_box)
        scope_box.setStyleSheet(mode_box.styleSheet())

        def _scope():
            return {0: "data", 1: "schema", 2: "code"}[scope_group.checkedId()]

        def _on_scope_changed(*_):
            s = _scope()
            # Loading modes (and CDC) only mean something when rows move, so
            # they are hidden otherwise rather than left looking choosable.
            mode_box.setVisible(s == "data")
            if s != "data":
                rb_initial.setChecked(True)
            scope_note.setText({
                "data": "",
                "schema": "Creates every selected table empty, then its keys, indexes, "
                          "foreign keys, triggers and sequences. Load the data later.",
                "code": "Tick the code objects to convert below. Tables are not migrated — "
                        "the objects' tables should already exist on the target.",
            }[s])
            scope_note.setVisible(s != "data")
        scope_group.idToggled.connect(lambda _id, on: on and _on_scope_changed())
        _on_scope_changed()

        # ── Tuning ───────────────────────────────────────────────
        tune_box = QGroupBox("Tuning")
        tune_box.setStyleSheet(mode_box.styleSheet() +
                               "QSpinBox { background:#0d1018; border:1px solid #30363d;"
                               "  border-radius:4px; padding:2px 6px; color:#e6edf3;"
                               "  font-size:11px; }")
        tune_box.setCheckable(True)
        tune_box.setChecked(False)          # collapsed; defaults are sane
        # Really collapsed: an unchecked QGroupBox only greys its children,
        # which left a wall of disabled controls squeezing the object list.
        _tune_outer = QVBoxLayout(tune_box)
        _tune_outer.setContentsMargins(8, 4, 8, 4)
        tune_body = QWidget()
        tune_lay = QVBoxLayout(tune_body)
        tune_lay.setContentsMargins(0, 0, 0, 0)
        tune_lay.setSpacing(4)
        _tune_outer.addWidget(tune_body)
        tune_body.setVisible(False)
        tune_box.toggled.connect(tune_body.setVisible)
        tune_box.setTitle("Tuning  (tick to adjust workers, batch sizes, CDC polling)")

        auto_cb = QCheckBox(
            "Auto-size the initial load from each table's row count "
            "(workers and batch size)")
        auto_cb.setChecked(True)
        auto_cb.setToolTip(
            "The engine already scales workers and batch size by estimated "
            "table size. Untick only to pin them yourself.")
        tune_lay.addWidget(auto_cb)

        def _spin(label, lo, hi, val, tip):
            row = QHBoxLayout()
            lbl = QLabel(label)
            lbl.setStyleSheet("color:#8b949e; font-size:10px;")
            lbl.setMinimumWidth(190)
            sp = QSpinBox()
            sp.setRange(lo, hi)
            sp.setValue(val)
            sp.setToolTip(tip)
            sp.setFixedWidth(110)
            row.addWidget(lbl)
            row.addWidget(sp)
            row.addStretch()
            tune_lay.addLayout(row)
            return sp

        sp_workers = _spin("Load · parallel workers", 1, 256, 16,
                           "Each worker opens its own source and target "
                           "connection. Ignored while auto-sizing is on.")
        sp_lbatch = _spin("Load · batch size (rows)", 1000, 500_000, 50_000,
                          "Rows per read/COPY block. Ignored while "
                          "auto-sizing is on.")
        sp_poll = _spin("CDC · poll interval (s)", 1, 300, 5,
                        "How often LogMiner is asked for new redo.")
        sp_fetch = _spin("CDC · fetch batch (rows)", 100, 100_000, 1000,
                         "Maximum change rows pulled per poll.")
        sp_apply = _spin("CDC · apply batch (rows)", 100, 1_000_000, 10_000,
                         "Safety valve only: commits follow the source "
                         "transaction boundary, and a single transaction "
                         "larger than this is flushed early.")
        defer_cb = QCheckBox("CDC · defer constraint checks until commit")
        defer_cb.setChecked(True)
        defer_cb.setToolTip(
            "Lets rows arrive in an order that would transiently violate a "
            "foreign key, which is normal mid-transaction.")
        tune_lay.addWidget(defer_cb)

        def _sync_auto(on):
            sp_workers.setEnabled(not on)
            sp_lbatch.setEnabled(not on)
        auto_cb.toggled.connect(_sync_auto)
        _sync_auto(True)
        layout.addWidget(tune_box)

        # ── OK / Cancel ──────────────────────────────────────────
        ok_row = QHBoxLayout()
        ok_row.addStretch()
        ok_btn = QPushButton("Continue")
        ok_btn.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "  stop:0 #f97316, stop:1 #008fb3);"
            "  color:#080b11; font-weight:bold; border:none; border-radius:5px;"
            "  padding:7px 24px; font-size:12px; }"
            "QPushButton:hover { background:#f97316; }"
        )
        def _ticked(cat):
            p = category_items.get(cat)
            return [] if p is None else [p.child(j) for j in range(p.childCount())
                                         if p.child(j).checkState(0) == Qt.CheckState.Checked]

        def _confirm_and_accept():
            # Each scope needs something to work on, said before the run
            # rather than discovered as an empty one.
            if _scope() == "code":
                if not any(_ticked(c) for c in ("procedures", "functions", "packages", "triggers")):
                    QMessageBox.information(
                        dlg, "Nothing to convert",
                        "Tick at least one procedure, function, package or trigger "
                        "to convert to PL/pgSQL.")
                    return
                dlg.accept()                    # no tables are touched
                return
            if not _ticked("tables"):
                QMessageBox.information(
                    dlg, "No tables selected",
                    "Tick at least one table — or choose “PL/SQL code only” to "
                    "convert code objects without tables.")
                return
            # Dropping target tables is irreversible: name every one, with
            # its row estimate, and make "No" the default answer.
            doomed = [c for c in _existing_children()
                      if c.checkState(0) == Qt.CheckState.Checked
                      and c.checkState(5) == Qt.CheckState.Checked]
            if doomed:
                lines = []
                for c in doomed[:15]:
                    est = c.data(5, Qt.ItemDataRole.UserRole)
                    rows = "rows unknown" if est is None else f"~{est:,} rows"
                    lines.append(f"    {c.text(0)}  ({rows})")
                if len(doomed) > 15:
                    lines.append(f"    … and {len(doomed) - 15} more")
                box = QMessageBox(dlg)
                box.setIcon(QMessageBox.Icon.Warning)
                box.setWindowTitle("Drop and re-create on the target?")
                box.setText(
                    f"{len(doomed)} table(s) in {tgt_label} will be DROPPED and "
                    f"re-created from the source:\n\n" + "\n".join(lines) +
                    "\n\nTheir current data is deleted. DROP … CASCADE also removes "
                    "foreign keys and views on the target that depend on them.")
                box.setStandardButtons(QMessageBox.StandardButton.Yes
                                       | QMessageBox.StandardButton.No)
                box.setDefaultButton(QMessageBox.StandardButton.No)
                box.button(QMessageBox.StandardButton.Yes).setText("Drop and re-create")
                if box.exec() != QMessageBox.StandardButton.Yes:
                    return
            dlg.accept()

        ok_btn.clicked.connect(_confirm_and_accept)
        ok_row.addWidget(ok_btn)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet("color:#8b949e;")
        cancel_btn.clicked.connect(dlg.reject)
        ok_row.addWidget(cancel_btn)
        layout.addLayout(ok_row)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None

        # ── 3. Collect checked items ─────────────────────────────
        result = {"tables": [], "cdc_tables": [], "extra_objects": {
            "views": [], "procedures": [], "functions": [],
            "packages": [], "sequences": [], "synonyms": [], "triggers": [],
        }}

        for cat, parent in category_items.items():
            for j in range(parent.childCount()):
                child = parent.child(j)
                if child.checkState(0) == Qt.CheckState.Checked:
                    data = child.data(0, Qt.ItemDataRole.UserRole)
                    if data:
                        obj_cat, obj_name = data
                        if obj_cat == "tables":
                            result["tables"].append(obj_name)
                            if child.checkState(3) == Qt.CheckState.Checked:
                                result["cdc_tables"].append(obj_name)
                        elif obj_cat in result["extra_objects"]:
                            result["extra_objects"][obj_cat].append(obj_name)

        result["scope"] = _scope()
        result["verify_content"] = result["scope"] == "data" and chk_verify.isChecked()
        result["ai_repair"] = chk_ai_repair.isChecked()
        result["native_division"] = chk_native_div.isChecked()
        if result["scope"] == "code":
            # Code only: no table is created, loaded or captured.
            result["tables"], result["cdc_tables"] = [], []
        mode = {0: "initial", 1: "initial+cdc", 2: "cdc"}[mode_group.checkedId()]
        if result["scope"] != "data":
            mode = "initial"                     # nothing streams without rows
            result["cdc_tables"] = []
        # Reconcile the radio with the ticks rather than letting them disagree:
        # a CDC mode with nothing ticked would start a stream over an empty
        # table set, and that failure is silent.
        if mode in ("initial+cdc", "cdc") and not result["cdc_tables"]:
            result["cdc_tables"] = [
                t for t in result["tables"]
                if not self._table_lacks_pk(t, table_meta)
            ]
            if not result["cdc_tables"]:
                mode = "initial"
        result["mode"] = mode
        result["full_load_tables"] = [
            t for t in result["tables"] if t not in set(result["cdc_tables"])
        ]
        # Which selected tables cannot be captured, and why. Dropping them is
        # right — without a row key an UPDATE or DELETE has nothing to match
        # on — but dropping them quietly is how a table comes to be believed
        # replicated while its inserts never arrive. The caller logs this.
        result["cdc_excluded"] = [
            (t, "no primary key or unique constraint")
            for t in result["tables"]
            if self._table_lacks_pk(t, table_meta)
        ]
        # Target names (as the target stores them) to drop and re-create —
        # already confirmed by the user in _confirm_and_accept.
        from core.target_inventory import target_name
        result["recreate_tables"] = [] if result["scope"] == "code" else [
            target_name(c.text(0), tgt_db_type) for c in _existing_children()
            if c.checkState(0) == Qt.CheckState.Checked
            and c.checkState(5) == Qt.CheckState.Checked
        ]
        result["tuning"] = {
            "auto_size_load": auto_cb.isChecked(),
            "load_workers": sp_workers.value(),
            "load_batch_rows": sp_lbatch.value(),
            "cdc_poll_seconds": sp_poll.value(),
            "cdc_fetch_rows": sp_fetch.value(),
            "cdc_apply_rows": sp_apply.value(),
            "cdc_defer_constraints": defer_cb.isChecked(),
        }
        return result

    def _show_mig_stream_dialog(
        self, src_type: str, src_schema: str, tgt_type: str, tgt_schema: str
    ):
        """
        Show the Migration Stream dialog.
        Returns (project_name, base_dir) or None if cancelled.
        """
        from PyQt6.QtWidgets import (
            QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
            QPushButton, QFileDialog, QDialogButtonBox,
        )
        from pathlib import Path
        import os

        dlg = QDialog(self)
        dlg.setWindowTitle("Migration Stream")
        dlg.setMinimumWidth(520)
        dlg.setStyleSheet(
            "QDialog { background:#0d1117; }"
            "QLabel { color:#c9d1d9; font-size:11px; }"
            "QLineEdit { background:#0d1018; border:1px solid #30363d; "
            "  border-radius:5px; padding:6px 10px; color:#e6edf3; font-size:11px; }"
            "QLineEdit:focus { border-color:#f97316; }"
            "QPushButton { background:#161b22; border:1px solid #30363d; "
            "  border-radius:5px; padding:6px 14px; color:#c9d1d9; font-size:11px; }"
            "QPushButton:hover { background:#1f2937; border-color:#f97316; color:#f97316; }"
        )
        layout = QVBoxLayout(dlg)
        layout.setSpacing(12)
        layout.setContentsMargins(20, 20, 20, 16)

        # ── Header ─────────────────────────────────────────────
        hdr = QLabel("Define Migration Stream (mig-stream)")
        hdr.setStyleSheet(
            "color:#f97316; font-size:14px; font-weight:bold; "
            "padding-bottom:4px; border-bottom:1px solid #21262d;"
        )
        layout.addWidget(hdr)

        sub = QLabel(
            f"{src_type.upper()} ({src_schema})  →  "
            f"{tgt_type.upper()} ({tgt_schema})"
        )
        sub.setStyleSheet("color:#8b949e; font-size:10px; margin-bottom:4px;")
        layout.addWidget(sub)

        # ── Project Name ───────────────────────────────────────
        layout.addWidget(QLabel("Project Name (mig-stream)"))
        default_name = f"{src_schema}-to-{tgt_schema}-migration"
        name_edit = QLineEdit(default_name)
        name_edit.setPlaceholderText("e.g. school-db-migration")
        name_edit.selectAll()
        layout.addWidget(name_edit)

        # ── Directory ──────────────────────────────────────────
        layout.addWidget(QLabel("Project Directory"))
        dir_row = QHBoxLayout()
        default_dir = str(Path(os.getcwd()) / "projects")
        dir_edit = QLineEdit(default_dir)
        dir_edit.setPlaceholderText("Directory where project folder will be created")
        dir_row.addWidget(dir_edit, 1)

        browse_btn = QPushButton("Browse…")
        browse_btn.setFixedWidth(80)

        def _browse():
            chosen = QFileDialog.getExistingDirectory(
                dlg, "Select Project Directory", dir_edit.text()
            )
            if chosen:
                dir_edit.setText(chosen)
        browse_btn.clicked.connect(_browse)
        dir_row.addWidget(browse_btn)
        layout.addLayout(dir_row)

        # ── Preview ────────────────────────────────────────────
        preview = QLabel()
        preview.setStyleSheet(
            "color:#8b949e; font-size:9px; padding:6px 8px; "
            "background:#161b22; border:1px solid #21262d; border-radius:4px;"
        )
        preview.setWordWrap(True)
        layout.addWidget(preview)

        def _update_preview():
            pname = name_edit.text().strip() or default_name
            safe = "".join(
                c if c.isalnum() or c in "-_ " else "_" for c in pname
            ).strip().replace(" ", "_")
            base = dir_edit.text().strip() or default_dir
            full = str(Path(base) / f"{safe}_<timestamp>")
            preview.setText(f"Will create:  {full}/")
        name_edit.textChanged.connect(lambda: _update_preview())
        dir_edit.textChanged.connect(lambda: _update_preview())
        _update_preview()

        # ── Embed related tables (document targets only) ───────
        # For a MongoDB (document) target, offer to fold 1:N child tables into
        # their parent as nested arrays after the flat load. Auto-detected from
        # the source's foreign keys; junction/M:N and referenced tables stay
        # standalone. Off by default — it reshapes the output.
        from connectors import is_document_target
        embed_chk = None
        if is_document_target(tgt_type):
            from PyQt6.QtWidgets import QCheckBox
            embed_chk = QCheckBox("Embed related tables (1:N) into parent documents")
            embed_chk.setChecked(False)
            embed_chk.setStyleSheet(
                "QCheckBox { color:#c9d1d9; font-size:10px; margin-top:6px; }"
                "QCheckBox::indicator { width:14px; height:14px; }"
            )
            embed_chk.setToolTip(
                "After each table loads as its own collection, fold leaf child "
                "tables into their parent document as nested arrays (auto-detected "
                "from foreign keys). Junction/M:N tables and tables referenced by "
                "others stay as standalone collections."
            )
            layout.addWidget(embed_chk)

        # ── Buttons ────────────────────────────────────────────
        btn_box = QDialogButtonBox()
        start_btn = QPushButton("Start Migration")
        start_btn.setStyleSheet(
            "QPushButton { background: qlineargradient(x1:0,y1:0,x2:1,y2:0,"
            "  stop:0 #f97316, stop:1 #008fb3);"
            "  color:#080b11; font-weight:bold; font-size:12px;"
            "  border:none; border-radius:6px; padding:8px 24px; }"
            "QPushButton:hover { background:#f97316; }"
        )
        cancel_btn = QPushButton("Cancel")
        cancel_btn.setStyleSheet("color:#8b949e;")
        btn_box.addButton(start_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        btn_box.addButton(cancel_btn, QDialogButtonBox.ButtonRole.RejectRole)
        btn_box.accepted.connect(dlg.accept)
        btn_box.rejected.connect(dlg.reject)
        layout.addWidget(btn_box)

        # Focus the name field
        name_edit.setFocus()

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None

        return (
            name_edit.text().strip() or default_name,
            dir_edit.text().strip() or default_dir,
            bool(embed_chk.isChecked()) if embed_chk is not None else False,
        )

    @_safe_handler
    def _on_flash_clicked(self, *args):
        """
        Start the Flash Migration engine for the first connected edge on the canvas.
        args may be (source_node, target_node) from canvas.migration_requested signal,
        or empty when called from the top-bar button.
        """
        from .nodes import DBNode, TransformNode

        # Determine source/target nodes, walking through TransformNodes
        transform_rules = {}  # {sql_filter: "...", renames: {...}, ...}

        if len(args) >= 2 and args[0] is not None and args[1] is not None:
            src_node, tgt_node = args[0], args[1]
        else:
            # Walk all edges to find the real DBNode source and target,
            # collecting any TransformNode rules along the way.
            edges = getattr(self.canvas, '_edges', [])
            if not edges:
                QMessageBox.warning(
                    self, "No Pipeline",
                    "No migration pipeline found.\n\n"
                    "Drag a source DB node and a target DB node onto the canvas, "
                    "then connect them with an edge.",
                )
                return

            # Collect all DBNodes and TransformNodes from edges
            src_node = None
            tgt_node = None
            for edge in edges:
                if isinstance(edge.source, DBNode) and src_node is None:
                    src_node = edge.source
                if isinstance(edge.target, DBNode):
                    tgt_node = edge.target
                # Pick up transform rules from any TransformNode
                if isinstance(edge.source, TransformNode):
                    _tfm = edge.source
                    if hasattr(_tfm, 'rules') and isinstance(_tfm.rules, dict):
                        transform_rules.update(_tfm.rules)
                    elif hasattr(_tfm, 'transforms') and isinstance(_tfm.transforms, list):
                        # transforms is a list of rule strings like "product_id >= 350"
                        for rule in _tfm.transforms:
                            rule = rule.strip()
                            if rule and rule.lower() not in ("filter rows", "rename cols", "cast types"):
                                transform_rules.setdefault("sql_filter", "")
                                if transform_rules["sql_filter"]:
                                    transform_rules["sql_filter"] += " AND " + rule
                                else:
                                    transform_rules["sql_filter"] = rule
                if isinstance(edge.target, TransformNode):
                    _tfm = edge.target
                    if hasattr(_tfm, 'rules') and isinstance(_tfm.rules, dict):
                        transform_rules.update(_tfm.rules)
                    elif hasattr(_tfm, 'transforms') and isinstance(_tfm.transforms, list):
                        for rule in _tfm.transforms:
                            rule = rule.strip()
                            if rule and rule.lower() not in ("filter rows", "rename cols", "cast types"):
                                transform_rules.setdefault("sql_filter", "")
                                if transform_rules["sql_filter"]:
                                    transform_rules["sql_filter"] += " AND " + rule
                                else:
                                    transform_rules["sql_filter"] = rule

            if src_node is None or tgt_node is None:
                # Fallback: just use first edge's endpoints
                src_node = src_node or edges[0].source
                tgt_node = tgt_node or edges[-1].target

            # If we still ended up with a TransformNode, bail out
            if not isinstance(src_node, DBNode) or not isinstance(tgt_node, DBNode):
                QMessageBox.warning(
                    self, "Invalid Pipeline",
                    "Could not find source and target database nodes.\n\n"
                    "Make sure you have a Source DB → Target DB pipeline "
                    "(optionally with a Transform node in between).",
                )
                return

        # Store transform rules for later use by the engine
        self._transform_rules = transform_rules

        # Validate source config
        src_cfg = src_node.config
        if not src_cfg.get("host") or not src_cfg.get("database"):
            QMessageBox.warning(
                self, "Source Not Configured",
                f"Please configure the source connection ({src_node.conn_name}) "
                "before running a migration.\n\nClick the source node and fill in "
                "Host, Port, Database, Username, Password, and Schema.",
            )
            return

        # Validate target config
        tgt_cfg = tgt_node.config
        if not tgt_cfg.get("host") or not tgt_cfg.get("database"):
            QMessageBox.warning(
                self, "Target Not Configured",
                f"Please configure the target connection ({tgt_node.conn_name}) "
                "before running a migration.\n\nClick the target node and fill in "
                "Host, Port, Database, Username, Password, and Schema.",
            )
            return

        src_schema = src_cfg.get("schema") or "public"
        tgt_schema = tgt_cfg.get("schema") or "public"

        # ══════════════════════════════════════════════════════════
        # Schema Object Picker — list ALL objects in the source
        # schema and let the user choose what to migrate.
        # Dependent objects (sequences, indexes, triggers) are
        # auto-included when their parent table is selected.
        # ══════════════════════════════════════════════════════════
        pick_result = self._show_object_picker(
            src_node, src_schema, tgt_node.db_type,
            tgt_node=tgt_node, tgt_schema=tgt_schema,
        )
        if pick_result is None:
            return   # user cancelled

        src_tables = pick_result["tables"]
        extra_objects = pick_result.get("extra_objects", {})
        # extra_objects = {"procedures": [...], "functions": [...],
        #                  "packages": [...], "views": [...], "sequences": [...]}

        # What to migrate. "code" needs no table at all: it converts the
        # selected PL/SQL objects only (the picker already required one).
        self._migration_scope = pick_result.get("scope", "data")
        if not src_tables and self._migration_scope != "code":
            QMessageBox.warning(
                self, "No Tables Selected",
                "Please select at least one table to migrate — or choose "
                "“PL/SQL code only” to convert procedures, functions, packages "
                "and triggers without tables.",
            )
            return

        # Store extra objects on the worker later
        self._extra_migration_objects = extra_objects

        # What the picker decided about capture and tuning. Kept alongside
        # the table list rather than folded into it, so the CDC phase starts
        # from the same answer the user gave on the object page instead of a
        # list retyped somewhere else.
        self._migration_mode = pick_result.get("mode", "initial")
        self._cdc_tables = pick_result.get("cdc_tables", [])
        self._migration_tuning = pick_result.get("tuning", {})
        if self._cdc_tables:
            logger.info(
                f"Picker: mode={self._migration_mode}, "
                f"{len(self._cdc_tables)} table(s) marked for CDC, "
                f"{len(pick_result.get('full_load_tables', []))} full load only"
            )
        # Say which selected tables cannot be captured. They are loaded in
        # full and then stop receiving changes, and the only way to notice
        # used to be counting rows days later and wondering.
        _excluded = pick_result.get("cdc_excluded") or []
        if _excluded and self._migration_mode in ("initial+cdc", "cdc"):
            _names = ", ".join(f"{t} ({why})" for t, why in _excluded)
            logger.warning(
                f"Not captured by CDC — {len(_excluded)} table(s): {_names}. "
                f"These are loaded in full and will not receive later "
                f"changes. Add a primary key or unique constraint to capture "
                f"them."
            )
            QMessageBox.warning(
                self,
                "Some tables cannot be captured",
                f"{len(_excluded)} selected table(s) have no primary key or "
                f"unique constraint, so CDC cannot address their rows for "
                f"UPDATE or DELETE:\n\n    "
                + "\n    ".join(t for t, _ in _excluded)
                + "\n\nThey will be loaded in full and then stop receiving "
                  "changes. Add a key to capture them.",
            )

        # Build target table list — PostgreSQL folds unquoted identifiers to lowercase.
        if tgt_node.db_type.lower() == "postgres":
            tgt_schema = tgt_schema.lower()
            tgt_tables = [t.lower() for t in src_tables]
        else:
            tgt_tables = list(src_tables)

        # Map db_type string to connector class via the central registry, so
        # EVERY supported engine resolves correctly. The old oracle-or-postgres
        # if/else silently routed mongodb/mysql/mssql targets to the Postgres
        # connector, which then dialed port 27017 and died with "server closed
        # the connection unexpectedly".
        from connectors import get_connector
        src_connector_cls = get_connector(src_node.db_type)
        tgt_connector_cls = get_connector(tgt_node.db_type)

        _DEFAULT_PORTS = {
            "oracle": 1521, "postgres": 5432, "mysql": 3306,
            "mssql": 1433, "sybase": 5000, "mongodb": 27017,
        }
        def _default_port(db_type):
            return _DEFAULT_PORTS.get((db_type or "").lower(), 5432)

        def _safe_port(cfg, default):
            try:
                return int(cfg.get("port") or default)
            except (ValueError, TypeError):
                return default

        from core.engine import MigrationConfig
        # Base config — source_table/target_table are placeholders;
        # MigrationWorker replaces them correctly per-table.
        base_config = MigrationConfig(
            source_connector_cls=src_connector_cls,
            source_config={
                "host":     src_cfg.get("host", ""),
                "port":     _safe_port(src_cfg, 1521 if src_node.db_type == "oracle" else 5432),
                "database": src_cfg.get("database", ""),
                "username": src_cfg.get("username", ""),
                "password": src_cfg.get("password", ""),
                "schema":   src_schema,
            },
            source_schema=src_schema,
            source_table=src_tables[0] if src_tables else "",   # placeholder — worker replaces per table
            target_connector_cls=tgt_connector_cls,
            target_config={
                "host":     tgt_cfg.get("host", ""),
                "port":     _safe_port(tgt_cfg, _default_port(tgt_node.db_type)),
                "database": tgt_cfg.get("database", ""),
                "username": tgt_cfg.get("username", ""),
                "password": tgt_cfg.get("password", ""),
                "schema":   tgt_schema,
            },
            target_schema=tgt_schema,
            target_table=tgt_tables[0] if tgt_tables else "",   # placeholder — worker replaces per table
            source_db_type=src_node.db_type,
            target_db_type=tgt_node.db_type,
            enable_validation=False,
            drop_target_if_exists=False,
            where_clause=self._transform_rules.get("sql_filter", ""),
            num_workers=self._perf_spins.get("pipe_workers", QSpinBox()).value() or 64,
            batch_size=self._perf_spins.get("batch_size", QSpinBox()).value() or 10_000,
        )

        # ── Type Mapping Dialog ───────────────────────────────────────
        # Only shown for tables that do NOT yet exist on the target side.
        # Already-existing tables keep their schema untouched.
        try:
            from ui.type_map_dialog import TypeMappingDialog
            from core.type_mapper import TypeMapper
            from connectors.base import ConnectionConfig

            # Build source connector — to fetch column metadata
            _src_inst = src_connector_cls(ConnectionConfig(**{
                "host":     src_cfg.get("host", ""),
                "port":     _safe_port(src_cfg, 1521 if src_node.db_type == "oracle" else 5432),
                "database": src_cfg.get("database", ""),
                "username": src_cfg.get("username", ""),
                "password": src_cfg.get("password", ""),
            }))

            # Build target connector — to check which tables already exist
            _tgt_inst = tgt_connector_cls(ConnectionConfig(**{
                "host":     tgt_cfg.get("host", ""),
                "port":     _safe_port(tgt_cfg, _default_port(tgt_node.db_type)),
                "database": tgt_cfg.get("database", ""),
                "username": tgt_cfg.get("username", ""),
                "password": tgt_cfg.get("password", ""),
            }))

            _src_inst.connect()
            _tgt_inst.connect()

            # Collect columns for NEW tables only (those missing on target)
            _new_table_cols: dict = {}
            for _src_tbl, _tgt_tbl in zip(src_tables, tgt_tables):
                if hasattr(_tgt_inst, "table_exists"):
                    _exists = _tgt_inst.table_exists(tgt_schema, _tgt_tbl)
                else:
                    _tgt_db = tgt_node.db_type.lower()
                    if _tgt_db == "oracle":
                        _row = _tgt_inst.fetchone(
                            "SELECT 1 FROM all_tables "
                            "WHERE owner=:1 AND table_name=:2",
                            (tgt_schema.upper(), _tgt_tbl.upper()),
                        )
                    else:
                        _row = _tgt_inst.fetchone(
                            "SELECT 1 FROM information_schema.tables "
                            "WHERE table_schema=%s AND table_name=%s",
                            (tgt_schema, _tgt_tbl),
                        )
                    _exists = _row is not None

                # A table being dropped and re-created is new for mapping
                # purposes: its target columns come from the source again.
                if not _exists or _tgt_tbl.lower() in {
                        t.lower() for t in pick_result.get("recreate_tables") or []}:
                    _tm = _src_inst.get_table_meta(src_schema, _src_tbl)
                    _new_table_cols[_tgt_tbl] = _tm.columns

            _src_inst.disconnect()
            _tgt_inst.disconnect()

            if _new_table_cols:
                # At least one new table — let the user review/override types
                _mapper = TypeMapper(src_node.db_type, tgt_node.db_type)
                dlg = TypeMappingDialog(
                    self,
                    src_node.db_type,
                    tgt_node.db_type,
                    _new_table_cols,   # {tgt_table_name: [ColumnMeta, ...]}
                    _mapper,
                )
                if not dlg.exec():
                    return   # user cancelled
                # {tgt_table_name: {col_name: "TARGET_TYPE"}} — stored for DDL wiring
                _type_overrides = dlg.get_overrides()
            # All tables already exist → skip dialog, migration proceeds as-is

        except Exception as _tmd_err:
            self._log("WARN", f"Type mapping dialog skipped: {_tmd_err}")

        # ══════════════════════════════════════════════════════════
        # Migration Stream (mig-stream) dialog — user defines the
        # project name and output directory BEFORE migration starts.
        # ══════════════════════════════════════════════════════════
        from core.project_manager import ProjectManager

        mig_stream_result = self._show_mig_stream_dialog(
            src_node.db_type, src_schema, tgt_node.db_type, tgt_schema
        )
        if mig_stream_result is None:
            return   # user cancelled
        project_name, base_dir, embed_related = mig_stream_result

        # Stop any running worker
        if self._worker and self._worker.isRunning():
            self._worker.terminate()
            self._worker.wait()
            # terminate() skips finished signal — mark the previous project
            # ABORTED so it doesn't sit in CREATED state forever.
            if hasattr(self, "_project") and self._project is not None:
                try:
                    self._project.update_status("ABORTED")
                except Exception:
                    pass

        # Persist config for single-table retry
        self._last_base_config  = base_config
        self._last_native_division = bool(pick_result.get("native_division", False))
        self._last_src_tables   = list(src_tables)
        self._last_tgt_tables   = list(tgt_tables)

        self._worker = MigrationWorker(base_config, src_tables, tgt_tables,
                                       embed_related=embed_related,
                                       recreate_tables=pick_result.get("recreate_tables"),
                                       scope=self._migration_scope,
                                       verify_content=pick_result.get("verify_content", False),
                                       ai_repair=pick_result.get("ai_repair", False),
                                       native_division=pick_result.get("native_division", False))
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.log_line.connect(self._on_log_line)
        self._worker.state_changed.connect(self._update_pipe_state)
        self._worker.table_progress.connect(self._on_table_progress)

        # Create project folder at user-chosen location
        self._project = ProjectManager.create(
            source_db_type = src_node.db_type,
            source_host    = src_cfg.get("host", ""),
            source_schema  = src_schema,
            target_db_type = tgt_node.db_type,
            target_host    = tgt_cfg.get("host", ""),
            target_schema  = tgt_schema,
            project_name   = project_name,
            base_dir       = base_dir,
        )
        # Pass the project manager and extra selected objects to the worker
        self._worker._project_manager = self._project
        self._worker._extra_objects = getattr(self, '_extra_migration_objects', {})

        self._worker.start()
        # HUD table counters — reset at every new migration run
        self._hud_tables_done  = 0
        self._hud_tables_total = len(src_tables)
        # Auto-notify Digital HUD if open
        self._hud_start("MIGRATION")
        self._hud_log(f"▶ Migration started — {len(src_tables)} table(s)", "ok")
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                h._node_src.set_value(src_tables[0].split(".")[-1][:10] if src_tables else "--")
                h._node_tgt.set_value(tgt_tables[0].split(".")[-1][:10] if tgt_tables else "--")
                h.update_tables(0, len(src_tables))
        except Exception:
            pass

        # Log what was selected
        extras = self._worker._extra_objects
        extra_summary = ", ".join(
            f"{len(v)} {k}" for k, v in extras.items() if v
        ) or "none"
        self._log_view.append(
            f"[PROJECT]  Stream: {project_name}\n"
            f"[PROJECT]  Folder: {self._project.dir}\n"
            f"[PROJECT]  Tables: {len(src_tables)} selected\n"
            f"[PROJECT]  Extra objects: {extra_summary}"
        )

        # Show the per-table migration panel (separate window) and bring it up
        # — not for a code-only run, which has no tables to show.
        if tgt_tables:
            self._mig_panel.show_panel(tgt_tables)
            self._mig_panel.raise_()
            self._mig_panel.activateWindow()

        # Update UI state
        if not tgt_tables:
            tbl_summary = "PL/SQL code objects"
        else:
            tbl_summary = tgt_tables[0] if len(tgt_tables) == 1 else f"{len(tgt_tables)} tables"
        self._step_label.setText("Step 1/6: Schema introspection")
        self._prog_label.setText(f"Starting migration of {tbl_summary}...")
        self._prog_bar.setValue(0)
        self._status_label.setText(f"Migrating {tbl_summary}…")
        self.canvas.set_edge_active(True)

        # Locate the specific edge between src and tgt so its badge can be updated
        self._mig_edge = None
        for _e in self.canvas.edges():
            if _e.source is src_node and _e.target is tgt_node:
                self._mig_edge = _e
                break

        self._update_pipe_state("running")
        self._log_view.append(
            f"\n[Flash Migration] {src_node.conn_name}.{src_schema} "
            f"→ {tgt_node.conn_name}.{tgt_schema}  "
            f"tables: {', '.join(tgt_tables)}"
        )

    @pyqtSlot(str, int, int, float, float, str, str)
    def _on_table_progress(
        self,
        table_name:  str,
        rows_done:   int,
        rows_total:  int,
        speed_rps:   float,
        elapsed_sec: float,
        status:      str,
        error_msg:   str,
    ) -> None:
        """Route per-table update to the MigrationPanel strip and edge badge."""
        self._mig_panel.update_table(
            table_name, rows_done, rows_total, speed_rps, elapsed_sec, status, error_msg
        )
        # ── Live HUD updates ─────────────────────────────────────────────────
        if status == "DONE":
            self._hud_tables_done = getattr(self, '_hud_tables_done', 0) + 1
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                t_done  = getattr(self, '_hud_tables_done',  0)
                t_total = getattr(self, '_hud_tables_total', 0)
                h.update_tables(t_done, t_total)
                short = table_name.split(".")[-1][:12]
                if status == "RUNNING":
                    h._node_src.set_value(short)
                    h._node_src.set_active(True)
                    h._node_load.set_active(True)
                elif status in ("DONE", "FAILED"):
                    h._node_src.set_value(short)
                    h._node_src.set_active(False)
                if status == "FAILED" and error_msg:
                    self._hud_error(f"{short}: {error_msg[:60]}")
        except Exception:
            pass
        # ── Status bar error detail ───────────────────────────────────────────
        # Show full error detail in the window status bar when a table fails
        if status == "FAILED" and error_msg:
            self.statusBar().setStyleSheet(
                "QStatusBar { background:#1a0a0d; color:#e05c6a; font-size:11px; padding:2px 8px; }"
            )
            self.statusBar().showMessage(
                f"✕  FAILED [{table_name}]  —  {error_msg}", 0   # 0 = stays until cleared
            )
        elif status == "DONE":
            # Restore normal status bar style when something succeeds
            self.statusBar().setStyleSheet("")
        # Update the floating badge on the active pipeline edge
        edge = getattr(self, "_mig_edge", None)
        if edge is not None:
            if status == "RUNNING":
                edge.set_migration_status(
                    table_name, rows_done, rows_total, speed_rps, elapsed_sec
                )
            else:
                # Table finished (DONE / FAILED / QUEUED) — hide the badge
                edge.clear_migration_status()

    def _on_log_line(self, line: str) -> None:
        """Receive a log line from MigrationWorker, display it, and persist to
        the project log and the tool log (~/.dbmigratepro/logs). The tool log
        is where people look first; per-object reasons used to reach only
        the project folder, so a failed run's log showed nothing at all."""
        self._log_view.append(line)
        if line.strip():
            logger.opt(depth=0).info(f"[run] {line}")
        if hasattr(self, '_project') and self._project is not None:
            try:
                self._project.append_log("04_data_migration/migration.log", line)
            except Exception:
                pass

    def _on_progress(self, rows_done: int, rows_total: int, speed: float, current_step: str = ""):
        if rows_total > 0:
            pct = int(rows_done / rows_total * 100)
            self._prog_bar.setValue(pct)
        self._prog_label.setText(f"{rows_done:,} / {rows_total:,} rows")
        self._speed_label.setText(f"{speed:,.0f} rows/s")
        if current_step:
            self._step_label.setText(current_step)
        # ── Feed the Digital HUD ─────────────────────────────────────────────
        t_done  = getattr(self, '_hud_tables_done',  0)
        t_total = getattr(self, '_hud_tables_total', 0)
        self._hud_throughput(speed,
                             tables_done=t_done,
                             tables_total=t_total,
                             events=rows_done)
        if current_step:
            self._hud_log(f"⚙ {current_step}", "info")
        # Update GlowNode values: Extract = speed, Transform = %, Load = rows
        try:
            h = getattr(self, '_hud', None)
            if h and h.isVisible():
                spd_str = (f"{speed/1_000:.1f}K/s" if speed >= 1_000
                           else f"{speed:.0f}/s")
                rows_str = (f"{rows_done/1_000_000:.1f}M" if rows_done >= 1_000_000
                            else f"{rows_done/1_000:.1f}K" if rows_done >= 1_000
                            else str(rows_done))
                pct_str = (f"{rows_done/rows_total*100:.0f}%"
                           if rows_total > 0 else "--")
                h._node_extr.set_value(spd_str)
                h._node_tfm.set_value(pct_str)
                h._node_load.set_value(rows_str)
        except Exception:
            pass

    def _auto_open_hud_on_error(self):
        """Auto-open the Digital HUD if not already visible (called on errors)."""
        try:
            h = getattr(self, '_hud', None)
            if not h or not h.isVisible():
                self._open_monitoring_panel()
        except Exception:
            pass

    def _show_code_results(self, results: list) -> None:
        """Per-object outcome of a code migration: what was applied, what
        needs a person, what PostgreSQL rejected and why — with a button to
        the folder holding the converted code (failed objects included, with
        the error at the top of each file)."""
        from PyQt6.QtWidgets import (QDialog, QHBoxLayout, QHeaderView, QLabel,
                                     QPushButton, QTableWidget, QTableWidgetItem,
                                     QVBoxLayout)
        dlg = QDialog(self)
        dlg.setWindowTitle("Code migration results")
        dlg.resize(980, 420)
        lay = QVBoxLayout(dlg)
        n_ok = sum(r[2] == "applied" for r in results)
        n_rev = sum(r[2] == "needs review" for r in results)
        n_bad = sum(r[2] == "failed" for r in results)
        head = QLabel(f"<b>{n_ok}</b> applied &nbsp;·&nbsp; <b>{n_rev}</b> need review "
                      f"&nbsp;·&nbsp; <b>{n_bad}</b> rejected by PostgreSQL")
        head.setStyleSheet("font-size:13px; padding:4px 0;")
        lay.addWidget(head)
        tbl = QTableWidget(len(results), 4)
        tbl.setHorizontalHeaderLabels(["Object", "Type", "Result", "Reason"])
        colours = {"applied": "#2dd4a7", "needs review": "#ffb547", "failed": "#ff5570"}
        for i, (obj, kind, status, reason) in enumerate(results):
            for j, val in enumerate((obj, kind, status, reason or "—")):
                it = QTableWidgetItem(val)
                if j == 2:
                    it.setForeground(QColor(colours.get(status, "#c2cadb")))
                if j == 3:
                    it.setToolTip(val)
                tbl.setItem(i, j, it)
        tbl.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        tbl.resizeColumnsToContents()
        tbl.verticalHeader().setVisible(False)
        lay.addWidget(tbl, 1)
        note = QLabel("Converted code for every object — including the rejected ones, with "
                      "PostgreSQL's error at the top — is saved in the project folder "
                      "(03_code_objects/converted) for review and correction.")
        note.setWordWrap(True)
        note.setStyleSheet("color:#8b949e; font-size:11px;")
        lay.addWidget(note)
        row = QHBoxLayout()
        row.addStretch()
        proj = getattr(self, "_project", None)
        if proj is not None and getattr(proj, "dir", None):
            open_btn = QPushButton("Open converted code folder")

            def _open():
                import os
                from pathlib import Path
                d = Path(proj.dir) / "03_code_objects" / "converted"
                os.startfile(str(d if d.exists() else Path(proj.dir)))
            open_btn.clicked.connect(_open)
            row.addWidget(open_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dlg.accept)
        row.addWidget(close_btn)
        lay.addLayout(row)
        dlg.exec()

    def _on_finished(self, message: str):
        self._status_label.setText(message)
        self._prog_label.setText(message)
        # The step label kept "Step 1/6: Schema introspection" after a run
        # had ended — a finished run looked stuck at its first step.
        self._step_label.setText("Finished — see results" if "error" in message.lower()
                                 or "fail" in message.lower() else "Finished")
        self.canvas.set_edge_active(False)
        self._log_view.append(f"\n{message}")
        self._update_pipe_state("idle")
        # Notify HUD
        self._hud_stop()
        self._hud_log(f"✔ {message}", "ok" if "FAIL" not in message.upper() else "error")
        # Finalise the migration panel (mark all running → done, show summary)
        self._mig_panel.finish_panel(message)
        # Clear the floating badge on the active edge and release the reference
        edge = getattr(self, "_mig_edge", None)
        if edge is not None:
            edge.clear_migration_status()
        self._mig_edge = None
        # If migration completed with failures the status bar already shows the last error.
        # If it completed cleanly, reset status bar to normal style.
        if "FAILED" not in message.upper() and "ERROR" not in message.upper():
            self.statusBar().setStyleSheet("")
            self.statusBar().showMessage(message, 8000)

        # Code objects: one line per object with PostgreSQL's reason, instead
        # of a count in the status bar and the reasons in a file elsewhere.
        _results = getattr(getattr(self, "_worker", None), "_code_results", None)
        if _results and (getattr(self, "_migration_scope", "data") == "code"
                         or any(r[2] != "applied" for r in _results)):
            QTimer.singleShot(0, lambda r=list(_results): self._show_code_results(r))

        # Update project status
        if hasattr(self, '_project') and self._project is not None:
            try:
                import re as _re
                _elapsed = 0.0
                _m = _re.search(r'(\d+(?:\.\d+)?)s\b', message)
                if _m:
                    _elapsed = float(_m.group(1))
                final_status = "FAILED" if "fail" in message.lower() else "DONE"
                self._project.update_status(final_status, elapsed_sec=_elapsed)
                self._project.mark_phase_done("data_migration")
            except Exception:
                pass

        # If the migration was started with "Initial + CDC" from the Object Browser,
        # auto-start CDC replication now that the initial load is done.
        pending_mode = getattr(self, "_pending_cdc_mode", "initial")
        self._pending_cdc_mode = "initial"   # reset
        if pending_mode == "initial+cdc":
            # Re-resolve source/target nodes from the canvas
            src_node = tgt_node = None
            for edge in self.canvas.edges():
                if hasattr(edge, "source") and hasattr(edge, "target"):
                    src_node = edge.source
                    tgt_node = edge.target
                    break
            if src_node and tgt_node:
                tables = list(src_node.selected_tables)
                if tables:
                    self._log("OK",
                        "Initial load done — switching to CDC replication automatically."
                    )
                    self._start_cdc_worker(src_node, tgt_node, tables)

    # ── Retry single failed table ─────────────────────────────────────────────

    @pyqtSlot(str)
    def _on_retry_table(self, table_name: str) -> None:
        """
        Re-run the migration for a single failed table.

        Called when the user clicks "↺ Retry Table" in the error dialog.
        Uses the config stored in _last_base_config / _last_src/tgt_tables.
        Blocked while another migration is already running.
        """
        from PyQt6.QtWidgets import QMessageBox

        # Guard: must have a previous config
        base_cfg   = getattr(self, '_last_base_config',  None)
        src_tables = getattr(self, '_last_src_tables',   [])
        tgt_tables = getattr(self, '_last_tgt_tables',   [])
        if not base_cfg or not src_tables:
            QMessageBox.warning(self, "Retry",
                "No migration config found. Please start a fresh migration.")
            return

        # Guard: worker must not still be running
        worker = getattr(self, '_worker', None)
        if worker and worker.isRunning():
            QMessageBox.warning(self, "Retry",
                "A migration is still in progress.\n"
                "Wait for it to finish before retrying a table.")
            return

        # Find the matching source table (case-insensitive, strip schema prefix)
        def _bare(t: str) -> str:
            return t.split(".")[-1].upper()

        target_name = _bare(table_name)
        retry_src = retry_tgt = None
        for s, t in zip(src_tables, tgt_tables):
            if _bare(s) == target_name or _bare(t) == target_name:
                retry_src, retry_tgt = s, t
                break

        if retry_src is None:
            QMessageBox.warning(self, "Retry",
                f"Could not match '{table_name}' to the original table list.\n"
                "Please start a fresh migration.")
            return

        # ── Kick off a single-table MigrationWorker ───────────────────────
        self._log("OK", f"[RETRY] Re-running migration for {retry_tgt} …")
        self._mig_panel.show_panel([retry_tgt])
        self._hud_tables_done  = 0
        self._hud_tables_total = 1
        self._hud_start("RETRY")
        self._hud_log(f"↺ Retrying {retry_tgt}", "info")

        self._worker = MigrationWorker(base_cfg, [retry_src], [retry_tgt],
                                       native_division=getattr(self, "_last_native_division", False))
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.log_line.connect(self._on_log_line)
        self._worker.state_changed.connect(self._update_pipe_state)
        self._worker.table_progress.connect(self._on_table_progress)
        self._worker._project_manager = getattr(self, '_project', None)
        self._worker._extra_objects   = {}

        self._update_pipe_state("running")
        self._step_label.setText("Retrying table…")
        self._prog_bar.setValue(0)
        self._status_label.setText(f"Retrying {retry_tgt}…")
        self.canvas.set_edge_active(True)
        self._worker.start()

    def _on_retry_multiple_tables(self, table_names: list) -> None:
        """
        Re-run migration for a specific set of tables chosen in _FailedTablesDialog.

        Called when the user clicks "Retry All Failed" or "Retry Selected" in the
        Failed Tables dialog.  Accepts a list of table names and resolves each to
        its original source/target pair from the last migration config.

        Guards (same as single-table retry):
          - Requires _last_base_config to exist
          - Blocks if a migration worker is already running
          - Silently skips any name that cannot be matched
        """
        from PyQt6.QtWidgets import QMessageBox

        if not table_names:
            return

        base_cfg   = getattr(self, '_last_base_config', None)
        src_tables = getattr(self, '_last_src_tables',  [])
        tgt_tables = getattr(self, '_last_tgt_tables',  [])

        if not base_cfg or not src_tables:
            QMessageBox.warning(self, "Retry",
                "No migration config found. Please start a fresh migration.")
            return

        worker = getattr(self, '_worker', None)
        if worker and worker.isRunning():
            QMessageBox.warning(self, "Retry",
                "A migration is still in progress.\n"
                "Wait for it to finish before retrying.")
            return

        def _bare(t: str) -> str:
            return t.split(".")[-1].upper()

        # Build matched src/tgt pairs preserving original order
        retry_srcs, retry_tgts = [], []
        unmatched = []
        for name in table_names:
            target_bare = _bare(name)
            matched = False
            for s, t in zip(src_tables, tgt_tables):
                if _bare(s) == target_bare or _bare(t) == target_bare:
                    retry_srcs.append(s)
                    retry_tgts.append(t)
                    matched = True
                    break
            if not matched:
                unmatched.append(name)

        if not retry_srcs:
            QMessageBox.warning(self, "Retry",
                "Could not match any of the selected tables to the original list.\n"
                "Please start a fresh migration.")
            return

        if unmatched:
            self._log("WARN", f"[RETRY] Could not match: {', '.join(unmatched)}")

        n = len(retry_srcs)
        label = "table" if n == 1 else "tables"
        self._log("OK", f"[RETRY] Re-running migration for {n} {label}: "
                        f"{', '.join(retry_tgts)}")

        # Show panel with the selected tables
        self._mig_panel.show_panel(retry_tgts)
        self._hud_tables_done  = 0
        self._hud_tables_total = n
        self._hud_start("RETRY")
        self._hud_log(f"↺ Retrying {n} {label}", "info")

        self._worker = MigrationWorker(base_cfg, retry_srcs, retry_tgts,
                                       native_division=getattr(self, "_last_native_division", False))
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_finished)
        self._worker.log_line.connect(self._on_log_line)
        self._worker.state_changed.connect(self._update_pipe_state)
        self._worker.table_progress.connect(self._on_table_progress)
        self._worker._project_manager = getattr(self, '_project', None)
        self._worker._extra_objects   = {}

        self._update_pipe_state("running")
        self._step_label.setText(f"Retrying {n} {label}…")
        self._prog_bar.setValue(0)
        self._status_label.setText(
            f"Retrying: {', '.join(retry_tgts[:3])}"
            + (" …" if n > 3 else "")
        )
        self.canvas.set_edge_active(True)
        self._worker.start()
