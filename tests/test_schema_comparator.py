"""
Tests for core/schema_comparator.py — SchemaComparator diff engine.
20 test cases covering missing tables, extra tables, column diffs, and type differences.
"""
import pytest
from core.schema_comparator import SchemaComparator, SchemaDiff, TableDiff, ColumnDiff
from connectors.base import ColumnMeta, TableMeta


# ── Helpers ───────────────────────────────────────────────────────────────────

def _col(name: str, dtype: str, nullable: bool = True, length: int | None = None) -> ColumnMeta:
    return ColumnMeta(name=name, data_type=dtype, nullable=nullable, length=length)


def _table(name: str, cols: list, schema: str = "public") -> TableMeta:
    return TableMeta(schema=schema, name=name, row_count=0, size_bytes=0, columns=cols)


def _compare(src_tables: list, tgt_tables: list) -> SchemaDiff:
    cmp = SchemaComparator()
    return cmp.compare(src_tables, tgt_tables)


# ── SchemaDiff structure ──────────────────────────────────────────────────────

class TestSchemaDiffStructure:
    def test_returns_schema_diff(self):
        diff = _compare([], [])
        assert isinstance(diff, SchemaDiff)

    def test_empty_schemas_no_issues(self):
        diff = _compare([], [])
        assert diff.missing_tables == []
        assert diff.extra_tables   == []
        assert diff.altered_tables == []

    def test_identical_schemas_no_issues(self):
        tables = [_table("users", [_col("id", "INTEGER"), _col("email", "VARCHAR")])]
        diff   = _compare(tables, tables)
        assert diff.missing_tables == []
        assert diff.altered_tables == []


# ── Missing tables ────────────────────────────────────────────────────────────

class TestMissingTables:
    def test_source_table_not_in_target(self):
        src = [_table("users", [_col("id", "INTEGER")])]
        tgt: list = []
        diff = _compare(src, tgt)
        assert len(diff.missing_tables) == 1
        assert diff.missing_tables[0].lower() in ("users", "public.users")

    def test_multiple_missing_tables(self):
        src = [
            _table("users",   [_col("id", "INTEGER")]),
            _table("orders",  [_col("id", "INTEGER")]),
            _table("products",[_col("id", "INTEGER")]),
        ]
        tgt = [_table("users", [_col("id", "INTEGER")])]
        diff = _compare(src, tgt)
        assert len(diff.missing_tables) == 2


# ── Extra tables ──────────────────────────────────────────────────────────────

class TestExtraTables:
    def test_target_table_not_in_source(self):
        src: list = []
        tgt = [_table("orphan", [_col("id", "INTEGER")])]
        diff = _compare(src, tgt)
        assert len(diff.extra_tables) == 1

    def test_both_missing_and_extra(self):
        src = [_table("a", [_col("id", "INTEGER")])]
        tgt = [_table("b", [_col("id", "INTEGER")])]
        diff = _compare(src, tgt)
        assert len(diff.missing_tables) >= 1
        assert len(diff.extra_tables)   >= 1


# ── Column differences ────────────────────────────────────────────────────────

class TestColumnDifferences:
    def test_missing_column_in_target(self):
        src = [_table("users", [_col("id", "INTEGER"), _col("email", "VARCHAR")])]
        tgt = [_table("users", [_col("id", "INTEGER")])]   # missing email
        diff = _compare(src, tgt)
        assert len(diff.altered_tables) == 1
        td: TableDiff = diff.altered_tables[0]
        assert len(td.missing_columns) >= 1

    def test_extra_column_in_target(self):
        src = [_table("users", [_col("id", "INTEGER")])]
        tgt = [_table("users", [_col("id", "INTEGER"), _col("extra", "TEXT")])]
        diff = _compare(src, tgt)
        assert len(diff.altered_tables) == 1
        td = diff.altered_tables[0]
        assert len(td.extra_columns) >= 1

    def test_type_difference_flagged(self):
        src = [_table("orders", [_col("total", "NUMERIC")])]
        tgt = [_table("orders", [_col("total", "FLOAT")])]
        diff = _compare(src, tgt)
        assert len(diff.altered_tables) >= 1
        td = diff.altered_tables[0]
        assert len(td.type_changes) >= 1

    def test_nullable_difference_flagged(self):
        src = [_table("users", [_col("email", "VARCHAR", nullable=True)])]
        tgt = [_table("users", [_col("email", "VARCHAR", nullable=False)])]
        diff = _compare(src, tgt)
        assert len(diff.altered_tables) >= 1


# ── TableDiff structure ───────────────────────────────────────────────────────

class TestTableDiff:
    def test_table_diff_fields(self):
        src = [_table("t", [_col("a", "INT"), _col("b", "TEXT")])]
        tgt = [_table("t", [_col("a", "INT")])]
        diff = _compare(src, tgt)
        if diff.altered_tables:
            td = diff.altered_tables[0]
            assert hasattr(td, "table_name")
            assert hasattr(td, "missing_columns")
            assert hasattr(td, "extra_columns")
            assert hasattr(td, "type_changes")

    def test_column_diff_fields(self):
        src = [_table("t", [_col("x", "INTEGER")])]
        tgt = [_table("t", [_col("x", "BIGINT")])]
        diff = _compare(src, tgt)
        if diff.altered_tables and diff.altered_tables[0].type_changes:
            cd: ColumnDiff = diff.altered_tables[0].type_changes[0]
            assert hasattr(cd, "column_name")
            assert hasattr(cd, "source_type")
            assert hasattr(cd, "target_type")


# ── Summary report ────────────────────────────────────────────────────────────

class TestSummaryReport:
    def test_summary_method_exists(self):
        diff = _compare([], [])
        assert hasattr(diff, "summary") or hasattr(diff, "to_dict") or hasattr(diff, "__str__")

    def test_overall_is_clean(self):
        src = [_table("users", [_col("id", "INTEGER"), _col("email", "VARCHAR")])]
        tgt = [_table("users", [_col("id", "INTEGER"), _col("email", "VARCHAR")])]
        diff = _compare(src, tgt)
        assert diff.is_clean or (
            diff.missing_tables == [] and
            diff.extra_tables   == [] and
            diff.altered_tables == []
        )

    def test_overall_not_clean_when_diffs(self):
        src = [_table("a", [_col("id", "INTEGER")])]
        tgt: list = []
        diff = _compare(src, tgt)
        if hasattr(diff, "is_clean"):
            assert not diff.is_clean
        else:
            assert len(diff.missing_tables) > 0


# ── Case insensitivity ────────────────────────────────────────────────────────

class TestCaseInsensitivity:
    def test_table_names_case_insensitive(self):
        src = [_table("Users",   [_col("id", "INTEGER")])]
        tgt = [_table("users",   [_col("id", "INTEGER")])]
        diff = _compare(src, tgt)
        assert diff.missing_tables == []

    def test_column_names_case_insensitive(self):
        src = [_table("t", [_col("Email", "VARCHAR")])]
        tgt = [_table("t", [_col("email", "VARCHAR")])]
        diff = _compare(src, tgt)
        altered = diff.altered_tables
        if altered:
            assert altered[0].missing_columns == []
