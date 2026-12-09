"""
Data Profiling Engine — analyzes source data before migration.

Profiles each column with statistical metrics, PII detection, type inference,
value distributions, and outlier detection. Sample-based with configurable
sample sizes for handling large tables efficiently.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any, Optional

from loguru import logger


# ── PII detection patterns ─────────────────────────────────────────────────

_PII_PATTERNS: dict[str, re.Pattern] = {
    "email":       re.compile(r'[\w.\-]+@[\w.\-]+\.\w+', re.IGNORECASE),
    "phone":       re.compile(r'(\+\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}'),
    "ssn":         re.compile(r'\b\d{3}-\d{2}-\d{4}\b'),
    "credit_card": re.compile(r'\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b'),
    "ip_address":  re.compile(r'\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b'),
}

# Column-name based PII detection (no regex needed — just name matching)
_PII_NAME_PATTERNS: dict[str, list[str]] = {
    "date_of_birth": ["dob", "birth", "born", "birthdate", "birth_date"],
    "name":          ["name", "first", "last", "full_name", "firstname", "lastname", "fullname"],
    "address":       ["address", "street", "city", "zip", "postal", "addr", "location"],
}


# ── Dataclasses ────────────────────────────────────────────────────────────

@dataclass
class ColumnProfile:
    """Full statistical profile for a single column."""
    column_name: str
    data_type: str            # inferred type from actual values
    schema_type: str          # type from DB schema
    null_count: int
    null_pct: float
    distinct_count: int
    distinct_pct: float
    min_val: Any
    max_val: Any
    mean: Optional[float]
    median: Optional[float]
    stddev: Optional[float]
    min_length: Optional[int]   # for string columns
    max_length: Optional[int]
    avg_length: Optional[float]
    top_values: list            # [(value, count, pct), ...]
    outlier_count: int
    pii_types: list             # ['email', 'phone', etc.]
    is_pii: bool
    sample_size: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TableProfile:
    """Profile for a complete table."""
    table_name: str
    schema_name: str
    total_rows: int
    sampled_rows: int
    columns: list[ColumnProfile]
    pii_columns: list[str]
    profiling_time_seconds: float
    profiled_at: datetime

    def to_dict(self) -> dict:
        d = asdict(self)
        d["profiled_at"] = self.profiled_at.isoformat()
        return d


@dataclass
class ProfilingReport:
    """Top-level profiling report for one or more tables."""
    source_db_type: str
    source_schema: str
    tables: list[TableProfile]
    total_pii_columns: int
    high_risk_tables: list[str]   # tables with >= 3 PII columns
    generated_at: datetime

    def to_dict(self) -> dict:
        return {
            "source_db_type":    self.source_db_type,
            "source_schema":     self.source_schema,
            "tables":            [t.to_dict() for t in self.tables],
            "total_pii_columns": self.total_pii_columns,
            "high_risk_tables":  self.high_risk_tables,
            "generated_at":      self.generated_at.isoformat(),
        }

    def to_json(self) -> str:
        """Return a pretty-printed JSON string of the full report."""
        return json.dumps(self.to_dict(), indent=2, default=str)

    def summary(self) -> str:
        """Return a human-readable text summary."""
        lines = [
            f"=== Profiling Report ===",
            f"Source:        {self.source_db_type} / {self.source_schema}",
            f"Generated:     {self.generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Tables:        {len(self.tables)}",
            f"PII columns:   {self.total_pii_columns}",
            f"High-risk:     {', '.join(self.high_risk_tables) or 'None'}",
            "",
        ]
        for tbl in self.tables:
            null_cols = [c for c in tbl.columns if c.null_pct > 0.0]
            lines.append(
                f"  {tbl.table_name:30s}  rows={tbl.total_rows:>10,}  "
                f"cols={len(tbl.columns):>3}  "
                f"pii={len(tbl.pii_columns):>2}  "
                f"null_cols={len(null_cols):>3}  "
                f"sample={tbl.sampled_rows:>7,}"
            )
        return "\n".join(lines)


# ── Core profiler ──────────────────────────────────────────────────────────

class DataProfiler:
    """
    Analyzes source data before migration.

    Works with any connector that implements BaseConnector (fetchall, stream_rows,
    get_table_meta, list_tables).  All analysis is sample-based; the sample
    size is configurable per call.
    """

    def __init__(self, connector, db_type: str):
        """
        Parameters
        ----------
        connector : BaseConnector
            An already-connected source database connector.
        db_type : str
            Source database type string, e.g. 'postgres', 'oracle', 'mysql'.
        """
        self._connector = connector
        self._db_type = db_type.lower()
        logger.debug(f"DataProfiler initialised for db_type={db_type}")

    # ── Public API ──────────────────────────────────────────────────────────

    def profile_table(
        self,
        schema: str,
        table: str,
        sample_size: int = 10_000,
    ) -> TableProfile:
        """
        Profile a single table.

        Parameters
        ----------
        schema : str
            Schema/owner name.
        table : str
            Table name.
        sample_size : int
            Maximum number of rows to sample (default 10 000).

        Returns
        -------
        TableProfile
        """
        import time
        t0 = time.perf_counter()
        logger.info(f"Profiling {schema}.{table}  sample_size={sample_size:,}")

        # Retrieve metadata for column schema types
        try:
            table_meta = self._connector.get_table_meta(schema, table)
            total_rows = table_meta.row_count
            schema_types: dict[str, str] = {
                col.name: col.data_type for col in table_meta.columns
            }
        except Exception as exc:
            logger.warning(f"Could not retrieve metadata for {schema}.{table}: {exc}")
            total_rows = 0
            schema_types = {}

        # Fetch sample data
        rows, col_names = self._fetch_sample(schema, table, sample_size)
        sampled_rows = len(rows)
        logger.debug(f"  Fetched {sampled_rows:,} sample rows, {len(col_names)} columns")

        if not rows:
            logger.warning(f"No rows returned for {schema}.{table}; returning empty profile")
            return TableProfile(
                table_name=table,
                schema_name=schema,
                total_rows=total_rows,
                sampled_rows=0,
                columns=[],
                pii_columns=[],
                profiling_time_seconds=time.perf_counter() - t0,
                profiled_at=datetime.now(),
            )

        # Transpose rows → per-column value lists
        col_values: dict[str, list] = {name: [] for name in col_names}
        for row in rows:
            for idx, name in enumerate(col_names):
                col_values[name].append(row[idx] if idx < len(row) else None)

        # Profile each column
        col_profiles: list[ColumnProfile] = []
        for col_name in col_names:
            values = col_values[col_name]
            schema_type = schema_types.get(col_name, "UNKNOWN")
            cp = self._profile_column(col_name, values, schema_type, sampled_rows)
            col_profiles.append(cp)

        pii_columns = [cp.column_name for cp in col_profiles if cp.is_pii]

        elapsed = time.perf_counter() - t0
        logger.success(
            f"Profiled {schema}.{table} in {elapsed:.2f}s  "
            f"pii_cols={len(pii_columns)}"
        )

        return TableProfile(
            table_name=table,
            schema_name=schema,
            total_rows=total_rows if total_rows > 0 else sampled_rows,
            sampled_rows=sampled_rows,
            columns=col_profiles,
            pii_columns=pii_columns,
            profiling_time_seconds=elapsed,
            profiled_at=datetime.now(),
        )

    def profile_schema(
        self,
        schema: str,
        tables: Optional[list] = None,
        sample_size: int = 10_000,
    ) -> ProfilingReport:
        """
        Profile all (or selected) tables in a schema.

        Parameters
        ----------
        schema : str
            Schema/owner name.
        tables : list[str], optional
            Subset of table names to profile.  Profiles all tables if None.
        sample_size : int
            Maximum rows to sample per table.

        Returns
        -------
        ProfilingReport
        """
        if tables is None:
            try:
                tables = self._connector.list_tables(schema)
                logger.info(f"Discovered {len(tables)} tables in {schema}")
            except Exception as exc:
                logger.error(f"Cannot list tables in {schema}: {exc}")
                tables = []

        table_profiles: list[TableProfile] = []
        for tbl in tables:
            try:
                tp = self.profile_table(schema, tbl, sample_size)
                table_profiles.append(tp)
            except Exception as exc:
                logger.error(f"Error profiling {schema}.{tbl}: {exc}")

        total_pii = sum(len(tp.pii_columns) for tp in table_profiles)
        high_risk = [tp.table_name for tp in table_profiles if len(tp.pii_columns) >= 3]

        return ProfilingReport(
            source_db_type=self._db_type,
            source_schema=schema,
            tables=table_profiles,
            total_pii_columns=total_pii,
            high_risk_tables=high_risk,
            generated_at=datetime.now(),
        )

    # ── Column-level profiling ───────────────────────────────────────────────

    def _profile_column(
        self,
        col_name: str,
        values: list,
        schema_type: str,
        total_sample: int,
    ) -> ColumnProfile:
        """Compute a full ColumnProfile from a list of raw values."""
        n = len(values)
        non_null = [v for v in values if v is not None]
        null_count = n - len(non_null)
        null_pct = round(null_count / n * 100, 4) if n else 0.0

        distinct_vals = set()
        for v in non_null:
            try:
                distinct_vals.add(v)
            except TypeError:
                distinct_vals.add(str(v))
        distinct_count = len(distinct_vals)
        distinct_pct = round(distinct_count / n * 100, 4) if n else 0.0

        inferred_type = self._infer_type(non_null)

        # --- Numeric stats ---
        mean = median = stddev = None
        outlier_count = 0
        min_val = max_val = None

        numeric_vals = self._coerce_numeric(non_null)
        if numeric_vals:
            min_val = min(numeric_vals)
            max_val = max(numeric_vals)
            mean = round(statistics.mean(numeric_vals), 6)
            median = round(statistics.median(numeric_vals), 6)
            if len(numeric_vals) > 1:
                try:
                    stddev = round(statistics.stdev(numeric_vals), 6)
                except statistics.StatisticsError:
                    stddev = 0.0
            outlier_count = self._detect_outliers(numeric_vals)
        elif non_null:
            try:
                str_vals = [str(v) for v in non_null]
                sorted_vals = sorted(str_vals)
                min_val = sorted_vals[0]
                max_val = sorted_vals[-1]
            except Exception:
                pass

        # --- String length stats ---
        min_length = max_length = avg_length = None
        str_rep = [str(v) for v in non_null if v is not None]
        if str_rep and inferred_type in ("string", "email", "phone", "url"):
            lengths = [len(s) for s in str_rep]
            min_length = min(lengths)
            max_length = max(lengths)
            avg_length = round(statistics.mean(lengths), 2)

        # --- Top values ---
        top_values = self._compute_distribution(non_null, total_sample)

        # --- PII detection ---
        pii_types = self._detect_pii(col_name, non_null)
        is_pii = bool(pii_types)

        return ColumnProfile(
            column_name=col_name,
            data_type=inferred_type,
            schema_type=schema_type,
            null_count=null_count,
            null_pct=null_pct,
            distinct_count=distinct_count,
            distinct_pct=distinct_pct,
            min_val=min_val,
            max_val=max_val,
            mean=mean,
            median=median,
            stddev=stddev,
            min_length=min_length,
            max_length=max_length,
            avg_length=avg_length,
            top_values=top_values,
            outlier_count=outlier_count,
            pii_types=pii_types,
            is_pii=is_pii,
            sample_size=n,
        )

    # ── Type inference ────────────────────────────────────────────────────────

    def _infer_type(self, values: list) -> str:
        """
        Infer the logical data type from a list of non-null sample values.

        Returns one of: 'integer', 'float', 'boolean', 'date', 'datetime',
        'email', 'phone', 'uuid', 'json', 'string', 'binary', 'null'
        """
        if not values:
            return "null"

        sample = [v for v in values[:200] if v is not None]
        if not sample:
            return "null"

        # Already typed Python objects
        type_counts: Counter = Counter()
        for v in sample:
            if isinstance(v, bool):
                type_counts["boolean"] += 1
            elif isinstance(v, int):
                type_counts["integer"] += 1
            elif isinstance(v, float):
                type_counts["float"] += 1
            elif isinstance(v, datetime):
                type_counts["datetime"] += 1
            elif isinstance(v, bytes):
                type_counts["binary"] += 1
            else:
                type_counts["string"] += 1

        dominant = type_counts.most_common(1)[0][0]

        # If mostly strings, try to narrow down
        if dominant == "string":
            str_sample = [str(v) for v in sample]
            return self._infer_string_type(str_sample)

        return dominant

    def _infer_string_type(self, str_values: list[str]) -> str:
        """Narrow down a string column to a more specific type."""
        checked = min(len(str_values), 50)
        sub = str_values[:checked]

        # Boolean-like
        bool_vals = {"true", "false", "yes", "no", "1", "0", "t", "f", "y", "n"}
        if all(s.lower() in bool_vals for s in sub):
            return "boolean"

        # UUID
        _uuid_re = re.compile(
            r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',
            re.IGNORECASE,
        )
        if all(_uuid_re.match(s) for s in sub):
            return "uuid"

        # Email
        if all(_PII_PATTERNS["email"].fullmatch(s) for s in sub):
            return "email"

        # Phone
        if all(_PII_PATTERNS["phone"].fullmatch(s) for s in sub[:20]):
            return "phone"

        # Date / datetime
        date_re = re.compile(
            r'^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$'
        )
        if sum(1 for s in sub if date_re.match(s)) > checked * 0.9:
            return "datetime" if any(" " in s or "T" in s for s in sub) else "date"

        # JSON
        json_count = 0
        for s in sub:
            stripped = s.strip()
            if (stripped.startswith("{") and stripped.endswith("}")) or \
               (stripped.startswith("[") and stripped.endswith("]")):
                try:
                    json.loads(stripped)
                    json_count += 1
                except (json.JSONDecodeError, ValueError):
                    pass
        if json_count > checked * 0.8:
            return "json"

        # Integer-like
        int_count = sum(1 for s in sub if re.match(r'^-?\d+$', s))
        if int_count > checked * 0.95:
            return "integer"

        # Float-like
        float_count = sum(1 for s in sub if re.match(r'^-?\d+\.\d+$', s))
        if float_count > checked * 0.90:
            return "float"

        return "string"

    # ── PII detection ─────────────────────────────────────────────────────────

    def _detect_pii(self, col_name: str, values: list) -> list[str]:
        """
        Detect PII types for a column using column-name heuristics and
        regex matching on sampled values.

        Returns a deduplicated list of detected PII type strings.
        """
        detected: set[str] = set()
        col_lower = col_name.lower()

        # Name-based detection (fast path)
        for pii_type, keywords in _PII_NAME_PATTERNS.items():
            for kw in keywords:
                if kw in col_lower:
                    detected.add(pii_type)
                    break

        # Regex-based detection on value sample
        sample = [str(v) for v in values[:500] if v is not None]
        if not sample:
            return sorted(detected)

        for pii_type, pattern in _PII_PATTERNS.items():
            match_count = sum(1 for s in sample if pattern.search(s))
            # Require at least 10 % of sample to match to avoid false positives
            if match_count >= max(1, len(sample) * 0.10):
                detected.add(pii_type)

        return sorted(detected)

    # ── Distribution ──────────────────────────────────────────────────────────

    def _compute_distribution(self, values: list, total_sample: int) -> list:
        """
        Compute top-10 value distribution for a column.

        Returns [(value, count, pct), ...] sorted by frequency descending.
        High-cardinality columns (> 100 distinct) return an empty list.
        """
        if not values:
            return []

        # Convert to hashable
        hashable = []
        for v in values:
            try:
                hash(v)
                hashable.append(v)
            except TypeError:
                hashable.append(str(v))

        distinct = len(set(hashable))

        # Skip distribution for high-cardinality columns
        if distinct > 100:
            return []

        counter = Counter(hashable)
        top10 = counter.most_common(10)
        n = total_sample if total_sample > 0 else len(values)

        return [
            (val, cnt, round(cnt / n * 100, 2))
            for val, cnt in top10
        ]

    # ── Outlier detection ─────────────────────────────────────────────────────

    def _detect_outliers(self, values: list) -> int:
        """
        Detect outliers using the IQR (Interquartile Range) method.

        A value is an outlier if it falls below Q1 - 1.5*IQR or above Q3 + 1.5*IQR.
        Returns the count of outlier values.
        """
        if len(values) < 4:
            return 0

        try:
            sorted_vals = sorted(float(v) for v in values)
        except (TypeError, ValueError):
            return 0

        n = len(sorted_vals)
        q1 = sorted_vals[n // 4]
        q3 = sorted_vals[(3 * n) // 4]
        iqr = q3 - q1

        if iqr == 0:
            return 0

        lower = q1 - 1.5 * iqr
        upper = q3 + 1.5 * iqr

        return sum(1 for v in sorted_vals if v < lower or v > upper)

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _coerce_numeric(self, values: list) -> list[float]:
        """Attempt to coerce values to floats, returning only successful conversions."""
        result = []
        for v in values:
            if isinstance(v, bool):
                continue  # booleans are int subclass; skip
            try:
                result.append(float(v))
            except (TypeError, ValueError):
                pass
        return result

    def _fetch_sample(
        self,
        schema: str,
        table: str,
        sample_size: int,
    ) -> tuple[list, list[str]]:
        """
        Fetch a sample of rows from the source table.

        Returns (rows, col_names).  Rows are lists/tuples of raw values.
        """
        # Try connector-specific SQL first for efficiency
        qualified = f"{schema}.{table}" if schema else table
        limit_sql = self._build_limit_sql(schema, table, sample_size)

        try:
            raw_rows = self._connector.fetchall(limit_sql)
        except Exception as exc:
            logger.warning(f"fetchall failed for {qualified}: {exc}; trying stream_rows")
            raw_rows = []
            try:
                for batch in self._connector.stream_rows(
                    table=qualified,
                    where="",
                    columns=[],
                    batch_size=sample_size,
                ):
                    raw_rows.extend(batch)
                    if len(raw_rows) >= sample_size:
                        break
                raw_rows = raw_rows[:sample_size]
            except Exception as exc2:
                logger.error(f"stream_rows also failed for {qualified}: {exc2}")
                return [], []

        if not raw_rows:
            return [], []

        # Retrieve column names
        col_names = self._get_column_names(schema, table)

        # Trim to sample_size
        rows = list(raw_rows[:sample_size])
        return rows, col_names

    def _build_limit_sql(self, schema: str, table: str, limit: int) -> str:
        """Build a DB-appropriate LIMIT/FETCH SQL statement."""
        qualified = f'"{schema}"."{table}"' if schema else f'"{table}"'

        if self._db_type in ("postgres", "mysql", "mariadb", "snowflake", "bigquery", "mongodb"):
            return f"SELECT * FROM {qualified} LIMIT {limit}"
        elif self._db_type in ("oracle",):
            return f"SELECT * FROM {qualified} WHERE ROWNUM <= {limit}"
        elif self._db_type in ("mssql", "sqlserver"):
            return f"SELECT TOP {limit} * FROM {qualified}"
        else:
            return f"SELECT * FROM {qualified} LIMIT {limit}"

    def _get_column_names(self, schema: str, table: str) -> list[str]:
        """Retrieve column names for a table via metadata."""
        try:
            meta = self._connector.get_table_meta(schema, table)
            return [col.name for col in meta.columns]
        except Exception as exc:
            logger.warning(f"Cannot get column names for {schema}.{table}: {exc}")
            # Fall back to generic indexed names; caller must handle
            return []
