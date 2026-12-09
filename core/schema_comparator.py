"""
Schema Diff Engine — compares source and target schemas side by side.

Detects: missing tables, extra tables, column differences, type mismatches,
nullable differences, missing indexes, FK differences. Computes a 0-100 %
compatibility score and can generate SQL scripts to bring the target
schema in sync with the source.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional

from loguru import logger


# ── Dataclasses ────────────────────────────────────────────────────────────

@dataclass
class ColumnDiff:
    """Represents a difference between a source and target column."""
    column_name: str
    diff_type: str          # 'MISSING_IN_TARGET' | 'EXTRA_IN_TARGET' |
                            # 'TYPE_MISMATCH' | 'NULLABLE_DIFF' | 'LENGTH_DIFF'
    source_type: str
    target_type: str
    source_nullable: bool
    target_nullable: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TableDiff:
    """Represents differences between one source table and its target counterpart."""
    table_name: str
    diff_type: str          # 'MISSING_IN_TARGET' | 'EXTRA_IN_TARGET' | 'SCHEMA_DRIFT'
    column_diffs: list[ColumnDiff] = field(default_factory=list)
    missing_indexes: list[str] = field(default_factory=list)
    extra_indexes: list[str] = field(default_factory=list)
    missing_fks: list[str] = field(default_factory=list)
    compatibility_score: float = 100.0

    @property
    def missing_columns(self) -> list[ColumnDiff]:
        """Columns present in source but missing from target."""
        return [cd for cd in self.column_diffs if cd.diff_type == "MISSING_IN_TARGET"]

    @property
    def extra_columns(self) -> list[ColumnDiff]:
        """Columns present in target but not in source."""
        return [cd for cd in self.column_diffs if cd.diff_type == "EXTRA_IN_TARGET"]

    @property
    def type_changes(self) -> list[ColumnDiff]:
        """Columns with type or length mismatches."""
        return [cd for cd in self.column_diffs
                if cd.diff_type in ("TYPE_MISMATCH", "LENGTH_DIFF", "NULLABLE_DIFF")]

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


@dataclass
class SchemaDiff:
    """Top-level result of comparing two schemas."""
    source_db: str
    source_schema: str
    target_db: str
    target_schema: str
    missing_tables: list[str]           # in source, not in target
    extra_tables: list[str]             # in target, not in source
    drifted_tables: list[TableDiff]
    overall_compatibility: float        # 0-100
    compared_at: datetime

    @property
    def altered_tables(self) -> list[TableDiff]:
        """Alias for drifted_tables, for callers that use the 'altered' naming."""
        return self.drifted_tables

    @property
    def is_clean(self) -> bool:
        """True when schemas are identical (no missing, extra, or drifted tables)."""
        return (
            not self.missing_tables
            and not self.extra_tables
            and not self.drifted_tables
        )

    def to_dict(self) -> dict:
        return {
            "source_db":             self.source_db,
            "source_schema":         self.source_schema,
            "target_db":             self.target_db,
            "target_schema":         self.target_schema,
            "missing_tables":        self.missing_tables,
            "extra_tables":          self.extra_tables,
            "drifted_tables":        [t.to_dict() for t in self.drifted_tables],
            "overall_compatibility": self.overall_compatibility,
            "compared_at":           self.compared_at.isoformat(),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, default=str)

    def generate_sync_sql(self, dialect: str = "postgres") -> str:
        """
        Generate SQL DDL statements to bring the target schema in sync with source.

        Generates:
          - CREATE TABLE for missing tables (placeholder with column info)
          - ALTER TABLE ADD COLUMN for missing columns
          - ALTER TABLE ALTER COLUMN for type mismatches
          - ALTER TABLE DROP COLUMN for extra columns (commented-out, safety)
          - CREATE INDEX for missing indexes

        Parameters
        ----------
        dialect : str
            Target SQL dialect: 'postgres', 'mysql', 'oracle', 'mssql', 'snowflake'
        """
        lines: list[str] = [
            f"-- Schema Sync SQL  ({dialect.upper()})",
            f"-- Source: {self.source_db} / {self.source_schema}",
            f"-- Target: {self.target_db} / {self.target_schema}",
            f"-- Generated: {self.compared_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"-- Compatibility: {self.overall_compatibility:.1f}%",
            "",
        ]

        # --- Missing tables ---
        if self.missing_tables:
            lines.append("-- ─── MISSING TABLES (exist in source, not in target) ───────────────")
            for tbl in self.missing_tables:
                lines.append(f"-- TODO: CREATE TABLE {self.target_schema}.{tbl} (...);")
                lines.append(f"--   (run DDL generator with source metadata for full DDL)")
            lines.append("")

        # --- Extra tables ---
        if self.extra_tables:
            lines.append("-- ─── EXTRA TABLES (exist in target, not in source) ─────────────────")
            for tbl in self.extra_tables:
                lines.append(f"-- DROP TABLE {self.target_schema}.{tbl};  -- REVIEW BEFORE RUNNING")
            lines.append("")

        # --- Drifted tables ---
        for td in self.drifted_tables:
            col_changes = [
                cd for cd in td.column_diffs
                if cd.diff_type not in ("EXTRA_IN_TARGET",)
            ]
            extra_cols = [cd for cd in td.column_diffs if cd.diff_type == "EXTRA_IN_TARGET"]

            if not (col_changes or extra_cols or td.missing_indexes):
                continue

            lines.append(f"-- ─── {td.table_name}  (score={td.compatibility_score:.0f}%) ───")

            for cd in col_changes:
                target_tbl = f"{self.target_schema}.{td.table_name}"
                if cd.diff_type == "MISSING_IN_TARGET":
                    nullable_kw = "NULL" if cd.source_nullable else "NOT NULL"
                    lines.append(
                        _add_column_sql(dialect, target_tbl, cd.column_name,
                                        cd.source_type, nullable_kw)
                    )
                elif cd.diff_type in ("TYPE_MISMATCH", "LENGTH_DIFF"):
                    lines.append(
                        _alter_column_type_sql(dialect, target_tbl,
                                               cd.column_name, cd.source_type)
                    )
                elif cd.diff_type == "NULLABLE_DIFF":
                    nullable_kw = "DROP NOT NULL" if cd.source_nullable else "SET NOT NULL"
                    lines.append(
                        _alter_column_nullable_sql(dialect, target_tbl,
                                                   cd.column_name, nullable_kw)
                    )

            for cd in extra_cols:
                target_tbl = f"{self.target_schema}.{td.table_name}"
                lines.append(
                    f"-- ALTER TABLE {target_tbl} DROP COLUMN {cd.column_name};"
                    f"  -- EXTRA column; review before dropping"
                )

            for idx in td.missing_indexes:
                lines.append(f"-- Missing index: {idx}  (recreate manually)")

            lines.append("")

        return "\n".join(lines)

    def summary(self) -> str:
        """Human-readable text summary."""
        total_drifted_cols = sum(len(td.column_diffs) for td in self.drifted_tables)
        lines = [
            "=== Schema Comparison Report ===",
            f"Source:          {self.source_db} / {self.source_schema}",
            f"Target:          {self.target_db} / {self.target_schema}",
            f"Compared at:     {self.compared_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Compatibility:   {self.overall_compatibility:.1f}%",
            f"Missing tables:  {len(self.missing_tables)}",
            f"Extra tables:    {len(self.extra_tables)}",
            f"Drifted tables:  {len(self.drifted_tables)}",
            f"Total col diffs: {total_drifted_cols}",
        ]
        if self.missing_tables:
            lines.append(f"  Missing: {', '.join(self.missing_tables[:10])}"
                         + ("…" if len(self.missing_tables) > 10 else ""))
        if self.drifted_tables:
            lines.append("  Drifted tables:")
            for td in self.drifted_tables:
                lines.append(
                    f"    {td.table_name:30s}  score={td.compatibility_score:5.1f}%  "
                    f"col_diffs={len(td.column_diffs)}"
                )
        return "\n".join(lines)


# ── SQL helpers (dialect-aware) ────────────────────────────────────────────

def _add_column_sql(dialect: str, table: str, col: str,
                    col_type: str, nullable_kw: str) -> str:
    """Generate ADD COLUMN statement for the given dialect."""
    if dialect in ("postgres", "mysql", "snowflake"):
        return f"ALTER TABLE {table} ADD COLUMN {col} {col_type} {nullable_kw};"
    elif dialect == "oracle":
        # Oracle uses ADD (col type) syntax
        null_clause = "" if nullable_kw == "NULL" else "NOT NULL"
        return f"ALTER TABLE {table} ADD ({col} {col_type} {null_clause});"
    elif dialect == "mssql":
        return f"ALTER TABLE {table} ADD {col} {col_type} {nullable_kw};"
    else:
        return f"ALTER TABLE {table} ADD COLUMN {col} {col_type} {nullable_kw};"


def _alter_column_type_sql(dialect: str, table: str, col: str, new_type: str) -> str:
    if dialect == "postgres":
        return f"ALTER TABLE {table} ALTER COLUMN {col} TYPE {new_type};"
    elif dialect == "mysql":
        return f"ALTER TABLE {table} MODIFY COLUMN {col} {new_type};"
    elif dialect == "oracle":
        return f"ALTER TABLE {table} MODIFY ({col} {new_type});"
    elif dialect == "mssql":
        return f"ALTER TABLE {table} ALTER COLUMN {col} {new_type};"
    elif dialect == "snowflake":
        return f"ALTER TABLE {table} ALTER COLUMN {col} SET DATA TYPE {new_type};"
    else:
        return f"ALTER TABLE {table} ALTER COLUMN {col} TYPE {new_type};"


def _alter_column_nullable_sql(dialect: str, table: str, col: str, action: str) -> str:
    if dialect == "postgres":
        return f"ALTER TABLE {table} ALTER COLUMN {col} {action};"
    elif dialect == "mysql":
        return f"-- ALTER TABLE {table} MODIFY COLUMN {col} [type] {action};  -- add column type"
    elif dialect == "oracle":
        return f"ALTER TABLE {table} MODIFY ({col} {action.replace('DROP NOT NULL', 'NULL').replace('SET NOT NULL', 'NOT NULL')});"
    elif dialect == "mssql":
        return f"-- ALTER TABLE {table} ALTER COLUMN {col} [type] {action};  -- add column type"
    else:
        return f"ALTER TABLE {table} ALTER COLUMN {col} {action};"


# ── SchemaComparator ───────────────────────────────────────────────────────

class SchemaComparator:
    """
    Compares source and target schemas and produces a SchemaDiff report.

    Uses the connector's get_table_meta() and get_full_table_meta() for
    introspection, then computes differences column-by-column.
    """

    def __init__(
        self,
        source_connector=None,
        target_connector=None,
        source_db_type: str = "",
        target_db_type: str = "",
    ):
        """
        Parameters
        ----------
        source_connector : BaseConnector, optional
            An already-connected source connector.  May be omitted when
            compare() is called with pre-fetched TableMeta lists.
        target_connector : BaseConnector, optional
            An already-connected target connector.  May be omitted when
            compare() is called with pre-fetched TableMeta lists.
        source_db_type : str
            e.g. 'oracle', 'postgres', 'mysql'
        target_db_type : str
            e.g. 'postgres', 'snowflake'
        """
        self._src = source_connector
        self._tgt = target_connector
        self._src_db = source_db_type.lower() if source_db_type else ""
        self._tgt_db = target_db_type.lower() if target_db_type else ""
        if source_db_type or target_db_type:
            logger.debug(
                f"SchemaComparator: {source_db_type} → {target_db_type}"
            )

    # ── Public API ──────────────────────────────────────────────────────────

    def compare(
        self,
        source_schema_or_tables=None,
        target_schema_or_tables=None,
        tables: Optional[list] = None,
    ) -> SchemaDiff:
        """
        Compare source and target schemas.

        Supports two calling conventions:

        1. **Connector mode** (original):
           ``compare("public", "public")`` — uses the connectors passed
           to ``__init__`` to introspect table metadata.

        2. **Table-list mode** (test-friendly):
           ``compare(src_table_metas, tgt_table_metas)`` — accepts
           pre-built ``list[TableMeta]`` directly, no connectors needed.

        Parameters
        ----------
        source_schema_or_tables : str | list[TableMeta]
        target_schema_or_tables : str | list[TableMeta]
        tables : list[str], optional
            Limit comparison to these table names (connector mode only).

        Returns
        -------
        SchemaDiff
        """
        # Detect calling convention: if the first arg is a list, use
        # table-list mode; otherwise fall back to connector/schema mode.
        if isinstance(source_schema_or_tables, list):
            return self._compare_from_table_lists(
                source_schema_or_tables,
                target_schema_or_tables if target_schema_or_tables is not None else [],
            )

        # -- Connector mode (original behaviour) --------------------------------
        source_schema: str = source_schema_or_tables or ""
        target_schema: str = target_schema_or_tables or ""

        logger.info(
            f"Comparing schemas: {source_schema} ({self._src_db}) "
            f"→ {target_schema} ({self._tgt_db})"
        )

        src_tables = self._list_tables(self._src, source_schema)
        tgt_tables = self._list_tables(self._tgt, target_schema)

        if tables:
            src_tables = [t for t in src_tables if t in tables]

        src_set = set(src_tables)
        tgt_set = set(tgt_tables)

        missing_in_target = sorted(src_set - tgt_set)
        extra_in_target   = sorted(tgt_set - src_set)
        common            = sorted(src_set & tgt_set)

        logger.debug(
            f"  src={len(src_set)}  tgt={len(tgt_set)}  "
            f"missing={len(missing_in_target)}  extra={len(extra_in_target)}  "
            f"common={len(common)}"
        )

        drifted_tables: list[TableDiff] = []
        for tbl in common:
            try:
                src_meta = self._src.get_full_table_meta(source_schema, tbl)
                tgt_meta = self._tgt.get_full_table_meta(target_schema, tbl)
                diff = self._compare_table(src_meta, tgt_meta)
                if diff.column_diffs or diff.missing_indexes or diff.extra_indexes or diff.missing_fks:
                    drifted_tables.append(diff)
            except Exception as exc:
                logger.warning(f"  Cannot compare {tbl}: {exc}")

        overall = self._compute_overall_score(
            src_set, tgt_set, missing_in_target, drifted_tables
        )

        logger.success(
            f"Comparison complete: compatibility={overall:.1f}%  "
            f"missing={len(missing_in_target)}  drifted={len(drifted_tables)}"
        )

        return SchemaDiff(
            source_db=self._src_db,
            source_schema=source_schema,
            target_db=self._tgt_db,
            target_schema=target_schema,
            missing_tables=missing_in_target,
            extra_tables=extra_in_target,
            drifted_tables=drifted_tables,
            overall_compatibility=overall,
            compared_at=datetime.now(),
        )

    def _compare_from_table_lists(
        self,
        src_table_metas: list,
        tgt_table_metas: list,
    ) -> SchemaDiff:
        """Compare two pre-built lists of TableMeta objects directly."""

        # Build lookup dicts keyed by upper-cased table name
        src_by_name: dict[str, object] = {
            t.name.upper(): t for t in src_table_metas
        }
        tgt_by_name: dict[str, object] = {
            t.name.upper(): t for t in tgt_table_metas
        }

        src_keys = set(src_by_name.keys())
        tgt_keys = set(tgt_by_name.keys())

        missing_upper = sorted(src_keys - tgt_keys)
        extra_upper   = sorted(tgt_keys - src_keys)
        common_upper  = sorted(src_keys & tgt_keys)

        # Use the original-cased names for output
        missing_in_target = [src_by_name[k].name for k in missing_upper]
        extra_in_target   = [tgt_by_name[k].name for k in extra_upper]

        drifted_tables: list[TableDiff] = []
        for key in common_upper:
            src_meta = src_by_name[key]
            tgt_meta = tgt_by_name[key]
            diff = self._compare_table(src_meta, tgt_meta)
            if diff.column_diffs or diff.missing_indexes or diff.extra_indexes or diff.missing_fks:
                drifted_tables.append(diff)

        overall = self._compute_overall_score(
            src_keys, tgt_keys, missing_in_target, drifted_tables
        )

        return SchemaDiff(
            source_db=self._src_db or "source",
            source_schema="",
            target_db=self._tgt_db or "target",
            target_schema="",
            missing_tables=missing_in_target,
            extra_tables=extra_in_target,
            drifted_tables=drifted_tables,
            overall_compatibility=overall,
            compared_at=datetime.now(),
        )

    # ── Table-level comparison ───────────────────────────────────────────────

    def _compare_table(self, src_meta, tgt_meta) -> TableDiff:
        """
        Compare one source table against its target counterpart.

        Returns a TableDiff with column diffs, index diffs, and FK diffs.
        """
        tbl_name = src_meta.name
        col_diffs = self._compare_columns(src_meta.columns, tgt_meta.columns)

        # Index comparison
        src_idx_names = {getattr(i, "name", str(i)) for i in getattr(src_meta, "indexes", [])}
        tgt_idx_names = {getattr(i, "name", str(i)) for i in getattr(tgt_meta, "indexes", [])}
        missing_indexes = sorted(src_idx_names - tgt_idx_names)
        extra_indexes   = sorted(tgt_idx_names - src_idx_names)

        # FK comparison
        src_fk_names = {getattr(f, "name", str(f)) for f in getattr(src_meta, "foreign_keys", [])}
        tgt_fk_names = {getattr(f, "name", str(f)) for f in getattr(tgt_meta, "foreign_keys", [])}
        missing_fks = sorted(src_fk_names - tgt_fk_names)

        diff = TableDiff(
            table_name=tbl_name,
            diff_type="SCHEMA_DRIFT",
            column_diffs=col_diffs,
            missing_indexes=missing_indexes,
            extra_indexes=extra_indexes,
            missing_fks=missing_fks,
        )
        diff.compatibility_score = self._score_table(diff)
        return diff

    # ── Column-level comparison ──────────────────────────────────────────────

    def _compare_columns(self, src_cols: list, tgt_cols: list) -> list[ColumnDiff]:
        """
        Diff source columns against target columns.

        Returns a list of ColumnDiff objects for any discrepancies.
        """
        diffs: list[ColumnDiff] = []

        src_map: dict[str, object] = {c.name.upper(): c for c in src_cols}
        tgt_map: dict[str, object] = {c.name.upper(): c for c in tgt_cols}

        # Columns in source but not in target
        for col_upper, sc in src_map.items():
            if col_upper not in tgt_map:
                diffs.append(ColumnDiff(
                    column_name=sc.name,
                    diff_type="MISSING_IN_TARGET",
                    source_type=sc.data_type,
                    target_type="",
                    source_nullable=getattr(sc, "nullable", True),
                    target_nullable=True,
                ))
                continue

            tc = tgt_map[col_upper]
            src_type = self._normalise_type(sc.data_type)
            tgt_type = self._normalise_type(tc.data_type)

            # Type mismatch
            if src_type != tgt_type:
                # Check if just a length difference
                if self._base_type(src_type) == self._base_type(tgt_type):
                    diffs.append(ColumnDiff(
                        column_name=sc.name,
                        diff_type="LENGTH_DIFF",
                        source_type=sc.data_type,
                        target_type=tc.data_type,
                        source_nullable=getattr(sc, "nullable", True),
                        target_nullable=getattr(tc, "nullable", True),
                    ))
                else:
                    diffs.append(ColumnDiff(
                        column_name=sc.name,
                        diff_type="TYPE_MISMATCH",
                        source_type=sc.data_type,
                        target_type=tc.data_type,
                        source_nullable=getattr(sc, "nullable", True),
                        target_nullable=getattr(tc, "nullable", True),
                    ))
                continue

            # Nullable mismatch
            s_null = getattr(sc, "nullable", True)
            t_null = getattr(tc, "nullable", True)
            if s_null != t_null:
                diffs.append(ColumnDiff(
                    column_name=sc.name,
                    diff_type="NULLABLE_DIFF",
                    source_type=sc.data_type,
                    target_type=tc.data_type,
                    source_nullable=s_null,
                    target_nullable=t_null,
                ))

        # Columns in target but not in source
        for col_upper, tc in tgt_map.items():
            if col_upper not in src_map:
                diffs.append(ColumnDiff(
                    column_name=tc.name,
                    diff_type="EXTRA_IN_TARGET",
                    source_type="",
                    target_type=tc.data_type,
                    source_nullable=True,
                    target_nullable=getattr(tc, "nullable", True),
                ))

        return diffs

    # ── Scoring ───────────────────────────────────────────────────────────────

    def _score_table(self, diff: TableDiff) -> float:
        """
        Compute a 0-100 compatibility score for a single drifted table.

        Penalties:
          - MISSING_IN_TARGET column : -10 pts
          - TYPE_MISMATCH            :  -8 pts
          - LENGTH_DIFF              :  -3 pts
          - NULLABLE_DIFF            :  -2 pts
          - EXTRA_IN_TARGET column   :  -1 pt  (target has extra; low severity)
          - Missing index            :  -1 pt per index
          - Missing FK               :  -2 pts per FK
        """
        score = 100.0
        penalties = {
            "MISSING_IN_TARGET": 10.0,
            "TYPE_MISMATCH":      8.0,
            "LENGTH_DIFF":        3.0,
            "NULLABLE_DIFF":      2.0,
            "EXTRA_IN_TARGET":    1.0,
        }
        for cd in diff.column_diffs:
            score -= penalties.get(cd.diff_type, 5.0)

        score -= len(diff.missing_indexes) * 1.0
        score -= len(diff.missing_fks) * 2.0

        return max(0.0, round(score, 2))

    def _compute_overall_score(
        self,
        src_set: set[str],
        tgt_set: set[str],
        missing: list[str],
        drifted: list[TableDiff],
    ) -> float:
        """
        Compute overall schema compatibility score (0-100).

        Based on:
          - Ratio of source tables present in target (weighted 60 %)
          - Average table score of common tables (weighted 40 %)
        """
        if not src_set:
            return 100.0

        presence_score = (len(src_set) - len(missing)) / len(src_set) * 100

        if drifted:
            drift_score = sum(td.compatibility_score for td in drifted) / len(drifted)
            avg_drift_penalty = (100.0 - drift_score)
        else:
            avg_drift_penalty = 0.0

        overall = presence_score * 0.60 + (100.0 - avg_drift_penalty) * 0.40
        return round(max(0.0, min(100.0, overall)), 2)

    # ── Utilities ─────────────────────────────────────────────────────────────

    def _list_tables(self, connector, schema: str) -> list[str]:
        """Safely list tables from a connector."""
        try:
            return connector.list_tables(schema)
        except Exception as exc:
            logger.error(f"list_tables failed for schema={schema}: {exc}")
            return []

    def _normalise_type(self, raw_type: str) -> str:
        """
        Normalise a raw SQL type string for comparison.
        Strips leading/trailing whitespace, uppercases, and collapses
        numeric precision where it's irrelevant (e.g. VARCHAR vs VARCHAR(255)).
        """
        t = raw_type.strip().upper()
        # Preserve length for char types; strip for others
        base = t.split("(")[0].strip()
        length_types = {"VARCHAR", "VARCHAR2", "NVARCHAR", "NVARCHAR2", "CHAR", "NCHAR",
                        "NUMERIC", "NUMBER", "DECIMAL"}
        if base in length_types and "(" in t:
            return t  # keep length for these types
        return base

    def _base_type(self, normalised: str) -> str:
        """Return just the base type name without precision/length."""
        return normalised.split("(")[0].strip()
