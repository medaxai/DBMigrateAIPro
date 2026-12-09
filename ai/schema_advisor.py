"""
SchemaAdvisor — Built-in AI schema optimization engine.
Analyzes source schema and produces actionable target-side recommendations.
Zero external APIs — pure heuristics + rules.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional, Any

from loguru import logger


# ── Enumerations ──────────────────────────────────────────────────────────────

class AdvisoryLevel(Enum):
    INFO     = "info"
    WARNING  = "warning"
    CRITICAL = "critical"


class AdvisoryCategory(Enum):
    DATA_TYPE       = "data_type"
    INDEXING        = "indexing"
    PARTITIONING    = "partitioning"
    NORMALIZATION   = "normalization"
    PERFORMANCE     = "performance"
    COMPATIBILITY   = "compatibility"
    SECURITY        = "security"
    BEST_PRACTICE   = "best_practice"
    HEALTH_CHECK    = "health_check"


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class Advisory:
    """A single actionable advisory item."""
    id: str
    level: AdvisoryLevel
    category: AdvisoryCategory
    table_name: str
    column_name: Optional[str]
    title: str
    description: str
    recommendation: str
    example_sql: str
    estimated_impact: str   # 'HIGH', 'MEDIUM', 'LOW'
    auto_fixable: bool


@dataclass
class SchemaAdvisoryReport:
    """Full advisory report for a source→target schema migration."""
    source_db_type: str
    target_db_type: str
    advisories: List[Advisory]
    critical_count: int
    warning_count: int
    info_count: int
    overall_risk: str           # 'LOW', 'MEDIUM', 'HIGH', 'CRITICAL'
    estimated_effort_hours: float
    generated_at: datetime

    # ── Grouping helpers ──────────────────────────────────────────────────

    def by_table(self) -> Dict[str, List[Advisory]]:
        """Return advisories grouped by table name."""
        result: Dict[str, List[Advisory]] = {}
        for a in self.advisories:
            result.setdefault(a.table_name, []).append(a)
        return result

    def by_category(self) -> Dict[str, List[Advisory]]:
        """Return advisories grouped by category string."""
        result: Dict[str, List[Advisory]] = {}
        for a in self.advisories:
            result.setdefault(a.category.value, []).append(a)
        return result

    def auto_fixable(self) -> List[Advisory]:
        """Return only auto-fixable advisories."""
        return [a for a in self.advisories if a.auto_fixable]

    def to_dict(self) -> dict:
        return {
            "source_db_type": self.source_db_type,
            "target_db_type": self.target_db_type,
            "generated_at": self.generated_at.isoformat(),
            "overall_risk": self.overall_risk,
            "estimated_effort_hours": self.estimated_effort_hours,
            "counts": {
                "critical": self.critical_count,
                "warning": self.warning_count,
                "info": self.info_count,
                "total": len(self.advisories),
                "auto_fixable": len(self.auto_fixable()),
            },
            "advisories": [
                {
                    "id": a.id,
                    "level": a.level.value,
                    "category": a.category.value,
                    "table": a.table_name,
                    "column": a.column_name,
                    "title": a.title,
                    "description": a.description,
                    "recommendation": a.recommendation,
                    "example_sql": a.example_sql,
                    "estimated_impact": a.estimated_impact,
                    "auto_fixable": a.auto_fixable,
                }
                for a in self.advisories
            ],
        }

    def summary(self) -> str:
        lines = [
            f"Schema Advisory Report — {self.source_db_type.upper()} → {self.target_db_type.upper()}",
            f"Generated : {self.generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Risk Level: {self.overall_risk}",
            f"Est. Effort: {self.estimated_effort_hours:.1f} hours",
            f"Advisories: {len(self.advisories)} total  "
            f"({self.critical_count} critical, {self.warning_count} warnings, {self.info_count} info)",
            f"Auto-fixable: {len(self.auto_fixable())}",
        ]
        if self.advisories:
            lines.append("\nTop issues:")
            for a in sorted(
                self.advisories,
                key=lambda x: (["info", "warning", "critical"].index(x.level.value), x.estimated_impact),
                reverse=True,
            )[:5]:
                lines.append(
                    f"  [{a.level.value.upper()}] {a.table_name}"
                    + (f".{a.column_name}" if a.column_name else "")
                    + f" — {a.title}"
                )
        return "\n".join(lines)


# ── Main advisor ──────────────────────────────────────────────────────────────

class SchemaAdvisor:
    """
    Analyzes source schema and generates migration advisories.

    Advisor rules include:
    - Type compatibility issues per DB pair
    - Missing index recommendations (FK columns, date columns, status columns)
    - Large table partitioning recommendations (> 100M rows)
    - Denormalization detection (repeated column groups)
    - VARCHAR(MAX) / CLOB usage warnings
    - FLOAT precision loss warnings (use DECIMAL/NUMERIC instead)
    - Timestamp timezone awareness
    - Case sensitivity issues (Oracle UPPER vs PostgreSQL lower)
    - Reserved word collisions
    - Character set/collation mismatches
    """

    # ── Reserved words per target DB ─────────────────────────────────────
    _RESERVED_WORDS: Dict[str, set] = {
        "postgres": {
            "user", "order", "table", "select", "where", "group", "index",
            "column", "constraint", "check", "primary", "foreign", "references",
            "default", "end", "begin", "current", "session", "transaction",
            "value", "values", "offset", "limit", "returning", "partition",
        },
        "oracle": {
            "uid", "user", "comment", "date", "level", "rownum", "rowid",
            "sysdate", "dual", "connect", "start", "size", "type", "resource",
            "access", "audit", "cluster", "number", "increment", "maxvalue",
        },
        "mysql": {
            "rank", "row", "groups", "function", "schema", "system",
            "condition", "cursor", "declare", "undo", "sensitive",
            "leading", "trailing", "both", "interval", "mod",
        },
        "mssql": {
            "backup", "break", "browse", "bulk", "checkpoint", "clustered",
            "compute", "contains", "containstable", "dbcc", "deny",
            "disk", "distributed", "dump", "errlvl", "exit", "fillfactor",
            "freetext", "freetexttable", "identity_insert", "kill",
            "lineno", "load", "nocheck", "nonclustered", "off", "offsets",
            "opendatasource", "openquery", "openrowset", "openxml",
            "plan", "print", "proc", "raiserror", "readtext", "reconfigure",
            "replication", "restore", "revert", "save", "setuser",
            "shutdown", "statistics", "textsize", "top", "tran",
            "truncate", "try", "updatetext", "use", "waitfor", "writetext",
        },
        "bigquery": {
            "array", "struct", "date", "time", "timestamp", "numeric",
            "bytes", "float64", "int64", "bool", "string", "any", "all",
            "some", "qualify", "window", "except", "intersect",
        },
        "snowflake": {
            "sample", "tablesample", "ilike", "qualify", "match_condition",
            "connect_by", "within", "changes", "asof",
        },
    }

    # ── Type-compatibility rules ──────────────────────────────────────────
    # Map: (source_type_keyword, target_db) → (advisory_level, message, recommendation)
    _TYPE_COMPAT: Dict[tuple, tuple] = {
        # FLOAT precision loss
        ("float",     "postgres"): ("WARNING",  "Floating-point precision loss risk",
                                    "Use NUMERIC(p,s) or DECIMAL(p,s) instead of FLOAT"),
        ("float",     "oracle"):   ("WARNING",  "Floating-point precision loss risk",
                                    "Use NUMBER(p,s) instead of FLOAT/BINARY_FLOAT for exact math"),
        ("real",      "postgres"): ("WARNING",  "REAL has only 6 decimal digits of precision",
                                    "Use NUMERIC(p,s) for financial data"),
        # Oracle-specific
        ("number",    "postgres"): ("INFO",     "Oracle NUMBER maps to NUMERIC in PostgreSQL",
                                    "Verify precision/scale; bare NUMBER() maps to NUMERIC(38,10)"),
        ("varchar2",  "postgres"): ("INFO",     "Oracle VARCHAR2 maps to VARCHAR in PostgreSQL",
                                    "No action needed; max 32767 chars is within PostgreSQL limits"),
        ("clob",      "postgres"): ("WARNING",  "Oracle CLOB maps to TEXT in PostgreSQL",
                                    "TEXT has no size limit but LOB streaming is required for large values"),
        ("blob",      "postgres"): ("WARNING",  "Oracle BLOB maps to BYTEA in PostgreSQL",
                                    "BYTEA stores full binary; ensure loader uses Binary protocol"),
        ("nclob",     "postgres"): ("WARNING",  "Oracle NCLOB maps to TEXT in PostgreSQL",
                                    "Verify encoding; Oracle NCLOB uses AL16UTF16, PostgreSQL uses UTF-8"),
        ("xmltype",   "postgres"): ("CRITICAL", "Oracle XMLTYPE has no direct PostgreSQL equivalent",
                                    "Use XML type (PostgreSQL 8.3+) or TEXT; xpath() function available"),
        ("sdo_geometry","postgres"):("CRITICAL","Oracle SDO_GEOMETRY requires PostGIS extension",
                                    "Install PostGIS and map to geometry/geography types"),
        ("rowid",     "postgres"): ("CRITICAL", "Oracle ROWID has no PostgreSQL equivalent",
                                    "Remove ROWID columns; use ctid (internal) or add a SERIAL PK"),
        # SQL Server
        ("bit",       "postgres"): ("INFO",     "MSSQL BIT maps to BOOLEAN in PostgreSQL",
                                    "Replace BIT(1) with BOOLEAN; 0→false, 1→true"),
        ("uniqueidentifier","postgres"):("INFO","MSSQL UNIQUEIDENTIFIER maps to UUID in PostgreSQL",
                                    "Use UUID type; gen_random_uuid() for new values"),
        ("nvarchar",  "postgres"): ("INFO",     "MSSQL NVARCHAR maps to VARCHAR in PostgreSQL",
                                    "PostgreSQL stores all strings as UTF-8 natively"),
        ("text",      "postgres"): ("INFO",     "MSSQL TEXT (deprecated) maps to TEXT in PostgreSQL",
                                    "No action needed"),
        ("image",     "postgres"): ("WARNING",  "MSSQL IMAGE maps to BYTEA in PostgreSQL",
                                    "IMAGE is deprecated in MSSQL; confirm binary content type"),
        ("money",     "postgres"): ("WARNING",  "MSSQL MONEY has limited precision",
                                    "Use NUMERIC(19,4) for financial accuracy instead of MONEY type"),
        ("smallmoney","postgres"): ("WARNING",  "MSSQL SMALLMONEY maps to NUMERIC(10,4)",
                                    "Use NUMERIC(10,4) for precision guarantee"),
        ("datetime",  "postgres"): ("INFO",     "MSSQL DATETIME maps to TIMESTAMP in PostgreSQL",
                                    "Verify timezone handling; consider TIMESTAMPTZ if tz-aware"),
        ("datetime2", "postgres"): ("INFO",     "MSSQL DATETIME2 maps to TIMESTAMP(7) in PostgreSQL",
                                    "PostgreSQL TIMESTAMP has max 6 fractional digits; sub-microsecond is truncated"),
        ("datetimeoffset","postgres"):("INFO",  "MSSQL DATETIMEOFFSET maps to TIMESTAMPTZ in PostgreSQL",
                                    "TIMESTAMPTZ stores in UTC and displays in session timezone"),
        ("geography", "postgres"): ("CRITICAL", "MSSQL GEOGRAPHY requires PostGIS",
                                    "Install PostGIS; map to geography type"),
        ("geometry",  "postgres"): ("CRITICAL", "MSSQL GEOMETRY requires PostGIS",
                                    "Install PostGIS; map to geometry type"),
        ("hierarchyid","postgres"):("CRITICAL", "MSSQL HIERARCHYID has no PostgreSQL equivalent",
                                    "Convert to LTREE (PostGIS) or store as text path"),
        # MySQL
        ("tinyint",   "postgres"): ("INFO",     "MySQL TINYINT maps to SMALLINT in PostgreSQL",
                                    "No action needed"),
        ("mediumint", "postgres"): ("INFO",     "MySQL MEDIUMINT maps to INTEGER in PostgreSQL",
                                    "No action needed"),
        ("enum",      "postgres"): ("WARNING",  "MySQL ENUM should be converted to CHECK constraint or lookup table",
                                    "Use VARCHAR + CHECK constraint or create a lookup table"),
        ("set",       "postgres"): ("WARNING",  "MySQL SET type has no PostgreSQL equivalent",
                                    "Convert to TEXT[] (array) or normalize to junction table"),
        ("year",      "postgres"): ("WARNING",  "MySQL YEAR has no PostgreSQL equivalent",
                                    "Use SMALLINT or EXTRACT(YEAR FROM date_col)"),
        ("tinytext",  "postgres"): ("INFO",     "MySQL TINYTEXT maps to TEXT in PostgreSQL",
                                    "No action needed"),
        ("mediumtext","postgres"): ("INFO",     "MySQL MEDIUMTEXT maps to TEXT in PostgreSQL",
                                    "No action needed"),
        ("longtext",  "postgres"): ("INFO",     "MySQL LONGTEXT maps to TEXT in PostgreSQL",
                                    "No action needed"),
        ("tinyblob",  "postgres"): ("INFO",     "MySQL TINYBLOB maps to BYTEA in PostgreSQL",
                                    "No action needed"),
        ("mediumblob","postgres"): ("INFO",     "MySQL MEDIUMBLOB maps to BYTEA in PostgreSQL",
                                    "No action needed"),
        ("longblob",  "postgres"): ("WARNING",  "MySQL LONGBLOB can hold up to 4 GB",
                                    "BYTEA supports up to 1 GB; use lo (large object) for larger values"),
    }

    # ── PII column name patterns ──────────────────────────────────────────
    _PII_PATTERNS = [
        "ssn", "social_security", "sin", "national_id",
        "passport", "driver_license", "credit_card", "card_number", "cvv",
        "password", "passwd", "secret", "pin",
        "date_of_birth", "dob", "birth_date",
        "salary", "wage", "income", "compensation",
        "email", "phone", "mobile", "cell", "address",
        "ip_address", "device_id", "mac_address",
    ]

    # ── Status / flag column patterns (low cardinality — index candidate) ──
    _STATUS_PATTERNS = [
        "status", "state", "flag", "active", "enabled", "deleted",
        "is_active", "is_deleted", "is_enabled", "approved", "is_",
    ]

    # ── FK-likely suffixes ────────────────────────────────────────────────
    _FK_SUFFIXES = ["_id", "_fk", "_ref", "_key", "_code"]

    # ── Date column patterns ──────────────────────────────────────────────
    _DATE_PATTERNS = [
        "date", "created", "updated", "modified", "timestamp",
        "inserted", "deleted_at", "closed_at", "opened_at",
    ]

    def __init__(self, source_db_type: str, target_db_type: str) -> None:
        self.source_db = source_db_type.lower()
        self.target_db = target_db_type.lower()
        self._reserved = self._RESERVED_WORDS.get(self.target_db, set())
        logger.debug(
            f"SchemaAdvisor initialized: {self.source_db} → {self.target_db}"
        )

    # ── Public API ────────────────────────────────────────────────────────

    def analyze(self, tables_meta: list, profiling_report=None) -> SchemaAdvisoryReport:
        """
        Analyze all tables and return a complete SchemaAdvisoryReport.

        Parameters
        ----------
        tables_meta:
            List of TableMeta or FullTableMeta objects from the source schema.
        profiling_report:
            Optional DataProfileReport; used for PII/security checks.
        """
        logger.info(
            f"SchemaAdvisor.analyze(): {len(tables_meta)} tables, "
            f"{self.source_db}→{self.target_db}"
        )
        advisories: List[Advisory] = []

        for table_meta in tables_meta:
            try:
                advisories += self._check_type_compatibility(table_meta)
                advisories += self._check_reserved_words(table_meta)
                advisories += self._check_indexing(table_meta)
                advisories += self._check_partitioning(table_meta)
                advisories += self._check_float_precision(table_meta)
                advisories += self._check_clob_text_usage(table_meta)
                advisories += self._check_timestamp_tz(table_meta)
                advisories += self._check_case_sensitivity(table_meta)
                advisories += self._check_normalization(table_meta)
                advisories += self._check_performance_tuning(table_meta)
                advisories += self._check_post_migration_health(table_meta)
            except Exception as exc:
                logger.warning(f"Advisory check failed for {table_meta.name}: {exc}")

        # Cross-table analysis (needs all tables)
        try:
            advisories += self._check_cross_table_normalization(tables_meta)
            advisories += self._check_cross_table_performance(tables_meta)
        except Exception as exc:
            logger.warning(f"Cross-table check failed: {exc}")

        if profiling_report is not None:
            try:
                advisories += self._check_pii_security(profiling_report)
            except Exception as exc:
                logger.warning(f"PII check failed: {exc}")

        critical = sum(1 for a in advisories if a.level == AdvisoryLevel.CRITICAL)
        warning  = sum(1 for a in advisories if a.level == AdvisoryLevel.WARNING)
        info     = sum(1 for a in advisories if a.level == AdvisoryLevel.INFO)

        if critical > 0:
            risk = "CRITICAL"
        elif warning > 5:
            risk = "HIGH"
        elif warning > 0:
            risk = "MEDIUM"
        else:
            risk = "LOW"

        effort = self._estimate_effort(advisories)

        report = SchemaAdvisoryReport(
            source_db_type=self.source_db,
            target_db_type=self.target_db,
            advisories=advisories,
            critical_count=critical,
            warning_count=warning,
            info_count=info,
            overall_risk=risk,
            estimated_effort_hours=effort,
            generated_at=datetime.utcnow(),
        )
        logger.success(
            f"Advisory complete: {len(advisories)} advisories, risk={risk}"
        )
        return report

    # ── Check methods ─────────────────────────────────────────────────────

    def _check_type_compatibility(self, table_meta) -> List[Advisory]:
        """
        Generate advisories for columns whose source type has a known
        compatibility issue with the target DB.
        """
        advisories: List[Advisory] = []
        table = table_meta.name.upper()

        for col in table_meta.columns:
            col_type_lower = col.data_type.lower()

            # Walk all registered rules and match on keyword substring
            for (src_keyword, tgt_db), (lvl_str, desc, rec) in self._TYPE_COMPAT.items():
                if tgt_db != self.target_db:
                    continue
                if src_keyword not in col_type_lower:
                    continue

                level = AdvisoryLevel[lvl_str]

                # Build example SQL
                example_sql = self._example_type_sql(
                    table, col.name, col.data_type, rec, level
                )

                impact = "HIGH" if level == AdvisoryLevel.CRITICAL else (
                    "MEDIUM" if level == AdvisoryLevel.WARNING else "LOW"
                )
                auto_fix = level == AdvisoryLevel.INFO

                advisories.append(Advisory(
                    id=f"TYPE-{uuid.uuid4().hex[:8].upper()}",
                    level=level,
                    category=AdvisoryCategory.DATA_TYPE,
                    table_name=table,
                    column_name=col.name.upper(),
                    title=desc,
                    description=(
                        f"Column {table}.{col.name.upper()} has type "
                        f"'{col.data_type}' which requires attention when "
                        f"migrating to {self.target_db.upper()}."
                    ),
                    recommendation=rec,
                    example_sql=example_sql,
                    estimated_impact=impact,
                    auto_fixable=auto_fix,
                ))
                break  # only first matching rule per column

        return advisories

    def _check_reserved_words(self, table_meta) -> List[Advisory]:
        """Check table and column names against target DB reserved words."""
        advisories: List[Advisory] = []
        if not self._reserved:
            return advisories

        table_lower = table_meta.name.lower()
        table_upper = table_meta.name.upper()

        # Check table name
        if table_lower in self._reserved:
            advisories.append(Advisory(
                id=f"RES-{uuid.uuid4().hex[:8].upper()}",
                level=AdvisoryLevel.CRITICAL,
                category=AdvisoryCategory.COMPATIBILITY,
                table_name=table_upper,
                column_name=None,
                title=f"Table name '{table_upper}' is a reserved word in {self.target_db.upper()}",
                description=(
                    f"The table name '{table_upper}' conflicts with a reserved keyword "
                    f"in {self.target_db.upper()}. This will cause SQL syntax errors."
                ),
                recommendation=(
                    f"Rename the table (e.g., {table_upper}S or _{table_upper}) "
                    f"or always quote the name in SQL."
                ),
                example_sql=(
                    f'-- Option A: rename\n'
                    f'ALTER TABLE {table_upper} RENAME TO {table_upper}S;\n\n'
                    f'-- Option B: always quote\n'
                    f'SELECT * FROM "{table_upper}";'
                ),
                estimated_impact="HIGH",
                auto_fixable=True,
            ))

        # Check column names
        for col in table_meta.columns:
            col_lower = col.name.lower()
            if col_lower in self._reserved:
                advisories.append(Advisory(
                    id=f"RES-{uuid.uuid4().hex[:8].upper()}",
                    level=AdvisoryLevel.WARNING,
                    category=AdvisoryCategory.COMPATIBILITY,
                    table_name=table_upper,
                    column_name=col.name.upper(),
                    title=(
                        f"Column '{col.name.upper()}' in {table_upper} is a "
                        f"reserved word in {self.target_db.upper()}"
                    ),
                    description=(
                        f"Column '{col.name.upper()}' conflicts with a reserved keyword. "
                        f"Unquoted references will fail."
                    ),
                    recommendation=(
                        f"Rename the column (e.g., {col.name.upper()}_VAL) "
                        f"or always use double quotes."
                    ),
                    example_sql=(
                        f'-- Always quote:\n'
                        f'SELECT "{col.name.upper()}" FROM {table_upper};\n\n'
                        f'-- Or rename:\n'
                        f'ALTER TABLE {table_upper} '
                        f'RENAME COLUMN "{col.name.upper()}" TO {col.name.upper()}_VAL;'
                    ),
                    estimated_impact="MEDIUM",
                    auto_fixable=True,
                ))

        return advisories

    def _check_indexing(self, table_meta) -> List[Advisory]:
        """
        Recommend indexes for:
        - FK-likely columns (suffix _id, _fk, etc.) with no existing index
        - Low-cardinality status/flag columns on large tables
        - Date columns frequently used in range queries
        """
        advisories: List[Advisory] = []
        table = table_meta.name.upper()
        row_count = getattr(table_meta, "row_count", 0) or 0

        # Collect existing indexed columns (if FullTableMeta)
        indexed_cols: set = set()
        existing_indexes = getattr(table_meta, "indexes", []) or []
        pk_cols = set(getattr(table_meta, "primary_key", []) or [])
        for idx in existing_indexes:
            for c in getattr(idx, "columns", []):
                indexed_cols.add(str(c).upper())
        for c in pk_cols:
            indexed_cols.add(str(c).upper())

        for col in table_meta.columns:
            col_upper = col.name.upper()
            col_lower = col.name.lower()

            # Skip already indexed columns
            if col_upper in indexed_cols:
                continue

            # FK-likely columns
            if any(col_lower.endswith(sfx) for sfx in self._FK_SUFFIXES) and row_count > 10_000:
                advisories.append(Advisory(
                    id=f"IDX-{uuid.uuid4().hex[:8].upper()}",
                    level=AdvisoryLevel.WARNING,
                    category=AdvisoryCategory.INDEXING,
                    table_name=table,
                    column_name=col_upper,
                    title=f"Missing index on FK-likely column {table}.{col_upper}",
                    description=(
                        f"{table}.{col_upper} appears to be a foreign key column "
                        f"(suffix pattern) but has no index. JOIN queries will require "
                        f"full table scans on {row_count:,} rows."
                    ),
                    recommendation=(
                        f"Add a B-tree index on {col_upper} to speed up JOIN and "
                        f"lookup queries."
                    ),
                    example_sql=(
                        f"CREATE INDEX idx_{table.lower()}_{col_lower} "
                        f"ON {table} ({col_upper});"
                    ),
                    estimated_impact="MEDIUM",
                    auto_fixable=True,
                ))

            # Status/flag columns on large tables (> 1M rows)
            elif (
                any(pat in col_lower for pat in self._STATUS_PATTERNS)
                and row_count > 1_000_000
            ):
                advisories.append(Advisory(
                    id=f"IDX-{uuid.uuid4().hex[:8].upper()}",
                    level=AdvisoryLevel.INFO,
                    category=AdvisoryCategory.INDEXING,
                    table_name=table,
                    column_name=col_upper,
                    title=f"Consider partial/bitmap index on low-cardinality column {table}.{col_upper}",
                    description=(
                        f"{table}.{col_upper} (status/flag column) on a {row_count:,}-row "
                        f"table has low cardinality. A partial index on common filter values "
                        f"can dramatically speed up filtered queries."
                    ),
                    recommendation=(
                        "Add a partial index for the most common filter value, "
                        "e.g., WHERE status = 'ACTIVE'."
                    ),
                    example_sql=(
                        f"-- Partial index example (PostgreSQL):\n"
                        f"CREATE INDEX idx_{table.lower()}_{col_lower}_active\n"
                        f"  ON {table} ({col_upper})\n"
                        f"  WHERE {col_upper} = 'ACTIVE';\n\n"
                        f"-- Or a standard index:\n"
                        f"CREATE INDEX idx_{table.lower()}_{col_lower} ON {table} ({col_upper});"
                    ),
                    estimated_impact="LOW",
                    auto_fixable=True,
                ))

            # Date columns on large tables (> 100K rows)
            elif (
                any(pat in col_lower for pat in self._DATE_PATTERNS)
                and ("date" in col.data_type.lower() or "time" in col.data_type.lower())
                and row_count > 100_000
            ):
                advisories.append(Advisory(
                    id=f"IDX-{uuid.uuid4().hex[:8].upper()}",
                    level=AdvisoryLevel.INFO,
                    category=AdvisoryCategory.INDEXING,
                    table_name=table,
                    column_name=col_upper,
                    title=f"Consider index on date column {table}.{col_upper}",
                    description=(
                        f"{table}.{col_upper} is a date/timestamp column on a "
                        f"{row_count:,}-row table. Date range queries without an index "
                        f"will scan all rows."
                    ),
                    recommendation=(
                        f"Add an index on {col_upper} to support range queries "
                        f"(BETWEEN, >, <)."
                    ),
                    example_sql=(
                        f"CREATE INDEX idx_{table.lower()}_{col_lower} "
                        f"ON {table} ({col_upper});"
                    ),
                    estimated_impact="MEDIUM",
                    auto_fixable=True,
                ))

        return advisories

    def _check_partitioning(self, table_meta) -> List[Advisory]:
        """
        Recommend partitioning for tables with > 100M rows or > 10 GB.
        Suggests RANGE partitioning on date columns, HASH on PK otherwise.
        """
        advisories: List[Advisory] = []
        table = table_meta.name.upper()
        row_count = getattr(table_meta, "row_count", 0) or 0
        size_bytes = getattr(table_meta, "size_bytes", 0) or 0
        size_gb = size_bytes / (1024 ** 3)

        if row_count < 100_000_000 and size_gb < 10:
            return advisories

        # Look for a date column to use for RANGE partitioning
        date_col = None
        for col in table_meta.columns:
            col_lower = col.name.lower()
            col_type = col.data_type.lower()
            if any(pat in col_lower for pat in self._DATE_PATTERNS) and (
                "date" in col_type or "time" in col_type
            ):
                date_col = col.name.upper()
                break

        pk_cols = list(getattr(table_meta, "primary_key", []) or [])

        if date_col:
            partition_sql = (
                f"-- PostgreSQL declarative partitioning by {date_col}:\n"
                f"CREATE TABLE {table}_PART\n"
                f"  (LIKE {table} INCLUDING ALL)\n"
                f"  PARTITION BY RANGE ({date_col});\n\n"
                f"CREATE TABLE {table}_2023\n"
                f"  PARTITION OF {table}_PART\n"
                f"  FOR VALUES FROM ('2023-01-01') TO ('2024-01-01');\n\n"
                f"CREATE TABLE {table}_2024\n"
                f"  PARTITION OF {table}_PART\n"
                f"  FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');"
            )
            recommendation = (
                f"Partition {table} by RANGE on {date_col} (e.g., monthly or yearly). "
                f"This improves query performance and allows partition pruning."
            )
        elif pk_cols:
            pk_col = pk_cols[0].upper() if pk_cols else "ID"
            partition_sql = (
                f"-- PostgreSQL HASH partitioning on PK:\n"
                f"CREATE TABLE {table}_PART\n"
                f"  (LIKE {table} INCLUDING ALL)\n"
                f"  PARTITION BY HASH ({pk_col});\n\n"
                f"CREATE TABLE {table}_P0 PARTITION OF {table}_PART\n"
                f"  FOR VALUES WITH (MODULUS 4, REMAINDER 0);\n"
                f"CREATE TABLE {table}_P1 PARTITION OF {table}_PART\n"
                f"  FOR VALUES WITH (MODULUS 4, REMAINDER 1);\n"
                f"CREATE TABLE {table}_P2 PARTITION OF {table}_PART\n"
                f"  FOR VALUES WITH (MODULUS 4, REMAINDER 2);\n"
                f"CREATE TABLE {table}_P3 PARTITION OF {table}_PART\n"
                f"  FOR VALUES WITH (MODULUS 4, REMAINDER 3);"
            )
            recommendation = (
                f"Partition {table} using HASH on primary key {pk_col} (4–8 partitions). "
                f"This enables parallel scans and reduces lock contention."
            )
        else:
            partition_sql = (
                f"-- Add a surrogate key first:\n"
                f"ALTER TABLE {table} ADD COLUMN id BIGSERIAL PRIMARY KEY;\n"
                f"-- Then partition by HASH on id."
            )
            recommendation = (
                f"Add a surrogate PK to {table} then apply HASH partitioning."
            )

        size_label = (
            f"{row_count:,} rows" if row_count >= 100_000_000 else f"{size_gb:.1f} GB"
        )
        advisories.append(Advisory(
            id=f"PART-{uuid.uuid4().hex[:8].upper()}",
            level=AdvisoryLevel.WARNING,
            category=AdvisoryCategory.PARTITIONING,
            table_name=table,
            column_name=date_col,
            title=f"Large table {table} ({size_label}) should be partitioned",
            description=(
                f"Table {table} has {size_label}. Without partitioning, "
                f"full-table scans and maintenance operations (VACUUM, ANALYZE) "
                f"will be slow on the target database."
            ),
            recommendation=recommendation,
            example_sql=partition_sql,
            estimated_impact="HIGH",
            auto_fixable=False,
        ))

        return advisories

    def _check_float_precision(self, table_meta) -> List[Advisory]:
        """
        Warn when FLOAT/REAL/DOUBLE are used for columns whose names suggest
        financial or precise measurements (salary, price, amount, rate, etc.).
        """
        advisories: List[Advisory] = []
        table = table_meta.name.upper()

        financial_patterns = [
            "price", "cost", "salary", "wage", "income", "tax", "fee", "rate",
            "amount", "balance", "total", "subtotal", "discount", "charge",
            "revenue", "profit", "loss", "interest", "percent", "ratio",
        ]
        float_types = {"float", "real", "double", "binary_float", "binary_double"}

        for col in table_meta.columns:
            col_lower = col.name.lower()
            col_type_lower = col.data_type.lower()

            is_float_type = any(ft in col_type_lower for ft in float_types)
            is_financial   = any(pat in col_lower for pat in financial_patterns)

            if not is_float_type:
                continue

            level = AdvisoryLevel.WARNING if is_financial else AdvisoryLevel.INFO
            impact = "HIGH" if is_financial else "LOW"

            target_type = "NUMERIC(15,2)" if self.target_db in ("postgres", "mssql") else "NUMBER(15,2)"

            advisories.append(Advisory(
                id=f"PREC-{uuid.uuid4().hex[:8].upper()}",
                level=level,
                category=AdvisoryCategory.DATA_TYPE,
                table_name=table,
                column_name=col.name.upper(),
                title=f"FLOAT precision loss risk on {table}.{col.name.upper()}",
                description=(
                    f"Column {table}.{col.name.upper()} uses {col.data_type.upper()} "
                    f"which is an approximate numeric type. Floating-point arithmetic can "
                    f"introduce rounding errors — especially dangerous for "
                    + ("financial data." if is_financial else "precise measurements.")
                ),
                recommendation=(
                    f"Change type to {target_type} to guarantee exact decimal arithmetic. "
                    f"FLOAT/DOUBLE should only be used for scientific/engineering values "
                    f"where small rounding errors are acceptable."
                ),
                example_sql=(
                    f"ALTER TABLE {table}\n"
                    f"  ALTER COLUMN {col.name.upper()} TYPE {target_type};"
                    if self.target_db == "postgres" else
                    f"ALTER TABLE {table}\n"
                    f"  MODIFY {col.name.upper()} {target_type};"
                ),
                estimated_impact=impact,
                auto_fixable=True,
            ))

        return advisories

    def _check_clob_text_usage(self, table_meta) -> List[Advisory]:
        """
        Warn about CLOB/BLOB/TEXT/NCLOB columns and their target implications.
        Also warn if VARCHAR(MAX) / VARCHAR(4000+) is used.
        """
        advisories: List[Advisory] = []
        table = table_meta.name.upper()

        lob_types = {"clob", "nclob", "blob", "mediumblob", "longblob",
                     "mediumtext", "longtext", "bytea", "image", "text"}

        for col in table_meta.columns:
            col_type_lower = col.data_type.lower()
            col_upper = col.name.upper()

            # LOB columns
            if any(lt in col_type_lower for lt in lob_types):
                target_type = "TEXT" if "text" in col_type_lower or "clob" in col_type_lower else "BYTEA"
                advisories.append(Advisory(
                    id=f"LOB-{uuid.uuid4().hex[:8].upper()}",
                    level=AdvisoryLevel.WARNING,
                    category=AdvisoryCategory.PERFORMANCE,
                    table_name=table,
                    column_name=col_upper,
                    title=f"LOB column {table}.{col_upper} requires streaming during migration",
                    description=(
                        f"Column {table}.{col_upper} ({col.data_type.upper()}) contains "
                        f"large object data. Standard row-by-row copy may exhaust memory. "
                        f"The migration engine must use LOB streaming mode."
                    ),
                    recommendation=(
                        f"Enable LOB streaming in migration settings. "
                        f"Target type: {target_type}. "
                        f"Reduce batch size for this table (recommended: 500–1000 rows)."
                    ),
                    example_sql=(
                        f"-- Ensure target column is correctly typed:\n"
                        f"ALTER TABLE {table} ALTER COLUMN {col_upper} TYPE {target_type};"
                        if self.target_db == "postgres" else
                        f"-- Ensure target column is correctly typed:\n"
                        f"ALTER TABLE {table} MODIFY {col_upper} {target_type};"
                    ),
                    estimated_impact="MEDIUM",
                    auto_fixable=False,
                ))

            # Large VARCHAR — check for VARCHAR(MAX) or very long lengths
            elif "varchar" in col_type_lower or "nvarchar" in col_type_lower:
                length = col.length or 0
                if length == -1 or length > 8000:  # -1 = MAX in MSSQL
                    advisories.append(Advisory(
                        id=f"LOB-{uuid.uuid4().hex[:8].upper()}",
                        level=AdvisoryLevel.INFO,
                        category=AdvisoryCategory.DATA_TYPE,
                        table_name=table,
                        column_name=col_upper,
                        title=f"VARCHAR(MAX) on {table}.{col_upper} maps to TEXT in target",
                        description=(
                            f"Column {table}.{col_upper} is declared as "
                            f"{col.data_type}({length if length != -1 else 'MAX'}). "
                            f"In {self.target_db.upper()} this will map to TEXT (unbounded). "
                            f"This is fine but note that TEXT columns cannot be indexed with "
                            f"a standard B-tree index without a length prefix."
                        ),
                        recommendation=(
                            "Map to TEXT. If this column is used in equality lookups, "
                            "consider adding a hash index or using a functional index."
                        ),
                        example_sql=(
                            f"CREATE INDEX idx_{table.lower()}_{col.name.lower()}_hash\n"
                            f"  ON {table} USING HASH ({col_upper});"
                        ),
                        estimated_impact="LOW",
                        auto_fixable=True,
                    ))

        return advisories

    def _check_timestamp_tz(self, table_meta) -> List[Advisory]:
        """
        Warn when timestamp columns do not carry timezone info and the
        target is PostgreSQL (which distinguishes TIMESTAMP vs TIMESTAMPTZ).
        """
        advisories: List[Advisory] = []
        table = table_meta.name.upper()

        tz_sensitive_targets = {"postgres", "oracle"}
        if self.target_db not in tz_sensitive_targets:
            return advisories

        for col in table_meta.columns:
            col_type_lower = col.data_type.lower()
            col_upper = col.name.upper()

            # Already timezone-aware types — skip
            if "with time zone" in col_type_lower or "timestamptz" in col_type_lower:
                continue

            if "timestamp" in col_type_lower or "datetime" in col_type_lower:
                advisories.append(Advisory(
                    id=f"TZ-{uuid.uuid4().hex[:8].upper()}",
                    level=AdvisoryLevel.INFO,
                    category=AdvisoryCategory.COMPATIBILITY,
                    table_name=table,
                    column_name=col_upper,
                    title=f"Timestamp column {table}.{col_upper} has no timezone info",
                    description=(
                        f"Column {table}.{col_upper} ({col.data_type}) does not carry "
                        f"timezone information. If your application operates across timezones, "
                        f"migrating as plain TIMESTAMP may cause incorrect time display."
                    ),
                    recommendation=(
                        "If the data is stored in UTC or a known timezone, map to "
                        "TIMESTAMPTZ (PostgreSQL) and set the session timezone before "
                        "loading. Otherwise keep as TIMESTAMP and document the assumed timezone."
                    ),
                    example_sql=(
                        f"-- Convert to TIMESTAMPTZ (assumes source data is UTC):\n"
                        f"ALTER TABLE {table}\n"
                        f"  ALTER COLUMN {col_upper} TYPE TIMESTAMPTZ\n"
                        f"  USING {col_upper} AT TIME ZONE 'UTC';"
                        if self.target_db == "postgres" else
                        f"-- Oracle: use TIMESTAMP WITH TIME ZONE:\n"
                        f"ALTER TABLE {table} MODIFY {col_upper} TIMESTAMP WITH TIME ZONE;"
                    ),
                    estimated_impact="LOW",
                    auto_fixable=False,
                ))

        return advisories

    def _check_case_sensitivity(self, table_meta) -> List[Advisory]:
        """
        Warn about Oracle's default UPPER-case naming when migrating to
        PostgreSQL (which lower-cases unquoted identifiers).
        """
        advisories: List[Advisory] = []
        table = table_meta.name

        # Only relevant for Oracle → case-sensitive targets
        if self.source_db != "oracle":
            return advisories

        # Oracle stores all unquoted identifiers in UPPER CASE
        # PostgreSQL folds unquoted identifiers to lower case
        # If the source uses mixed-case quoted identifiers it needs quoting in target

        has_mixed = any(
            c != c.upper() and c != c.lower()
            for c in table
        ) or any(
            any(c != c.upper() and c != c.lower() for c in col.name)
            for col in table_meta.columns
        )

        if has_mixed:
            advisories.append(Advisory(
                id=f"CASE-{uuid.uuid4().hex[:8].upper()}",
                level=AdvisoryLevel.WARNING,
                category=AdvisoryCategory.COMPATIBILITY,
                table_name=table.upper(),
                column_name=None,
                title=f"Mixed-case Oracle identifiers in {table.upper()} will change behaviour in {self.target_db.upper()}",
                description=(
                    f"Oracle stores identifiers as UPPER CASE by default. "
                    f"Table or column names with mixed case require double-quoting "
                    f"in both Oracle and the target database."
                ),
                recommendation=(
                    "Standardize all identifiers to lowercase (PostgreSQL convention) "
                    "during migration. Update application queries accordingly."
                ),
                example_sql=(
                    f'-- PostgreSQL: unquoted names are lower-case\n'
                    f'SELECT * FROM {table.lower()};\n\n'
                    f'-- If you keep mixed-case, always quote:\n'
                    f'SELECT * FROM "{table}";'
                ),
                estimated_impact="MEDIUM",
                auto_fixable=True,
            ))

        # Even if all upper-case, warn about column name casing
        if self.target_db == "postgres":
            advisories.append(Advisory(
                id=f"CASE-{uuid.uuid4().hex[:8].upper()}",
                level=AdvisoryLevel.INFO,
                category=AdvisoryCategory.COMPATIBILITY,
                table_name=table.upper(),
                column_name=None,
                title=f"Oracle UPPER-case names will be lower-cased in PostgreSQL",
                description=(
                    f"Oracle identifiers (e.g., EMPLOYEE_ID, FIRST_NAME) will be stored "
                    f"as lowercase in PostgreSQL (employee_id, first_name). "
                    f"Applications using uppercase identifiers must update their queries."
                ),
                recommendation=(
                    "Review all application queries for hardcoded UPPER-case table/column "
                    "names. PostgreSQL is case-insensitive for unquoted identifiers, "
                    "but conventions differ — standardize to lowercase."
                ),
                example_sql=(
                    f"-- Both work in PostgreSQL (unquoted):\n"
                    f"SELECT EMPLOYEE_ID FROM employees;  -- OK\n"
                    f"SELECT employee_id FROM employees;  -- OK (same column)\n\n"
                    f"-- Quoted names ARE case-sensitive:\n"
                    f'SELECT "EMPLOYEE_ID" FROM employees;  -- ERROR if stored as employee_id'
                ),
                estimated_impact="LOW",
                auto_fixable=False,
            ))

        return advisories

    def _check_pii_security(self, profiling_report) -> List[Advisory]:
        """
        Generate SECURITY advisories for columns that appear to contain PII
        based on the data profiling report's column names.
        """
        advisories: List[Advisory] = []

        # profiling_report may be a DataProfileReport or dict
        # Try dict-like access first, then attribute access
        tables: dict = {}
        if hasattr(profiling_report, "tables"):
            tables = profiling_report.tables or {}
        elif isinstance(profiling_report, dict):
            tables = profiling_report

        for tname, tdata in tables.items():
            table_upper = tname.upper()
            cols = []
            if hasattr(tdata, "columns"):
                cols = list(tdata.columns.keys() if isinstance(tdata.columns, dict)
                            else tdata.columns)
            elif isinstance(tdata, dict):
                cols = list(tdata.get("columns", {}).keys())

            for col_name in cols:
                col_lower = col_name.lower()
                if any(pat in col_lower for pat in self._PII_PATTERNS):
                    # Determine which PII category
                    pii_cat = "sensitive personal data"
                    if any(p in col_lower for p in ("password", "passwd", "secret", "pin")):
                        pii_cat = "CREDENTIAL / SECRET"
                        level = AdvisoryLevel.CRITICAL
                    elif any(p in col_lower for p in ("ssn", "social_security", "passport", "national_id")):
                        pii_cat = "GOVERNMENT IDENTIFIER"
                        level = AdvisoryLevel.CRITICAL
                    elif any(p in col_lower for p in ("credit_card", "card_number", "cvv")):
                        pii_cat = "PAYMENT CARD DATA (PCI-DSS)"
                        level = AdvisoryLevel.CRITICAL
                    elif any(p in col_lower for p in ("salary", "wage", "income", "compensation")):
                        pii_cat = "FINANCIAL / COMPENSATION DATA"
                        level = AdvisoryLevel.WARNING
                    else:
                        level = AdvisoryLevel.WARNING

                    advisories.append(Advisory(
                        id=f"SEC-{uuid.uuid4().hex[:8].upper()}",
                        level=level,
                        category=AdvisoryCategory.SECURITY,
                        table_name=table_upper,
                        column_name=col_name.upper(),
                        title=f"PII detected: {table_upper}.{col_name.upper()} — {pii_cat}",
                        description=(
                            f"Column {table_upper}.{col_name.upper()} appears to contain "
                            f"{pii_cat}. Ensure data is handled according to your "
                            f"organization's privacy and compliance requirements "
                            f"(GDPR, HIPAA, PCI-DSS)."
                        ),
                        recommendation=(
                            "Before migrating: (1) Confirm data classification with DPO/security team. "
                            "(2) Apply encryption at rest on target column. "
                            "(3) Mask/pseudonymize in non-production environments. "
                            "(4) Audit access controls post-migration."
                        ),
                        example_sql=(
                            f"-- PostgreSQL: enable pgcrypto for column-level encryption:\n"
                            f"CREATE EXTENSION IF NOT EXISTS pgcrypto;\n\n"
                            f"-- Encrypt on insert:\n"
                            f"INSERT INTO {table_upper} ({col_name.upper()}, ...)\n"
                            f"VALUES (pgp_sym_encrypt('value', 'passphrase'), ...);\n\n"
                            f"-- Or use row-level security:\n"
                            f"ALTER TABLE {table_upper} ENABLE ROW LEVEL SECURITY;"
                        ),
                        estimated_impact="HIGH",
                        auto_fixable=False,
                    ))

        return advisories

    def _estimate_effort(self, advisories: List[Advisory]) -> float:
        """
        Estimate remediation effort in hours based on advisory severity,
        category, and auto-fixability.
        """
        effort = 0.0

        for a in advisories:
            if a.auto_fixable:
                effort += 0.1
            elif a.level == AdvisoryLevel.CRITICAL:
                if a.category == AdvisoryCategory.SECURITY:
                    effort += 8.0
                elif a.category == AdvisoryCategory.DATA_TYPE:
                    effort += 4.0
                else:
                    effort += 6.0
            elif a.level == AdvisoryLevel.WARNING:
                if a.category == AdvisoryCategory.PARTITIONING:
                    effort += 4.0
                elif a.category == AdvisoryCategory.DATA_TYPE:
                    effort += 1.0
                else:
                    effort += 0.5
            else:  # INFO
                effort += 0.25

        return round(effort, 1)

    # ── Internal helpers ──────────────────────────────────────────────────

    def _example_type_sql(
        self,
        table: str,
        col: str,
        src_type: str,
        recommendation: str,
        level: AdvisoryLevel,
    ) -> str:
        """Build a concise example DDL for a type-change advisory."""
        # Extract the recommended target type from the recommendation string
        import re as _re
        match = _re.search(r"(NUMERIC\(\d+,\d+\)|NUMBER\(\d+,\d+\)|TEXT|BYTEA|BOOLEAN|UUID|XML|SMALLINT|INTEGER|BIGINT|VARCHAR\(\d+\)|TIMESTAMPTZ|TIMESTAMP WITH TIME ZONE)", recommendation)
        if match:
            target_type = match.group(1)
        else:
            target_type = "TEXT"  # safe fallback

        if self.target_db == "postgres":
            return (
                f"-- Change column type:\n"
                f"ALTER TABLE {table}\n"
                f"  ALTER COLUMN {col} TYPE {target_type};"
            )
        elif self.target_db == "oracle":
            return f"ALTER TABLE {table} MODIFY {col} {target_type};"
        elif self.target_db == "mysql":
            return f"ALTER TABLE {table} MODIFY COLUMN {col} {target_type};"
        elif self.target_db == "mssql":
            return f"ALTER TABLE {table} ALTER COLUMN {col} {target_type};"
        else:
            return f"ALTER TABLE {table} ALTER COLUMN {col} TYPE {target_type};"

    # ══════════════════════════════════════════════════════════════════════
    # NORMALIZATION ANALYSIS — detect 1NF/2NF/3NF violations
    # ══════════════════════════════════════════════════════════════════════

    def _check_normalization(self, table_meta) -> List[Advisory]:
        """Detect normalization violations per table."""
        advisories = []
        tbl = table_meta.name
        cols = getattr(table_meta, "columns", [])
        col_names = [c.name.upper() for c in cols]
        col_types = {c.name.upper(): (c.data_type or "").upper() for c in cols}

        # ── 1NF: Repeating groups / multi-value columns ───────────
        # Detect columns named col1, col2, col3... (repeating groups)
        import re
        base_names: Dict[str, list] = {}
        for cn in col_names:
            m = re.match(r'^(.+?)(\d+)$', cn)
            if m:
                base_names.setdefault(m.group(1), []).append(cn)
        for base, repeated in base_names.items():
            if len(repeated) >= 3:
                advisories.append(Advisory(
                    id=str(uuid.uuid4())[:8],
                    level=AdvisoryLevel.WARNING,
                    category=AdvisoryCategory.NORMALIZATION,
                    table_name=tbl, column_name=", ".join(repeated[:5]),
                    title=f"1NF Violation: Repeating group ({base}1, {base}2, ...)",
                    description=(
                        f"Table {tbl} has {len(repeated)} columns following the pattern "
                        f"{base}1, {base}2, etc. This violates First Normal Form (1NF). "
                        f"Repeating groups should be moved to a separate child table."
                    ),
                    recommendation=(
                        f"Create a child table '{tbl}_{base.lower().rstrip('_')}s' with a FK "
                        f"back to {tbl}. Move the repeating values into rows."
                    ),
                    example_sql=(
                        f"CREATE TABLE {tbl}_{base.lower().rstrip('_')}s (\n"
                        f"  id SERIAL PRIMARY KEY,\n"
                        f"  {tbl.lower()}_id INTEGER REFERENCES {tbl}(id),\n"
                        f"  {base.lower().rstrip('_')}_value TEXT\n);"
                    ),
                    estimated_impact="MEDIUM",
                    auto_fixable=False,
                ))

        # Detect CSV/delimited data in TEXT/VARCHAR columns
        for cn in col_names:
            dt = col_types.get(cn, "")
            if any(k in cn for k in ["LIST", "CSV", "TAGS", "CATEGORIES", "ITEMS"]):
                if "TEXT" in dt or "VARCHAR" in dt or "CLOB" in dt:
                    advisories.append(Advisory(
                        id=str(uuid.uuid4())[:8],
                        level=AdvisoryLevel.WARNING,
                        category=AdvisoryCategory.NORMALIZATION,
                        table_name=tbl, column_name=cn,
                        title=f"1NF Violation: Possible multi-value column ({cn})",
                        description=(
                            f"Column {cn} appears to store multiple values (CSV/list) "
                            f"in a single field. This violates 1NF atomicity."
                        ),
                        recommendation="Split into a junction/bridge table with one row per value.",
                        example_sql=f"-- Extract values from {cn} into a separate table",
                        estimated_impact="MEDIUM",
                        auto_fixable=False,
                    ))

        # ── 2NF: Partial dependencies (composite PK with non-key depending on part) ──
        pk_cols = getattr(table_meta, "primary_key", [])
        if len(pk_cols) >= 2:
            non_pk = [c for c in col_names if c not in [p.upper() for p in pk_cols]]
            # Heuristic: if column name contains a PK part name, likely partial dependency
            for npk in non_pk:
                for pkc in pk_cols:
                    if pkc.upper() in npk and npk != pkc.upper():
                        advisories.append(Advisory(
                            id=str(uuid.uuid4())[:8],
                            level=AdvisoryLevel.INFO,
                            category=AdvisoryCategory.NORMALIZATION,
                            table_name=tbl, column_name=npk,
                            title=f"Possible 2NF Violation: {npk} may depend on partial key {pkc}",
                            description=(
                                f"Table {tbl} has a composite PK ({', '.join(pk_cols)}). "
                                f"Column {npk} name suggests it may depend only on {pkc}, "
                                f"not the full composite key. Review for partial dependency."
                            ),
                            recommendation=f"If {npk} depends only on {pkc}, move it to a separate table keyed by {pkc}.",
                            example_sql="-- Review: does this column depend on the full composite key?",
                            estimated_impact="LOW",
                            auto_fixable=False,
                        ))

        # ── 3NF: Transitive dependencies ──────────────────────────
        # Detect columns that look like they belong to another entity
        _entity_hints = {
            "NAME": ["_NAME", "_TITLE", "_LABEL"],
            "ADDRESS": ["_ADDRESS", "_ADDR", "_STREET", "_CITY", "_STATE", "_ZIP", "_POSTAL", "_COUNTRY"],
            "CONTACT": ["_PHONE", "_EMAIL", "_FAX", "_MOBILE"],
        }
        for entity, suffixes in _entity_hints.items():
            found = [cn for cn in col_names if any(cn.endswith(s) for s in suffixes)]
            id_col = next((cn for cn in col_names if cn.endswith(f"_{entity}_ID") or cn == f"{entity}_ID"), None)
            if len(found) >= 2 and id_col:
                advisories.append(Advisory(
                    id=str(uuid.uuid4())[:8],
                    level=AdvisoryLevel.INFO,
                    category=AdvisoryCategory.NORMALIZATION,
                    table_name=tbl, column_name=", ".join(found[:4]),
                    title=f"Possible 3NF Violation: {entity} attributes embedded in {tbl}",
                    description=(
                        f"Table {tbl} has {entity}_ID plus {len(found)} {entity}-related columns "
                        f"({', '.join(found[:3])}). These may be transitively dependent on "
                        f"{entity}_ID rather than the primary key of {tbl}."
                    ),
                    recommendation=f"Consider extracting {entity} attributes into a separate {entity.lower()}s table.",
                    example_sql=f"-- Move {', '.join(found[:3])} to a {entity.lower()}s table referenced by {id_col}",
                    estimated_impact="LOW",
                    auto_fixable=False,
                ))

        # ── Wide table warning ────────────────────────────────────
        if len(cols) > 30:
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.WARNING,
                category=AdvisoryCategory.NORMALIZATION,
                table_name=tbl, column_name=None,
                title=f"Wide Table: {tbl} has {len(cols)} columns",
                description=(
                    f"Table {tbl} has {len(cols)} columns, which often indicates "
                    f"denormalization or a \"god table\" anti-pattern. Consider splitting "
                    f"into related tables for better maintainability and performance."
                ),
                recommendation="Analyze column groups and extract related columns into separate tables.",
                example_sql="-- Review column groups for potential table extraction",
                estimated_impact="MEDIUM",
                auto_fixable=False,
            ))

        return advisories

    def _check_cross_table_normalization(self, tables_meta: list) -> List[Advisory]:
        """Cross-table normalization analysis."""
        advisories = []

        # Detect duplicate column patterns across tables (denormalization)
        col_signatures: Dict[str, list] = {}
        for tm in tables_meta:
            cols = getattr(tm, "columns", [])
            for c in cols:
                cn = c.name.upper()
                if cn not in ("ID", "CREATED_AT", "UPDATED_AT", "STATUS", "NAME"):
                    col_signatures.setdefault(cn, []).append(tm.name)

        for cn, tables in col_signatures.items():
            if len(tables) >= 3 and not cn.endswith("_ID"):
                advisories.append(Advisory(
                    id=str(uuid.uuid4())[:8],
                    level=AdvisoryLevel.INFO,
                    category=AdvisoryCategory.NORMALIZATION,
                    table_name=", ".join(tables[:4]), column_name=cn,
                    title=f"Possible Denormalization: Column '{cn}' appears in {len(tables)} tables",
                    description=(
                        f"Column '{cn}' is duplicated across {len(tables)} tables "
                        f"({', '.join(tables[:4])}). This may indicate denormalization "
                        f"where a lookup/reference table should be used instead."
                    ),
                    recommendation=f"Consider creating a reference table for '{cn}' values and using FK references.",
                    example_sql=f"-- Create lookup table for {cn} if values are repeated",
                    estimated_impact="LOW",
                    auto_fixable=False,
                ))

        # Tables without primary key
        for tm in tables_meta:
            pk = getattr(tm, "primary_key", [])
            if not pk:
                advisories.append(Advisory(
                    id=str(uuid.uuid4())[:8],
                    level=AdvisoryLevel.CRITICAL,
                    category=AdvisoryCategory.NORMALIZATION,
                    table_name=tm.name, column_name=None,
                    title=f"No Primary Key: {tm.name}",
                    description=f"Table {tm.name} has no primary key defined. Every table should have a PK for data integrity and performance.",
                    recommendation="Add a primary key column (SERIAL/IDENTITY or natural key).",
                    example_sql=f"ALTER TABLE {tm.name} ADD COLUMN id SERIAL PRIMARY KEY;",
                    estimated_impact="HIGH",
                    auto_fixable=True,
                ))

        return advisories

    # ══════════════════════════════════════════════════════════════════════
    # PERFORMANCE TUNING — post-migration optimization recommendations
    # ══════════════════════════════════════════════════════════════════════

    def _check_performance_tuning(self, table_meta) -> List[Advisory]:
        """Per-table performance tuning recommendations."""
        advisories = []
        tbl = table_meta.name
        row_count = getattr(table_meta, "row_count", 0) or 0
        cols = getattr(table_meta, "columns", [])
        indexes = getattr(table_meta, "indexes", [])
        fks = getattr(table_meta, "foreign_keys", [])
        idx_col_set = set()
        for idx in indexes:
            for c in getattr(idx, "columns", []):
                idx_col_set.add(c.upper())

        # ── Missing FK indexes ────────────────────────────────────
        for fk in fks:
            for fc in getattr(fk, "columns", []):
                if fc.upper() not in idx_col_set:
                    advisories.append(Advisory(
                        id=str(uuid.uuid4())[:8],
                        level=AdvisoryLevel.WARNING,
                        category=AdvisoryCategory.PERFORMANCE,
                        table_name=tbl, column_name=fc,
                        title=f"Missing Index on FK Column: {tbl}.{fc}",
                        description=(
                            f"Foreign key column {fc} on table {tbl} has no index. "
                            f"JOIN and DELETE operations on the parent table will be slow "
                            f"without an index on the FK column."
                        ),
                        recommendation=f"Create an index on {tbl}({fc}).",
                        example_sql=f'CREATE INDEX idx_{tbl.lower()}_{fc.lower()} ON "{tbl.lower()}" ("{fc.lower()}");',
                        estimated_impact="HIGH",
                        auto_fixable=True,
                    ))

        # ── Large table without partitioning hint ─────────────────
        if row_count > 10_000_000:
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.WARNING,
                category=AdvisoryCategory.PERFORMANCE,
                table_name=tbl, column_name=None,
                title=f"Large Table: {tbl} has {row_count:,} rows — consider partitioning",
                description=(
                    f"Table {tbl} has {row_count:,} rows. Tables over 10M rows benefit "
                    f"significantly from partitioning for query performance and maintenance."
                ),
                recommendation="Partition by date range (created_at) or hash (id).",
                example_sql=(
                    f"-- PostgreSQL declarative partitioning:\n"
                    f"CREATE TABLE {tbl.lower()} (\n  ...\n) PARTITION BY RANGE (created_at);\n"
                    f"CREATE TABLE {tbl.lower()}_2024 PARTITION OF {tbl.lower()}\n"
                    f"  FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');"
                ),
                estimated_impact="HIGH",
                auto_fixable=False,
            ))

        # ── Suggest covering indexes for common patterns ──────────
        date_cols = [c.name for c in cols if any(k in c.name.upper() for k in ["DATE", "CREATED", "UPDATED", "TIME", "MODIFIED"])]
        status_cols = [c.name for c in cols if any(k in c.name.upper() for k in ["STATUS", "STATE", "TYPE", "CATEGORY", "FLAG", "ACTIVE", "ENABLED"])]

        if date_cols and row_count > 100_000:
            dc = date_cols[0]
            if dc.upper() not in idx_col_set:
                advisories.append(Advisory(
                    id=str(uuid.uuid4())[:8],
                    level=AdvisoryLevel.INFO,
                    category=AdvisoryCategory.PERFORMANCE,
                    table_name=tbl, column_name=dc,
                    title=f"Consider Index on Date Column: {tbl}.{dc}",
                    description=f"Date column {dc} on large table {tbl} ({row_count:,} rows) has no index. Range queries will be slow.",
                    recommendation=f"Create index on {dc} for time-range queries.",
                    example_sql=f'CREATE INDEX idx_{tbl.lower()}_{dc.lower()} ON "{tbl.lower()}" ("{dc.lower()}");',
                    estimated_impact="MEDIUM",
                    auto_fixable=True,
                ))

        if status_cols and row_count > 100_000:
            sc = status_cols[0]
            if sc.upper() not in idx_col_set:
                advisories.append(Advisory(
                    id=str(uuid.uuid4())[:8],
                    level=AdvisoryLevel.INFO,
                    category=AdvisoryCategory.PERFORMANCE,
                    table_name=tbl, column_name=sc,
                    title=f"Consider Index on Status Column: {tbl}.{sc}",
                    description=f"Status/type column {sc} is often used in WHERE clauses. Adding an index improves filter performance.",
                    recommendation=f"Create index on {sc} (partial index if low cardinality).",
                    example_sql=f'CREATE INDEX idx_{tbl.lower()}_{sc.lower()} ON "{tbl.lower()}" ("{sc.lower()}");',
                    estimated_impact="MEDIUM",
                    auto_fixable=True,
                ))

        # ── Redundant indexes ─────────────────────────────────────
        idx_cols_list = []
        for idx in indexes:
            idx_cols = tuple(c.upper() for c in getattr(idx, "columns", []))
            idx_cols_list.append((idx.name, idx_cols))

        for i, (name_i, cols_i) in enumerate(idx_cols_list):
            for j, (name_j, cols_j) in enumerate(idx_cols_list):
                if i < j and len(cols_i) > 0 and cols_i == cols_j[:len(cols_i)] and name_i != name_j:
                    advisories.append(Advisory(
                        id=str(uuid.uuid4())[:8],
                        level=AdvisoryLevel.INFO,
                        category=AdvisoryCategory.PERFORMANCE,
                        table_name=tbl, column_name=None,
                        title=f"Redundant Index: {name_i} is prefix of {name_j}",
                        description=f"Index {name_i}({', '.join(cols_i)}) is a prefix of {name_j}({', '.join(cols_j)}). The shorter index is redundant.",
                        recommendation=f"Drop redundant index {name_i}.",
                        example_sql=f"DROP INDEX IF EXISTS {name_i};",
                        estimated_impact="LOW",
                        auto_fixable=True,
                    ))

        # ── ANALYZE recommendation ────────────────────────────────
        if row_count > 10000:
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.INFO,
                category=AdvisoryCategory.PERFORMANCE,
                table_name=tbl, column_name=None,
                title=f"Run ANALYZE After Migration: {tbl}",
                description="PostgreSQL query planner needs up-to-date statistics. Run ANALYZE after data migration for optimal query plans.",
                recommendation="Run ANALYZE on all migrated tables.",
                example_sql=f'ANALYZE "{tbl.lower()}";',
                estimated_impact="HIGH",
                auto_fixable=True,
            ))

        return advisories

    def _check_cross_table_performance(self, tables_meta: list) -> List[Advisory]:
        """Cross-table performance analysis."""
        advisories = []
        total_rows = sum(getattr(tm, "row_count", 0) or 0 for tm in tables_meta)
        total_size = sum(getattr(tm, "size_bytes", 0) or 0 for tm in tables_meta)

        # ── Connection pool sizing ────────────────────────────────
        if total_rows > 10_000_000:
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.INFO,
                category=AdvisoryCategory.PERFORMANCE,
                table_name="(global)", column_name=None,
                title="Increase shared_buffers for Large Database",
                description=f"Total database size is {total_size / 1024**3:.1f} GB with {total_rows:,} rows. Default PostgreSQL shared_buffers (128MB) is too small.",
                recommendation="Set shared_buffers to 25% of available RAM. Set effective_cache_size to 75%.",
                example_sql="ALTER SYSTEM SET shared_buffers = '4GB';\nALTER SYSTEM SET effective_cache_size = '12GB';\nSELECT pg_reload_conf();",
                estimated_impact="HIGH",
                auto_fixable=False,
            ))

        # ── Vacuum settings ───────────────────────────────────────
        if total_rows > 1_000_000:
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.INFO,
                category=AdvisoryCategory.PERFORMANCE,
                table_name="(global)", column_name=None,
                title="Tune Autovacuum for Post-Migration",
                description="After bulk loading millions of rows, autovacuum needs aggressive settings to reclaim dead tuples and update statistics promptly.",
                recommendation="Increase autovacuum_vacuum_scale_factor for large tables.",
                example_sql="ALTER TABLE large_table SET (autovacuum_vacuum_scale_factor = 0.01, autovacuum_analyze_scale_factor = 0.005);",
                estimated_impact="MEDIUM",
                auto_fixable=False,
            ))

        # ── WAL settings ──────────────────────────────────────────
        if total_size > 10 * 1024**3:  # > 10 GB
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.INFO,
                category=AdvisoryCategory.PERFORMANCE,
                table_name="(global)", column_name=None,
                title="Increase WAL Settings for Large Migration",
                description="Default WAL settings cause excessive checkpointing during large data loads.",
                recommendation="Increase max_wal_size and checkpoint_completion_target.",
                example_sql="ALTER SYSTEM SET max_wal_size = '4GB';\nALTER SYSTEM SET checkpoint_completion_target = 0.9;\nALTER SYSTEM SET wal_buffers = '64MB';",
                estimated_impact="HIGH",
                auto_fixable=False,
            ))

        return advisories

    # ══════════════════════════════════════════════════════════════════════
    # POST-MIGRATION HEALTH CHECK
    # ══════════════════════════════════════════════════════════════════════

    def _check_post_migration_health(self, table_meta) -> List[Advisory]:
        """Post-migration health check recommendations."""
        advisories = []
        tbl = table_meta.name
        cols = getattr(table_meta, "columns", [])
        fks = getattr(table_meta, "foreign_keys", [])
        triggers = getattr(table_meta, "triggers", [])
        check_constraints = getattr(table_meta, "check_constraints", [])

        # ── Orphaned FK check ─────────────────────────────────────
        if fks:
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.INFO,
                category=AdvisoryCategory.COMPATIBILITY,
                table_name=tbl, column_name=None,
                title=f"Verify FK Integrity: {tbl} ({len(fks)} foreign keys)",
                description=f"Table {tbl} has {len(fks)} foreign key constraints. After migration, verify that all FK references are valid.",
                recommendation="Run FK validation query to detect orphaned references.",
                example_sql="\n".join(
                    f'SELECT COUNT(*) FROM "{tbl.lower()}" t\n'
                    f'LEFT JOIN "{fk.ref_table.lower()}" r ON t."{fk.columns[0].lower()}" = r."{fk.ref_columns[0].lower()}"\n'
                    f'WHERE r."{fk.ref_columns[0].lower()}" IS NULL AND t."{fk.columns[0].lower()}" IS NOT NULL;\n'
                    f'-- FK: {fk.name}'
                    for fk in fks if fk.columns and fk.ref_columns
                ),
                estimated_impact="HIGH",
                auto_fixable=False,
            ))

        # ── Trigger verification ──────────────────────────────────
        if triggers:
            advisories.append(Advisory(
                id=str(uuid.uuid4())[:8],
                level=AdvisoryLevel.WARNING,
                category=AdvisoryCategory.COMPATIBILITY,
                table_name=tbl, column_name=None,
                title=f"Test Triggers: {tbl} ({len(triggers)} triggers)",
                description=(
                    f"Table {tbl} has {len(triggers)} triggers that were transpiled from "
                    f"the source database. Transpiled triggers may have subtle behavior "
                    f"differences. Test INSERT/UPDATE/DELETE operations."
                ),
                recommendation="Execute test DML operations and verify trigger behavior matches source.",
                example_sql=f'-- Test trigger on {tbl}:\nINSERT INTO "{tbl.lower()}" (...) VALUES (...);\n-- Verify trigger side effects',
                estimated_impact="HIGH",
                auto_fixable=False,
            ))

        # ── NULL columns that should have defaults ────────────────
        for c in cols:
            if c.nullable and c.name.upper() in ("STATUS", "ACTIVE", "ENABLED", "DELETED", "VISIBLE"):
                defaults = getattr(table_meta, "column_defaults", {})
                if c.name not in defaults and c.name.upper() not in {k.upper() for k in defaults}:
                    advisories.append(Advisory(
                        id=str(uuid.uuid4())[:8],
                        level=AdvisoryLevel.INFO,
                        category=AdvisoryCategory.BEST_PRACTICE if hasattr(AdvisoryCategory, 'BEST_PRACTICE') else AdvisoryCategory.COMPATIBILITY,
                        table_name=tbl, column_name=c.name,
                        title=f"Missing Default: {tbl}.{c.name} is nullable without default",
                        description=f"Column {c.name} is nullable and has no default value. Application INSERTs that omit this column will get NULL, which may cause unexpected behavior.",
                        recommendation=f"Add a DEFAULT value for {c.name}.",
                        example_sql=f"ALTER TABLE \"{tbl.lower()}\" ALTER COLUMN \"{c.name.lower()}\" SET DEFAULT 'active';",
                        estimated_impact="LOW",
                        auto_fixable=True,
                    ))

        return advisories
