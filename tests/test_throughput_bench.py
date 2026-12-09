"""
Tests for the data-path throughput harness.

A performance gate is only worth having if it is trustworthy, so most of these
tests are about the harness refusing to report a number it cannot stand behind:
scenarios that are not deterministic, stages that do no work, and absolute
timings compared across machines where they mean nothing.

The tests deliberately never assert an absolute throughput. That would fail on
a slow or busy machine, which is exactly the failure mode that gets a perf gate
switched off.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import json
import time

import pytest

from core.throughput_bench import (
    DEFAULT_BASELINE,
    DEFAULT_TOLERANCE,
    FAILING_VERDICTS,
    SCENARIOS,
    SCENARIOS_BY_NAME,
    STAGE_RUNNERS,
    ABResult,
    BenchReport,
    Comparison,
    Measurement,
    Scenario,
    Stage,
    SuiteResult,
    ThroughputBench,
    Verdict,
    ab_compare,
    ab_compare_stage,
    autorange,
    compare,
    confirm_regressions,
    fingerprints_match,
    machine_fingerprint,
    time_work,
)

# Behaviour, not speed — keep every window tiny so the suite stays fast.
FAST = dict(rows=400, iterations=2, min_window_sec=0.002)


def _bench(**kw) -> ThroughputBench:
    cfg = dict(FAST)
    cfg.update(kw)
    return ThroughputBench(**cfg)


def _measurement(key="copy_format:x", ns_per_row=100.0, rows=1000) -> Measurement:
    return Measurement(
        key=key, stage="copy_format", scenario="x", rows=rows,
        best_sec=ns_per_row * rows / 1e9,
        median_sec=ns_per_row * rows / 1e9,
        out_bytes=rows * 10, reps_per_window=3, windows=2,
    )


def _suite(*measurements, machine=None) -> SuiteResult:
    return SuiteResult(
        measurements=list(measurements),
        machine=machine if machine is not None else machine_fingerprint(),
    )


# ── Scenario definitions ──────────────────────────────────────────────────────

class TestScenarios:

    def test_scenario_names_are_unique(self):
        names = [s.name for s in SCENARIOS]
        assert len(names) == len(set(names))

    def test_every_scenario_has_a_description(self):
        for s in SCENARIOS:
            assert s.description.strip(), f"{s.name} has no description"

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
    def test_generator_is_deterministic(self, scenario):
        """
        A scenario whose data varies between calls would make every run look
        like a regression or an improvement at random.
        """
        assert scenario.make_rows(50) == scenario.make_rows(50)

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
    def test_generator_produces_the_requested_row_count(self, scenario):
        assert len(scenario.make_rows(37)) == 37

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
    def test_rows_are_uniform_tuples(self, scenario):
        rows = scenario.make_rows(10)
        assert all(isinstance(r, tuple) for r in rows)
        assert len({len(r) for r in rows}) == 1, "ragged rows"

    @pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.name)
    def test_hints_align_with_the_row_width(self, scenario):
        if scenario.hints is None:
            return
        assert len(scenario.hints) == len(scenario.make_rows(1)[0])

    def test_the_realistic_oracle_shapes_are_covered(self):
        """Decimal and temporal are in almost every real Oracle table."""
        for required in ("numeric_decimal", "temporal", "clob_4kb", "mixed_oltp"):
            assert required in SCENARIOS_BY_NAME

    def test_escape_heavy_actually_hits_the_escaping_slow_path(self):
        """
        _escape_text fast-paths any value with no special characters, so this
        scenario is pointless unless every string really contains one.
        """
        rows = SCENARIOS_BY_NAME["escape_heavy"].make_rows(50)
        strings = [v for row in rows for v in row if isinstance(v, str)]
        assert strings
        assert all(any(c in s for c in "\t\n\r\\") for s in strings)

    def test_temporal_scenario_includes_an_aware_datetime(self):
        """The aware branch used to cost two strftime calls — keep it covered."""
        rows = SCENARIOS_BY_NAME["temporal"].make_rows(3)
        assert any(getattr(v, "tzinfo", None) is not None
                   for row in rows for v in row)


# ── Stage semantics ───────────────────────────────────────────────────────────

class TestStages:

    def test_only_the_formatter_reports_bytes(self):
        assert Stage.COPY_FORMAT.measures_bytes
        assert not Stage.MERKLE_HASH.measures_bytes

    def test_every_stage_has_a_runner(self):
        for stage in Stage:
            assert stage in STAGE_RUNNERS

    def test_hash_stage_reports_no_byte_volume(self):
        """Rows hashed are not bytes written — an MB/s there would be invented."""
        m = _bench().measure(SCENARIOS_BY_NAME["narrow_int"], Stage.MERKLE_HASH)
        assert m.out_bytes == 0
        assert m.mb_per_sec == 0.0
        assert m.rows_per_sec > 0

    def test_format_stage_reports_byte_volume(self):
        m = _bench().measure(SCENARIOS_BY_NAME["narrow_int"], Stage.COPY_FORMAT)
        assert m.out_bytes > 0
        assert m.mb_per_sec > 0

    def test_format_stage_byte_count_matches_the_real_formatter(self):
        from core.flash_pipe import rows_to_pg_copy_bytes
        scenario = SCENARIOS_BY_NAME["mixed_oltp"]
        n = max(100, int(FAST["rows"] * scenario.row_scale))
        expected = len(rows_to_pg_copy_bytes(scenario.make_rows(n), scenario.hints))
        assert _bench().measure(scenario, Stage.COPY_FORMAT).out_bytes == expected

    def test_hash_runner_returns_the_row_count(self):
        """finalize() resets the hasher, so the count must come off the root."""
        rows = SCENARIOS_BY_NAME["narrow_int"].make_rows(123)
        assert STAGE_RUNNERS[Stage.MERKLE_HASH](rows, None) == 123


# ── Timing primitives ─────────────────────────────────────────────────────────

class TestTiming:

    def test_autorange_reaches_the_requested_window(self):
        calls = []

        def work():
            calls.append(1)
            time.sleep(0.001)
            return 1

        reps = autorange(work, 0.02)
        assert reps >= 1
        t0 = time.perf_counter()
        for _ in range(reps):
            work()
        assert time.perf_counter() - t0 >= 0.015      # allow clock slack

    def test_autorange_terminates_on_instant_work(self):
        """A stage too fast to time must not loop forever."""
        assert autorange(lambda: 1, 0.001) > 1

    def test_autorange_returns_one_for_already_slow_work(self):
        def slow():
            time.sleep(0.02)
            return 1
        assert autorange(slow, 0.005) == 1

    def test_time_work_reports_per_call_time(self):
        timing = time_work(lambda: 1, iterations=2, min_window_sec=0.002)
        assert timing.best_sec > 0
        assert timing.reps_per_window >= 1
        assert timing.windows == 2

    def test_best_is_never_slower_than_the_median(self):
        timing = time_work(lambda: 1, iterations=3, min_window_sec=0.002)
        assert timing.best_sec <= timing.median_sec + 1e-12


# ── Guards against meaningless measurements ───────────────────────────────────

class TestMeasurementGuards:

    def test_a_non_deterministic_stage_is_rejected(self, monkeypatch):
        import itertools
        counter = itertools.count()
        monkeypatch.setitem(STAGE_RUNNERS, Stage.COPY_FORMAT,
                            lambda rows, hints: 1000 + next(counter))
        with pytest.raises(RuntimeError, match="not deterministic"):
            _bench().measure(SCENARIOS_BY_NAME["narrow_int"], Stage.COPY_FORMAT)

    def test_a_stage_that_does_no_work_is_rejected(self, monkeypatch):
        monkeypatch.setitem(STAGE_RUNNERS, Stage.COPY_FORMAT,
                            lambda rows, hints: 0)
        with pytest.raises(RuntimeError, match="no work"):
            _bench().measure(SCENARIOS_BY_NAME["narrow_int"], Stage.COPY_FORMAT)

    def test_row_scale_is_applied(self):
        scenario = Scenario("tiny", "d", SCENARIOS_BY_NAME["narrow_int"].make_rows,
                            row_scale=0.5)
        m = ThroughputBench(rows=1000, iterations=1,
                            min_window_sec=0.002).measure(scenario, Stage.COPY_FORMAT)
        assert m.rows == 500

    def test_a_minimum_row_count_is_enforced(self):
        """Too few rows and the measurement is loop overhead, not the stage."""
        scenario = Scenario("tiny", "d", SCENARIOS_BY_NAME["narrow_int"].make_rows,
                            row_scale=0.0001)
        m = ThroughputBench(rows=10, iterations=1,
                            min_window_sec=0.002).measure(scenario, Stage.COPY_FORMAT)
        assert m.rows >= 100

    def test_zero_elapsed_time_does_not_divide_by_zero(self):
        m = Measurement(key="k", stage="copy_format", scenario="s",
                        rows=100, best_sec=0.0, out_bytes=0)
        assert m.rows_per_sec == 0.0
        assert m.mb_per_sec == 0.0
        assert m.ns_per_row == 0.0

    def test_zero_rows_does_not_divide_by_zero(self):
        m = Measurement(key="k", stage="copy_format", scenario="s",
                        rows=0, best_sec=0.5, out_bytes=10)
        assert m.ns_per_row == 0.0
        assert m.bytes_per_row == 0.0


# ── A/B comparison ────────────────────────────────────────────────────────────

class TestABCompare:
    """
    The A/B path is the instrument used to justify an optimisation, so it has
    to report a ratio honestly and refuse to hide an output change.
    """

    def test_slower_implementation_yields_speedup_above_one(self):
        def slow():
            time.sleep(0.004)
            return 7

        def fast():
            time.sleep(0.001)
            return 7

        r = ab_compare("slow", slow, "fast", fast, rows=1000,
                       iterations=2, min_window_sec=0.004)
        assert r.speedup > 1.5
        assert r.identical_output

    def test_differing_output_is_reported_not_hidden(self):
        """An optimisation that changes the output is not an optimisation."""
        r = ab_compare("a", lambda: 1, "b", lambda: 2, rows=10,
                       iterations=1, min_window_sec=0.001)
        assert not r.identical_output
        assert r.signature_a != r.signature_b

    def test_zero_time_does_not_divide_by_zero(self):
        r = ABResult("a", "b", rows=10, a_sec=0.0, b_sec=0.0,
                     identical_output=True)
        assert r.speedup == 0.0
        assert r.a_rows_per_sec == 0.0

    def test_summary_states_the_speedup_and_identity(self):
        r = ABResult("old", "new", rows=1000, a_sec=0.2, b_sec=0.1,
                     identical_output=True)
        out = r.summary()
        assert "2.00x" in out
        assert "identical" in out

    def test_result_serialises(self):
        r = ABResult("old", "new", rows=1000, a_sec=0.2, b_sec=0.1,
                     identical_output=True)
        assert json.loads(json.dumps(r.to_dict()))["speedup"] == 2.0

    def test_stage_level_ab_restores_the_patched_attribute(self):
        from core import flash_pipe
        original = flash_pipe.fmt_temporal

        def slower(v):
            return original(v)

        ab_compare_stage(
            SCENARIOS_BY_NAME["temporal"], Stage.COPY_FORMAT,
            "original", original, "wrapped", slower,
            patch_target=(flash_pipe, "fmt_temporal"),
            rows=200, iterations=1, min_window_sec=0.002,
        )
        assert flash_pipe.fmt_temporal is original

    def test_stage_level_ab_restores_on_failure(self):
        from core import flash_pipe
        original = flash_pipe.fmt_temporal

        def broken(v):
            raise ValueError("boom")

        with pytest.raises(ValueError):
            ab_compare_stage(
                SCENARIOS_BY_NAME["temporal"], Stage.COPY_FORMAT,
                "original", original, "broken", broken,
                patch_target=(flash_pipe, "fmt_temporal"),
                rows=200, iterations=1, min_window_sec=0.002,
            )
        assert flash_pipe.fmt_temporal is original

    def test_stage_level_ab_detects_an_output_change(self):
        from core import flash_pipe
        original = flash_pipe.fmt_temporal

        def different(v):
            out = original(v)
            return out + "x" if isinstance(out, str) else out

        r = ab_compare_stage(
            SCENARIOS_BY_NAME["temporal"], Stage.COPY_FORMAT,
            "original", original, "different", different,
            patch_target=(flash_pipe, "fmt_temporal"),
            rows=200, iterations=1, min_window_sec=0.002,
        )
        assert not r.identical_output


# ── Machine fingerprinting ────────────────────────────────────────────────────

class TestMachineFingerprint:

    def test_fingerprint_has_the_fields_that_decide_comparability(self):
        fp = machine_fingerprint()
        for key in ("system", "machine", "processor", "python"):
            assert fp.get(key)

    def test_a_fingerprint_matches_itself(self):
        assert fingerprints_match(machine_fingerprint(), machine_fingerprint())

    def test_a_different_machine_does_not_match(self):
        other = dict(machine_fingerprint(), system="Haiku-OS")
        assert not fingerprints_match(machine_fingerprint(), other)

    def test_a_different_python_does_not_match(self):
        """A different interpreter changes timings on its own."""
        other = dict(machine_fingerprint(), python="2.7.18")
        assert not fingerprints_match(machine_fingerprint(), other)

    def test_an_empty_fingerprint_never_matches(self):
        assert not fingerprints_match({}, machine_fingerprint())
        assert not fingerprints_match(machine_fingerprint(), {})


# ── Serialisation ─────────────────────────────────────────────────────────────

class TestSerialisation:

    def test_measurement_round_trips(self):
        m = _measurement(ns_per_row=250.0)
        back = Measurement.from_dict(m.to_dict())
        assert back.key == m.key
        assert back.rows == m.rows
        assert back.ns_per_row == pytest.approx(m.ns_per_row)

    def test_suite_round_trips(self):
        s = _suite(_measurement("a"), _measurement("b"))
        back = SuiteResult.from_dict(s.to_dict())
        assert set(back.by_key()) == {"a", "b"}
        assert back.machine == s.machine

    def test_suite_save_and_load(self, tmp_path):
        path = _suite(_measurement()).save(tmp_path / "b.json")
        assert SuiteResult.load(path).by_key()

    def test_saved_file_is_valid_json(self, tmp_path):
        path = _suite(_measurement()).save(tmp_path / "b.json")
        json.loads(path.read_text(encoding="utf-8"))

    def test_save_creates_missing_directories(self, tmp_path):
        assert _suite(_measurement()).save(tmp_path / "a" / "b" / "c.json").exists()

    def test_measurements_are_written_sorted(self, tmp_path):
        path = _suite(_measurement("z:z"), _measurement("a:a")).save(
            tmp_path / "b.json")
        keys = list(json.loads(path.read_text(encoding="utf-8"))["measurements"])
        assert keys == sorted(keys)

    def test_machine_is_recorded_on_a_real_run(self):
        result = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]]).run()
        assert fingerprints_match(result.machine, machine_fingerprint())

    def test_summary_is_printable(self):
        out = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]]).run().summary()
        assert "rows/s" in out
        assert "copy_format:narrow_int" in out

    def test_summary_shows_a_dash_rather_than_a_fake_mb_per_sec(self):
        out = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]]).run().summary()
        hash_line = [l for l in out.splitlines() if "merkle_hash" in l][0]
        assert "-" in hash_line


# ── Comparison and the gate ───────────────────────────────────────────────────

class TestComparison:

    def test_identical_timings_are_unchanged(self):
        base = _suite(_measurement(ns_per_row=100))
        now = _suite(_measurement(ns_per_row=100))
        assert compare(base, now).comparisons[0].verdict is Verdict.UNCHANGED

    def test_a_large_slowdown_is_a_regression(self):
        base = _suite(_measurement(ns_per_row=100))
        now = _suite(_measurement(ns_per_row=200))
        c = compare(base, now).comparisons[0]
        assert c.verdict is Verdict.REGRESSION
        assert c.change == pytest.approx(1.0)

    def test_a_large_speedup_is_an_improvement(self):
        base = _suite(_measurement(ns_per_row=400))
        now = _suite(_measurement(ns_per_row=100))
        assert compare(base, now).comparisons[0].verdict is Verdict.IMPROVEMENT

    def test_a_change_exactly_on_the_tolerance_is_unchanged(self):
        """The band is inclusive, so a borderline result does not fail a build."""
        base = _suite(_measurement(ns_per_row=100))
        now = _suite(_measurement(ns_per_row=100 * (1 + DEFAULT_TOLERANCE)))
        assert compare(base, now).comparisons[0].verdict is Verdict.UNCHANGED

    def test_noise_inside_the_tolerance_is_unchanged(self):
        base = _suite(_measurement(ns_per_row=100))
        now = _suite(_measurement(ns_per_row=100 * (1 + DEFAULT_TOLERANCE / 2)))
        assert compare(base, now).comparisons[0].verdict is Verdict.UNCHANGED

    def test_tolerance_is_configurable(self):
        base = _suite(_measurement(ns_per_row=100))
        now = _suite(_measurement(ns_per_row=115))
        assert compare(base, now, tolerance=0.5).comparisons[0].verdict \
            is Verdict.UNCHANGED
        assert compare(base, now, tolerance=0.01).comparisons[0].verdict \
            is Verdict.REGRESSION

    def test_slower_is_positive_change_because_the_metric_is_time(self):
        base = _suite(_measurement(ns_per_row=100))
        now = _suite(_measurement(ns_per_row=150))
        assert compare(base, now).comparisons[0].change > 0

    def test_a_measurement_absent_from_the_run_fails_the_gate(self):
        report = compare(_suite(_measurement("gone")), _suite())
        assert report.comparisons[0].verdict is Verdict.MISSING
        assert not report.ok

    def test_a_new_measurement_does_not_fail_the_gate(self):
        report = compare(_suite(), _suite(_measurement("fresh")))
        assert report.comparisons[0].verdict is Verdict.NEW
        assert report.ok

    def test_a_baseline_without_a_timing_is_treated_as_new(self):
        base = _suite(Measurement(key="copy_format:x", stage="copy_format",
                                  scenario="x", rows=0, best_sec=0.0))
        assert compare(base, _suite(_measurement())).comparisons[0].verdict \
            is Verdict.NEW

    def test_regressions_and_missing_fail_improvements_do_not(self):
        assert Verdict.REGRESSION in FAILING_VERDICTS
        assert Verdict.MISSING in FAILING_VERDICTS
        assert Verdict.IMPROVEMENT not in FAILING_VERDICTS
        assert Verdict.NEW not in FAILING_VERDICTS
        assert Verdict.UNCHANGED not in FAILING_VERDICTS

    def test_report_names_the_regressed_measurement(self):
        base = _suite(_measurement("copy_format:bad", ns_per_row=100))
        now = _suite(_measurement("copy_format:bad", ns_per_row=500))
        summary = compare(base, now).summary()
        assert "copy_format:bad" in summary
        assert "FAIL" in summary

    def test_report_lists_improvements_for_baseline_refresh(self):
        base = _suite(_measurement(ns_per_row=300))
        now = _suite(_measurement(ns_per_row=100))
        report = compare(base, now)
        assert report.ok
        assert len(report.improvements) == 1
        assert "refresh the baseline" in report.summary()

    def test_report_json_is_serialisable(self):
        report = compare(_suite(_measurement()), _suite(_measurement()))
        data = json.loads(report.to_json())
        assert data["ok"] is True
        assert data["measurements"] == 1

    def test_empty_report_is_ok(self):
        assert BenchReport().ok


class TestCrossMachineComparison:
    """
    Absolute CPU timings mean nothing on another machine. The gate must say so
    rather than failing a build for running somewhere else.
    """

    FOREIGN = {"system": "Haiku-OS", "machine": "m68k",
               "processor": "dragon", "python": "3.12.0"}

    def test_a_foreign_baseline_is_not_enforced(self):
        base = _suite(_measurement(ns_per_row=10), machine=self.FOREIGN)
        now = _suite(_measurement(ns_per_row=10_000))
        report = compare(base, now)
        assert not report.enforced
        assert report.regressions          # still reported
        assert report.ok                   # but does not fail
        assert not report.failures

    def test_the_reason_is_explained_in_the_summary(self):
        base = _suite(_measurement(ns_per_row=10), machine=self.FOREIGN)
        report = compare(base, _suite(_measurement(ns_per_row=10_000)))
        assert "NOT ENFORCED" in report.summary()
        assert "not comparable" in report.summary()

    def test_a_matching_machine_is_enforced(self):
        base = _suite(_measurement(ns_per_row=10))
        report = compare(base, _suite(_measurement(ns_per_row=10_000)))
        assert report.enforced
        assert not report.ok

    def test_enforcement_state_is_serialised(self):
        base = _suite(_measurement(), machine=self.FOREIGN)
        data = json.loads(compare(base, _suite(_measurement())).to_json())
        assert data["enforced"] is False
        assert data["machine_note"]


# ── End-to-end run ────────────────────────────────────────────────────────────

class TestEndToEnd:

    def test_run_covers_every_scenario_and_stage(self):
        result = _bench().run()
        expected = {f"{stage.value}:{s.name}"
                    for s in SCENARIOS for stage in s.stages}
        assert set(result.by_key()) == expected

    def test_run_produces_positive_throughput_everywhere(self):
        for m in _bench().run().measurements:
            assert m.rows_per_sec > 0, m.key
            assert m.ns_per_row > 0, m.key

    def test_a_run_compared_against_itself_is_clean(self):
        result = _bench().run()
        report = compare(result, result)
        assert report.ok
        assert all(c.verdict is Verdict.UNCHANGED for c in report.comparisons)

    def test_scenario_subset_can_be_run(self):
        result = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]]).run()
        assert {m.scenario for m in result.measurements} == {"narrow_int"}


class TestBestOfRecording:
    """
    A baseline recorded from one pass can bake in a pathologically slow sample,
    which then makes every later run look like a large improvement. That was
    observed in practice, hence best-of-N.
    """

    def test_best_of_covers_every_measurement(self):
        result = _bench().run_best_of(2)
        expected = {f"{stage.value}:{s.name}"
                    for s in SCENARIOS for stage in s.stages}
        assert set(result.by_key()) == expected

    def test_best_of_keeps_the_fastest_time_per_measurement(self):
        bench = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]])
        passes = [
            [Measurement(key="copy_format:narrow_int", stage="copy_format",
                         scenario="narrow_int", rows=100, best_sec=0.9)],
            [Measurement(key="copy_format:narrow_int", stage="copy_format",
                         scenario="narrow_int", rows=100, best_sec=0.2)],
            [Measurement(key="copy_format:narrow_int", stage="copy_format",
                         scenario="narrow_int", rows=100, best_sec=0.5)],
        ]
        calls = iter(passes)
        bench.run = lambda: SuiteResult(measurements=next(calls))
        result = bench.run_best_of(3)
        assert result.by_key()["copy_format:narrow_int"].best_sec == 0.2

    def test_a_single_repeat_is_equivalent_to_one_run(self):
        result = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]]).run_best_of(1)
        assert len(result.measurements) == 2      # two stages

    def test_zero_repeats_still_records_one_pass(self):
        result = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]]).run_best_of(0)
        assert result.measurements

    def test_best_of_records_the_machine(self):
        result = _bench(scenarios=[SCENARIOS_BY_NAME["narrow_int"]]).run_best_of(2)
        assert fingerprints_match(result.machine, machine_fingerprint())


class TestRegressionConfirmation:
    """
    Twenty independent comparisons hit the multiple-comparisons problem, so a
    regression has to reproduce before it is believed.
    """

    def _scenario(self):
        return SCENARIOS_BY_NAME["narrow_int"]

    def test_a_regression_that_does_not_reproduce_is_dropped(self):
        key = "copy_format:narrow_int"
        # Baseline is absurdly slow, so a re-measure cannot be a regression.
        baseline = _suite(_measurement(key, ns_per_row=10_000_000))
        report = BenchReport(comparisons=[
            Comparison(key, Verdict.REGRESSION, "spurious", 5.0)])
        confirmed = confirm_regressions(_bench(), baseline, report)
        assert confirmed.comparisons[0].verdict is Verdict.UNCHANGED
        assert "did not reproduce" in confirmed.comparisons[0].detail
        assert confirmed.ok

    def test_a_real_regression_survives_confirmation(self):
        key = "copy_format:narrow_int"
        # Baseline absurdly fast, so any real measurement is a regression.
        baseline = _suite(_measurement(key, ns_per_row=0.001))
        report = BenchReport(comparisons=[
            Comparison(key, Verdict.REGRESSION, "real", 5.0)])
        confirmed = confirm_regressions(_bench(), baseline, report)
        assert confirmed.comparisons[0].verdict is Verdict.REGRESSION
        assert "confirmed on re-measure" in confirmed.comparisons[0].detail
        assert not confirmed.ok

    def test_a_clean_report_is_returned_untouched(self):
        report = BenchReport(comparisons=[
            Comparison("k", Verdict.UNCHANGED, "", 0.0)])
        assert confirm_regressions(_bench(), _suite(), report) is report

    def test_a_missing_measurement_cannot_be_re_measured_and_still_fails(self):
        report = BenchReport(comparisons=[
            Comparison("copy_format:gone", Verdict.MISSING, "gone", 0.0)])
        confirmed = confirm_regressions(_bench(), _suite(), report)
        assert confirmed.comparisons[0].verdict is Verdict.MISSING
        assert not confirmed.ok

    def test_an_unknown_scenario_is_left_as_reported(self):
        report = BenchReport(comparisons=[
            Comparison("copy_format:not_a_scenario", Verdict.REGRESSION, "?", 1.0)])
        confirmed = confirm_regressions(_bench(), _suite(), report)
        assert confirmed.comparisons[0].verdict is Verdict.REGRESSION

    def test_enforcement_state_is_carried_through_confirmation(self):
        report = BenchReport(
            comparisons=[Comparison("copy_format:narrow_int",
                                    Verdict.REGRESSION, "x", 1.0)],
            enforced=False, machine_note="other machine")
        baseline = _suite(_measurement("copy_format:narrow_int",
                                       ns_per_row=0.001))
        confirmed = confirm_regressions(_bench(), baseline, report)
        assert confirmed.enforced is False
        assert confirmed.machine_note == "other machine"
        assert confirmed.ok            # not enforced, so it does not fail


# ── The committed baseline ────────────────────────────────────────────────────

class TestCommittedBaseline:

    def test_baseline_exists(self):
        assert DEFAULT_BASELINE.exists(), (
            "throughput baseline is missing — regenerate it with "
            "python main.py bench-throughput --update-baseline"
        )

    def test_baseline_is_loadable_and_timed(self):
        baseline = SuiteResult.load(DEFAULT_BASELINE)
        assert baseline.measurements
        assert baseline.machine, "baseline has no machine fingerprint"
        for m in baseline.measurements:
            assert m.ns_per_row > 0, f"{m.key} has no timing"

    def test_baseline_covers_every_scenario_and_stage(self):
        baseline = SuiteResult.load(DEFAULT_BASELINE)
        expected = {f"{stage.value}:{s.name}"
                    for s in SCENARIOS for stage in s.stages}
        missing = expected - set(baseline.by_key())
        assert not missing, f"no baseline entry for: {sorted(missing)}"
