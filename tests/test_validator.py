"""Tests for the MigrationValidator."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.validator import (
    MigrationValidator, BatchValidator, ValidationStatus, ValidationLevel,
    ValidationReport, ColumnResult, SampleMismatch,
)
from datetime import datetime


# ── Mock connectors ────────────────────────────────────────────────────────────

class MockConnector:
    """Minimal connector mock for validator tests."""

    def __init__(self, row_count: int, rows: list = None, checksum_val: str = "abc123"):
        self._count = row_count
        self._rows = rows or []
        self._checksum = checksum_val

    def fetchone(self, sql: str, *args, **kwargs):
        if "COUNT(*)" in sql.upper():
            return (self._count,)
        if "MD5" in sql.upper() or "STANDARD_HASH" in sql.upper():
            return (self._checksum,)
        return (self._count,)

    def fetchall(self, sql: str, *args, **kwargs):
        return self._rows

    def get_table_meta(self, table: str):
        from connectors.base import TableMeta, ColumnMeta
        cols = [ColumnMeta(name="id", db_type="NUMBER", nullable=False)]
        return TableMeta(table_name=table, columns=cols, row_count=self._count, size_bytes=0)


# ── Count validation ───────────────────────────────────────────────────────────

def test_count_pass():
    src = MockConnector(row_count=1000)
    tgt = MockConnector(row_count=1000)
    v = MigrationValidator(src, tgt)
    report = v.validate("src.t", "public.t", level="count")
    assert report.count_match is True
    assert report.source_count == 1000
    assert report.target_count == 1000
    assert report.status == ValidationStatus.PASS


def test_count_fail():
    src = MockConnector(row_count=1000)
    tgt = MockConnector(row_count=999)
    v = MigrationValidator(src, tgt)
    report = v.validate("src.t", "public.t", level="count")
    assert report.count_match is False
    assert report.status == ValidationStatus.FAIL


def test_count_zero_rows():
    src = MockConnector(row_count=0)
    tgt = MockConnector(row_count=0)
    v = MigrationValidator(src, tgt)
    report = v.validate("src.t", "public.t", level="count")
    assert report.count_match is True
    assert report.status == ValidationStatus.PASS


# ── Checksum validation ────────────────────────────────────────────────────────

def test_checksum_pass():
    src = MockConnector(row_count=100, checksum_val="abc123")
    tgt = MockConnector(row_count=100, checksum_val="abc123")
    v = MigrationValidator(src, tgt)
    report = v.validate("src.t", "public.t", level="checksum", columns=["id"])
    matching = [c for c in report.column_results if c.match]
    assert len(matching) == 1


def test_checksum_fail():
    src = MockConnector(row_count=100, checksum_val="abc123")
    tgt = MockConnector(row_count=100, checksum_val="xyz999")
    v = MigrationValidator(src, tgt)
    report = v.validate("src.t", "public.t", level="checksum", columns=["salary"])
    failing = [c for c in report.column_results if not c.match]
    assert len(failing) == 1
    assert report.status == ValidationStatus.FAIL


# ── Sample validation ─────────────────────────────────────────────────────────

def test_sample_pass():
    rows = [(1, "Alice"), (2, "Bob"), (3, "Carol")]
    src = MockConnector(row_count=3, rows=rows)
    tgt = MockConnector(row_count=3, rows=rows)
    v = MigrationValidator(src, tgt)
    report = v.validate("src.t", "public.t", level="sample", columns=["id", "name"])
    assert len(report.sample_mismatches) == 0
    assert report.status == ValidationStatus.PASS


def test_sample_mismatch():
    src_rows = [(1, "Alice"), (2, "Bob")]
    tgt_rows = [(1, "Alice"), (2, "Robert")]   # name differs
    src = MockConnector(row_count=2, rows=src_rows)
    tgt = MockConnector(row_count=2, rows=tgt_rows)
    v = MigrationValidator(src, tgt)
    report = v.validate("src.t", "public.t", level="sample", columns=["id", "name"])
    assert len(report.sample_mismatches) >= 1
    assert report.status == ValidationStatus.FAIL


# ── Values equal helper ────────────────────────────────────────────────────────

def test_values_equal_int_float():
    assert MigrationValidator._values_equal(1, 1.0) is True


def test_values_equal_none_none():
    assert MigrationValidator._values_equal(None, None) is True


def test_values_equal_none_value():
    assert MigrationValidator._values_equal(None, 0) is False


def test_values_equal_string_strip():
    assert MigrationValidator._values_equal("hello ", "hello") is True


def test_values_not_equal():
    assert MigrationValidator._values_equal(1, 2) is False


# ── Report summary ─────────────────────────────────────────────────────────────

def test_report_summary_contains_tables():
    report = ValidationReport(
        source_table="src.employees",
        target_table="public.employees",
        level=ValidationLevel.COUNT,
        started_at=datetime.now(),
        source_count=500,
        target_count=500,
        count_match=True,
        status=ValidationStatus.PASS,
    )
    summary = report.summary()
    assert "src.employees" in summary
    assert "public.employees" in summary
    assert "PASS" in summary


def test_report_passed_property():
    r = ValidationReport(
        source_table="a", target_table="b",
        level=ValidationLevel.COUNT, started_at=datetime.now(),
        status=ValidationStatus.PASS,
    )
    assert r.passed is True

    r.status = ValidationStatus.FAIL
    assert r.passed is False


# ── Batch validator ───────────────────────────────────────────────────────────

def test_batch_validate_all():
    src = MockConnector(row_count=100)
    tgt = MockConnector(row_count=100)
    bv = BatchValidator(src, tgt)
    reports = bv.validate_all(
        [("src.t1", "public.t1"), ("src.t2", "public.t2")],
        level="count",
    )
    assert len(reports) == 2
    assert all(r.passed for r in reports)


def test_batch_print_summary(capsys=None):
    reports = [
        ValidationReport("a", "a", ValidationLevel.COUNT, datetime.now(),
                         status=ValidationStatus.PASS),
        ValidationReport("b", "b", ValidationLevel.COUNT, datetime.now(),
                         status=ValidationStatus.FAIL, error_message="mismatch"),
    ]
    passed, failed = BatchValidator.print_summary(reports)
    assert passed == 1
    assert failed == 1


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
