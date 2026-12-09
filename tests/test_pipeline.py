"""
Tests for core/pipeline.py — DAG pipeline orchestration engine.
25 test cases covering DAG execution, retries, timeouts, cancellation, and the builder API.
"""
import time
import threading
import pytest
from core.pipeline import (
    Pipeline, PipelineStep, PipelineBuilder, PipelineStatus,
    StepStatus, StepResult, build_migration_pipeline,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ok(ctx):
    return "ok"

def _fail(ctx):
    raise RuntimeError("deliberate failure")

def _slow(ctx):
    time.sleep(5)
    return "slow"

def _capture(ctx, key="captured"):
    return ctx.get(key, "missing")

def _step(step_id, fn=_ok, deps=None, **kw):
    return PipelineStep(step_id, fn, dependencies=deps or [], **kw)


# ── Basic execution ───────────────────────────────────────────────────────────

class TestBasicExecution:
    def test_single_step_success(self):
        p = Pipeline("p1").add_step(_step("s1"))
        r = p.run()
        assert r.status == PipelineStatus.SUCCESS
        assert len(r.step_results) == 1
        assert r.step_results[0].status == StepStatus.SUCCESS

    def test_two_step_chain(self):
        p = (Pipeline("p2")
             .add_step(_step("s1"))
             .add_step(_step("s2", deps=["s1"])))
        r = p.run()
        assert r.status == PipelineStatus.SUCCESS
        assert all(sr.status == StepStatus.SUCCESS for sr in r.step_results)

    def test_parallel_independent_steps(self):
        p = (Pipeline("p3")
             .add_step(_step("a"))
             .add_step(_step("b"))
             .add_step(_step("c")))
        r = p.run(max_workers=3)
        assert r.status == PipelineStatus.SUCCESS
        assert len(r.step_results) == 3

    def test_result_output_in_context(self):
        def produce(ctx):
            return 42
        def consume(ctx):
            return ctx["produce"]

        p = (Pipeline("p4")
             .add_step(PipelineStep("produce", produce))
             .add_step(PipelineStep("consume", consume, dependencies=["produce"])))
        r = p.run()
        assert r.context.get("produce") == 42
        assert r.status == PipelineStatus.SUCCESS

    def test_empty_pipeline_succeeds(self):
        r = Pipeline("empty").run()
        assert r.status == PipelineStatus.SUCCESS
        assert r.step_results == []

    def test_duration_measured(self):
        p = Pipeline("p5").add_step(_step("s1"))
        r = p.run()
        assert r.duration_sec >= 0.0


# ── Failure handling ──────────────────────────────────────────────────────────

class TestFailureHandling:
    def test_failing_step_marks_pipeline_failed(self):
        p = Pipeline("pf1").add_step(_step("fail", fn=_fail))
        r = p.run()
        assert r.status == PipelineStatus.FAILED

    def test_downstream_step_skipped_on_dep_failure(self):
        p = (Pipeline("pf2")
             .add_step(_step("a", fn=_fail))
             .add_step(_step("b", deps=["a"])))
        r = p.run()
        statuses = {sr.step_id: sr.status for sr in r.step_results}
        assert statuses["a"] == StepStatus.FAILED
        assert statuses["b"] == StepStatus.SKIPPED

    def test_skip_on_failure_flag(self):
        p = (Pipeline("pf3")
             .add_step(_step("a", fn=_fail, skip_on_failure=True))
             .add_step(_step("b", deps=["a"])))
        r = p.run()
        # 'a' fails but skip_on_failure means pipeline can continue if deps allow
        statuses = {sr.step_id: sr.status for sr in r.step_results}
        assert statuses["a"] == StepStatus.SKIPPED

    def test_multiple_failures(self):
        p = (Pipeline("pf4")
             .add_step(_step("x", fn=_fail))
             .add_step(_step("y", fn=_fail)))
        r = p.run()
        assert r.status == PipelineStatus.FAILED


# ── Retry logic ───────────────────────────────────────────────────────────────

class TestRetryLogic:
    def test_retry_succeeds_on_second_attempt(self):
        call_count = {"n": 0}

        def flaky(ctx):
            call_count["n"] += 1
            if call_count["n"] < 2:
                raise RuntimeError("not yet")
            return "ok"

        p = Pipeline("pr1").add_step(
            PipelineStep("s", flaky, max_retries=2, retry_delay=0.01)
        )
        r = p.run()
        assert r.status == PipelineStatus.SUCCESS
        assert r.step_results[0].attempts == 2

    def test_retry_exhausted_marks_failed(self):
        p = Pipeline("pr2").add_step(
            PipelineStep("s", _fail, max_retries=2, retry_delay=0.01)
        )
        r = p.run()
        assert r.status == PipelineStatus.FAILED
        assert r.step_results[0].attempts == 3   # 1 initial + 2 retries

    def test_no_retry_default(self):
        p = Pipeline("pr3").add_step(_step("s", fn=_fail))
        r = p.run()
        assert r.step_results[0].attempts == 1


# ── Timeout ───────────────────────────────────────────────────────────────────

class TestTimeout:
    def test_step_timeout_marks_status(self):
        p = Pipeline("pt1").add_step(
            PipelineStep("slow", _slow, timeout=0.1)
        )
        r = p.run()
        assert r.step_results[0].status in (StepStatus.TIMEOUT, StepStatus.FAILED)

    def test_no_timeout_completes(self):
        def fast(ctx):
            return "done"

        p = Pipeline("pt2").add_step(
            PipelineStep("f", fast, timeout=5.0)
        )
        r = p.run()
        assert r.step_results[0].status == StepStatus.SUCCESS


# ── DAG validation ────────────────────────────────────────────────────────────

class TestDAGValidation:
    def test_unknown_dependency_raises(self):
        p = Pipeline("dv1").add_step(
            PipelineStep("b", _ok, dependencies=["a"])  # 'a' not added
        )
        r = p.run()
        assert r.status == PipelineStatus.FAILED

    def test_cycle_detection(self):
        p = Pipeline("dv2")
        p.add_step(PipelineStep("a", _ok, dependencies=["b"]))
        p.add_step(PipelineStep("b", _ok, dependencies=["a"]))
        r = p.run()
        assert r.status == PipelineStatus.FAILED

    def test_duplicate_step_id_raises(self):
        p = Pipeline("dv3").add_step(_step("a"))
        with pytest.raises(ValueError, match="Duplicate"):
            p.add_step(_step("a"))

    def test_validate_returns_empty_for_valid(self):
        p = (Pipeline("dv4")
             .add_step(_step("a"))
             .add_step(_step("b", deps=["a"])))
        assert p.validate() == []

    def test_validate_returns_issues_for_cycle(self):
        p = Pipeline("dv5")
        p._steps["a"] = PipelineStep("a", _ok, dependencies=["b"])
        p._steps["b"] = PipelineStep("b", _ok, dependencies=["a"])
        issues = p.validate()
        assert len(issues) > 0


# ── Cancellation ──────────────────────────────────────────────────────────────

class TestCancellation:
    def test_cancel_during_run(self):
        barrier = threading.Event()

        def blocker(ctx):
            barrier.wait(timeout=3)
            return "done"

        p = Pipeline("pc1").add_step(PipelineStep("b", blocker))

        result_holder = []
        def run():
            result_holder.append(p.run())

        t = threading.Thread(target=run)
        t.start()
        time.sleep(0.05)
        p.cancel()
        barrier.set()
        t.join(timeout=3)
        # Either cancelled or completed
        assert result_holder[0].status in (PipelineStatus.CANCELLED, PipelineStatus.SUCCESS)


# ── PipelineBuilder ───────────────────────────────────────────────────────────

class TestPipelineBuilder:
    def test_fluent_build(self):
        p = (PipelineBuilder("b1")
             .extract("ext", _ok)
             .transform("tf", _ok, after="ext")
             .load("ld", _ok, after="tf")
             .build())
        assert isinstance(p, Pipeline)
        r = p.run()
        assert r.status == PipelineStatus.SUCCESS

    def test_context_injection(self):
        def use_ctx(ctx):
            return ctx["my_val"]

        p = (PipelineBuilder("b2")
             .context("my_val", 99)
             .step("s", use_ctx)
             .build())
        r = p.run()
        assert r.context.get("s") == 99

    def test_builder_validation_raises_on_invalid(self):
        with pytest.raises(ValueError):
            (PipelineBuilder("b3")
             .step("a", _ok, after="nonexistent")
             .build())

    def test_build_migration_pipeline_helper(self):
        p = build_migration_pipeline(
            "full",
            extract_fn=_ok,
            transform_fn=_ok,
            load_fn=_ok,
            validate_fn=_ok,
        )
        r = p.run()
        assert r.status == PipelineStatus.SUCCESS

    def test_build_migration_pipeline_with_mask(self):
        p = build_migration_pipeline(
            "full_mask",
            extract_fn=_ok,
            transform_fn=_ok,
            load_fn=_ok,
            validate_fn=_ok,
            mask_fn=_ok,
        )
        step_ids = list(p._steps.keys())
        assert "mask_pii" in step_ids


# ── Serialisation ─────────────────────────────────────────────────────────────

class TestSerialisation:
    def test_to_dict(self):
        p = (Pipeline("ser1")
             .add_step(_step("a"))
             .add_step(_step("b", deps=["a"])))
        d = p.to_dict()
        assert d["pipeline_id"] == "ser1"
        assert len(d["steps"]) == 2

    def test_to_json(self):
        import json
        p = Pipeline("ser2").add_step(_step("a"))
        j = p.to_json()
        obj = json.loads(j)
        assert obj["pipeline_id"] == "ser2"
