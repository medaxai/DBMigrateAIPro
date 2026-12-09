"""Tests for MigrationAdvisor — the 95% / 5% honesty contract."""
from pathlib import Path

import pytest

from schema.migration_advisor import (
    MigrationAdvisor, MigrationReport, MigrationGap, ConvertedItem,
)

FIX = Path(__file__).parent / "fixtures" / "oracle"


def _read(rel: str) -> str:
    return (FIX / rel).read_text(encoding="utf-8")


# ── Empty / default ──────────────────────────────────────────────────────────

def test_empty_report_zero_pct_zero_total():
    rep = MigrationAdvisor().report()
    assert rep.total == 0
    assert rep.auto_pct == 0.0
    assert rep.auto_converted == []
    assert rep.gaps == []


# ── Materialized views ──────────────────────────────────────────────────────

class TestMV:
    def test_complete_refresh_is_auto(self):
        rep = MigrationAdvisor().report(
            mvs=[("sales_summary_mv", "SELECT region FROM sales", "COMPLETE", False)]
        )
        assert len(rep.auto_converted) == 1
        assert rep.gaps == []
        assert rep.auto_converted[0].construct == "mv"

    def test_fast_refresh_is_a_gap(self):
        rep = MigrationAdvisor().report(
            mvs=[("orders_mv", "SELECT 1", "FAST", False)]
        )
        assert rep.gaps and rep.gaps[0].construct == "mv"
        assert "FAST" in rep.gaps[0].reason or "MV log" in rep.gaps[0].reason
        assert "trigger" in rep.gaps[0].suggestion.lower() or "pg_cron" in rep.gaps[0].suggestion.lower()

    def test_on_commit_is_a_gap(self):
        rep = MigrationAdvisor().report(
            mvs=[("orders_mv", "SELECT 1", "COMPLETE", True)]
        )
        assert rep.gaps and rep.gaps[0].construct == "mv"
        assert "ON COMMIT" in rep.gaps[0].reason
        assert "trigger" in rep.gaps[0].suggestion.lower()


# ── Partitions ──────────────────────────────────────────────────────────────

class TestPartitions:
    def test_range_is_auto(self):
        rep = MigrationAdvisor().report(
            partitions=[_read("partitions/range_monthly.sql")]
        )
        assert len(rep.auto_converted) == 1
        assert rep.auto_converted[0].construct == "partition"

    def test_list_is_auto(self):
        rep = MigrationAdvisor().report(
            partitions=[_read("partitions/list_region.sql")]
        )
        assert len(rep.auto_converted) == 1

    def test_hash_is_auto(self):
        rep = MigrationAdvisor().report(
            partitions=[_read("partitions/hash_4parts.sql")]
        )
        assert len(rep.auto_converted) == 1

    def test_interval_is_a_gap_with_pg_partman_suggestion(self):
        rep = MigrationAdvisor().report(
            partitions=[_read("partitions/interval_daily.sql")]
        )
        assert rep.gaps and rep.gaps[0].construct == "partition"
        assert "pg_partman" in rep.gaps[0].suggestion.lower()

    def test_reference_is_a_gap(self):
        rep = MigrationAdvisor().report(
            partitions=[_read("partitions/reference_partition.sql")]
        )
        assert rep.gaps and rep.gaps[0].construct == "partition"
        assert "parent" in rep.gaps[0].suggestion.lower()


# ── Indexes ─────────────────────────────────────────────────────────────────

class TestIndexes:
    def test_btree_descending_is_auto(self):
        rep = MigrationAdvisor().report(
            indexes=[_read("indexes/descending.sql")]
        )
        assert len(rep.auto_converted) == 1

    def test_function_based_is_auto(self):
        rep = MigrationAdvisor().report(
            indexes=[_read("indexes/function_based.sql")]
        )
        assert len(rep.auto_converted) == 1

    def test_bitmap_is_a_gap_with_brin_suggestion(self):
        rep = MigrationAdvisor().report(
            indexes=[_read("indexes/bitmap_index.sql")]
        )
        assert rep.gaps and rep.gaps[0].construct == "index"
        assert "brin" in rep.gaps[0].suggestion.lower()

    def test_iot_is_a_gap_with_cluster_suggestion(self):
        rep = MigrationAdvisor().report(
            indexes=[_read("indexes/iot.sql")]
        )
        assert rep.gaps and rep.gaps[0].construct == "index"
        assert "cluster" in rep.gaps[0].suggestion.lower()


# ── PL/SQL ──────────────────────────────────────────────────────────────────

class TestPLSQL:
    def test_simple_procedure_is_auto(self):
        src = "CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; END;"
        rep = MigrationAdvisor().report(plsql=[src])
        assert len(rep.auto_converted) == 1
        assert rep.auto_converted[0].construct == "plsql"

    def test_autonomous_is_a_gap_with_dblink(self):
        rep = MigrationAdvisor().report(
            plsql=[_read("plsql/autonomous_transaction.sql")]
        )
        # Autonomous is reported as a gap (the converted code isn't safe)
        assert rep.gaps and rep.gaps[0].construct == "plsql"
        assert "dblink" in rep.gaps[0].suggestion.lower()
        # And it should NOT also be in auto_converted (no double-count)
        assert all(c.name != rep.gaps[0].name for c in rep.auto_converted)

    def test_pipelined_is_a_gap(self):
        rep = MigrationAdvisor().report(
            plsql=[_read("plsql/pipelined_function.sql")]
        )
        assert rep.gaps and rep.gaps[0].construct == "plsql"
        text = (rep.gaps[0].reason + " " + rep.gaps[0].suggestion).lower()
        assert "setof" in text or "return next" in text

    def test_bulk_collect_is_a_gap(self):
        rep = MigrationAdvisor().report(
            plsql=[_read("plsql/bulk_collect.sql")]
        )
        assert rep.gaps and rep.gaps[0].construct == "plsql"
        assert "array_agg" in rep.gaps[0].suggestion.lower()


# ── Aggregate behaviour (the 95%/5% claim) ─────────────────────────────────

class TestAggregate:
    def test_realistic_mix_lands_above_50pct(self):
        """A representative mix should mostly auto-translate; the gap items
        should be the genuinely hard cases."""
        rep = MigrationAdvisor().report(
            mvs=[
                ("good_mv",  "SELECT 1", "COMPLETE", False),
                ("good_mv2", "SELECT 1", "FORCE",    False),
                ("hard_mv",  "SELECT 1", "FAST",     False),     # gap
            ],
            partitions=[
                _read("partitions/range_monthly.sql"),
                _read("partitions/list_region.sql"),
                _read("partitions/hash_4parts.sql"),
                _read("partitions/composite_range_hash.sql"),
                _read("partitions/interval_daily.sql"),          # gap
                _read("partitions/reference_partition.sql"),     # gap
            ],
            indexes=[
                _read("indexes/descending.sql"),
                _read("indexes/function_based.sql"),
                _read("indexes/partial_predicate.sql"),
                _read("indexes/bitmap_index.sql"),               # gap
                _read("indexes/reverse_key.sql"),                # gap
                _read("indexes/iot.sql"),                        # gap
            ],
            plsql=[
                "CREATE OR REPLACE PROCEDURE p1 IS BEGIN NULL; END;",
                "CREATE OR REPLACE FUNCTION f1 RETURN NUMBER IS BEGIN RETURN 1; END;",
                _read("plsql/rowtype_param.sql"),
                _read("plsql/autonomous_transaction.sql"),       # gap
                _read("plsql/pipelined_function.sql"),           # gap
                _read("plsql/bulk_collect.sql"),                 # gap
            ],
        )
        assert rep.total == 21
        # 21 items, ~9 gaps → ~57% auto. We assert >= 50% to leave headroom.
        assert rep.auto_pct >= 50.0
        assert len(rep.gaps) >= 8

    def test_summary_string_is_human_readable(self):
        rep = MigrationAdvisor().report(
            mvs=[("a", "SELECT 1", "COMPLETE", False)],
            indexes=[_read("indexes/bitmap_index.sql")],
        )
        text = rep.summary()
        assert "Auto-converted" in text
        assert "/" in text and "%" in text
        assert "gap" in text.lower()

    def test_gap_carries_original_for_audit(self):
        rep = MigrationAdvisor().report(
            indexes=[_read("indexes/bitmap_index.sql")]
        )
        assert rep.gaps[0].original.strip() != ""
        assert "BITMAP" in rep.gaps[0].original.upper()
