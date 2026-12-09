"""Tests for PartitionConverter — Oracle PARTITION BY → PostgreSQL declarative partitioning."""
from pathlib import Path

import pytest

from schema.partition_converter import PartitionConverter, PartitionResult

FIX = Path(__file__).parent / "fixtures" / "oracle" / "partitions"


def _conv() -> PartitionConverter:
    return PartitionConverter()


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ── RANGE ────────────────────────────────────────────────────────────────────

class TestRange:
    def test_strategy_detected(self):
        r = _conv().convert(_read("range_monthly.sql"))
        assert r.strategy == "RANGE"
        assert r.column == "event_date"
        assert r.auto_translated

    def test_parent_uses_partition_by_range(self):
        r = _conv().convert(_read("range_monthly.sql"))
        assert "PARTITION BY RANGE (event_date)" in r.pg_sql

    def test_children_use_for_values_from_to(self):
        r = _conv().convert(_read("range_monthly.sql"))
        assert "FOR VALUES FROM" in r.pg_sql
        # First partition starts at MINVALUE (no preceding LESS THAN)
        assert "FROM (MINVALUE) TO" in r.pg_sql
        # Each Oracle TO_DATE(...) becomes PG DATE '...'
        assert "DATE '2025-02-01'" in r.pg_sql
        assert "DATE '2025-03-01'" in r.pg_sql
        assert "DATE '2025-04-01'" in r.pg_sql

    def test_three_child_partitions_emitted(self):
        r = _conv().convert(_read("range_monthly.sql"))
        assert r.pg_sql.count("PARTITION OF events") == 3


# ── LIST ─────────────────────────────────────────────────────────────────────

class TestList:
    def test_strategy_detected(self):
        r = _conv().convert(_read("list_region.sql"))
        assert r.strategy == "LIST"
        assert r.column == "region"
        assert r.auto_translated

    def test_for_values_in(self):
        r = _conv().convert(_read("list_region.sql"))
        assert "FOR VALUES IN ('N','NW','NE')" in r.pg_sql
        assert "FOR VALUES IN ('S','SW','SE')" in r.pg_sql

    def test_default_partition_uses_pg_default_clause(self):
        r = _conv().convert(_read("list_region.sql"))
        assert "DEFAULT;" in r.pg_sql
        # Should not literally have FOR VALUES IN (DEFAULT)
        assert "FOR VALUES IN (DEFAULT)" not in r.pg_sql


# ── HASH ─────────────────────────────────────────────────────────────────────

class TestHash:
    def test_strategy_detected(self):
        r = _conv().convert(_read("hash_4parts.sql"))
        assert r.strategy == "HASH"
        assert r.column == "customer_id"
        assert r.auto_translated

    def test_modulus_remainder_emitted(self):
        r = _conv().convert(_read("hash_4parts.sql"))
        # 4 child partitions with MODULUS 4, REMAINDER 0..3
        for i in range(4):
            assert f"MODULUS 4, REMAINDER {i}" in r.pg_sql
        assert r.pg_sql.count("PARTITION OF orders") == 4


# ── INTERVAL ────────────────────────────────────────────────────────────────

class TestInterval:
    def test_strategy_marked_interval_not_auto(self):
        r = _conv().convert(_read("interval_daily.sql"))
        assert r.strategy == "INTERVAL"
        assert r.auto_translated is False

    def test_warning_and_pg_partman_suggestion(self):
        r = _conv().convert(_read("interval_daily.sql"))
        joined = " ".join(r.warnings + r.suggestions).lower()
        assert "no native" in joined or "no native postgresql" in joined
        assert "pg_partman" in joined

    def test_seed_range_table_emitted(self):
        r = _conv().convert(_read("interval_daily.sql"))
        assert "PARTITION BY RANGE" in r.pg_sql
        assert "partman.create_parent" in r.pg_sql


# ── REFERENCE ────────────────────────────────────────────────────────────────

class TestReference:
    def test_not_auto_translated(self):
        r = _conv().convert(_read("reference_partition.sql"))
        assert r.strategy == "REFERENCE"
        assert r.auto_translated is False

    def test_actionable_suggestion(self):
        r = _conv().convert(_read("reference_partition.sql"))
        # Suggestion must mention the FK and tell the user to replicate parent's strategy
        text = " ".join(r.suggestions).lower()
        assert "fk" in text or "foreign key" in text or "fk_order" in text
        assert "parent" in text


# ── COMPOSITE (RANGE × HASH) ────────────────────────────────────────────────

class TestComposite:
    def test_strategy_detected(self):
        r = _conv().convert(_read("composite_range_hash.sql"))
        assert r.strategy == "COMPOSITE"
        assert r.sub_strategy == "HASH"
        assert r.subpartitions == 4

    def test_parent_is_range(self):
        r = _conv().convert(_read("composite_range_hash.sql"))
        assert "PARTITION BY RANGE (invoice_date)" in r.pg_sql

    def test_each_primary_partition_has_subpartitions(self):
        r = _conv().convert(_read("composite_range_hash.sql"))
        # 2 primary RANGE partitions × 4 HASH sub-partitions each = 8 leaves + 2 mid + 1 root
        assert "PARTITION BY HASH (customer_id)" in r.pg_sql
        # 4 modulus/remainder lines per primary partition
        for prefix in ("invoices_p_2024", "invoices_p_2025"):
            for i in range(4):
                assert f"{prefix}_p{i}" in r.pg_sql


# ── No partition clause (passthrough) ───────────────────────────────────────

def test_passthrough_no_partition_clause():
    ddl = "CREATE TABLE plain_table (id NUMBER PRIMARY KEY, name VARCHAR2(100))"
    r = _conv().convert(ddl)
    assert r.strategy == "NONE"
    assert r.pg_sql.endswith(";")
    assert r.auto_translated
