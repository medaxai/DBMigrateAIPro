"""Tests for IndexConverter — Oracle index DDL → PostgreSQL."""
import re
from pathlib import Path

import pytest

from schema.index_converter import IndexConverter

FIX = Path(__file__).parent / "fixtures" / "oracle" / "indexes"


def _conv() -> IndexConverter:
    return IndexConverter()


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ── Plain B-tree / DESCENDING ───────────────────────────────────────────────

class TestDescending:
    def test_passes_through_unchanged(self):
        r = _conv().convert(_read("descending.sql"))
        assert r.index_kind == "DESCENDING"
        assert r.auto_translated
        assert "DESC" in r.pg_sql.upper()
        assert "CREATE INDEX" in r.pg_sql
        assert r.pg_sql.endswith(";")
        assert not r.warnings


# ── Function-based ──────────────────────────────────────────────────────────

class TestFunctionBased:
    def test_kept_as_expression_index(self):
        r = _conv().convert(_read("function_based.sql"))
        assert r.index_kind == "FUNCTION-BASED"
        assert r.auto_translated
        assert "UPPER(last_name)" in r.pg_sql
        assert not r.warnings


# ── Bitmap ──────────────────────────────────────────────────────────────────

class TestBitmap:
    @staticmethod
    def _ddl_only(pg_sql: str) -> str:
        return "\n".join(
            ln for ln in pg_sql.splitlines() if not ln.lstrip().startswith("--")
        )

    def test_falls_back_to_btree_with_warning(self):
        r = _conv().convert(_read("bitmap_index.sql"))
        assert r.index_kind == "BITMAP"
        assert r.auto_translated is False
        assert any("bitmap" in w.lower() for w in r.warnings)
        # The actual DDL is a runnable PG B-tree CREATE INDEX (no BITMAP keyword)
        ddl = self._ddl_only(r.pg_sql)
        assert "CREATE INDEX" in ddl
        assert "BITMAP" not in ddl.upper()

    def test_brin_suggestion_emitted(self):
        r = _conv().convert(_read("bitmap_index.sql"))
        joined = " ".join(r.suggestions).lower()
        assert "brin" in joined


# ── Reverse-key ─────────────────────────────────────────────────────────────

class TestReverse:
    @staticmethod
    def _ddl_only(pg_sql: str) -> str:
        return "\n".join(
            ln for ln in pg_sql.splitlines() if not ln.lstrip().startswith("--")
        )

    def test_falls_back_to_btree(self):
        r = _conv().convert(_read("reverse_key.sql"))
        assert r.index_kind == "REVERSE"
        assert r.auto_translated is False
        ddl = self._ddl_only(r.pg_sql)
        # The DDL must not contain a trailing REVERSE keyword (PG syntax error)
        assert not re.search(r"\bREVERSE\s*;?\s*$", ddl, re.IGNORECASE | re.MULTILINE)
        assert any("reverse" in w.lower() for w in r.warnings)

    def test_helpful_pg_explanation_in_suggestions(self):
        r = _conv().convert(_read("reverse_key.sql"))
        text = " ".join(r.suggestions).lower()
        assert "right-hand" in text or "contention" in text


# ── IOT ─────────────────────────────────────────────────────────────────────

class TestIOT:
    def test_iot_converted_to_heap(self):
        r = _conv().convert(_read("iot.sql"))
        assert r.index_kind == "IOT"
        assert r.auto_translated is False
        # The actual CREATE TABLE statement must not carry ORGANIZATION INDEX
        non_comment = "\n".join(
            ln for ln in r.pg_sql.splitlines()
            if not ln.lstrip().startswith("--")
        )
        assert "ORGANIZATION INDEX" not in non_comment.upper()
        assert any("iot" in w.lower() or "organization index" in w.lower()
                   for w in r.warnings)

    def test_cluster_suggestion_emitted(self):
        r = _conv().convert(_read("iot.sql"))
        joined = " ".join(r.suggestions).lower()
        assert "cluster" in joined


# ── Partial-like (CASE / ELSE NULL) ─────────────────────────────────────────

class TestPartialLike:
    def test_case_idiom_converted_to_partial_index(self):
        r = _conv().convert(_read("partial_predicate.sql"))
        assert r.index_kind == "PARTIAL_LIKE"
        assert r.auto_translated
        # Real partial-index syntax
        assert "WHERE" in r.pg_sql
        assert "status = 'ACTIVE'" in r.pg_sql
        assert "CREATE INDEX" in r.pg_sql
        # Indexed column should be `user_id`, not the CASE expression
        assert "(user_id)" in r.pg_sql


# ── Edge cases ──────────────────────────────────────────────────────────────

class TestEdges:
    def test_unique_index_passes_through(self):
        r = _conv().convert("CREATE UNIQUE INDEX idx_email ON users (email)")
        assert r.index_kind == "UNIQUE"
        assert "UNIQUE INDEX" in r.pg_sql

    def test_compound_btree_passes_through(self):
        r = _conv().convert("CREATE INDEX idx_a_b ON t (a, b)")
        assert r.index_kind == "NORMAL"
        assert "(a, b)" in r.pg_sql

    def test_name_and_table_extracted(self):
        r = _conv().convert("CREATE INDEX idx_x ON sales.orders (id)")
        assert r.name == "idx_x"
        assert r.table == "sales.orders"
