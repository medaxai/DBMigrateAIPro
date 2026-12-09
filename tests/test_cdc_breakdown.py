"""
Per-table breakdown of what CDC applied.

A run that reports only a grand total cannot answer the first question asked
when reconciliation disagrees: *which* table came up short. The leaderboard in
the dashboard is not enough either — it shows the busiest ten, so a table that
saw no changes at all disappears, and zero applied rows is a finding rather
than an absence.
"""

from __future__ import annotations

import pytest

from cdc.metrics import CDCMetrics


def _applied(m, table, inserts=0, updates=0, deletes=0):
    for _ in range(inserts):
        m.record_applied(table, "INSERT")
    for _ in range(updates):
        m.record_applied(table, "UPDATE")
    for _ in range(deletes):
        m.record_applied(table, "DELETE")


class TestPerTable:
    def test_counts_are_kept_per_table_and_per_operation(self):
        m = CDCMetrics()
        _applied(m, "orders", inserts=3, updates=2, deletes=1)
        _applied(m, "payments", inserts=5)
        per = m.per_table()
        assert per["orders"] == {"insert": 3, "update": 2, "delete": 1}
        assert per["payments"]["insert"] == 5

    def test_every_table_is_returned_not_just_the_busiest(self):
        """top_tables shows ten; reconciliation needs them all."""
        m = CDCMetrics()
        for i in range(14):
            _applied(m, f"t{i:02d}", inserts=i + 1)
        assert len(m.per_table()) == 14
        assert len(m.snapshot()["top_tables"]) == 10

    def test_snapshot_carries_the_full_set(self):
        m = CDCMetrics()
        _applied(m, "orders", inserts=2)
        assert m.snapshot()["per_table"]["orders"]["insert"] == 2

    def test_per_table_is_a_copy(self):
        """Callers must not be able to mutate the live counters."""
        m = CDCMetrics()
        _applied(m, "orders", inserts=1)
        m.per_table()["orders"]["insert"] = 999
        assert m.per_table()["orders"]["insert"] == 1


class TestRenderedBreakdown:
    def test_names_each_table_and_operation(self):
        m = CDCMetrics()
        _applied(m, "orders", inserts=3, updates=2, deletes=1)
        out = m.render_breakdown()
        assert "orders" in out
        assert "INSERT" in out and "UPDATE" in out and "DELETE" in out

    def test_net_rows_counts_inserts_and_deletes_only(self):
        """An UPDATE does not change the row count, so totalling all three
        would overstate the table."""
        m = CDCMetrics()
        _applied(m, "orders", inserts=10, updates=50, deletes=4)
        assert "+6" in m.render_breakdown()

    def test_net_can_be_negative(self):
        m = CDCMetrics()
        _applied(m, "orders", inserts=1, deletes=5)
        assert "-4" in m.render_breakdown()

    def test_totals_row_sums_every_table(self):
        m = CDCMetrics()
        _applied(m, "a", inserts=2)
        _applied(m, "b", inserts=3)
        out = m.render_breakdown()
        assert "2 table(s)" in out and "+5" in out

    def test_empty_run_says_so_rather_than_printing_an_empty_table(self):
        assert "No changes applied yet" in CDCMetrics().render_breakdown()

    def test_a_table_with_no_changes_still_appears(self):
        """Zero applied rows is a finding, not an absence."""
        m = CDCMetrics()
        m.record_applied("quiet_table", "UNKNOWN_OP")   # registers the table
        out = m.render_breakdown()
        assert "quiet_table" in out
