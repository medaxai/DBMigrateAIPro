"""Tests for PartitionSplitter — mock connector tests."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from unittest.mock import MagicMock
from core.partition import PartitionSplitter, Partition


def _mock_connector(fetchone_return=None, fetchall_return=None):
    conn = MagicMock()
    conn.fetchone.return_value = fetchone_return
    conn.fetchall.return_value = fetchall_return or []
    return conn


def test_pk_range_split_creates_correct_number_of_partitions():
    conn = _mock_connector(
        fetchone_return=(1, 1_000_000),   # min=1, max=1_000_000
    )
    splitter = PartitionSplitter(conn, num_workers=4)
    partitions = splitter._pk_range_split("EMPLOYEES", "HR", "EMP_ID", "pg")

    assert len(partitions) == 4
    assert all(isinstance(p, Partition) for p in partitions)
    assert partitions[0].chunk_id == 0
    assert partitions[3].chunk_id == 3


def test_pk_range_where_clauses_are_distinct():
    conn = _mock_connector(fetchone_return=(1, 100))
    splitter = PartitionSplitter(conn, num_workers=4)
    partitions = splitter._pk_range_split("T", "S", "ID", "pg")

    where_clauses = [p.where_clause for p in partitions]
    assert len(set(where_clauses)) == len(where_clauses), "Where clauses must be unique"


def test_pk_range_split_empty_table():
    conn = _mock_connector(fetchone_return=(None, None))
    splitter = PartitionSplitter(conn, num_workers=8)
    partitions = splitter._pk_range_split("EMPTY_TBL", "S", "ID", "pg")
    assert partitions == []


def test_partition_has_table_name():
    conn = _mock_connector(fetchone_return=(0, 999))
    splitter = PartitionSplitter(conn, num_workers=2)
    partitions = splitter._pk_range_split("EMPLOYEES", "HR", "EMP_ID", "pg")
    for p in partitions:
        assert "EMPLOYEES" in p.table_name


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
