"""
AnomalyDetector — Built-in statistical anomaly detection.
Detects data quality issues before, during, and after migration.
Uses Z-score, IQR, and pattern-based detection. No ML libraries needed.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Iterator, List, Optional, Tuple

from loguru import logger


# ── Enumerations ──────────────────────────────────────────────────────────────

class AnomalyType(Enum):
    STATISTICAL_OUTLIER = "statistical_outlier"   # Z-score > 3
    FORMAT_VIOLATION    = "format_violation"       # Pattern mismatch
    REFERENTIAL_BREACH  = "referential_breach"     # FK violation
    DUPLICATE_KEY       = "duplicate_key"          # PK duplicate
    NULL_VIOLATION      = "null_violation"          # NULL in NOT NULL column
    RANGE_VIOLATION     = "range_violation"         # Value outside expected range
    ENCODING_ERROR      = "encoding_error"          # Non-UTF-8 characters
    TRUNCATION_RISK     = "truncation_risk"         # Value exceeds target column length
    TYPE_MISMATCH       = "type_mismatch"           # Value can't convert to target type


class AnomalySeverity(Enum):
    LOW      = "low"
    MEDIUM   = "medium"
    HIGH     = "high"
    CRITICAL = "critical"


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class Anomaly:
    """Represents a single detected data anomaly."""
    row_id: Any
    table_name: str
    column_name: str
    anomaly_type: AnomalyType
    severity: AnomalySeverity
    original_value: Any
    description: str
    auto_fixable: bool
    suggested_fix: str


@dataclass
class AnomalyReport:
    """Aggregated anomaly detection result for one table scan."""
    table_name: str
    total_rows_checked: int
    anomalies: List[Anomaly]
    anomaly_rate: float         # anomalies / rows_checked
    by_type: Dict[str, int]
    by_severity: Dict[str, int]
    critical_count: int
    auto_fixable_count: int
    generated_at: datetime

    def is_clean(self, threshold: float = 0.001) -> bool:
        """Return True if anomaly rate is below the given threshold."""
        return self.anomaly_rate <= threshold

    def to_dict(self) -> dict:
        return {
            "table_name": self.table_name,
            "generated_at": self.generated_at.isoformat(),
            "total_rows_checked": self.total_rows_checked,
            "anomaly_count": len(self.anomalies),
            "anomaly_rate": round(self.anomaly_rate, 6),
            "is_clean": self.is_clean(),
            "critical_count": self.critical_count,
            "auto_fixable_count": self.auto_fixable_count,
            "by_type": self.by_type,
            "by_severity": self.by_severity,
            "anomalies": [
                {
                    "row_id": str(a.row_id),
                    "column": a.column_name,
                    "type": a.anomaly_type.value,
                    "severity": a.severity.value,
                    "value": repr(a.original_value)[:200],
                    "description": a.description,
                    "auto_fixable": a.auto_fixable,
                    "suggested_fix": a.suggested_fix,
                }
                for a in self.anomalies
            ],
        }

    def summary(self) -> str:
        lines = [
            f"Anomaly Report — {self.table_name}",
            f"Generated  : {self.generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Rows Checked: {self.total_rows_checked:,}",
            f"Anomalies  : {len(self.anomalies):,} ({self.anomaly_rate*100:.4f}%)",
            f"Status     : {'CLEAN' if self.is_clean() else 'ISSUES FOUND'}",
            f"Critical   : {self.critical_count}",
            f"Auto-fixable: {self.auto_fixable_count}",
        ]
        if self.by_type:
            lines.append("\nBy type:")
            for t, cnt in sorted(self.by_type.items(), key=lambda x: -x[1]):
                lines.append(f"  {t}: {cnt}")
        return "\n".join(lines)


# ── Format patterns ───────────────────────────────────────────────────────────

_FORMAT_PATTERNS: Dict[str, re.Pattern] = {
    "email":        re.compile(r"^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$"),
    "phone":        re.compile(r"^[\+\d][\d\s\-\(\)\.]{6,20}$"),
    "zip_us":       re.compile(r"^\d{5}(-\d{4})?$"),
    "ipv4":         re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$"),
    "uuid":         re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"),
    "date_iso":     re.compile(r"^\d{4}-\d{2}-\d{2}$"),
    "datetime_iso": re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"),
    "url":          re.compile(r"^https?://[^\s]+$", re.IGNORECASE),
    "ssn_us":       re.compile(r"^\d{3}-\d{2}-\d{4}$"),
    "credit_card":  re.compile(r"^\d{13,19}$"),
    "integer_str":  re.compile(r"^-?\d+$"),
    "decimal_str":  re.compile(r"^-?\d+\.\d+$"),
}

# Map column name patterns → expected format key
_COLUMN_FORMAT_HINTS: List[Tuple[List[str], str]] = [
    (["email", "e_mail"],                          "email"),
    (["phone", "mobile", "tel", "cell"],           "phone"),
    (["zip", "postal_code", "postcode"],           "zip_us"),
    (["ip_address", "ip_addr", "ipaddress"],       "ipv4"),
    (["uuid", "guid", "uniqueidentifier"],         "uuid"),
    (["url", "website", "link", "href"],           "url"),
    (["ssn", "social_security"],                   "ssn_us"),
]


def _infer_format_hint(col_name: str) -> Optional[str]:
    """Return a format hint key based on the column name, or None."""
    col_lower = col_name.lower()
    for patterns, fmt_key in _COLUMN_FORMAT_HINTS:
        if any(pat in col_lower for pat in patterns):
            return fmt_key
    return None


# ── Main detector ─────────────────────────────────────────────────────────────

class AnomalyDetector:
    """
    Detects anomalies in source data using statistical methods.

    Detection methods:
    1. Z-score outlier detection (threshold = 3 standard deviations)
    2. IQR outlier detection (Q1 - 1.5*IQR to Q3 + 1.5*IQR)
    3. Format pattern validation (regex-based)
    4. Encoding validation (UTF-8 check)
    5. Truncation risk (value length vs target column length)
    6. Null violation (NULL in NOT NULL column)
    7. Type coercion testing (can this value be cast?)
    """

    # Maximum anomalies to collect per column (prevents memory explosion on bad data)
    _MAX_ANOMALIES_PER_COLUMN = 500

    def __init__(self, source_connector, target_db_type: str) -> None:
        """
        Parameters
        ----------
        source_connector:
            A BaseConnector instance pointing at the source database.
        target_db_type:
            Target database type string ('postgres', 'oracle', etc.).
        """
        self.source = source_connector
        self.target_db = target_db_type.lower()
        logger.debug(f"AnomalyDetector initialized for target={self.target_db}")

    # ── Public API ────────────────────────────────────────────────────────

    def detect_table(
        self,
        schema: str,
        table_name: str,
        sample_size: int = 50_000,
        target_meta=None,
    ) -> AnomalyReport:
        """
        Run full anomaly detection on a table by sampling up to ``sample_size``
        rows from the source database.

        Parameters
        ----------
        schema:
            Source schema name.
        table_name:
            Source table name.
        sample_size:
            Maximum number of rows to sample for analysis.
        target_meta:
            Optional target TableMeta / FullTableMeta; used for truncation and
            type-mismatch checks.
        """
        logger.info(
            f"AnomalyDetector.detect_table({schema}.{table_name}, "
            f"sample={sample_size:,})"
        )

        # Fetch source metadata
        try:
            table_meta = self.source.get_table_meta(schema, table_name)
        except Exception as exc:
            logger.error(f"Cannot fetch metadata for {schema}.{table_name}: {exc}")
            return self._empty_report(table_name)

        columns = table_meta.columns
        col_names = [c.name for c in columns]

        # Stream rows in batches — only read up to sample_size rows
        all_anomalies: List[Anomaly] = []
        rows_seen = 0

        try:
            for batch in self.source.stream_rows(
                table=table_name,
                where="",
                columns=col_names,
                batch_size=min(5_000, sample_size),
            ):
                if rows_seen >= sample_size:
                    break
                remaining = sample_size - rows_seen
                batch = batch[:remaining]
                rows_seen += len(batch)

                # Build per-column profiles for this batch
                col_profiles = self._build_column_profiles(batch, columns, target_meta)

                batch_anomalies = self.detect_batch(batch, columns, col_profiles)
                all_anomalies.extend(batch_anomalies)

        except Exception as exc:
            logger.warning(
                f"Row streaming failed for {table_name}: {exc}. "
                f"Returning partial report."
            )

        return self._build_report(table_name, rows_seen, all_anomalies)

    def detect_batch(
        self,
        rows: list,
        columns: list,
        column_profiles: list = None,
    ) -> List[Anomaly]:
        """
        Run anomaly detection on an in-memory list of rows.

        Parameters
        ----------
        rows:
            List of row tuples.
        columns:
            List of ColumnMeta objects (same order as values in each row).
        column_profiles:
            Optional list of per-column profile dicts produced by
            _build_column_profiles(). If absent, statistical checks are skipped.
        """
        anomalies: List[Anomaly] = []
        if not rows or not columns:
            return anomalies

        col_count = len(columns)
        profiles = column_profiles or [{}] * col_count

        # Transpose: group values by column index
        col_values: List[list] = [[] for _ in range(col_count)]
        col_row_ids: List[list] = [[] for _ in range(col_count)]

        for row_idx, row in enumerate(rows):
            for ci in range(min(col_count, len(row))):
                col_values[ci].append(row[ci])
                col_row_ids[ci].append(row_idx)

        for ci, col in enumerate(columns):
            values = col_values[ci]
            row_ids = col_row_ids[ci]
            profile = profiles[ci] if ci < len(profiles) else {}
            col_name = col.name
            col_type = col.data_type.lower()
            nullable = col.nullable

            # 1. Null violations
            anomalies += self._detect_null_violations(values, col_name, nullable, "batch")

            # 2. Encoding errors
            anomalies += self._detect_encoding_errors(values, col_name, "batch")

            # 3. Format violations (based on column name hints)
            fmt_hint = _infer_format_hint(col_name)
            if fmt_hint:
                anomalies += self._detect_format_violations(
                    values, col_name, fmt_hint, "batch"
                )

            # 4. Truncation risks (need target_length from profile)
            target_len = profile.get("target_length")
            if target_len and target_len > 0:
                anomalies += self._detect_truncation_risks(
                    values, col_name, target_len, "batch"
                )

            # 5. Statistical outliers — numeric types only
            numeric_vals = []
            numeric_ids  = []
            for v, rid in zip(values, row_ids):
                if v is None:
                    continue
                try:
                    numeric_vals.append(float(v))
                    numeric_ids.append(rid)
                except (TypeError, ValueError):
                    pass

            if len(numeric_vals) >= 30:
                z_anom  = self._detect_outliers_zscore(numeric_vals, col_name, "batch")
                iqr_anom = self._detect_outliers_iqr(numeric_vals, col_name, "batch")
                # Deduplicate: take union by (row_id, column)
                seen = {(a.row_id, a.column_name) for a in z_anom}
                for a in iqr_anom:
                    if (a.row_id, a.column_name) not in seen:
                        z_anom.append(a)
                        seen.add((a.row_id, a.column_name))
                anomalies += z_anom

            # 6. Type mismatch — if col looks numeric but has non-numeric values
            if any(t in col_type for t in ("int", "float", "numeric", "decimal", "number", "real")):
                for v, rid in zip(values, row_ids):
                    if v is None:
                        continue
                    try:
                        float(str(v))
                    except ValueError:
                        anomalies.append(Anomaly(
                            row_id=rid,
                            table_name="batch",
                            column_name=col_name,
                            anomaly_type=AnomalyType.TYPE_MISMATCH,
                            severity=AnomalySeverity.HIGH,
                            original_value=v,
                            description=(
                                f"Column '{col_name}' (type {col.data_type}) "
                                f"contains non-numeric value: {repr(str(v)[:100])}"
                            ),
                            auto_fixable=False,
                            suggested_fix=(
                                "Investigate source data; consider NULL-coalescing "
                                "non-numeric values or cleaning upstream."
                            ),
                        ))

        return anomalies

    # ── Internal detection methods ────────────────────────────────────────

    def _detect_outliers_zscore(
        self, values: list, col_name: str, table: str
    ) -> List[Anomaly]:
        """
        Detect statistical outliers using Z-score with threshold=3.
        Returns an Anomaly for each value where |z| > 3.
        """
        anomalies: List[Anomaly] = []
        if len(values) < 4:
            return anomalies

        numeric = [v for v in values if v is not None]
        if len(numeric) < 4:
            return anomalies

        zscores = self._zscore(numeric)
        count = 0
        for i, (v, z) in enumerate(zip(numeric, zscores)):
            if abs(z) > 3.0:
                if count >= self._MAX_ANOMALIES_PER_COLUMN:
                    break
                anomalies.append(Anomaly(
                    row_id=i,
                    table_name=table,
                    column_name=col_name,
                    anomaly_type=AnomalyType.STATISTICAL_OUTLIER,
                    severity=(
                        AnomalySeverity.CRITICAL if abs(z) > 6.0 else
                        AnomalySeverity.HIGH     if abs(z) > 4.5 else
                        AnomalySeverity.MEDIUM
                    ),
                    original_value=v,
                    description=(
                        f"Statistical outlier detected in '{col_name}': "
                        f"value={v}, z-score={z:.2f} (threshold=±3.0)"
                    ),
                    auto_fixable=False,
                    suggested_fix=(
                        "Verify value is correct. If an error, set to NULL or "
                        "replace with column median/mean before migration."
                    ),
                ))
                count += 1
        return anomalies

    def _detect_outliers_iqr(
        self, values: list, col_name: str, table: str
    ) -> List[Anomaly]:
        """
        Detect outliers using the IQR fence method:
        lower = Q1 - 1.5 * IQR,  upper = Q3 + 1.5 * IQR
        """
        anomalies: List[Anomaly] = []
        numeric = [v for v in values if v is not None]
        if len(numeric) < 4:
            return anomalies

        lower, upper = self._iqr_bounds(numeric)
        count = 0
        for i, v in enumerate(numeric):
            if v < lower or v > upper:
                if count >= self._MAX_ANOMALIES_PER_COLUMN:
                    break
                # Determine how far outside the fence
                fence_dist = max(abs(v - lower), abs(v - upper))
                iqr_range = upper - lower
                ratio = fence_dist / iqr_range if iqr_range > 0 else 0

                severity = (
                    AnomalySeverity.CRITICAL if ratio > 5.0 else
                    AnomalySeverity.HIGH     if ratio > 2.0 else
                    AnomalySeverity.MEDIUM
                )
                anomalies.append(Anomaly(
                    row_id=i,
                    table_name=table,
                    column_name=col_name,
                    anomaly_type=AnomalyType.STATISTICAL_OUTLIER,
                    severity=severity,
                    original_value=v,
                    description=(
                        f"IQR outlier in '{col_name}': value={v} is outside "
                        f"fence [{lower:.4g}, {upper:.4g}]"
                    ),
                    auto_fixable=False,
                    suggested_fix=(
                        "Investigate whether the value is a data entry error or "
                        "a legitimate extreme value. Cap or NULL if invalid."
                    ),
                ))
                count += 1
        return anomalies

    def _detect_format_violations(
        self,
        values: list,
        col_name: str,
        col_type: str,
        table: str,
    ) -> List[Anomaly]:
        """
        Validate string values against a known format pattern.

        ``col_type`` here is a format hint key (e.g. 'email', 'uuid'),
        NOT a SQL type string.
        """
        anomalies: List[Anomaly] = []
        pattern = _FORMAT_PATTERNS.get(col_type)
        if pattern is None:
            return anomalies

        count = 0
        for i, v in enumerate(values):
            if v is None or v == "":
                continue
            s = str(v).strip()
            if not pattern.match(s):
                if count >= self._MAX_ANOMALIES_PER_COLUMN:
                    break
                anomalies.append(Anomaly(
                    row_id=i,
                    table_name=table,
                    column_name=col_name,
                    anomaly_type=AnomalyType.FORMAT_VIOLATION,
                    severity=AnomalySeverity.MEDIUM,
                    original_value=v,
                    description=(
                        f"Format violation in '{col_name}': "
                        f"value {repr(s[:80])} does not match "
                        f"expected format '{col_type}'"
                    ),
                    auto_fixable=False,
                    suggested_fix=(
                        f"Clean or reject values that do not match {col_type} format "
                        f"before migration. Consider a CHECK constraint on the target."
                    ),
                ))
                count += 1
        return anomalies

    def _detect_encoding_errors(
        self, values: list, col_name: str, table: str
    ) -> List[Anomaly]:
        """
        Detect non-UTF-8 sequences in string values.
        Attempts to encode each string value as UTF-8 bytes.
        """
        anomalies: List[Anomaly] = []
        count = 0
        for i, v in enumerate(values):
            if v is None:
                continue
            if not isinstance(v, (str, bytes)):
                continue
            try:
                if isinstance(v, bytes):
                    v.decode("utf-8")
                else:
                    v.encode("utf-8")
            except (UnicodeDecodeError, UnicodeEncodeError) as exc:
                if count >= self._MAX_ANOMALIES_PER_COLUMN:
                    break
                anomalies.append(Anomaly(
                    row_id=i,
                    table_name=table,
                    column_name=col_name,
                    anomaly_type=AnomalyType.ENCODING_ERROR,
                    severity=AnomalySeverity.HIGH,
                    original_value=repr(v[:50] if isinstance(v, bytes) else v[:50]),
                    description=(
                        f"Encoding error in '{col_name}': "
                        f"value cannot be represented as UTF-8. Error: {exc}"
                    ),
                    auto_fixable=True,
                    suggested_fix=(
                        "Apply encoding='replace' or encoding='ignore' to coerce "
                        "to UTF-8 during extraction. Alternatively, use "
                        "ftfy library to fix mojibake before migration."
                    ),
                ))
                count += 1
        return anomalies

    def _detect_truncation_risks(
        self,
        values: list,
        col_name: str,
        target_length: int,
        table: str,
    ) -> List[Anomaly]:
        """
        Flag string values longer than ``target_length`` characters.
        These would be silently truncated (or error) on the target database.
        """
        anomalies: List[Anomaly] = []
        count = 0
        for i, v in enumerate(values):
            if v is None:
                continue
            try:
                slen = len(str(v))
            except Exception:
                continue
            if slen > target_length:
                if count >= self._MAX_ANOMALIES_PER_COLUMN:
                    break
                severity = (
                    AnomalySeverity.CRITICAL if slen > target_length * 2 else
                    AnomalySeverity.HIGH
                )
                anomalies.append(Anomaly(
                    row_id=i,
                    table_name=table,
                    column_name=col_name,
                    anomaly_type=AnomalyType.TRUNCATION_RISK,
                    severity=severity,
                    original_value=str(v)[:120] + ("..." if slen > 120 else ""),
                    description=(
                        f"Truncation risk in '{col_name}': "
                        f"value length={slen} chars exceeds target column "
                        f"length={target_length}"
                    ),
                    auto_fixable=False,
                    suggested_fix=(
                        f"Either increase target column length to at least {slen}, "
                        f"or apply LEFT({col_name}, {target_length}) during extraction. "
                        f"Validate with the application team before truncating."
                    ),
                ))
                count += 1
        return anomalies

    def _detect_null_violations(
        self, values: list, col_name: str, nullable: bool, table: str
    ) -> List[Anomaly]:
        """
        Detect NULL values in columns declared as NOT NULL.
        """
        anomalies: List[Anomaly] = []
        if nullable:
            return anomalies
        count = 0
        for i, v in enumerate(values):
            if v is None:
                if count >= self._MAX_ANOMALIES_PER_COLUMN:
                    break
                anomalies.append(Anomaly(
                    row_id=i,
                    table_name=table,
                    column_name=col_name,
                    anomaly_type=AnomalyType.NULL_VIOLATION,
                    severity=AnomalySeverity.CRITICAL,
                    original_value=None,
                    description=(
                        f"NULL violation in NOT NULL column '{col_name}'. "
                        f"This row will fail to insert on the target database."
                    ),
                    auto_fixable=True,
                    suggested_fix=(
                        "Replace NULL with an appropriate default value before insertion. "
                        "Common fixes: empty string for VARCHAR, 0 for numeric, "
                        "CURRENT_TIMESTAMP for date columns."
                    ),
                ))
                count += 1
        return anomalies

    # ── Statistical helpers ───────────────────────────────────────────────

    def _zscore(self, values: list) -> list:
        """
        Compute Z-scores for a list of numeric values.
        Returns a list of floats of the same length.
        Uses population std (ddof=0) to avoid division by zero on small samples.
        """
        if len(values) < 2:
            return [0.0] * len(values)

        try:
            mu = statistics.mean(values)
        except statistics.StatisticsError:
            return [0.0] * len(values)

        try:
            sigma = statistics.pstdev(values)  # population std
        except statistics.StatisticsError:
            sigma = 0.0

        if sigma == 0.0:
            return [0.0] * len(values)

        return [(v - mu) / sigma for v in values]

    def _iqr_bounds(self, values: list) -> tuple:
        """
        Compute the IQR fence bounds: (Q1 - 1.5*IQR, Q3 + 1.5*IQR).
        Uses a simple linear interpolation quantile method.
        Returns (lower_fence, upper_fence).
        """
        if not values:
            return (float("-inf"), float("inf"))

        sorted_vals = sorted(values)
        n = len(sorted_vals)

        def quantile(q: float) -> float:
            """Linear interpolation quantile."""
            idx = q * (n - 1)
            lo = int(idx)
            hi = min(lo + 1, n - 1)
            frac = idx - lo
            return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])

        q1 = quantile(0.25)
        q3 = quantile(0.75)
        iqr = q3 - q1

        lower = q1 - 1.5 * iqr
        upper = q3 + 1.5 * iqr
        return (lower, upper)

    # ── Private helpers ───────────────────────────────────────────────────

    def _build_column_profiles(
        self, rows: list, columns: list, target_meta=None
    ) -> List[dict]:
        """
        Build a lightweight per-column profile dict for a batch of rows.
        Used to pass target_length and other hints to sub-detectors.
        """
        profiles = []
        target_col_map: Dict[str, Any] = {}

        if target_meta is not None:
            for tc in getattr(target_meta, "columns", []):
                target_col_map[tc.name.lower()] = tc

        for col in columns:
            profile: Dict[str, Any] = {}
            tc = target_col_map.get(col.name.lower())
            if tc is not None:
                target_len = getattr(tc, "length", None)
                if target_len and target_len > 0:
                    profile["target_length"] = target_len
            profiles.append(profile)

        return profiles

    def _build_report(
        self, table_name: str, rows_checked: int, anomalies: List[Anomaly]
    ) -> AnomalyReport:
        """Aggregate raw anomalies into an AnomalyReport."""
        by_type: Dict[str, int] = {}
        by_sev: Dict[str, int] = {}

        for a in anomalies:
            by_type[a.anomaly_type.value] = by_type.get(a.anomaly_type.value, 0) + 1
            by_sev[a.severity.value]      = by_sev.get(a.severity.value, 0) + 1

        critical    = by_sev.get("critical", 0)
        auto_fix    = sum(1 for a in anomalies if a.auto_fixable)
        anomaly_rate = len(anomalies) / max(rows_checked, 1)

        return AnomalyReport(
            table_name=table_name,
            total_rows_checked=rows_checked,
            anomalies=anomalies,
            anomaly_rate=anomaly_rate,
            by_type=by_type,
            by_severity=by_sev,
            critical_count=critical,
            auto_fixable_count=auto_fix,
            generated_at=datetime.utcnow(),
        )

    def _empty_report(self, table_name: str) -> AnomalyReport:
        """Return an empty report (used when metadata fetch fails)."""
        return AnomalyReport(
            table_name=table_name,
            total_rows_checked=0,
            anomalies=[],
            anomaly_rate=0.0,
            by_type={},
            by_severity={},
            critical_count=0,
            auto_fixable_count=0,
            generated_at=datetime.utcnow(),
        )
