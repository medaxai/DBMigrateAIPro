"""
Pipeline — DAG-based pipeline orchestration for DBMigratePro.

Provides a composable, dependency-aware step execution engine with:
  - DAG cycle detection (Kahn's algorithm)
  - Parallel step execution (ThreadPoolExecutor)
  - Step retry with back-off
  - Per-step timeout
  - Real-time progress callbacks
  - Context propagation between steps
  - Pipeline serialisation (JSON)
"""
from __future__ import annotations

import json
import time
import threading
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor, Future, as_completed
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Set
from loguru import logger


# ── Enums ─────────────────────────────────────────────────────────────────────

class StepStatus(Enum):
    PENDING   = "pending"
    RUNNING   = "running"
    SUCCESS   = "success"
    FAILED    = "failed"
    SKIPPED   = "skipped"
    TIMEOUT   = "timeout"


class PipelineStatus(Enum):
    IDLE      = "idle"
    RUNNING   = "running"
    SUCCESS   = "success"
    FAILED    = "failed"
    CANCELLED = "cancelled"


# ── Data Models ───────────────────────────────────────────────────────────────

@dataclass
class StepResult:
    step_id:       str
    status:        StepStatus
    output:        Any        = None
    error:         str        = ""
    duration_sec:  float      = 0.0
    attempts:      int        = 1


@dataclass
class PipelineResult:
    pipeline_id:  str
    status:       PipelineStatus
    step_results: List[StepResult]  = field(default_factory=list)
    started_at:   float             = field(default_factory=time.time)
    finished_at:  float             = 0.0
    context:      Dict[str, Any]    = field(default_factory=dict)

    @property
    def duration_sec(self) -> float:
        return (self.finished_at or time.time()) - self.started_at

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        for sr in d["step_results"]:
            sr["status"] = StepStatus(sr["status"]).value
        return d


# ── PipelineStep ──────────────────────────────────────────────────────────────

class PipelineStep:
    """
    A single unit of work in the pipeline DAG.

    Parameters
    ----------
    step_id:
        Unique identifier for this step.
    fn:
        Callable that accepts ``(context: dict) -> Any``.
        Return value is stored in ``context[step_id]``.
    dependencies:
        IDs of steps that must complete before this one runs.
    max_retries:
        Number of retry attempts on failure (0 = no retry).
    retry_delay:
        Seconds to wait between retries.
    timeout:
        Max seconds allowed for ``fn`` to complete (None = unlimited).
    skip_on_failure:
        If True, step failure marks it SKIPPED instead of FAILED
        and does not abort the pipeline.
    """

    def __init__(
        self,
        step_id:        str,
        fn:             Callable[[Dict[str, Any]], Any],
        *,
        dependencies:   Optional[List[str]] = None,
        max_retries:    int   = 0,
        retry_delay:    float = 1.0,
        timeout:        Optional[float] = None,
        skip_on_failure: bool = False,
        description:    str   = "",
    ):
        self.step_id        = step_id
        self.fn             = fn
        self.dependencies   = set(dependencies or [])
        self.max_retries    = max_retries
        self.retry_delay    = retry_delay
        self.timeout        = timeout
        self.skip_on_failure = skip_on_failure
        self.description    = description

        self._status        = StepStatus.PENDING
        self._lock          = threading.Lock()

    # ── Execution ─────────────────────────────────────────────────────────────

    def execute(self, context: Dict[str, Any]) -> StepResult:
        """Run the step, retrying on transient failures."""
        attempts = 0
        last_err = ""
        t0 = time.monotonic()

        for attempt in range(self.max_retries + 1):
            attempts = attempt + 1
            try:
                with self._lock:
                    self._status = StepStatus.RUNNING

                if self.timeout:
                    result_holder: list = []
                    exc_holder:    list = []

                    def _run():
                        try:
                            result_holder.append(self.fn(context))
                        except Exception as e:
                            exc_holder.append(e)

                    t = threading.Thread(target=_run, daemon=True)
                    t.start()
                    t.join(self.timeout)

                    if t.is_alive():
                        with self._lock:
                            self._status = StepStatus.TIMEOUT
                        return StepResult(
                            step_id=self.step_id,
                            status=StepStatus.TIMEOUT,
                            error=f"Timed out after {self.timeout}s",
                            duration_sec=time.monotonic() - t0,
                            attempts=attempts,
                        )

                    if exc_holder:
                        raise exc_holder[0]

                    output = result_holder[0] if result_holder else None
                else:
                    output = self.fn(context)

                with self._lock:
                    self._status = StepStatus.SUCCESS

                return StepResult(
                    step_id=self.step_id,
                    status=StepStatus.SUCCESS,
                    output=output,
                    duration_sec=time.monotonic() - t0,
                    attempts=attempts,
                )

            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    f"[Pipeline] Step '{self.step_id}' attempt {attempts} failed: {last_err}"
                )
                if attempt < self.max_retries:
                    time.sleep(self.retry_delay * (2 ** attempt))   # exponential back-off

        final_status = StepStatus.SKIPPED if self.skip_on_failure else StepStatus.FAILED
        with self._lock:
            self._status = final_status

        return StepResult(
            step_id=self.step_id,
            status=final_status,
            error=last_err,
            duration_sec=time.monotonic() - t0,
            attempts=attempts,
        )

    @property
    def status(self) -> StepStatus:
        with self._lock:
            return self._status

    def reset(self):
        with self._lock:
            self._status = StepStatus.PENDING


# ── Pipeline ──────────────────────────────────────────────────────────────────

class Pipeline:
    """
    DAG pipeline that runs steps in dependency order,
    executing independent steps in parallel.

    Usage::

        p = (Pipeline("etl_pipeline")
             .add_step(PipelineStep("extract", extract_fn))
             .add_step(PipelineStep("transform", transform_fn, dependencies=["extract"]))
             .add_step(PipelineStep("load", load_fn, dependencies=["transform"]))
        )
        result = p.run(max_workers=4)
    """

    def __init__(self, pipeline_id: str, description: str = ""):
        self.pipeline_id = pipeline_id
        self.description = description
        self._steps:    Dict[str, PipelineStep] = {}
        self._context:  Dict[str, Any]          = {}
        self._status    = PipelineStatus.IDLE
        self._cancel_event = threading.Event()
        self._progress_cb: Optional[Callable] = None

    # ── Builder API ───────────────────────────────────────────────────────────

    def add_step(self, step: PipelineStep) -> "Pipeline":
        """Add a step to the pipeline. Returns self for chaining."""
        if step.step_id in self._steps:
            raise ValueError(f"Duplicate step_id: '{step.step_id}'")
        self._steps[step.step_id] = step
        return self

    def set_context(self, key: str, value: Any) -> "Pipeline":
        """Pre-seed the shared context."""
        self._context[key] = value
        return self

    def on_progress(self, callback: Callable[[str, StepStatus], None]) -> "Pipeline":
        """Register a progress callback: fn(step_id, status)."""
        self._progress_cb = callback
        return self

    # ── Execution ─────────────────────────────────────────────────────────────

    def run(self, max_workers: int = 4, initial_context: Optional[Dict] = None) -> PipelineResult:
        """Execute the pipeline. Blocks until all steps complete (or failure)."""
        if initial_context:
            self._context.update(initial_context)

        self._cancel_event.clear()
        self._status = PipelineStatus.RUNNING

        # Reset step states
        for step in self._steps.values():
            step.reset()

        result = PipelineResult(
            pipeline_id=self.pipeline_id,
            status=PipelineStatus.RUNNING,
            started_at=time.time(),
        )

        try:
            order = self._topological_sort()
        except ValueError as e:
            result.status = PipelineStatus.FAILED
            result.finished_at = time.time()
            logger.error(f"[Pipeline] DAG error: {e}")
            return result

        logger.info(
            f"[Pipeline] '{self.pipeline_id}' starting — "
            f"{len(self._steps)} steps, max_workers={max_workers}"
        )

        completed:  Set[str]           = set()
        failed:     Set[str]           = set()
        step_results: List[StepResult] = []
        ctx_lock = threading.Lock()

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            pending_futures: Dict[Future, PipelineStep] = {}
            remaining = list(order)   # step_ids in topo order

            while remaining or pending_futures:
                if self._cancel_event.is_set() and not pending_futures:
                    # All in-flight work is done; skip remaining steps
                    for sid in remaining:
                        step_results.append(StepResult(
                            step_id=sid,
                            status=StepStatus.SKIPPED,
                            error="Cancelled: prior step failed",
                        ))
                    remaining.clear()
                    break

                # Submit steps whose dependencies are all satisfied
                still_remaining = []
                for sid in remaining:
                    step = self._steps[sid]
                    deps_ok    = step.dependencies.issubset(completed)
                    deps_failed = step.dependencies & failed

                    if deps_failed and not step.skip_on_failure:
                        # Skip step — dependency failed
                        sr = StepResult(
                            step_id=sid,
                            status=StepStatus.SKIPPED,
                            error=f"Skipped: dependency failed ({deps_failed})",
                        )
                        step_results.append(sr)
                        completed.add(sid)   # treat as "done" so dependants can be skipped
                        self._notify(sid, StepStatus.SKIPPED)
                    elif deps_ok:
                        logger.info(f"[Pipeline] Submitting step '{sid}'")
                        self._notify(sid, StepStatus.RUNNING)
                        # Snapshot context for this step
                        with ctx_lock:
                            ctx_snapshot = dict(self._context)
                        future = pool.submit(step.execute, ctx_snapshot)
                        pending_futures[future] = step
                    else:
                        still_remaining.append(sid)

                remaining = still_remaining

                if not pending_futures:
                    # No futures in flight and no progress made — deadlock guard
                    if remaining:
                        logger.error(f"[Pipeline] Deadlock detected; remaining: {remaining}")
                        break
                    break

                # Wait for at least one future to finish
                done_futures = []
                for f in list(pending_futures):
                    if f.done():
                        done_futures.append(f)

                if not done_futures:
                    # Block briefly
                    done_iter = as_completed(list(pending_futures), timeout=0.1)
                    try:
                        done_futures = [next(done_iter)]
                    except (StopIteration, TimeoutError):
                        pass

                for f in done_futures:
                    step = pending_futures.pop(f)
                    try:
                        sr: StepResult = f.result()
                    except Exception as exc:
                        sr = StepResult(
                            step_id=step.step_id,
                            status=StepStatus.FAILED,
                            error=str(exc),
                        )

                    step_results.append(sr)
                    self._notify(step.step_id, sr.status)

                    if sr.status == StepStatus.SUCCESS:
                        completed.add(step.step_id)
                        if sr.output is not None:
                            with ctx_lock:
                                self._context[step.step_id] = sr.output
                        logger.info(
                            f"[Pipeline] Step '{step.step_id}' SUCCESS "
                            f"({sr.duration_sec:.2f}s, {sr.attempts} attempt(s))"
                        )
                    elif sr.status in (StepStatus.SKIPPED,):
                        completed.add(step.step_id)
                    else:
                        failed.add(step.step_id)
                        logger.error(
                            f"[Pipeline] Step '{step.step_id}' {sr.status.value.upper()}: {sr.error}"
                        )
                        if not step.skip_on_failure:
                            # Cancel remaining — fatal failure
                            self._cancel_event.set()

        # Determine overall status
        if failed and any(
            not self._steps[sid].skip_on_failure for sid in failed
        ):
            overall = PipelineStatus.FAILED
        elif self._cancel_event.is_set():
            overall = PipelineStatus.CANCELLED
        else:
            overall = PipelineStatus.SUCCESS

        result.status      = overall
        result.step_results = step_results
        result.finished_at = time.time()
        result.context     = dict(self._context)
        self._status       = overall

        logger.info(
            f"[Pipeline] '{self.pipeline_id}' {overall.value.upper()} "
            f"in {result.duration_sec:.1f}s — "
            f"{len([r for r in step_results if r.status == StepStatus.SUCCESS])}/{len(step_results)} steps OK"
        )
        return result

    def cancel(self):
        """Request cancellation of a running pipeline."""
        self._cancel_event.set()

    # ── DAG helpers ───────────────────────────────────────────────────────────

    def _topological_sort(self) -> List[str]:
        """Kahn's algorithm — raises ValueError on cycle."""
        in_degree: Dict[str, int] = {sid: 0 for sid in self._steps}
        adj:       Dict[str, List[str]] = {sid: [] for sid in self._steps}

        for sid, step in self._steps.items():
            for dep in step.dependencies:
                if dep not in self._steps:
                    raise ValueError(f"Step '{sid}' depends on unknown step '{dep}'")
                adj[dep].append(sid)
                in_degree[sid] += 1

        queue = deque(sid for sid, deg in in_degree.items() if deg == 0)
        order: List[str] = []

        while queue:
            node = queue.popleft()
            order.append(node)
            for neighbour in adj[node]:
                in_degree[neighbour] -= 1
                if in_degree[neighbour] == 0:
                    queue.append(neighbour)

        if len(order) != len(self._steps):
            cycle_nodes = [s for s in self._steps if s not in order]
            raise ValueError(f"Cycle detected in pipeline DAG: {cycle_nodes}")

        return order

    def _notify(self, step_id: str, status: StepStatus):
        if self._progress_cb:
            try:
                self._progress_cb(step_id, status)
            except Exception:
                pass

    # ── Serialisation ─────────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        return {
            "pipeline_id": self.pipeline_id,
            "description": self.description,
            "steps": [
                {
                    "step_id":      s.step_id,
                    "description":  s.description,
                    "dependencies": list(s.dependencies),
                    "max_retries":  s.max_retries,
                    "retry_delay":  s.retry_delay,
                    "timeout":      s.timeout,
                    "skip_on_failure": s.skip_on_failure,
                }
                for s in self._steps.values()
            ],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def validate(self) -> List[str]:
        """Return list of validation issues (empty = valid)."""
        issues = []
        try:
            self._topological_sort()
        except ValueError as e:
            issues.append(str(e))

        for sid, step in self._steps.items():
            for dep in step.dependencies:
                if dep not in self._steps:
                    issues.append(f"Step '{sid}': unknown dependency '{dep}'")

        return issues


# ── PipelineBuilder ───────────────────────────────────────────────────────────

class PipelineBuilder:
    """
    Fluent builder for constructing migration pipelines.

    Usage::

        pipeline = (
            PipelineBuilder("pg_to_oracle")
            .extract("extract_users",   fn=extract_users_fn)
            .transform("mask_pii",      fn=mask_fn,   after="extract_users")
            .load("load_users",         fn=load_fn,   after="mask_pii")
            .validate("check_counts",   fn=check_fn,  after="load_users")
            .build()
        )
    """

    def __init__(self, pipeline_id: str, description: str = ""):
        self._pipeline = Pipeline(pipeline_id, description)

    def step(
        self,
        step_id:   str,
        fn:        Callable,
        *,
        after:     Optional[str | List[str]] = None,
        retries:   int   = 0,
        delay:     float = 1.0,
        timeout:   Optional[float] = None,
        skip_on_failure: bool = False,
        description: str = "",
    ) -> "PipelineBuilder":
        deps = []
        if after:
            deps = [after] if isinstance(after, str) else list(after)
        self._pipeline.add_step(PipelineStep(
            step_id=step_id,
            fn=fn,
            dependencies=deps,
            max_retries=retries,
            retry_delay=delay,
            timeout=timeout,
            skip_on_failure=skip_on_failure,
            description=description,
        ))
        return self

    # Semantic aliases
    def extract(self, step_id: str, fn: Callable, **kw) -> "PipelineBuilder":
        kw.setdefault("description", "extract")
        return self.step(step_id, fn, **kw)

    def transform(self, step_id: str, fn: Callable, **kw) -> "PipelineBuilder":
        kw.setdefault("description", "transform")
        return self.step(step_id, fn, **kw)

    def load(self, step_id: str, fn: Callable, **kw) -> "PipelineBuilder":
        kw.setdefault("description", "load")
        return self.step(step_id, fn, **kw)

    def validate(self, step_id: str, fn: Callable, **kw) -> "PipelineBuilder":
        kw.setdefault("description", "validate")
        return self.step(step_id, fn, **kw)

    def context(self, key: str, value: Any) -> "PipelineBuilder":
        self._pipeline.set_context(key, value)
        return self

    def on_progress(self, cb: Callable) -> "PipelineBuilder":
        self._pipeline.on_progress(cb)
        return self

    def build(self) -> Pipeline:
        issues = self._pipeline.validate()
        if issues:
            raise ValueError(f"Pipeline validation failed: {issues}")
        return self._pipeline


# ── Pre-built Migration Pipeline ──────────────────────────────────────────────

def build_migration_pipeline(
    pipeline_id:    str,
    extract_fn:     Callable,
    transform_fn:   Callable,
    load_fn:        Callable,
    validate_fn:    Callable,
    *,
    pre_check_fn:   Optional[Callable] = None,
    post_notify_fn: Optional[Callable] = None,
    mask_fn:        Optional[Callable] = None,
    snapshot_fn:    Optional[Callable] = None,
) -> Pipeline:
    """
    Returns a standard 6-step migration pipeline:

    pre_check → snapshot → extract → [mask →] transform → load → validate → post_notify
    """
    b = PipelineBuilder(pipeline_id, "Standard DBMigratePro migration pipeline")

    last = None

    if pre_check_fn:
        b.step("pre_check", pre_check_fn, description="Pre-flight checks")
        last = "pre_check"

    if snapshot_fn:
        b.step("snapshot", snapshot_fn, after=last, description="Rollback snapshot")
        last = "snapshot"

    b.extract("extract", extract_fn, after=last, retries=2, description="Extract rows from source")
    last = "extract"

    if mask_fn:
        b.transform("mask_pii", mask_fn, after=last, description="PII masking")
        last = "mask_pii"

    b.transform("transform", transform_fn, after=last, description="Type coercion & transforms")
    last = "transform"

    b.load("load", load_fn, after=last, retries=1, description="Load rows into target")
    last = "load"

    b.validate("validate", validate_fn, after=last,
               skip_on_failure=True, description="Row-count & checksum validation")
    last = "validate"

    if post_notify_fn:
        b.step("post_notify", post_notify_fn, after=last,
               skip_on_failure=True, description="Post-migration notification")

    return b.build()
