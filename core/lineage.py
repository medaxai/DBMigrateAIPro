"""
Data Lineage Tracker — Tracks the complete journey of data through migrations.
Records: source table/column → transformations applied → target table/column.
Provides searchable lineage graph for data governance and auditing.

No external APIs — pure Python graph implementation.
"""
from __future__ import annotations

import json
import uuid
import sqlite3
from dataclasses import dataclass, field, asdict
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Optional, List, Dict, Set, Any

from loguru import logger


# ── Enums & Models ────────────────────────────────────────────────────────────

class TransformationType(Enum):
    DIRECT_COPY  = "direct_copy"       # Source → Target 1:1
    TYPE_CAST    = "type_cast"         # Data type conversion
    RENAME       = "rename"            # Column renamed
    SPLIT        = "split"             # One column → multiple
    MERGE        = "merge"             # Multiple columns → one
    MASK         = "mask"              # PII masking applied
    FILTER       = "filter"            # Some rows excluded
    AGGREGATE    = "aggregate"         # Aggregation applied
    LOOKUP       = "lookup"            # FK lookup / join
    COMPUTED     = "computed"          # Derived/calculated column
    CONSTANT     = "constant"          # Fixed value added


@dataclass
class ColumnLineage:
    """Lineage record for a single column."""
    id:              str
    run_id:          str
    source_db:       str
    source_schema:   str
    source_table:    str
    source_column:   str
    source_type:     str
    target_db:       str
    target_schema:   str
    target_table:    str
    target_column:   str
    target_type:     str
    transformation:  TransformationType
    transform_detail: str    # Human-readable description of transform
    transform_sql:   str     # SQL/expression used
    rows_affected:   int
    recorded_at:     datetime = field(default_factory=datetime.utcnow)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["transformation"] = self.transformation.value
        d["recorded_at"] = self.recorded_at.isoformat()
        return d


@dataclass
class TableLineage:
    """Lineage record for a whole table migration."""
    id:            str
    run_id:        str
    source_db:     str
    source_schema: str
    source_table:  str
    target_db:     str
    target_schema: str
    target_table:  str
    rows_migrated: int
    columns:       List[ColumnLineage]
    started_at:    datetime
    completed_at:  Optional[datetime]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["columns"] = [c.to_dict() for c in self.columns]
        d["started_at"] = self.started_at.isoformat()
        d["completed_at"] = self.completed_at.isoformat() if self.completed_at else None
        return d


@dataclass
class LineageGraph:
    """
    Full lineage graph for a migration run.
    Nodes = tables/columns, Edges = data flow with transformations.
    """
    run_id:      str
    tables:      List[TableLineage]
    created_at:  datetime = field(default_factory=datetime.utcnow)

    def get_column_path(self, target_db: str, target_table: str,
                        target_column: str) -> List[ColumnLineage]:
        """Trace a target column back to its source(s)."""
        results = []
        for tbl in self.tables:
            for col in tbl.columns:
                if (col.target_db.lower() == target_db.lower()
                        and col.target_table.upper() == target_table.upper()
                        and col.target_column.upper() == target_column.upper()):
                    results.append(col)
        return results

    def get_pii_columns(self) -> List[ColumnLineage]:
        """Return all columns where masking was applied."""
        return [
            col
            for tbl in self.tables
            for col in tbl.columns
            if col.transformation == TransformationType.MASK
        ]

    def get_table_sources(self, target_table: str) -> List[str]:
        """Return all source tables that contributed to a target table."""
        sources = set()
        for tbl in self.tables:
            if tbl.target_table.upper() == target_table.upper():
                sources.add(f"{tbl.source_schema}.{tbl.source_table}"
                            if tbl.source_schema else tbl.source_table)
        return list(sources)

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "tables": [t.to_dict() for t in self.tables],
            "created_at": self.created_at.isoformat(),
            "total_tables": len(self.tables),
            "total_columns": sum(len(t.columns) for t in self.tables),
            "total_rows": sum(t.rows_migrated for t in self.tables),
        }

    def to_cytoscape(self) -> dict:
        """
        Export as Cytoscape.js-compatible graph format for UI visualization.
        Returns {nodes: [...], edges: [...]}
        """
        nodes = []
        edges = []
        seen_nodes: Set[str] = set()

        for tbl in self.tables:
            # Source table node
            src_id = f"{tbl.source_db}:{tbl.source_schema}.{tbl.source_table}"
            if src_id not in seen_nodes:
                nodes.append({
                    "data": {
                        "id": src_id,
                        "label": f"{tbl.source_schema}.{tbl.source_table}",
                        "db": tbl.source_db,
                        "type": "source_table",
                        "rows": tbl.rows_migrated,
                    }
                })
                seen_nodes.add(src_id)

            # Target table node
            tgt_id = f"{tbl.target_db}:{tbl.target_schema}.{tbl.target_table}"
            if tgt_id not in seen_nodes:
                nodes.append({
                    "data": {
                        "id": tgt_id,
                        "label": f"{tbl.target_schema}.{tbl.target_table}",
                        "db": tbl.target_db,
                        "type": "target_table",
                        "rows": tbl.rows_migrated,
                    }
                })
                seen_nodes.add(tgt_id)

            # Edge: source → target
            edge_id = f"{src_id}→{tgt_id}"
            edges.append({
                "data": {
                    "id": edge_id,
                    "source": src_id,
                    "target": tgt_id,
                    "rows": tbl.rows_migrated,
                    "columns": len(tbl.columns),
                    "run_id": tbl.run_id,
                }
            })

        return {"nodes": nodes, "edges": edges}

    def to_mermaid(self) -> str:
        """Export as Mermaid flowchart string."""
        lines = ["flowchart LR"]
        for tbl in self.tables:
            src = f"{tbl.source_table}[{tbl.source_table}]"
            tgt = f"{tbl.target_table}[{tbl.target_table}]"
            rows = f"{tbl.rows_migrated:,} rows"
            lines.append(f"    {src} -->|{rows}| {tgt}")
        return "\n".join(lines)


# ── LineageTracker ─────────────────────────────────────────────────────────────

class LineageTracker:
    """
    Records and queries data lineage for migrations.

    Usage::

        tracker = LineageTracker()

        # During migration:
        tracker.record_column(
            run_id="run_001",
            source_db="oracle", source_schema="HR", source_table="EMPLOYEES",
            source_column="EMP_ID", source_type="NUMBER",
            target_db="postgres", target_schema="public", target_table="employees",
            target_column="emp_id", target_type="INTEGER",
            transformation=TransformationType.TYPE_CAST,
            transform_detail="NUMBER → INTEGER",
            rows_affected=500000,
        )

        # After migration:
        graph = tracker.get_graph("run_001")
        print(graph.to_mermaid())
    """

    _DB_FILE = "lineage.db"

    def __init__(self, storage_dir: str = ".", db_path: str | None = None):
        if db_path is not None:
            # Direct SQLite path mode (e.g. ":memory:" or explicit file)
            self._db_path = db_path
            self._storage = Path(".") if db_path == ":memory:" else Path(db_path).parent
        else:
            self._storage = Path(storage_dir)
            self._storage.mkdir(parents=True, exist_ok=True)
            self._db_path = str(self._storage / self._DB_FILE)
        self._db = self._init_db()

    # ── Helpers for parsing dotted table names ────────────────────────────────

    @staticmethod
    def _parse_qualified_table(qualified: str) -> tuple[str, str, str]:
        """Parse 'db.schema.table' or 'schema.table' or 'table' into (db, schema, table)."""
        parts = qualified.split(".")
        if len(parts) >= 3:
            return parts[0], parts[1], ".".join(parts[2:])
        elif len(parts) == 2:
            return "", parts[0], parts[1]
        else:
            return "", "", parts[0]

    # ── Recording ─────────────────────────────────────────────────────────────

    def record_table_start(self, run_id: str,
                           source_table: str, target_table: str = "",
                           source_db: str = "", source_schema: str = "",
                           target_db: str = "", target_schema: str = "",
                           **kwargs) -> str:
        """Record start of a table migration. Returns table_lineage_id.

        Accepts either fully-qualified dotted names (e.g. ``"pg.users"``)
        or explicit ``source_db``/``source_schema``/``target_db``/``target_schema`` kwargs.
        """
        # If target_table was passed as 3rd positional arg the old way,
        # that still works because of parameter ordering.
        # Parse dotted names to fill in missing db/schema.
        if not source_db and not source_schema and "." in source_table:
            source_db, source_schema, source_table = self._parse_qualified_table(source_table)
        if not target_db and not target_schema and "." in target_table:
            target_db, target_schema, target_table = self._parse_qualified_table(target_table)

        lineage_id = str(uuid.uuid4())[:12]
        now = datetime.utcnow().isoformat()
        with self._db:
            self._db.execute(
                """INSERT INTO table_lineage
                   (id, run_id, source_db, source_schema, source_table,
                    target_db, target_schema, target_table, rows_migrated, started_at)
                   VALUES (?,?,?,?,?,?,?,?,0,?)""",
                (lineage_id, run_id, source_db, source_schema, source_table,
                 target_db, target_schema, target_table, now)
            )
        return lineage_id

    def record_table_complete(self, lineage_id: str, rows_migrated: int = 0,
                              status: str = "success", error: str = ""):
        """Update table lineage record with completion stats."""
        now = datetime.utcnow().isoformat()
        with self._db:
            self._db.execute(
                """UPDATE table_lineage SET rows_migrated=?, completed_at=?, status=?, error=?
                   WHERE id=?""",
                (rows_migrated, now, status, error, lineage_id)
            )

    def record_column(self, *args,
                      run_id: str = "",
                      source_db: str = "", source_schema: str = "",
                      source_table: str = "",
                      source_column: str = "", source_type: str = "",
                      target_db: str = "", target_schema: str = "",
                      target_table: str = "",
                      target_column: str = "", target_type: str = "",
                      transformation: TransformationType = TransformationType.DIRECT_COPY,
                      transform_detail: str = "",
                      transform_sql: str = "",
                      rows_affected: int = 0,
                      # Simplified interface kwargs
                      table_lineage_id: str = "",
                      source_col: str = "",
                      target_col: str = "",
                      notes: str = "",
                      **kwargs):
        """Record column-level lineage.

        Supports two calling conventions:

        1. Simplified (positional): ``record_column(table_lineage_id, source_col, target_col, transformation, ...)``
        2. Full (keyword): ``record_column(run_id=..., source_db=..., ...)``
        """
        # Handle positional args: (table_lineage_id, source_col, target_col, transformation)
        if args:
            if len(args) >= 1 and not table_lineage_id:
                table_lineage_id = args[0]
            if len(args) >= 2 and not source_col and not source_column:
                source_col = args[1]
            if len(args) >= 3 and not target_col and not target_column:
                target_col = args[2]
            if len(args) >= 4 and isinstance(args[3], TransformationType):
                transformation = args[3]

        # Support simplified interface: source_col/target_col aliases
        if source_col and not source_column:
            source_column = source_col
        if target_col and not target_column:
            target_column = target_col
        if notes and not transform_detail:
            transform_detail = notes

        # If called with table_lineage_id, resolve run_id / source / target from DB
        if table_lineage_id and not run_id:
            row = self._db.execute(
                """SELECT run_id, source_db, source_schema, source_table,
                          target_db, target_schema, target_table
                   FROM table_lineage WHERE id=?""",
                (table_lineage_id,)
            ).fetchone()
            if row:
                run_id = row[0]
                source_db = source_db or row[1] or ""
                source_schema = source_schema or row[2] or ""
                source_table = source_table or row[3] or ""
                target_db = target_db or row[4] or ""
                target_schema = target_schema or row[5] or ""
                target_table = target_table or row[6] or ""

        col_id = str(uuid.uuid4())[:12]
        now = datetime.utcnow().isoformat()
        with self._db:
            self._db.execute(
                """INSERT INTO column_lineage
                   (id, run_id, source_db, source_schema, source_table, source_column, source_type,
                    target_db, target_schema, target_table, target_column, target_type,
                    transformation, transform_detail, transform_sql, rows_affected, recorded_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (col_id, run_id, source_db, source_schema, source_table, source_column, source_type,
                 target_db, target_schema, target_table, target_column, target_type,
                 transformation.value, transform_detail, transform_sql, rows_affected, now)
            )

    def record_table_columns_from_meta(self, run_id: str,
                                        source_db: str, source_schema: str, source_table: str,
                                        source_columns: list,
                                        target_db: str, target_schema: str, target_table: str,
                                        target_columns: list,
                                        column_mappings: list = None,
                                        rows_migrated: int = 0):
        """
        Convenience method: record all columns for a table migration at once.

        Args:
            source_columns: List of ColumnMeta from source
            target_columns: List of ColumnMeta from target
            column_mappings: Optional list of ColumnMapping from AutoMapper
        """
        if column_mappings:
            for mapping in column_mappings:
                src_col = next((c for c in source_columns
                                if c.name.upper() == mapping.source_column.upper()), None)
                tgt_col = next((c for c in target_columns
                                if c.name.upper() == mapping.target_column.upper()), None)

                if not src_col or not tgt_col:
                    continue

                transform = (TransformationType.RENAME
                             if mapping.source_column.upper() != mapping.target_column.upper()
                             else TransformationType.TYPE_CAST
                             if getattr(src_col, "data_type", "") != getattr(tgt_col, "data_type", "")
                             else TransformationType.DIRECT_COPY)

                self.record_column(
                    run_id=run_id,
                    source_db=source_db, source_schema=source_schema,
                    source_table=source_table, source_column=src_col.name,
                    source_type=getattr(src_col, "data_type", ""),
                    target_db=target_db, target_schema=target_schema,
                    target_table=target_table, target_column=tgt_col.name,
                    target_type=getattr(tgt_col, "data_type", ""),
                    transformation=transform,
                    transform_detail=mapping.match_reason,
                    rows_affected=rows_migrated,
                )
        else:
            # Direct 1:1 column mapping by position/name
            src_by_name = {c.name.upper(): c for c in source_columns}
            tgt_by_name = {c.name.upper(): c for c in target_columns}

            matched = set(src_by_name.keys()) & set(tgt_by_name.keys())
            for col_name in matched:
                src = src_by_name[col_name]
                tgt = tgt_by_name[col_name]
                src_type = getattr(src, "data_type", "")
                tgt_type = getattr(tgt, "data_type", "")

                transform = (TransformationType.TYPE_CAST if src_type != tgt_type
                             else TransformationType.DIRECT_COPY)

                self.record_column(
                    run_id=run_id,
                    source_db=source_db, source_schema=source_schema,
                    source_table=source_table, source_column=src.name,
                    source_type=src_type,
                    target_db=target_db, target_schema=target_schema,
                    target_table=target_table, target_column=tgt.name,
                    target_type=tgt_type,
                    transformation=transform,
                    rows_affected=rows_migrated,
                )

    # ── Querying ──────────────────────────────────────────────────────────────

    def get_lineage_graph(self, run_id: str) -> LineageGraph:
        """Alias for get_graph — matches simplified test interface."""
        return self.get_graph(run_id)

    def get_graph(self, run_id: str) -> LineageGraph:
        """Build complete lineage graph for a migration run."""
        # Load table lineage
        tbl_rows = self._db.execute(
            """SELECT id, run_id, source_db, source_schema, source_table,
                      target_db, target_schema, target_table, rows_migrated,
                      started_at, completed_at
               FROM table_lineage WHERE run_id = ?""", (run_id,)
        ).fetchall()

        tables = []
        for row in tbl_rows:
            (lid, rid, sdb, ssch, stbl, tdb, tsch, ttbl, rows, started, completed) = row

            # Load column lineage for this table
            col_rows = self._db.execute(
                """SELECT id, run_id, source_db, source_schema, source_table, source_column,
                          source_type, target_db, target_schema, target_table, target_column,
                          target_type, transformation, transform_detail, transform_sql,
                          rows_affected, recorded_at
                   FROM column_lineage
                   WHERE run_id=? AND source_table=? AND target_table=?""",
                (run_id, stbl, ttbl)
            ).fetchall()

            cols = []
            for cr in col_rows:
                cols.append(ColumnLineage(
                    id=cr[0], run_id=cr[1],
                    source_db=cr[2], source_schema=cr[3], source_table=cr[4],
                    source_column=cr[5], source_type=cr[6],
                    target_db=cr[7], target_schema=cr[8], target_table=cr[9],
                    target_column=cr[10], target_type=cr[11],
                    transformation=TransformationType(cr[12]),
                    transform_detail=cr[13] or "",
                    transform_sql=cr[14] or "",
                    rows_affected=cr[15] or 0,
                    recorded_at=datetime.fromisoformat(cr[16]),
                ))

            tables.append(TableLineage(
                id=lid, run_id=rid,
                source_db=sdb, source_schema=ssch, source_table=stbl,
                target_db=tdb, target_schema=tsch, target_table=ttbl,
                rows_migrated=rows or 0,
                columns=cols,
                started_at=datetime.fromisoformat(started),
                completed_at=datetime.fromisoformat(completed) if completed else None,
            ))

        return LineageGraph(run_id=run_id, tables=tables)

    def search_column(self, column_name: str,
                      db_type: str = None) -> List[ColumnLineage]:
        """Find all lineage records for a column name across all runs."""
        query = """SELECT id, run_id, source_db, source_schema, source_table, source_column,
                          source_type, target_db, target_schema, target_table, target_column,
                          target_type, transformation, transform_detail, transform_sql,
                          rows_affected, recorded_at
                   FROM column_lineage
                   WHERE UPPER(source_column) = ? OR UPPER(target_column) = ?"""
        params = [column_name.upper(), column_name.upper()]

        if db_type:
            query += " AND (LOWER(source_db) = ? OR LOWER(target_db) = ?)"
            params += [db_type.lower(), db_type.lower()]

        rows = self._db.execute(query, params).fetchall()
        results = []
        for cr in rows:
            results.append(ColumnLineage(
                id=cr[0], run_id=cr[1],
                source_db=cr[2], source_schema=cr[3], source_table=cr[4],
                source_column=cr[5], source_type=cr[6],
                target_db=cr[7], target_schema=cr[8], target_table=cr[9],
                target_column=cr[10], target_type=cr[11],
                transformation=TransformationType(cr[12]),
                transform_detail=cr[13] or "",
                transform_sql=cr[14] or "",
                rows_affected=cr[15] or 0,
                recorded_at=datetime.fromisoformat(cr[16]),
            ))
        return results

    def get_pii_audit(self) -> List[Dict]:
        """Return all columns where masking was applied (PII audit trail)."""
        rows = self._db.execute(
            """SELECT run_id, source_db, source_schema, source_table, source_column,
                      target_table, target_column, rows_affected, recorded_at
               FROM column_lineage WHERE transformation = ?
               ORDER BY recorded_at DESC""",
            (TransformationType.MASK.value,)
        ).fetchall()
        return [
            {
                "run_id": r[0], "source_db": r[1],
                "source_table": f"{r[2]}.{r[3]}", "source_col": r[4],
                "source_column": r[4], "column": r[4],
                "target_table": r[5], "target_column": r[6],
                "rows_affected": r[7], "recorded_at": r[8],
            }
            for r in rows
        ]

    def list_runs(self, limit: int = 50) -> List[Dict]:
        """List all migration runs with lineage data."""
        rows = self._db.execute(
            """SELECT run_id, COUNT(DISTINCT source_table) as tables,
                      SUM(rows_migrated) as total_rows,
                      MIN(started_at) as started, MAX(completed_at) as completed
               FROM table_lineage GROUP BY run_id ORDER BY started DESC LIMIT ?""",
            (limit,)
        ).fetchall()
        return [
            {
                "run_id": r[0], "tables": r[1],
                "total_rows": r[2] or 0,
                "started": r[3], "completed": r[4],
            }
            for r in rows
        ]

    # ── DB Init ───────────────────────────────────────────────────────────────

    def _init_db(self) -> sqlite3.Connection:
        if hasattr(self, "_db_path"):
            db_path = self._db_path
        else:
            db_path = str(self._storage / self._DB_FILE)
            self._db_path = db_path
        conn = sqlite3.connect(db_path, check_same_thread=False)
        self._db = conn  # Also store on instance for callers that don't capture return
        conn.execute("""
            CREATE TABLE IF NOT EXISTS table_lineage (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                source_db TEXT, source_schema TEXT, source_table TEXT,
                target_db TEXT, target_schema TEXT, target_table TEXT,
                rows_migrated INTEGER DEFAULT 0,
                started_at TEXT, completed_at TEXT,
                status TEXT DEFAULT '',
                error TEXT DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS column_lineage (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                source_db TEXT, source_schema TEXT, source_table TEXT,
                source_column TEXT, source_type TEXT,
                target_db TEXT, target_schema TEXT, target_table TEXT,
                target_column TEXT, target_type TEXT,
                transformation TEXT, transform_detail TEXT, transform_sql TEXT,
                rows_affected INTEGER DEFAULT 0,
                recorded_at TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_col_run ON column_lineage(run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_col_src ON column_lineage(source_column)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_col_tgt ON column_lineage(target_column)")
        conn.commit()
        return conn
