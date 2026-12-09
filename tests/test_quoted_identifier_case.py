"""Oracle stores a quoted identifier exactly as written.

SCOTT.ITEM_DUMMY_NEW_v1 was created quoted, so its stored name has a lower-case
tail. Every metadata query asked for ``TABLE_NAME = UPPER(:t)``, which cannot
match it, and the consequences cascaded without a single failure being reported
until the very last step:

    ALL_TAB_COLUMNS                 → no rows  → the table "has no columns"
    CREATE TABLE "s"."t" ()         → accepted → PostgreSQL allows that
    COPY "s"."t" () FROM STDIN      → rejected → once per chunk, 8 of 8
    row-count verification          → 4,217 vs 0

Only the last line told the truth, and only because it is unconditional. The
tests here pin each link in that chain:

  * the stored name is resolved, exactly first and upper-cased second;
  * the extractor's FROM clause is quoted, so Oracle does not re-fold it;
  * an empty column list is refused by the loader rather than sent to COPY;
  * the row estimate matches a mixed-case name too.
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from connectors.base import ConnectionConfig
from connectors.oracle import OracleConnector
from core.partition import PartitionSplitter


# ── resolve_case ────────────────────────────────────────────────────────────

def _oracle_with_fetchone(result):
    o = OracleConnector(ConnectionConfig(
        host="h", port=1521, database="d", username="u", password="p"))
    o.fetchone = MagicMock(return_value=result)
    return o


def test_resolve_case_returns_the_stored_name():
    o = _oracle_with_fetchone(("SCOTT", "ITEM_DUMMY_NEW_v1"))
    assert o.resolve_case("SCOTT", "ITEM_DUMMY_NEW_v1") == (
        "SCOTT", "ITEM_DUMMY_NEW_v1")


def test_resolve_case_query_prefers_an_exact_match():
    """Both spellings can exist at once, and the exact one must win.

    ITEM_DUMMY_NEW_V1 and ITEM_DUMMY_NEW_v1 are two different tables as far as
    Oracle is concerned. Ordering the candidates puts the as-given spelling
    first so the caller gets the table it named.
    """
    o = _oracle_with_fetchone(("SCOTT", "ITEM_DUMMY_NEW_v1"))
    o.resolve_case("SCOTT", "ITEM_DUMMY_NEW_v1")
    sql = o.fetchone.call_args[0][0]
    assert "ORDER BY CASE WHEN TABLE_NAME = :t THEN 0 ELSE 1 END" in sql
    assert "OR TABLE_NAME = UPPER(:t)" in sql


def test_resolve_case_falls_back_to_upper_when_nothing_matches():
    """A name that matches nothing keeps the old behaviour.

    Resolution must not change what happens for a table that is absent — the
    caller still gets the upper-cased name and the same downstream error.
    """
    o = _oracle_with_fetchone(None)
    assert o.resolve_case("scott", "no_such_table") == ("SCOTT", "NO_SUCH_TABLE")


def test_resolve_case_survives_an_unreadable_dictionary():
    o = OracleConnector(ConnectionConfig(
        host="h", port=1521, database="d", username="u", password="p"))
    o.fetchone = MagicMock(side_effect=RuntimeError("ORA-00942"))
    assert o.resolve_case("scott", "emp") == ("SCOTT", "EMP")


# ── the extractor's FROM clause ─────────────────────────────────────────────

def _splitter(num_workers=4):
    conn = MagicMock()
    conn.fetchone.return_value = (100,)
    conn.fetchall.return_value = []
    return PartitionSplitter(conn, num_workers=num_workers)


def test_split_oracle_quotes_the_table_name():
    parts = _splitter().split_oracle("ITEM_DUMMY_NEW_v1", "SCOTT")
    assert parts, "expected one partition per worker"
    for p in parts:
        assert p.table_name == '"SCOTT"."ITEM_DUMMY_NEW_v1"', (
            "an unquoted name is re-folded to upper case when Oracle parses "
            "the extractor's SELECT, which raised ORA-00942 in every chunk")


def test_split_oracle_still_covers_every_row():
    """The quoting change must not disturb the ORA_HASH bucketing."""
    parts = _splitter(num_workers=8).split_oracle("EMP", "SCOTT")
    assert len(parts) == 8
    buckets = sorted(p.extra["hash_bucket"] for p in parts)
    assert buckets == list(range(8))
    assert all(p.where_clause == f"ORA_HASH(ROWID, 7) = {i}"
               for i, p in enumerate(parts))


def test_row_estimate_matches_a_mixed_case_name():
    s = _splitter()
    s.split_oracle("ITEM_DUMMY_NEW_v1", "SCOTT")
    estimate_sql = "\n".join(str(c[0][0]) for c in s.conn.fetchone.call_args_list)
    assert "TABLE_NAME = 'ITEM_DUMMY_NEW_v1'" in estimate_sql, (
        "matching only UPPER(table_name) estimated every chunk at 0 rows, "
        "leaving the progress bar at 0.0% for the whole load")


# ── the loader refuses an empty column list ─────────────────────────────────

def test_bulk_load_refuses_an_empty_column_list():
    from connectors.postgres import PostgresConnector

    pg = PostgresConnector(ConnectionConfig(
        host="h", port=5432, database="d", username="u", password="p"))
    pg._conn = MagicMock()
    with pytest.raises(ValueError, match="no columns to load"):
        pg.bulk_load("item_dummy_new_v1", "scott_smoke", iter([b""]), [])
    pg._conn.cursor.assert_not_called()


def test_bulk_load_names_the_table_it_refused():
    from connectors.postgres import PostgresConnector

    pg = PostgresConnector(ConnectionConfig(
        host="h", port=5432, database="d", username="u", password="p"))
    pg._conn = MagicMock()
    with pytest.raises(ValueError) as exc:
        pg.bulk_load("t", "s", iter([b""]), [])
    assert "s.t" in str(exc.value)
