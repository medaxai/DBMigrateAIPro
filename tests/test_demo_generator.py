"""
tests/test_demo_generator.py — demo Oracle generator emits Oracle-compatible SQL

Why this file exists
────────────────────
On 2026-05-23 a user got ``ORA-00933: SQL command not properly ended``
when running ``07_data_lookup.sql`` against Oracle 19c.  Root cause: the
demo generator (``demo/oracle_source/generator/generate.py``) was emitting
PostgreSQL/MySQL-style multi-row ``INSERT INTO t VALUES (..), (..), (..);``
— a dialect Oracle has never supported, despite the misleading comment in
the source claiming "Oracle 23ai standard multi-row VALUES."

The generator was patched to emit Oracle's ``INSERT ALL ... SELECT 1 FROM
DUAL`` form, and a converter (``fix_postgres_inserts.py``) was added to
fix files produced by the old generator.

This test suite locks both behaviours in place so the regression cannot
return.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest


_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, path: Path):
    """Import a non-package Python file by absolute path."""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def generate_mod():
    """Load demo/oracle_source/generator/generate.py once per session."""
    return _load_module(
        "demo_generate",
        _REPO_ROOT / "demo" / "oracle_source" / "generator" / "generate.py",
    )


@pytest.fixture(scope="module")
def converter_mod():
    """Load demo/oracle_source/fix_postgres_inserts.py once per session."""
    return _load_module(
        "fix_pg_inserts",
        _REPO_ROOT / "demo" / "oracle_source" / "fix_postgres_inserts.py",
    )


# ─────────────────────────────────────────────────────────────────────────────
# 1. Generator output is Oracle-compatible
# ─────────────────────────────────────────────────────────────────────────────


class TestGeneratorOracleSyntax:

    def _write_sample(self, generate_mod, tmp_path: Path, n_rows: int = 5) -> str:
        """Write n_rows rows via SqlWriter and return the file contents."""
        path = tmp_path / "sample.sql"
        w = generate_mod.SqlWriter(
            path,
            "date_dim",
            ["d_date_sk", "d_date", "d_year"],
            batch=10,   # all rows fit in one batch
        )
        for i in range(n_rows):
            w.add(f"({43464 + i}, DATE '2019-01-{i + 1:02d}', 2019)")
        w.close()
        return path.read_text(encoding="utf-8")

    def test_emits_insert_all_header(self, generate_mod, tmp_path):
        sql = self._write_sample(generate_mod, tmp_path)
        assert "INSERT ALL" in sql

    def test_no_pg_style_multi_row_values(self, generate_mod, tmp_path):
        """The bug: lines ending in `VALUES` followed by a list of (...) tuples."""
        sql = self._write_sample(generate_mod, tmp_path)
        # PG-style smoking gun: "VALUES\n  (...)" — multi-row tuple list
        # following a bare VALUES.  Use a regex anchored to start-of-line so
        # we don't accidentally match the per-row "VALUES (...)" inside an
        # INSERT ALL block.
        assert not re.search(r"^\s*VALUES\s*\n\s*\(", sql, re.MULTILINE), \
            "Generator regressed to PG-style multi-row VALUES"

    def test_emits_select_from_dual_terminator(self, generate_mod, tmp_path):
        sql = self._write_sample(generate_mod, tmp_path)
        assert "SELECT 1 FROM DUAL;" in sql

    def test_emits_one_into_per_row(self, generate_mod, tmp_path):
        sql = self._write_sample(generate_mod, tmp_path, n_rows=5)
        # 5 rows → 5 `INTO date_dim (...) VALUES (...)` lines
        into_count = sql.count("INTO date_dim")
        assert into_count == 5

    def test_inserts_terminated_with_semicolon(self, generate_mod, tmp_path):
        """Every INSERT ALL block must end with `SELECT 1 FROM DUAL;`."""
        sql = self._write_sample(generate_mod, tmp_path)
        # The block ends with `SELECT 1 FROM DUAL;\n` — confirm the
        # semicolon is on that line, not floating.
        assert re.search(r"SELECT\s+1\s+FROM\s+DUAL\s*;", sql)

    def test_close_emits_commit(self, generate_mod, tmp_path):
        sql = self._write_sample(generate_mod, tmp_path)
        assert sql.rstrip().endswith("COMMIT;")

    def test_session_pragmas_still_present(self, generate_mod, tmp_path):
        """SET DEFINE OFF and NLS settings are critical for sqlplus loads."""
        sql = self._write_sample(generate_mod, tmp_path)
        assert "SET DEFINE OFF" in sql
        assert "ALTER SESSION SET NLS_DATE_FORMAT" in sql

    def test_multi_batch_emits_multiple_insert_all(self, generate_mod, tmp_path):
        """When the buffer exceeds batch size, we get >1 INSERT ALL blocks."""
        path = tmp_path / "multi.sql"
        w = generate_mod.SqlWriter(
            path, "date_dim", ["d_date_sk", "d_year"], batch=3,
        )
        for i in range(7):  # 7 rows / batch 3 → ceil(7/3) = 3 blocks
            w.add(f"({i}, 2024)")
        w.close()
        sql = path.read_text(encoding="utf-8")
        assert sql.count("INSERT ALL\n") == 3
        assert sql.count("SELECT 1 FROM DUAL;") == 3


# ─────────────────────────────────────────────────────────────────────────────
# 2. Converter handles PG-style legacy files
# ─────────────────────────────────────────────────────────────────────────────


_LEGACY_PG_INSERT = (
    "-- Generated row data for date_dim\n"
    "SET DEFINE OFF\n"
    "INSERT INTO date_dim (d_date_sk, d_date, d_year) VALUES\n"
    "  (1, DATE '2019-01-01', 2019),\n"
    "  (2, DATE '2019-01-02', 2019),\n"
    "  (3, DATE '2019-01-03', 2019);\n"
    "COMMIT;\n"
)


class TestConverterFixesLegacyFiles:

    def test_converter_eliminates_pg_style_block(self, converter_mod):
        out, _ = converter_mod.convert_text(_LEGACY_PG_INSERT)
        # PG-style smoking gun gone
        assert not re.search(r"VALUES\s*\n\s*\(", out)

    def test_converter_emits_insert_all(self, converter_mod):
        out, _ = converter_mod.convert_text(_LEGACY_PG_INSERT)
        assert "INSERT ALL" in out
        assert "SELECT 1 FROM DUAL;" in out

    def test_converter_preserves_row_data(self, converter_mod):
        out, _ = converter_mod.convert_text(_LEGACY_PG_INSERT)
        # Every original row tuple must be present in the output, exactly
        for row in ("(1, DATE '2019-01-01', 2019)",
                    "(2, DATE '2019-01-02', 2019)",
                    "(3, DATE '2019-01-03', 2019)"):
            assert row in out, f"Lost row in conversion: {row}"

    def test_converter_preserves_session_pragmas(self, converter_mod):
        out, _ = converter_mod.convert_text(_LEGACY_PG_INSERT)
        assert "SET DEFINE OFF" in out
        assert "COMMIT;" in out

    def test_converter_stats(self, converter_mod):
        _, stats = converter_mod.convert_text(_LEGACY_PG_INSERT)
        assert stats["inserts_converted"] == 1
        assert stats["rows_total"] == 3

    # ── No-op on already-Oracle SQL ─────────────────────────────────────────

    def test_converter_noop_on_already_oracle_sql(self, converter_mod):
        already_oracle = (
            "INSERT ALL\n"
            "  INTO t (a, b) VALUES (1, 'x')\n"
            "  INTO t (a, b) VALUES (2, 'y')\n"
            "SELECT 1 FROM DUAL;\n"
            "COMMIT;\n"
        )
        out, stats = converter_mod.convert_text(already_oracle)
        assert out == already_oracle
        assert stats["inserts_converted"] == 0
        assert stats["rows_total"] == 0


# ─────────────────────────────────────────────────────────────────────────────
# 3. End-to-end: generator output passes through converter unchanged (idempotent)
# ─────────────────────────────────────────────────────────────────────────────


class TestGeneratorOutputIsAlreadyOracle:
    """
    The strongest possible guard: anything the *patched* generator emits
    should be a fixed-point of the converter.  If a future commit accidentally
    re-introduces a PG-style INSERT, the converter will rewrite it and
    this test will fail.
    """

    def test_converter_is_noop_on_generator_output(self, generate_mod, converter_mod, tmp_path):
        path = tmp_path / "fresh.sql"
        w = generate_mod.SqlWriter(
            path, "item", ["i_item_sk", "i_item_id", "i_color"], batch=4,
        )
        for i in range(10):
            w.add(f"({i}, 'I{i:016d}', 'red')")
        w.close()
        sql = path.read_text(encoding="utf-8")
        out, stats = converter_mod.convert_text(sql)
        assert out == sql, "Generator output is not Oracle-clean — converter rewrote it"
        assert stats["inserts_converted"] == 0
