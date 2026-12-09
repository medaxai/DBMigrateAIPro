"""
Validation sweep.

Single-table validation makes the operator the aggregator: twenty tables
means twenty invocations, twenty exit codes, and a judgement call made at the
end of a cutover window, which is when judgement is worst. The sweep runs the
set, keeps going after a failure so every problem surfaces in one pass, and
returns one verdict.
"""

from __future__ import annotations

import pytest

from core.validation_sweep import (
    TableOutcome,
    ValidationSweep,
    parse_table_map,
)


class _Outcome:
    def __init__(self, passed, reason="", source_rows=None, target_rows=None):
        self.passed = passed
        self.reason = reason
        self.source_rows = source_rows
        self.target_rows = target_rows


def _sweep(responses, **kw):
    calls = []

    def validate_one(src, tgt):
        calls.append((src, tgt))
        value = responses[src]
        if isinstance(value, Exception):
            raise value
        return value

    sweep = ValidationSweep(validate_one, **kw)
    return sweep, calls


class TestAggregation:
    def test_all_passing_is_one_clean_verdict(self):
        sweep, _ = _sweep({"A": _Outcome(True), "B": _Outcome(True)})
        report = sweep.run({"A": "a", "B": "b"})
        assert report.ok is True
        assert len(report.passed) == 2
        assert "every table validated" in report.render()

    def test_one_mismatch_fails_the_whole_sweep(self):
        sweep, _ = _sweep({"A": _Outcome(True),
                           "B": _Outcome(False, "checksum differs on SALARY")})
        report = sweep.run({"A": "a", "B": "b"})
        assert report.ok is False
        assert len(report.mismatched) == 1
        assert "do not sign off" in report.render()

    def test_mismatch_reason_reaches_the_report(self):
        sweep, _ = _sweep({"A": _Outcome(False, "checksum differs on SALARY")})
        assert "checksum differs on SALARY" in sweep.run({"A": "a"}).render()


class TestKeepsGoing:
    def test_a_failure_does_not_stop_the_remaining_tables(self):
        """Stopping early means one problem per re-run."""
        sweep, calls = _sweep({
            "A": RuntimeError("connection reset"),
            "B": _Outcome(True),
            "C": _Outcome(False, "row count differs"),
        })
        report = sweep.run({"A": "a", "B": "b", "C": "c"})
        assert [c[0] for c in calls] == ["A", "B", "C"]
        assert len(report.results) == 3

    def test_every_problem_is_reported_in_one_pass(self):
        sweep, _ = _sweep({
            "A": RuntimeError("connection reset"),
            "B": _Outcome(False, "row count differs"),
        })
        report = sweep.run({"A": "a", "B": "b"})
        assert len(report.errored) == 1 and len(report.mismatched) == 1


class TestErrorsAreNotPasses:
    def test_a_table_that_could_not_be_validated_counts_against_us(self):
        """Unvalidated is indistinguishable from failed; treating it as a
        pass is how a sweep gives false assurance."""
        sweep, _ = _sweep({"A": RuntimeError("ORA-00942")})
        report = sweep.run({"A": "a"})
        assert report.results[0].outcome is TableOutcome.ERROR
        assert report.ok is False

    def test_error_text_is_kept(self):
        sweep, _ = _sweep({"A": RuntimeError("ORA-00942: table does not exist")})
        assert "ORA-00942" in sweep.run({"A": "a"}).render()


class TestRowCounts:
    def test_row_delta_is_computed(self):
        sweep, _ = _sweep({"A": _Outcome(True, source_rows=1000, target_rows=998)})
        r = sweep.run({"A": "a"}).results[0]
        assert r.row_delta == -2

    def test_delta_shown_even_when_the_table_passed(self):
        sweep, _ = _sweep({"A": _Outcome(True, source_rows=1000, target_rows=998)})
        assert "-2" in sweep.run({"A": "a"}).render()

    def test_no_counts_means_no_delta(self):
        sweep, _ = _sweep({"A": _Outcome(True)})
        assert sweep.run({"A": "a"}).results[0].row_delta is None


class TestProgress:
    def test_each_table_is_reported_as_it_finishes(self):
        seen = []
        sweep, _ = _sweep({"A": _Outcome(True), "B": _Outcome(True)},
                          on_progress=seen.append)
        sweep.run({"A": "a", "B": "b"})
        assert [r.source_table for r in seen] == ["A", "B"]


class TestSerialisation:
    def test_dict_form_carries_the_counts(self):
        sweep, _ = _sweep({"A": _Outcome(True), "B": _Outcome(False, "differs")})
        d = sweep.run({"A": "a", "B": "b"}).to_dict()
        assert d["tables"] == 2 and d["passed"] == 1 and d["mismatched"] == 1
        assert d["ok"] is False


class TestTableMapParsing:
    def test_explicit_mapping(self):
        assert parse_table_map("HR.EMP=hr.emp") == {"HR.EMP": "hr.emp"}

    def test_unmapped_name_keeps_its_own(self):
        assert parse_table_map("HR.EMP") == {"HR.EMP": "HR.EMP"}

    def test_mixed_list_and_whitespace(self):
        assert parse_table_map(" HR.A=hr.a , HR.B ") == {
            "HR.A": "hr.a", "HR.B": "HR.B"}

    def test_empty_entries_are_ignored(self):
        assert parse_table_map("HR.A,,") == {"HR.A": "HR.A"}
