"""
Regression tests for the incremental-sync ON CONFLICT target resolution
(core/pg_incremental). A table with no primary key used to fall back to a
hardcoded "id" conflict column -> 'column "id" does not exist'. Now it prefers
PK -> unique constraint -> a configured column that exists, else a clear error.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from core.pg_incremental import _resolve_conflict_columns, _build_upsert_sql


class _Res:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConn:
    """Answers the PK / unique-constraint introspection queries by inspecting
    the contype filter in the SQL."""
    def __init__(self, pk=None, uq=None):
        self.pk = pk or []
        self.uq = uq or []

    def execute(self, sql, params=None):
        s = sql.lower()
        if "contype = 'p'" in s:
            return _Res([(c,) for c in self.pk])
        if "contype = 'u'" in s:
            return _Res([("uq_name", c) for c in self.uq])
        return _Res([])


COLS = ["code", "name", "updated_at"]


def test_prefers_primary_key():
    conn = _FakeConn(pk=["id"], uq=["code"])
    assert _resolve_conflict_columns(conn, "public", "t", ["id"] + COLS, "id") == ["id"]


def test_falls_back_to_unique_constraint():
    conn = _FakeConn(pk=[], uq=["code"])
    assert _resolve_conflict_columns(conn, "public", "t", COLS, "id") == ["code"]


def test_uses_configured_pk_only_if_it_exists():
    conn = _FakeConn(pk=[], uq=[])
    assert _resolve_conflict_columns(conn, "public", "t", ["id"] + COLS, "id") == ["id"]


def test_raises_when_no_conflict_key_and_id_missing():
    conn = _FakeConn(pk=[], uq=[])
    with pytest.raises(RuntimeError) as exc:
        _resolve_conflict_columns(conn, "public", "t", COLS, "id")
    msg = str(exc.value)
    assert "no primary key or unique constraint" in msg and "id" in msg


def test_build_upsert_uses_resolved_conflict_cols():
    sql = _build_upsert_sql("public", "t", COLS, ["code"])
    assert 'ON CONFLICT ("code")' in sql
    assert 'DO UPDATE SET' in sql and '"name" = EXCLUDED."name"' in sql


def test_build_upsert_do_nothing_when_all_cols_are_key():
    sql = _build_upsert_sql("public", "t", ["code"], ["code"])
    assert "DO NOTHING" in sql
