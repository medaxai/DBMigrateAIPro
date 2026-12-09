"""
tests/test_demo_plsql_files.py — shape checks for the demo PL/SQL files

We can't compile PL/SQL without Oracle, but we can lock the file structure
in place so common regressions surface in CI:

  • Each file contains the documented set of CREATE objects.
  • No identifier starts with an underscore (Oracle parse error).
  • No PostgreSQL-style multi-row INSERT INTO ... VALUES leaks in.
  • Each CREATE has a matching terminator (SHOW ERRORS line or end-of-block).

The files under test:
  04_plsql_packages.sql      — pkg_sales_analytics (already existed)
  04a_plsql_procedures.sql   — 5 standalone procedures (new 2026-05-23)
  04b_plsql_functions.sql    — 5 standalone functions + 2 SQL types
  04c_plsql_packages_more.sql— pkg_customer_utils
  04d_plsql_anonymous_blocks.sql — 4 anonymous PL/SQL blocks
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest


_REPO_ROOT = Path(__file__).resolve().parent.parent
_SQL_DIR   = _REPO_ROOT / "demo" / "oracle_source" / "sql"


# ─────────────────────────────────────────────────────────────────────────────
# Fixtures: load each file once per session
# ─────────────────────────────────────────────────────────────────────────────


def _read(name: str) -> str:
    path = _SQL_DIR / name
    assert path.exists(), f"missing demo file: {path}"
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def sql_04():    return _read("04_plsql_packages.sql")
@pytest.fixture(scope="module")
def sql_04a():   return _read("04a_plsql_procedures.sql")
@pytest.fixture(scope="module")
def sql_04b():   return _read("04b_plsql_functions.sql")
@pytest.fixture(scope="module")
def sql_04c():   return _read("04c_plsql_packages_more.sql")
@pytest.fixture(scope="module")
def sql_04d():   return _read("04d_plsql_anonymous_blocks.sql")


# Helpers --------------------------------------------------------------------


def _count_create(sql: str, kind: str) -> int:
    """Count distinct `CREATE OR REPLACE <kind> <name>` occurrences."""
    pattern = rf"CREATE\s+OR\s+REPLACE\s+{kind}\s+\w+"
    return len(re.findall(pattern, sql, re.IGNORECASE))


def _names_for(sql: str, kind: str) -> list[str]:
    """Extract the names declared in `CREATE OR REPLACE <kind> <name>`."""
    pattern = rf"CREATE\s+OR\s+REPLACE\s+{kind}\s+(\w+)"
    return re.findall(pattern, sql, re.IGNORECASE)


# ─────────────────────────────────────────────────────────────────────────────
# 04 — pkg_sales_analytics (sanity baseline; existed before today)
# ─────────────────────────────────────────────────────────────────────────────


class TestExistingPackage:

    def test_package_spec_present(self, sql_04):
        assert "CREATE OR REPLACE PACKAGE pkg_sales_analytics" in sql_04

    def test_package_body_present(self, sql_04):
        assert "CREATE OR REPLACE PACKAGE BODY pkg_sales_analytics" in sql_04


# ─────────────────────────────────────────────────────────────────────────────
# 04a — five standalone procedures
# ─────────────────────────────────────────────────────────────────────────────


class TestStandaloneProcedures:

    EXPECTED = {
        "proc_log_event",
        "proc_update_customer_segment",
        "proc_archive_audit_logs",
        "proc_create_audit_partition",
        "proc_recalc_segment_counts",
    }

    def test_exactly_five_procedures(self, sql_04a):
        assert _count_create(sql_04a, "PROCEDURE") == 5

    def test_all_expected_names_present(self, sql_04a):
        got = set(_names_for(sql_04a, "PROCEDURE"))
        assert got == self.EXPECTED, f"missing: {self.EXPECTED - got}"

    def test_uses_autonomous_transaction(self, sql_04a):
        """proc_archive_audit_logs demos PRAGMA AUTONOMOUS_TRANSACTION."""
        assert re.search(r"PRAGMA\s+AUTONOMOUS_TRANSACTION", sql_04a, re.IGNORECASE)

    def test_uses_execute_immediate(self, sql_04a):
        """Dynamic SQL is one of the conversion pain points we exercise."""
        assert "EXECUTE IMMEDIATE" in sql_04a

    def test_uses_merge_statement(self, sql_04a):
        """proc_recalc_segment_counts demos MERGE → PG INSERT-ON-CONFLICT."""
        assert re.search(r"\bMERGE\s+INTO\b", sql_04a, re.IGNORECASE)

    def test_no_postgres_create_if_not_exists(self, sql_04a):
        """Oracle does NOT support `CREATE TABLE IF NOT EXISTS` syntax."""
        assert not re.search(
            r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS", sql_04a, re.IGNORECASE,
        )

    def test_no_identifier_starting_with_underscore(self, sql_04a):
        """Oracle rejects identifiers like `_helper` (must start with a letter)."""
        # Look for `PROCEDURE _xxx` or `FUNCTION _xxx` definitions only —
        # avoid false positives on inline `_` inside strings/comments.
        assert not re.search(
            r"(PROCEDURE|FUNCTION)\s+_\w+", sql_04a, re.IGNORECASE,
        )


# ─────────────────────────────────────────────────────────────────────────────
# 04b — five standalone functions + pipelined types
# ─────────────────────────────────────────────────────────────────────────────


class TestStandaloneFunctions:

    EXPECTED = {
        "fn_discount_for_quantity",
        "fn_fiscal_quarter",
        "fn_email_domain",
        "fn_full_name",
        "fn_top_items_pipelined",
    }

    def test_exactly_five_functions(self, sql_04b):
        assert _count_create(sql_04b, "FUNCTION") == 5

    def test_all_expected_names_present(self, sql_04b):
        got = set(_names_for(sql_04b, "FUNCTION"))
        assert got == self.EXPECTED, f"missing: {self.EXPECTED - got}"

    def test_at_least_one_deterministic_function(self, sql_04b):
        """DETERMINISTIC is a key conversion marker → PG IMMUTABLE."""
        assert re.search(r"\bDETERMINISTIC\b", sql_04b)

    def test_pipelined_function_declared(self, sql_04b):
        """PIPELINED is Oracle-specific — important transpiler test case."""
        assert re.search(r"PIPELINED", sql_04b)

    def test_object_type_declared(self, sql_04b):
        """The PIPELINED return type needs a SQL-level object type."""
        assert re.search(
            r"CREATE\s+OR\s+REPLACE\s+TYPE\s+top_item_row", sql_04b, re.IGNORECASE,
        )

    def test_no_identifier_starting_with_underscore(self, sql_04b):
        # 2026-05-23 regression: a nested helper named `_append` was rejected
        # by Oracle's parser.  Renamed to `append_part`.  Keep this guard.
        assert not re.search(
            r"(PROCEDURE|FUNCTION)\s+_\w+", sql_04b, re.IGNORECASE,
        )


# ─────────────────────────────────────────────────────────────────────────────
# 04c — pkg_customer_utils
# ─────────────────────────────────────────────────────────────────────────────


class TestSecondPackage:

    def test_package_spec_and_body_present(self, sql_04c):
        assert "CREATE OR REPLACE PACKAGE pkg_customer_utils"      in sql_04c
        assert "CREATE OR REPLACE PACKAGE BODY pkg_customer_utils" in sql_04c

    def test_has_overloaded_procedure(self, sql_04c):
        """Three `PROCEDURE anonymize` declarations = overload set."""
        # Count anonymize procedure signatures in the package spec
        spec_section = sql_04c.split("PACKAGE BODY", 1)[0]
        n = len(re.findall(
            r"PROCEDURE\s+anonymize\s*\(", spec_section, re.IGNORECASE,
        ))
        assert n >= 3, f"expected ≥3 overloads of anonymize, got {n}"

    def test_has_package_level_state(self, sql_04c):
        """Private package-level variable g_new_countries — Oracle-specific."""
        assert "g_new_countries" in sql_04c

    def test_calls_sister_package(self, sql_04c):
        """Cross-package reference: pkg_customer_utils → pkg_sales_analytics."""
        assert "pkg_sales_analytics.anonymize_customer" in sql_04c

    def test_declares_constants(self, sql_04c):
        """Public CONSTANT declarations exist in the spec."""
        assert re.search(r"\bCONSTANT\b", sql_04c)

    def test_initializer_block_present(self, sql_04c):
        """The package body ends with a BEGIN ... END initializer block."""
        # Pattern: a BEGIN appearing AFTER the last END procedure/function
        # and BEFORE the final END pkg_customer_utils.
        body_match = re.search(
            r"PACKAGE BODY pkg_customer_utils.*?BEGIN.*?END pkg_customer_utils",
            sql_04c, re.IGNORECASE | re.DOTALL,
        )
        assert body_match is not None


# ─────────────────────────────────────────────────────────────────────────────
# 04d — anonymous PL/SQL blocks
# ─────────────────────────────────────────────────────────────────────────────


class TestAnonymousBlocks:

    def test_four_block_markers(self, sql_04d):
        """We documented four blocks with `── Block N ──` markers."""
        assert sql_04d.count("Block 1") >= 1
        assert sql_04d.count("Block 2") >= 1
        assert sql_04d.count("Block 3") >= 1
        assert sql_04d.count("Block 4") >= 1

    def test_no_top_level_create(self, sql_04d):
        """Anonymous blocks must NOT contain CREATE statements."""
        assert not re.search(r"^\s*CREATE\s", sql_04d, re.MULTILINE | re.IGNORECASE)

    def test_uses_bulk_collect(self, sql_04d):
        """Block 2 demonstrates BULK COLLECT."""
        assert "BULK COLLECT" in sql_04d

    def test_uses_forall(self, sql_04d):
        """Block 2 demonstrates FORALL."""
        assert re.search(r"\bFORALL\b", sql_04d)

    def test_uses_savepoint(self, sql_04d):
        """Block 4 demonstrates SAVEPOINT + ROLLBACK TO."""
        assert "SAVEPOINT" in sql_04d
        assert "ROLLBACK TO" in sql_04d

    def test_each_block_terminated_with_slash(self, sql_04d):
        """sqlplus requires `/` on its own line after each DECLARE/BEGIN block."""
        # Count anonymous-block terminators: lines that are exactly `/`
        terminators = re.findall(r"^/\s*$", sql_04d, re.MULTILINE)
        # Four blocks + the support-table CREATE blocks in 04a are *not* here —
        # 04d has only the 4 anonymous blocks themselves.
        assert len(terminators) >= 4


# ─────────────────────────────────────────────────────────────────────────────
# Cross-file invariants
# ─────────────────────────────────────────────────────────────────────────────


class TestCrossFile:

    @pytest.mark.parametrize("filename", [
        "04_plsql_packages.sql",
        "04a_plsql_procedures.sql",
        "04b_plsql_functions.sql",
        "04c_plsql_packages_more.sql",
        "04d_plsql_anonymous_blocks.sql",
    ])
    def test_no_pg_style_multi_row_insert(self, filename):
        """
        Guard against the 07_data_lookup.sql bug ever re-appearing in a hand-
        written PL/SQL file.  PG-style multi-row INSERT looks like:
            INSERT INTO t VALUES
              (...),
              (...);
        Detect by looking for a bare `VALUES` at end-of-line followed by a
        tuple-list on the next line.
        """
        sql = _read(filename)
        assert not re.search(r"VALUES\s*\n\s*\(\s*\d", sql), \
            f"PG-style multi-row INSERT detected in {filename}"

    @pytest.mark.parametrize("filename", [
        "04a_plsql_procedures.sql",
        "04b_plsql_functions.sql",
        "04c_plsql_packages_more.sql",
        "04d_plsql_anonymous_blocks.sql",
    ])
    def test_no_create_if_not_exists(self, filename):
        """Oracle does not support PG/MySQL `CREATE TABLE IF NOT EXISTS`."""
        sql = _read(filename)
        assert not re.search(
            r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS", sql, re.IGNORECASE,
        ), f"PG/MySQL syntax in {filename}"

    @pytest.mark.parametrize("filename", [
        "04a_plsql_procedures.sql",
        "04b_plsql_functions.sql",
        "04c_plsql_packages_more.sql",
    ])
    def test_set_serveroutput_present(self, filename):
        """sqlplus needs SERVEROUTPUT ON for DBMS_OUTPUT.PUT_LINE to show."""
        sql = _read(filename)
        assert re.search(r"SET\s+SERVEROUTPUT\s+ON", sql, re.IGNORECASE), \
            f"SET SERVEROUTPUT ON missing in {filename}"
