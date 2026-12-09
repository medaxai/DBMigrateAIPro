"""
Tests for the conversion regression harness.

The harness is the release gate: it must classify a change to conversion
behaviour correctly, and in particular must never confuse "the transpiler got
better" with "the verifier stopped looking".
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import json
from pathlib import Path

import pytest

from schema.conversion_verifier import Outcome
from schema.regression_harness import (
    Baseline,
    CaseSnapshot,
    DEFAULT_BASELINE,
    DEFAULT_CORPUS_DIR,
    FAILING_VERDICTS,
    OUTCOME_RANK,
    RegressionHarness,
    Verdict,
)


def snap(case="c.sql", outcome=Outcome.CLEAN.value, rules=(), sha="aaa",
         critical=0, high=0, medium=0) -> CaseSnapshot:
    return CaseSnapshot(
        case=case, outcome=outcome, rule_ids=sorted(rules), converted_sha=sha,
        critical=critical, high=high, medium=medium,
    )


def compare_one(base: CaseSnapshot, now: CaseSnapshot) -> Verdict:
    baseline = Baseline.from_snapshots([base])
    return RegressionHarness.compare(baseline, [now]).comparisons[0].verdict


# ── Snapshot and baseline modelling ───────────────────────────────────────────

class TestSnapshotModel:

    def test_outcome_rank_orders_best_to_worst(self):
        assert (OUTCOME_RANK[Outcome.CLEAN.value]
                < OUTCOME_RANK[Outcome.CONVERTED_WITH_CHANGES.value]
                < OUTCOME_RANK[Outcome.PARTIAL.value]
                < OUTCOME_RANK[Outcome.NEEDS_REVIEW.value]
                < OUTCOME_RANK[Outcome.UNSUPPORTED.value]
                < OUTCOME_RANK[Outcome.FAILED.value])

    def test_every_outcome_has_a_rank(self):
        for outcome in Outcome:
            assert outcome.value in OUTCOME_RANK

    def test_snapshot_round_trips_through_dict(self):
        s = snap(rules=["RES002", "SEM004"], critical=1, high=2, medium=3)
        assert CaseSnapshot.from_dict(s.to_dict()) == s

    def test_snapshot_rule_ids_are_sorted_for_stable_diffs(self):
        s = CaseSnapshot(case="c", rule_ids=["SEM004", "RES002"])
        assert s.to_dict()["rule_ids"] == ["RES002", "SEM004"]

    def test_unknown_outcome_ranks_worst(self):
        s = CaseSnapshot(case="c", outcome="something_new")
        assert s.outcome_rank == len(OUTCOME_RANK)


class TestBaselinePersistence:

    def test_save_and_load_round_trip(self, tmp_path):
        base = Baseline.from_snapshots(
            [snap("a.sql"), snap("b.sql")], tool_version="1.2.3")
        path = base.save(tmp_path / "baseline.json")
        loaded = Baseline.load(path)
        assert loaded.tool_version == "1.2.3"
        assert set(loaded.snapshots) == {"a.sql", "b.sql"}

    def test_saved_file_is_valid_json(self, tmp_path):
        path = Baseline.from_snapshots([snap()]).save(tmp_path / "b.json")
        json.loads(path.read_text(encoding="utf-8"))

    def test_save_creates_missing_directories(self, tmp_path):
        path = Baseline.from_snapshots([snap()]).save(
            tmp_path / "nested" / "deeper" / "b.json")
        assert path.exists()

    def test_baseline_records_a_creation_timestamp(self):
        assert Baseline.from_snapshots([snap()]).created_at.endswith("Z")

    def test_snapshots_are_written_in_sorted_order(self, tmp_path):
        base = Baseline.from_snapshots([snap("z.sql"), snap("a.sql")])
        path = base.save(tmp_path / "b.json")
        keys = list(json.loads(path.read_text(encoding="utf-8"))["snapshots"])
        assert keys == sorted(keys)


# ── Classification logic ──────────────────────────────────────────────────────

class TestClassification:
    """
    The discriminator: whether the converted SQL itself changed decides how a
    change in findings should be read.
    """

    def test_identical_snapshot_is_unchanged(self):
        assert compare_one(snap(rules=["RES002"]),
                           snap(rules=["RES002"])) is Verdict.UNCHANGED

    def test_lost_rule_on_unchanged_output_is_detection_loss(self):
        assert compare_one(
            snap(rules=["RES002", "SEM004"], sha="same"),
            snap(rules=["RES002"], sha="same"),
        ) is Verdict.DETECTION_LOSS

    def test_gained_rule_on_unchanged_output_is_detection_gain(self):
        assert compare_one(
            snap(rules=["RES002"], sha="same"),
            snap(rules=["RES002", "SEM004"], sha="same"),
        ) is Verdict.DETECTION_GAIN

    def test_lost_rule_on_changed_output_is_an_improvement_not_a_loss(self):
        """The transpiler was fixed — the defect is genuinely gone."""
        assert compare_one(
            snap(outcome=Outcome.FAILED.value, rules=["SYN008"], sha="old"),
            snap(outcome=Outcome.CLEAN.value, rules=[], sha="new"),
        ) is Verdict.CONVERSION_IMPROVEMENT

    def test_worse_outcome_on_changed_output_is_a_regression(self):
        assert compare_one(
            snap(outcome=Outcome.CLEAN.value, sha="old"),
            snap(outcome=Outcome.FAILED.value, sha="new"),
        ) is Verdict.CONVERSION_REGRESSION

    def test_same_outcome_with_more_critical_findings_is_a_regression(self):
        assert compare_one(
            snap(outcome=Outcome.NEEDS_REVIEW.value, sha="old", critical=0, high=2),
            snap(outcome=Outcome.NEEDS_REVIEW.value, sha="new", critical=1, high=2),
        ) is Verdict.CONVERSION_REGRESSION

    def test_same_outcome_with_fewer_findings_is_an_improvement(self):
        assert compare_one(
            snap(outcome=Outcome.NEEDS_REVIEW.value, sha="old", critical=2),
            snap(outcome=Outcome.NEEDS_REVIEW.value, sha="new", critical=1),
        ) is Verdict.CONVERSION_IMPROVEMENT

    def test_critical_outweighs_high_when_ranking_severity(self):
        """One new critical is worse than several fewer high findings."""
        assert compare_one(
            snap(outcome=Outcome.NEEDS_REVIEW.value, sha="old", critical=0, high=9),
            snap(outcome=Outcome.NEEDS_REVIEW.value, sha="new", critical=1, high=0),
        ) is Verdict.CONVERSION_REGRESSION

    def test_changed_output_with_identical_verdict_is_unchanged(self):
        assert compare_one(
            snap(outcome=Outcome.CLEAN.value, sha="old"),
            snap(outcome=Outcome.CLEAN.value, sha="new"),
        ) is Verdict.UNCHANGED

    def test_case_only_in_the_current_run_is_new(self):
        report = RegressionHarness.compare(Baseline(), [snap("new.sql")])
        assert report.comparisons[0].verdict is Verdict.NEW_CASE

    def test_case_only_in_the_baseline_is_missing(self):
        report = RegressionHarness.compare(
            Baseline.from_snapshots([snap("gone.sql")]), [])
        assert report.comparisons[0].verdict is Verdict.MISSING_CASE


class TestFailurePolicy:

    def test_regressions_and_losses_fail_the_gate(self):
        assert Verdict.CONVERSION_REGRESSION in FAILING_VERDICTS
        assert Verdict.DETECTION_LOSS in FAILING_VERDICTS
        assert Verdict.MISSING_CASE in FAILING_VERDICTS

    def test_improvements_do_not_fail_the_gate(self):
        assert Verdict.CONVERSION_IMPROVEMENT not in FAILING_VERDICTS
        assert Verdict.DETECTION_GAIN not in FAILING_VERDICTS
        assert Verdict.NEW_CASE not in FAILING_VERDICTS

    def test_report_is_ok_when_only_improvements(self):
        report = RegressionHarness.compare(
            Baseline.from_snapshots([snap(outcome=Outcome.FAILED.value, sha="a")]),
            [snap(outcome=Outcome.CLEAN.value, sha="b")])
        assert report.ok
        assert len(report.improvements) == 1

    def test_report_is_not_ok_on_a_regression(self):
        report = RegressionHarness.compare(
            Baseline.from_snapshots([snap(outcome=Outcome.CLEAN.value, sha="a")]),
            [snap(outcome=Outcome.FAILED.value, sha="b")])
        assert not report.ok
        assert len(report.failures) == 1

    def test_summary_names_the_failing_case(self):
        report = RegressionHarness.compare(
            Baseline.from_snapshots([snap("bad.sql", Outcome.CLEAN.value, sha="a")]),
            [snap("bad.sql", Outcome.FAILED.value, sha="b")])
        assert "bad.sql" in report.summary()
        assert "FAIL" in report.summary()

    def test_report_json_is_serialisable(self):
        report = RegressionHarness.compare(
            Baseline.from_snapshots([snap()]), [snap()])
        data = json.loads(report.to_json())
        assert data["ok"] is True
        assert data["cases"] == 1


# ── Corpus execution ──────────────────────────────────────────────────────────

class TestCorpusExecution:

    def test_corpus_directory_exists_and_is_populated(self):
        assert DEFAULT_CORPUS_DIR.exists(), "conversion corpus is missing"
        assert len(list(DEFAULT_CORPUS_DIR.glob("*.sql"))) >= 20

    def test_discover_returns_posix_relative_names(self):
        names = [name for name, _ in RegressionHarness().discover()]
        assert names == sorted(names)
        assert all("\\" not in n for n in names), "names must be portable"

    def test_missing_corpus_directory_returns_no_cases(self, tmp_path):
        harness = RegressionHarness(corpus_dir=tmp_path / "does-not-exist")
        assert harness.discover() == []
        assert harness.run() == []

    def test_run_produces_one_snapshot_per_case(self):
        harness = RegressionHarness()
        assert len(harness.run()) == len(harness.discover())

    def test_run_is_deterministic(self):
        """A snapshot must not drift between runs or the gate is worthless."""
        harness = RegressionHarness()
        first = {s.case: s.to_dict() for s in harness.run()}
        second = {s.case: s.to_dict() for s in harness.run()}
        assert first == second

    def test_every_snapshot_records_a_content_hash(self):
        assert all(s.converted_sha for s in RegressionHarness().run())

    def test_run_case_handles_an_empty_source(self):
        s = RegressionHarness().run_case("empty.sql", "")
        assert s.outcome == Outcome.FAILED.value

    def test_run_case_handles_garbage_without_raising(self):
        s = RegressionHarness().run_case("junk.sql", "!!! not sql at all ???")
        assert isinstance(s.outcome, str)

    def test_update_baseline_writes_a_loadable_file(self, tmp_path):
        path = RegressionHarness().update_baseline(
            tmp_path / "b.json", tool_version="test")
        loaded = Baseline.load(path)
        assert loaded.tool_version == "test"
        assert loaded.snapshots


# ── The release gate ──────────────────────────────────────────────────────────

class TestReleaseGate:
    """
    The test that runs in CI. A change to the transpiler or the verifier that
    degrades a previously supported scenario fails here.
    """

    def test_shipped_baseline_exists(self):
        assert DEFAULT_BASELINE.exists(), (
            "conversion baseline is missing — regenerate it with "
            "scripts/verify_conversions.py --update-baseline"
        )

    def test_no_regressions_against_the_shipped_baseline(self):
        report = RegressionHarness().check()
        assert report.ok, "\n" + report.summary()

    def test_baseline_covers_every_corpus_case(self):
        baseline = Baseline.load(DEFAULT_BASELINE)
        corpus = {name for name, _ in RegressionHarness().discover()}
        missing = corpus - set(baseline.snapshots)
        assert not missing, f"corpus cases with no baseline entry: {sorted(missing)}"

    def test_no_corpus_case_regresses_to_failed(self):
        failed = [s.case for s in RegressionHarness().run()
                  if s.outcome == Outcome.FAILED.value]
        baseline = Baseline.load(DEFAULT_BASELINE)
        allowed = {c for c, s in baseline.snapshots.items()
                   if s.outcome == Outcome.FAILED.value}
        assert set(failed) <= allowed, (
            f"newly failing cases: {sorted(set(failed) - allowed)}")
