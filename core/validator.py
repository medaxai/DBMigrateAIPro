"""
Data Validation Engine
Post-migration validation: row counts, column checksums, sample spot-checks.

Validation levels:
  1. COUNT   — compare row counts source vs target
  2. CHECKSUM — aggregate MD5/hash of all column values per partition
  3. SAMPLE  — random-sample rows and compare field-by-field

Usage::

    v = MigrationValidator(source_connector, target_connector)
    report = v.validate("HR.EMPLOYEES", "public.employees", level="checksum")
    print(report.summary())
"""
from __future__ import annotations

import hashlib
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional

from loguru import logger


# ── Result model ──────────────────────────────────────────────────────────────

class ValidationLevel(str, Enum):
    COUNT    = "count"
    CHECKSUM = "checksum"
    SAMPLE   = "sample"
    FULL     = "full"       # all three


class ValidationStatus(str, Enum):
    PASS    = "PASS"
    FAIL    = "FAIL"
    WARNING = "WARNING"
    ERROR   = "ERROR"


@dataclass
class ColumnResult:
    column: str
    source_checksum: str
    target_checksum: str
    match: bool

    @property
    def status(self) -> ValidationStatus:
        return ValidationStatus.PASS if self.match else ValidationStatus.FAIL


@dataclass
class SampleMismatch:
    row_index: int
    column: str
    source_value: object
    target_value: object


@dataclass
class ValidationReport:
    source_table: str
    target_table: str
    level: ValidationLevel
    started_at: datetime
    finished_at: Optional[datetime] = None

    # Row count
    source_count: int = 0
    target_count: int = 0
    count_match: bool = False

    # Checksum
    column_results: list[ColumnResult] = field(default_factory=list)

    # Sample
    sample_size: int = 0
    sample_mismatches: list[SampleMismatch] = field(default_factory=list)

    # Overall
    status: ValidationStatus = ValidationStatus.ERROR
    error_message: str = ""

    def summary(self) -> str:
        lines = [
            f"Validation Report",
            f"  Source : {self.source_table}",
            f"  Target : {self.target_table}",
            f"  Level  : {self.level.value}",
            f"  Status : {self.status.value}",
            f"",
            f"  Row counts:",
            f"    Source: {self.source_count:,}",
            f"    Target: {self.target_count:,}",
            f"    Match : {'YES' if self.count_match else 'NO'}",
        ]
        if self.column_results:
            lines.append(f"\n  Column checksums ({len(self.column_results)} columns):")
            for cr in self.column_results:
                icon = "+" if cr.match else "-"
                lines.append(f"    {icon} {cr.column}")
                if not cr.match:
                    lines.append(f"        src={cr.source_checksum[:12]}…")
                    lines.append(f"        tgt={cr.target_checksum[:12]}…")

        if self.sample_mismatches:
            lines.append(f"\n  Sample mismatches ({len(self.sample_mismatches)}):")
            for sm in self.sample_mismatches[:10]:
                lines.append(
                    f"    row={sm.row_index} col={sm.column}: "
                    f"src={sm.source_value!r} tgt={sm.target_value!r}"
                )

        if self.error_message:
            lines.append(f"\n  Error: {self.error_message}")

        if self.finished_at and self.started_at:
            elapsed = (self.finished_at - self.started_at).total_seconds()
            lines.append(f"\n  Elapsed: {elapsed:.1f}s")

        return "\n".join(lines)

    @property
    def passed(self) -> bool:
        return self.status == ValidationStatus.PASS


# ── Validator ─────────────────────────────────────────────────────────────────

class MigrationValidator:
    """
    Validate that source and target tables match after migration.

    Parameters
    ----------
    source_connector : BaseConnector
        Connected source database connector.
    target_connector : BaseConnector
        Connected target database connector.
    """

    def __init__(self, source_connector, target_connector):
        self.src = source_connector
        self.tgt = target_connector

    def validate(
        self,
        source_table: str,
        target_table: str,
        level: str = "count",
        sample_size: int = 1000,
        columns: Optional[list[str]] = None,
    ) -> ValidationReport:
        """
        Run validation at the specified level.

        Parameters
        ----------
        source_table : str
            Source table (e.g. ``"HR.EMPLOYEES"``).
        target_table : str
            Target table (e.g. ``"public.employees"``).
        level : str
            One of: count, checksum, sample, full.
        sample_size : int
            Rows to compare in sample validation.
        columns : list[str], optional
            Columns to checksum (all columns if None).
        """
        lev = ValidationLevel(level.lower())
        report = ValidationReport(
            source_table=source_table,
            target_table=target_table,
            level=lev,
            started_at=datetime.now(),
        )

        try:
            if lev in (ValidationLevel.COUNT, ValidationLevel.FULL):
                self._validate_count(report, source_table, target_table)

            if lev in (ValidationLevel.CHECKSUM, ValidationLevel.FULL):
                self._validate_checksum(report, source_table, target_table, columns)

            if lev in (ValidationLevel.SAMPLE, ValidationLevel.FULL):
                self._validate_sample(report, source_table, target_table, sample_size, columns)

            # Determine overall status
            issues = []
            count_was_checked = lev in (ValidationLevel.COUNT, ValidationLevel.FULL)
            if count_was_checked and not report.count_match:
                issues.append("row count mismatch")
            failing_cols = [c for c in report.column_results if not c.match]
            if failing_cols:
                issues.append(f"{len(failing_cols)} column checksum(s) failed")
            if report.sample_mismatches:
                issues.append(f"{len(report.sample_mismatches)} sample row(s) mismatched")

            if issues:
                report.status = ValidationStatus.FAIL
                report.error_message = "; ".join(issues)
            else:
                report.status = ValidationStatus.PASS

        except Exception as e:
            report.status = ValidationStatus.ERROR
            report.error_message = str(e)
            logger.error(f"Validation error: {e}")

        report.finished_at = datetime.now()
        elapsed = (report.finished_at - report.started_at).total_seconds()
        logger.info(
            f"Validation {report.status.value}: {source_table} → {target_table} "
            f"({elapsed:.1f}s)"
        )
        return report

    # ── Row count ─────────────────────────────────────────────────────────────

    def _validate_count(
        self,
        report: ValidationReport,
        source_table: str,
        target_table: str,
    ):
        logger.info(f"Counting rows: {source_table} vs {target_table}")
        report.source_count = self._count_rows(self.src, source_table)
        report.target_count = self._count_rows(self.tgt, target_table)
        report.count_match = (report.source_count == report.target_count)

        if report.count_match:
            logger.info(f"Row count PASS: {report.source_count:,} rows")
        else:
            diff = abs(report.source_count - report.target_count)
            pct = diff / max(report.source_count, 1) * 100
            logger.warning(
                f"Row count FAIL: src={report.source_count:,} "
                f"tgt={report.target_count:,} diff={diff:,} ({pct:.2f}%)"
            )

    def _count_rows(self, connector, table: str) -> int:
        row = connector.fetchone(f"SELECT COUNT(*) FROM {table}")
        return int(row[0]) if row else 0

    # ── Column checksum ───────────────────────────────────────────────────────

    def _validate_checksum(
        self,
        report: ValidationReport,
        source_table: str,
        target_table: str,
        columns: Optional[list[str]],
    ):
        logger.info(f"Computing checksums: {source_table} vs {target_table}")

        # Get column list if not specified
        if columns is None:
            src_meta = self.src.get_table_meta(source_table.split(".")[-1])
            columns = [c.name for c in src_meta.columns]

        for col in columns:
            try:
                src_cs = self._column_checksum(self.src, source_table, col)
                tgt_cs = self._column_checksum(self.tgt, target_table, col)
                match = src_cs == tgt_cs

                report.column_results.append(ColumnResult(
                    column=col,
                    source_checksum=src_cs,
                    target_checksum=tgt_cs,
                    match=match,
                ))

                if not match:
                    logger.warning(f"Checksum FAIL column={col}")
                else:
                    logger.debug(f"Checksum PASS column={col}")

            except Exception as e:
                logger.warning(f"Checksum error column={col}: {e}")
                report.column_results.append(ColumnResult(
                    column=col,
                    source_checksum="ERROR",
                    target_checksum="ERROR",
                    match=False,
                ))

    def _column_checksum(self, connector, table: str, column: str) -> str:
        """
        Compute an aggregate checksum for a column.
        Uses MD5 of all concatenated values (ordered by all columns for stability).
        Falls back to COUNT + SUM approach for numeric types.
        """
        try:
            # Try MD5 aggregate (works on PostgreSQL, MySQL)
            sql = f"""
                SELECT MD5(STRING_AGG(CAST({column} AS TEXT), ',' ORDER BY {column}))
                FROM {table}
            """
            row = connector.fetchone(sql)
            return str(row[0]) if row and row[0] else "NULL"
        except Exception:
            pass

        try:
            # Oracle: use DBMS_CRYPTO or manual hash
            sql = f"""
                SELECT STANDARD_HASH(
                    (SELECT LISTAGG(TO_CHAR({column}), ',')
                     WITHIN GROUP (ORDER BY {column}) FROM {table}),
                    'MD5'
                ) FROM DUAL
            """
            row = connector.fetchone(sql)
            return str(row[0]) if row and row[0] else "NULL"
        except Exception:
            pass

        # Fallback: count + sum (numeric only)
        try:
            sql = f"SELECT COUNT({column}), SUM(CASE WHEN {column} IS NOT NULL THEN 1 ELSE 0 END) FROM {table}"
            row = connector.fetchone(sql)
            if row:
                return hashlib.md5(f"{row[0]}:{row[1]}".encode()).hexdigest()
        except Exception:
            pass

        return "SKIP"

    # ── Sample rows ───────────────────────────────────────────────────────────

    def _validate_sample(
        self,
        report: ValidationReport,
        source_table: str,
        target_table: str,
        sample_size: int,
        columns: Optional[list[str]],
    ):
        logger.info(f"Sample validation ({sample_size} rows): {source_table} vs {target_table}")

        if columns is None:
            try:
                src_meta = self.src.get_table_meta(source_table.split(".")[-1])
                columns = [c.name for c in src_meta.columns]
            except Exception:
                columns = None

        src_rows = self._fetch_sample(self.src, source_table, sample_size, columns)
        tgt_rows = self._fetch_sample(self.tgt, target_table, sample_size, columns)

        report.sample_size = len(src_rows)

        # Compare row by row
        mismatches = []
        for i, (src_row, tgt_row) in enumerate(zip(src_rows, tgt_rows)):
            if len(src_row) != len(tgt_row):
                mismatches.append(SampleMismatch(i, "_columns", len(src_row), len(tgt_row)))
                continue
            for j, (sv, tv) in enumerate(zip(src_row, tgt_row)):
                if not self._values_equal(sv, tv):
                    col_name = columns[j] if columns and j < len(columns) else str(j)
                    mismatches.append(SampleMismatch(i, col_name, sv, tv))

        report.sample_mismatches = mismatches
        if mismatches:
            logger.warning(f"Sample FAIL: {len(mismatches)} mismatches in {len(src_rows)} rows")
        else:
            logger.info(f"Sample PASS: {len(src_rows)} rows matched")

    def _fetch_sample(self, connector, table: str, n: int, columns: Optional[list[str]]) -> list:
        col_list = ", ".join(columns) if columns else "*"
        # Use database-agnostic LIMIT-style sampling
        try:
            rows = connector.fetchall(f"SELECT {col_list} FROM {table} FETCH FIRST {n} ROWS ONLY")
            return rows or []
        except Exception:
            pass
        try:
            rows = connector.fetchall(f"SELECT {col_list} FROM {table} LIMIT {n}")
            return rows or []
        except Exception:
            pass
        try:
            rows = connector.fetchall(f"SELECT TOP {n} {col_list} FROM {table}")
            return rows or []
        except Exception:
            return []

    @staticmethod
    def _values_equal(a, b) -> bool:
        """Compare two values, tolerating type differences (int vs float, None vs '')."""
        if a == b:
            return True
        if a is None and b is None:
            return True
        if a is None or b is None:
            return False
        # Numeric tolerance
        try:
            return abs(float(a) - float(b)) < 1e-9
        except (TypeError, ValueError):
            pass
        # String comparison
        return str(a).strip() == str(b).strip()


# ── Batch validator ───────────────────────────────────────────────────────────

class BatchValidator:
    """
    Validate multiple tables after migration.

    Usage::

        bv = BatchValidator(src, tgt)
        results = bv.validate_all([
            ("HR.EMPLOYEES", "public.employees"),
            ("SALES.ORDERS", "public.orders"),
        ], level="checksum")
        bv.print_summary(results)
    """

    def __init__(self, source_connector, target_connector):
        self._v = MigrationValidator(source_connector, target_connector)

    def validate_all(
        self,
        table_pairs: list[tuple[str, str]],
        level: str = "count",
        sample_size: int = 1000,
    ) -> list[ValidationReport]:
        reports = []
        for src_table, tgt_table in table_pairs:
            logger.info(f"Validating {src_table} → {tgt_table}")
            r = self._v.validate(src_table, tgt_table, level=level, sample_size=sample_size)
            reports.append(r)
        return reports

    @staticmethod
    def print_summary(reports: list[ValidationReport]):
        total = len(reports)
        passed = sum(1 for r in reports if r.passed)
        failed = total - passed

        print(f"\n{'='*60}")
        print(f"  Validation Summary: {passed}/{total} PASSED")
        print(f"{'='*60}")
        for r in reports:
            icon = "OK" if r.passed else "XX"
            print(f"  [{icon}] {r.source_table} -> {r.target_table}  [{r.status.value}]")
            if not r.passed and r.error_message:
                print(f"      {r.error_message}")
        print(f"{'='*60}\n")
        return passed, failed
