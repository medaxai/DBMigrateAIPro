"""
Data-path throughput benchmark harness
======================================

Measures the CPU cost of moving rows, so a throughput claim can be re-run
instead of remembered, and a structural regression fails a build instead of a
customer POC.

What it measures, and why that is enough
----------------------------------------
Per batch, the Oracle -> PostgreSQL pipe in :mod:`core.flash_pipe` does:

    stream_rows()            # C driver, releases the GIL on network I/O
    MerkleHasher.add_rows()  # optional, Python, canonical_bytes per value
    rows_to_pg_copy_bytes()  # Python, _fmt_value per value   <- hot spot
    copy_sink.write()        # psycopg, releases the GIL

The two middle stages are the whole Python CPU cost of the pipeline, and they
are pure functions of the row data. So they can be measured precisely with no
database at all — which is what lets this run anywhere, including CI.

End-to-end wall-clock against live databases is a different measurement with
different noise and belongs in a live scenario runner. This harness measures
only the part that is deterministic.

Two instruments, for two different jobs
---------------------------------------
**A/B comparison** (:func:`ab_compare`) is the trustworthy instrument. It runs
two implementations alternately in one process and reports the ratio of their
best times. Because the two alternate, machine noise hits both equally and
largely cancels. Use it to decide whether an optimisation actually works, and
it also verifies the two produce identical output.

**The baseline gate** (:func:`compare`) is the coarse safety net. It compares
absolute per-row times against a committed baseline. It is honest about what
it can do: see the noise note below.

What this harness learned about its own noise
---------------------------------------------
Three measured findings shaped this design. The first two were the opposite of
what was expected, and the third is what makes the gate usable at all:

1. Normalising each score against a calibration workload — intended to make a
   committed baseline portable across machines — made results *worse*. The
   calibration's own run-to-run spread was as large as the measurements'
   (~13%), so dividing by it added variance instead of cancelling it: mean
   coefficient of variation went from 12.7% raw to 18.1% normalised. The
   normalisation was removed.

2. ``time.process_time`` would be the right clock for CPU-bound work, since it
   ignores time the process spends descheduled. On Windows its granularity is
   ~15.6 ms, coarser than several scenarios take, so it silently reports zero.
   The harness uses ``perf_counter`` and instead auto-ranges each measurement
   into a window long enough to dominate timer noise.

3. **Garbage collection was the dominant noise source, not the machine.** Both
   stages allocate per value, so whether a collection landed inside a given
   window decided the result. Pausing GC for the timed window (see
   :func:`paused_gc`) cut the worst observed coefficient of variation from
   31.7% to 6.5%, and cut some reported per-row times nearly in half, because
   collection time had been charged to the stage.

A third normalisation attempt also failed and is recorded so it is not retried:
dividing each measurement by a *real* reference stage measured in the same
process — the calibration idea done properly — did not help either (mean CV
8.7% absolute vs 9.3% ratio, worst 29.2% vs 38.0%). The noise is not a shared
multiplicative machine-state factor that cancels in a ratio; it is largely
independent per measurement, so any divisor just adds its own variance.

What that leaves, stated plainly: **the A/B comparison is the authoritative
instrument; the baseline comparison reports, and only enforces when asked.**

On the machine this was developed on, whole suite runs were observed differing
by a factor of three between process invocations — environmental, not
algorithmic. At that drift an absolute-threshold gate fails on unchanged code
roughly 40% of the time, and a CI signal that cries wolf is worse than no
signal, so ``bench-throughput`` reports by default and enforces only under
``--fail-on-regression``. Turn enforcement on where the machine is quiet, such
as a dedicated runner.

Use :func:`ab_compare` to decide whether an optimisation works — it is
interleaved in one process and robust to all of the above. Use the baseline to
keep a record of where throughput stood, and to notice a large loss.

Because absolute per-row times cannot be compared across machines, the
baseline records a machine fingerprint and the gate only *enforces* when the
fingerprint matches. On a different machine the comparison is reported for
information and does not fail.

Usage::

    python main.py bench-throughput
    python main.py bench-throughput --update-baseline
    python main.py bench-throughput --scenario temporal --format json
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import decimal
import gc
import json
import platform
import random
import statistics
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Optional

DEFAULT_BASELINE = (
    Path(__file__).resolve().parent.parent
    / "tests" / "fixtures" / "throughput_baseline.json"
)

BASELINE_FORMAT = 2

#: Fractional slowdown allowed before a measurement counts as a regression.
#: Set from measurement, not from a round number: with GC paused the worst
#: observed per-measurement coefficient of variation across process
#: invocations was ~29%, so this leaves a little under two standard deviations
#: and relies on :func:`confirm_regressions` to square the false positive rate.
#: A tighter gate fires on noise, and a gate that fires on noise gets switched
#: off. See the module docstring for what this does and does not catch.
DEFAULT_TOLERANCE = 0.50

#: Rows per measurement.
DEFAULT_ROWS = 20_000

#: Measured windows per measurement; the fastest is reported. The minimum is
#: the right estimator here — interference can only ever make a window slower.
DEFAULT_ITERATIONS = 7

#: Each timed window repeats the stage until it lasts at least this long, so
#: that timer resolution and loop overhead cannot dominate a fast scenario.
DEFAULT_MIN_WINDOW_SEC = 0.15


# ── Taxonomy ──────────────────────────────────────────────────────────────────


class Stage(str, Enum):
    """A CPU-bound stage of the data path."""
    COPY_FORMAT = "copy_format"     # rows_to_pg_copy_bytes
    MERKLE_HASH = "merkle_hash"     # MerkleHasher.add_rows

    @property
    def measures_bytes(self) -> bool:
        """
        Whether this stage's work signature is a byte count.

        The formatter produces the COPY payload, so its signature is a real
        wire volume and MB/s is meaningful. The hasher consumes rows and
        produces a 32-byte root, so only rows/s is meaningful for it —
        reporting an MB/s there would be inventing a number.
        """
        return self is Stage.COPY_FORMAT


class Verdict(str, Enum):
    UNCHANGED = "unchanged"
    REGRESSION = "regression"
    IMPROVEMENT = "improvement"
    NEW = "new_measurement"
    MISSING = "missing_measurement"


FAILING_VERDICTS = {Verdict.REGRESSION, Verdict.MISSING}


# ── Machine identity ──────────────────────────────────────────────────────────


def machine_fingerprint() -> dict:
    """
    Enough of the machine's identity to know whether two absolute timings are
    comparable at all. Deliberately coarse: an exact CPU model string is not
    needed, and over-specifying would make every baseline unenforceable.
    """
    return {
        "system": platform.system(),
        "machine": platform.machine(),
        "processor": platform.processor() or "unknown",
        "python": platform.python_version(),
    }


def fingerprints_match(a: dict, b: dict) -> bool:
    if not a or not b:
        return False
    return all(a.get(k) == b.get(k) for k in machine_fingerprint())


# ── Deterministic row generators ──────────────────────────────────────────────
#
# Every generator is seeded, so the same bytes are produced on every run and on
# every machine. The shapes are ones that turn up in a real Oracle source, not
# synthetic best cases.


def _rng(seed: int) -> random.Random:
    return random.Random(seed)


def gen_narrow_int(n: int) -> list[tuple]:
    """Four integer columns — an OLTP key/counter table."""
    r = _rng(1)
    return [(i, r.randint(0, 1 << 31), r.randint(0, 999), r.randint(0, 1))
            for i in range(n)]


def gen_numeric_decimal(n: int) -> list[tuple]:
    """
    Decimal-heavy. The most representative Oracle shape: the driver's output
    type handler maps Oracle NUMBER to decimal.Decimal, so almost every real
    Oracle table lands here.
    """
    r = _rng(2)
    return [(
        decimal.Decimal(i),
        decimal.Decimal(f"{r.randint(0, 99999)}.{r.randint(0, 99):02d}"),
        decimal.Decimal(f"{r.randint(0, 999)}.{r.randint(0, 9999):04d}"),
        decimal.Decimal("0.00"),
    ) for i in range(n)]


def gen_wide_varchar(n: int) -> list[tuple]:
    """Twenty short strings — a typical wide business table."""
    r = _rng(3)
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot",
             "golf", "hotel", "india", "juliet"]
    return [tuple(f"{r.choice(words)}-{i % 997}" for _ in range(20))
            for i in range(n)]


def gen_clob_4kb(n: int) -> list[tuple]:
    """
    A 4 KB text payload per row — the shape the lz4 TOAST setting in flash_pipe
    was tuned for, and the shape _escape_text was optimised for.
    """
    r = _rng(4)
    base = "".join(r.choice("abcdefghijklmnopqrstuvwxyz ") for _ in range(4096))
    return [(i, base[:4000] + str(i)) for i in range(n)]


def gen_escape_heavy(n: int) -> list[tuple]:
    """
    Strings that all contain COPY-special characters, forcing the escaping slow
    path on every value. _escape_text fast-paths values with none, so without
    this scenario the expensive branch is never measured.
    """
    r = _rng(5)
    specials = ["\t", "\n", "\\", "\r"]
    return [(i, f"col{i}{r.choice(specials)}value{r.choice(specials)}end",
             f"path\\to\\file\\{i}")
            for i in range(n)]


def gen_temporal(n: int) -> list[tuple]:
    """Dates, datetimes and an aware timestamp — audit / history columns."""
    base = _dt.datetime(2020, 1, 1, 12, 0, 0)
    tz = _dt.timezone(_dt.timedelta(hours=5, minutes=30))
    return [(
        i,
        base + _dt.timedelta(seconds=i),
        (base + _dt.timedelta(days=i % 3650)).date(),
        (base + _dt.timedelta(seconds=i)).replace(tzinfo=tz),
    ) for i in range(n)]


def gen_bytea_blob(n: int) -> list[tuple]:
    """A 1 KB binary payload — BLOB/RAW columns."""
    r = _rng(6)
    blob = bytes(r.randint(0, 255) for _ in range(1024))
    return [(i, blob) for i in range(n)]


def gen_nullable_sparse(n: int) -> list[tuple]:
    """Mostly NULL — common in wide denormalised tables."""
    r = _rng(7)
    return [tuple(None if r.random() < 0.8 else f"v{i}" for _ in range(12))
            for i in range(n)]


def gen_mixed_oltp(n: int) -> list[tuple]:
    """
    A realistic mixed row: keys, money, text, flags, timestamps. The most
    important single scenario, because it is the shape of an ordinary table.
    """
    r = _rng(8)
    base = _dt.datetime(2022, 6, 1)
    return [(
        i,
        decimal.Decimal(f"{r.randint(1, 99999)}.{r.randint(0, 99):02d}"),
        f"CUST-{i % 50000:06d}",
        r.choice(["ACTIVE", "PENDING", "CLOSED"]),
        base + _dt.timedelta(minutes=i),
        None if r.random() < 0.3 else f"note for order {i}",
        r.choice([True, False]),
        decimal.Decimal(r.randint(0, 1000)),
    ) for i in range(n)]


def gen_json_payload(n: int) -> list[tuple]:
    """json/jsonb columns — exercises the hint-driven serialisation path."""
    r = _rng(9)
    return [(i, {"id": i, "tags": [r.randint(0, 99) for _ in range(5)],
                 "name": f"item-{i}", "active": bool(i % 2)})
            for i in range(n)]


# ── Scenario definition ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    make_rows: Callable[[int], list[tuple]]
    #: Per-column COPY type hints, as flash_pipe passes them. None = all scalar.
    hints: Optional[tuple] = None
    stages: tuple[Stage, ...] = (Stage.COPY_FORMAT, Stage.MERKLE_HASH)
    #: Scale on the row count — wide or large rows need fewer rows to produce a
    #: stable measurement, and it keeps the suite fast.
    row_scale: float = 1.0


SCENARIOS: list[Scenario] = [
    Scenario("narrow_int", "4 integer columns (OLTP keys)", gen_narrow_int),
    Scenario("numeric_decimal", "4 Decimal columns (Oracle NUMBER)",
             gen_numeric_decimal),
    Scenario("wide_varchar", "20 short string columns", gen_wide_varchar,
             row_scale=0.25),
    Scenario("clob_4kb", "4 KB text payload per row", gen_clob_4kb,
             row_scale=0.1),
    Scenario("escape_heavy", "every string hits the escaping slow path",
             gen_escape_heavy),
    Scenario("temporal", "date / datetime / aware timestamp", gen_temporal),
    Scenario("bytea_blob", "1 KB binary payload per row", gen_bytea_blob,
             row_scale=0.25),
    Scenario("nullable_sparse", "80% NULL across 12 columns",
             gen_nullable_sparse, row_scale=0.5),
    Scenario("mixed_oltp", "realistic mixed order row", gen_mixed_oltp),
    Scenario("json_payload", "jsonb column via type hint", gen_json_payload,
             hints=(None, "json"), row_scale=0.5),
]

SCENARIOS_BY_NAME = {s.name: s for s in SCENARIOS}


# ── Stage runners ─────────────────────────────────────────────────────────────


def run_copy_format(rows: list[tuple], hints) -> int:
    """Format a batch as COPY text; returns the payload size in bytes."""
    from core.flash_pipe import rows_to_pg_copy_bytes
    return len(rows_to_pg_copy_bytes(rows, hints))


def run_merkle_hash(rows: list[tuple], hints) -> int:
    """Hash a batch as a partition would; returns the row count hashed."""
    from core.merkle import MerkleHasher
    hasher = MerkleHasher()
    hasher.add_rows(rows)
    # finalize() folds in the trailing group, as a real partition does, so its
    # cost belongs in the stage. It resets the hasher, so the row count has to
    # be read off the returned root rather than the hasher.
    root = hasher.finalize(chunk_id=0, table="bench", side="target",
                           column_names=[f"c{i}" for i in range(len(rows[0]))])
    return root.row_count


STAGE_RUNNERS: dict[Stage, Callable[[list[tuple], object], int]] = {
    Stage.COPY_FORMAT: run_copy_format,
    Stage.MERKLE_HASH: run_merkle_hash,
}


# ── Timing primitives ─────────────────────────────────────────────────────────


@contextlib.contextmanager
def paused_gc():
    """
    Suspend cyclic garbage collection for a timed window.

    This is the single largest improvement to this harness's trustworthiness.
    Both measured stages allocate heavily — the formatter builds a string per
    value, the hasher builds a digest per row — so a collection landing inside
    one window and not another dominated the result. Measured on the Merkle
    stage over a jsonb scenario, the run-to-run coefficient of variation fell
    from 31.7% to 6.5%, and the reported per-row time fell by nearly half,
    because collection time was being attributed to the stage.

    The heap is collected first so every window starts from the same state,
    and the previous GC setting is always restored.
    """
    was_enabled = gc.isenabled()
    gc.collect()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def autorange(work: Callable[[], int], min_window_sec: float) -> int:
    """
    Smallest repeat count whose combined runtime reaches ``min_window_sec``.

    Timing one fast call measures the clock, not the code. Repeating the call
    into a long enough window is the standard fix, and it is what makes a
    sub-millisecond stage measurable at all.
    """
    reps = 1
    while reps < 1 << 30:
        t0 = time.perf_counter()
        for _ in range(reps):
            work()
        elapsed = time.perf_counter() - t0
        if elapsed >= min_window_sec:
            return reps
        if elapsed <= 0:
            reps *= 8
            continue
        # Jump straight to the needed count with 20% headroom, but always
        # make progress even when the estimate rounds down.
        reps = max(reps + 1, int(reps * min_window_sec / elapsed * 1.2) + 1)
    return reps


@dataclass
class Timing:
    best_sec: float
    median_sec: float
    reps_per_window: int
    windows: int


def time_work(
    work: Callable[[], int],
    iterations: int = DEFAULT_ITERATIONS,
    min_window_sec: float = DEFAULT_MIN_WINDOW_SEC,
) -> Timing:
    """Time ``work`` over several auto-ranged windows; report per-call times."""
    reps = autorange(work, min_window_sec)
    samples: list[float] = []
    for _ in range(max(1, iterations)):
        with paused_gc():
            t0 = time.perf_counter()
            for _ in range(reps):
                work()
            samples.append((time.perf_counter() - t0) / reps)
    return Timing(best_sec=min(samples), median_sec=statistics.median(samples),
                  reps_per_window=reps, windows=len(samples))


# ── A/B comparison — the trustworthy instrument ───────────────────────────────


@dataclass
class ABResult:
    """Outcome of comparing two implementations of the same stage."""
    label_a: str
    label_b: str
    rows: int
    a_sec: float
    b_sec: float
    identical_output: bool
    signature_a: int = 0
    signature_b: int = 0

    @property
    def speedup(self) -> float:
        """How many times faster B is than A."""
        return self.a_sec / self.b_sec if self.b_sec > 0 else 0.0

    @property
    def a_rows_per_sec(self) -> float:
        return self.rows / self.a_sec if self.a_sec > 0 else 0.0

    @property
    def b_rows_per_sec(self) -> float:
        return self.rows / self.b_sec if self.b_sec > 0 else 0.0

    def summary(self) -> str:
        return (
            f"{self.rows:,} rows\n"
            f"  {self.label_a:28} {self.a_rows_per_sec:>12,.0f} rows/s "
            f"{self.a_sec / self.rows * 1e9:>9.0f} ns/row\n"
            f"  {self.label_b:28} {self.b_rows_per_sec:>12,.0f} rows/s "
            f"{self.b_sec / self.rows * 1e9:>9.0f} ns/row\n"
            f"  speedup {self.speedup:.2f}x   "
            f"output identical: {self.identical_output}"
        )

    def to_dict(self) -> dict:
        return {
            "label_a": self.label_a, "label_b": self.label_b,
            "rows": self.rows,
            "a_ns_per_row": round(self.a_sec / self.rows * 1e9, 1) if self.rows else 0,
            "b_ns_per_row": round(self.b_sec / self.rows * 1e9, 1) if self.rows else 0,
            "speedup": round(self.speedup, 3),
            "identical_output": self.identical_output,
        }


def ab_compare(
    label_a: str, work_a: Callable[[], int],
    label_b: str, work_b: Callable[[], int],
    rows: int,
    iterations: int = DEFAULT_ITERATIONS,
    min_window_sec: float = DEFAULT_MIN_WINDOW_SEC,
) -> ABResult:
    """
    Compare two implementations by running them alternately in one process.

    Interleaving is what makes this trustworthy: a thermal change or another
    process starting up hits both implementations, so the *ratio* survives even
    when neither absolute number does. Each callable returns a work signature,
    and a mismatch is reported rather than hidden — an optimisation that
    changes the output is not an optimisation.
    """
    sig_a, sig_b = work_a(), work_b()          # warm up and capture signatures
    reps_a = autorange(work_a, min_window_sec)
    reps_b = autorange(work_b, min_window_sec)

    best_a = best_b = float("inf")
    for _ in range(max(1, iterations)):
        with paused_gc():
            t0 = time.perf_counter()
            for _ in range(reps_a):
                work_a()
            best_a = min(best_a, (time.perf_counter() - t0) / reps_a)
        with paused_gc():
            t0 = time.perf_counter()
            for _ in range(reps_b):
                work_b()
            best_b = min(best_b, (time.perf_counter() - t0) / reps_b)

    return ABResult(
        label_a=label_a, label_b=label_b, rows=rows,
        a_sec=best_a, b_sec=best_b,
        identical_output=(sig_a == sig_b),
        signature_a=sig_a, signature_b=sig_b,
    )


def ab_compare_stage(
    scenario: Scenario, stage: Stage,
    label_a: str, impl_a: Callable,
    label_b: str, impl_b: Callable,
    patch_target: tuple[object, str],
    rows: int = DEFAULT_ROWS,
    iterations: int = DEFAULT_ITERATIONS,
    min_window_sec: float = DEFAULT_MIN_WINDOW_SEC,
) -> ABResult:
    """
    A/B two implementations of a function the stage calls internally.

    ``patch_target`` is the ``(module_or_object, attribute)`` to swap, which is
    how a helper buried inside the formatter can be compared without copying
    the formatter itself. The attribute is always restored.
    """
    module, attr = patch_target
    original = getattr(module, attr)
    n = max(100, int(rows * scenario.row_scale))
    data = scenario.make_rows(n)
    runner = STAGE_RUNNERS[stage]

    def make(impl):
        def work():
            setattr(module, attr, impl)
            try:
                return runner(data, scenario.hints)
            finally:
                setattr(module, attr, original)
        return work

    try:
        return ab_compare(label_a, make(impl_a), label_b, make(impl_b), n,
                          iterations=iterations, min_window_sec=min_window_sec)
    finally:
        setattr(module, attr, original)


# ── Suite measurement ─────────────────────────────────────────────────────────


@dataclass
class Measurement:
    key: str
    stage: str
    scenario: str
    rows: int
    best_sec: float = 0.0
    median_sec: float = 0.0
    out_bytes: int = 0
    reps_per_window: int = 0
    windows: int = 0

    @property
    def rows_per_sec(self) -> float:
        return self.rows / self.best_sec if self.best_sec > 0 else 0.0

    @property
    def mb_per_sec(self) -> float:
        if self.best_sec <= 0 or not self.out_bytes:
            return 0.0
        return (self.out_bytes / (1024 * 1024)) / self.best_sec

    @property
    def ns_per_row(self) -> float:
        return (self.best_sec / self.rows * 1e9) if self.rows else 0.0

    @property
    def bytes_per_row(self) -> float:
        return self.out_bytes / self.rows if self.rows else 0.0

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "stage": self.stage,
            "scenario": self.scenario,
            "rows": self.rows,
            "best_sec": round(self.best_sec, 9),
            "median_sec": round(self.median_sec, 9),
            "out_bytes": self.out_bytes,
            "reps_per_window": self.reps_per_window,
            "windows": self.windows,
            # ns_per_row is what the gate compares; the rest are for humans.
            "ns_per_row": round(self.ns_per_row, 1),
            "rows_per_sec": round(self.rows_per_sec, 1),
            "mb_per_sec": round(self.mb_per_sec, 2),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Measurement":
        return cls(
            key=d["key"], stage=d["stage"], scenario=d["scenario"],
            rows=d["rows"],
            best_sec=d.get("best_sec", 0.0),
            median_sec=d.get("median_sec", 0.0),
            out_bytes=d.get("out_bytes", 0),
            reps_per_window=d.get("reps_per_window", 0),
            windows=d.get("windows", 0),
        )


@dataclass
class SuiteResult:
    measurements: list[Measurement] = field(default_factory=list)
    machine: dict = field(default_factory=dict)
    recorded_at: str = ""

    def by_key(self) -> dict[str, Measurement]:
        return {m.key: m for m in self.measurements}

    def to_dict(self) -> dict:
        return {
            "format": BASELINE_FORMAT,
            "recorded_at": self.recorded_at or _dt.datetime.now(_dt.timezone.utc)
                              .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "machine": self.machine,
            "measurements": {m.key: m.to_dict()
                             for m in sorted(self.measurements,
                                             key=lambda x: x.key)},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "SuiteResult":
        return cls(
            machine=d.get("machine", {}),
            recorded_at=d.get("recorded_at", ""),
            measurements=[Measurement.from_dict(v)
                          for v in d.get("measurements", {}).values()],
        )

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def save(self, path: Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json() + "\n", encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "SuiteResult":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def summary(self) -> str:
        lines = [
            "Data-path throughput",
            f"  machine : {self.machine.get('system', '?')} "
            f"{self.machine.get('machine', '')} "
            f"py{self.machine.get('python', '?')}",
            "",
            f"  {'measurement':34} {'rows/s':>12} {'MB/s':>9} {'ns/row':>9}",
        ]
        for m in sorted(self.measurements, key=lambda x: x.key):
            mb = f"{m.mb_per_sec:>9.1f}" if m.out_bytes else f"{'-':>9}"
            lines.append(f"  {m.key:34} {m.rows_per_sec:>12,.0f} "
                         f"{mb} {m.ns_per_row:>9.0f}")
        return "\n".join(lines)


class ThroughputBench:
    """Runs the CPU-bound stages of the data path over the scenario set."""

    def __init__(
        self,
        rows: int = DEFAULT_ROWS,
        iterations: int = DEFAULT_ITERATIONS,
        min_window_sec: float = DEFAULT_MIN_WINDOW_SEC,
        scenarios: Optional[Iterable[Scenario]] = None,
    ) -> None:
        self.rows = rows
        self.iterations = iterations
        self.min_window_sec = min_window_sec
        self.scenarios = list(scenarios) if scenarios is not None else list(SCENARIOS)

    def measure(self, scenario: Scenario, stage: Stage) -> Measurement:
        n = max(100, int(self.rows * scenario.row_scale))
        rows = scenario.make_rows(n)
        runner = STAGE_RUNNERS[stage]

        def work() -> int:
            return runner(rows, scenario.hints)

        # A stage that reports no work is being timed as a no-op, and the
        # measurement would be meaningless.
        signature = work()
        if not signature:
            raise RuntimeError(
                f"{stage.value}:{scenario.name} reported no work — "
                f"the benchmark would be timing a no-op"
            )
        # A stage whose output varies between calls would make every run look
        # like a regression or an improvement at random.
        if work() != signature:
            raise RuntimeError(
                f"{stage.value}:{scenario.name} is not deterministic — the "
                f"scenario data or the stage depends on something that varies "
                f"between runs"
            )

        timing = time_work(work, self.iterations, self.min_window_sec)
        return Measurement(
            key=f"{stage.value}:{scenario.name}",
            stage=stage.value, scenario=scenario.name, rows=n,
            best_sec=timing.best_sec, median_sec=timing.median_sec,
            out_bytes=signature if stage.measures_bytes else 0,
            reps_per_window=timing.reps_per_window, windows=timing.windows,
        )

    def run(self) -> SuiteResult:
        result = SuiteResult(machine=machine_fingerprint())
        for scenario in self.scenarios:
            for stage in scenario.stages:
                result.measurements.append(self.measure(scenario, stage))
        return result

    def run_best_of(self, repeats: int = 2) -> SuiteResult:
        """
        Run the suite several times and keep the fastest time per measurement.

        Recording a baseline from a single pass can bake in a pathologically
        slow sample — in practice a whole suite has been observed running ~3x
        slow, which then makes every later run look like a large improvement.
        The minimum across passes is the right estimator: interference can only
        ever make a pass slower.
        """
        best: dict[str, Measurement] = {}
        for _ in range(max(1, repeats)):
            for m in self.run().measurements:
                incumbent = best.get(m.key)
                if incumbent is None or m.best_sec < incumbent.best_sec:
                    best[m.key] = m
        return SuiteResult(machine=machine_fingerprint(),
                           measurements=list(best.values()))


# ── Baseline comparison — the coarse safety net ───────────────────────────────


@dataclass
class Comparison:
    key: str
    verdict: Verdict
    detail: str = ""
    change: float = 0.0          # fractional change in per-row time

    @property
    def failing(self) -> bool:
        return self.verdict in FAILING_VERDICTS

    def to_dict(self) -> dict:
        return {"key": self.key, "verdict": self.verdict.value,
                "change_pct": round(self.change * 100, 1), "detail": self.detail}


@dataclass
class BenchReport:
    comparisons: list[Comparison] = field(default_factory=list)
    tolerance: float = DEFAULT_TOLERANCE
    #: False when the baseline came from a different machine, in which case
    #: absolute timings are not comparable and nothing is enforced.
    enforced: bool = True
    machine_note: str = ""

    @property
    def regressions(self) -> list[Comparison]:
        return [c for c in self.comparisons if c.failing]

    @property
    def failures(self) -> list[Comparison]:
        """Regressions that actually fail the gate."""
        return self.regressions if self.enforced else []

    @property
    def improvements(self) -> list[Comparison]:
        return [c for c in self.comparisons if c.verdict is Verdict.IMPROVEMENT]

    @property
    def ok(self) -> bool:
        return not self.failures

    def summary(self) -> str:
        lines = [
            "Throughput regression report",
            f"  measurements : {len(self.comparisons)}",
            f"  tolerance    : {self.tolerance * 100:.0f}% "
            f"(structural regressions only — see module docstring)",
            f"  status       : {'PASS' if self.ok else 'FAIL'}",
        ]
        if not self.enforced:
            lines.append(f"  NOT ENFORCED : {self.machine_note}")
        tally: dict[str, int] = {}
        for c in self.comparisons:
            tally[c.verdict.value] = tally.get(c.verdict.value, 0) + 1
        for verdict, n in sorted(tally.items()):
            lines.append(f"    {verdict:22} {n}")

        if self.regressions:
            lines.append("")
            label = "REGRESSIONS:" if self.enforced else "slower (not enforced):"
            lines.append(f"  {label}")
            for c in self.regressions:
                lines.append(f"    {c.key}: {c.detail}")
        if self.improvements:
            lines.append("")
            lines.append("  improvements (refresh the baseline to accept):")
            for c in self.improvements:
                lines.append(f"    {c.key}: {c.detail}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "enforced": self.enforced,
            "machine_note": self.machine_note,
            "tolerance": self.tolerance,
            "measurements": len(self.comparisons),
            "regressions": len(self.regressions),
            "improvements": len(self.improvements),
            "comparisons": [c.to_dict() for c in self.comparisons],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


def compare(
    baseline: SuiteResult, current: SuiteResult,
    tolerance: float = DEFAULT_TOLERANCE,
) -> BenchReport:
    """
    Compare per-row times against a baseline.

    Absolute CPU timings are only meaningful on the machine that produced
    them, so when the fingerprints differ the differences are reported but
    nothing is enforced.
    """
    enforced = fingerprints_match(baseline.machine, current.machine)
    report = BenchReport(
        tolerance=tolerance,
        enforced=enforced,
        machine_note="" if enforced else (
            f"baseline recorded on {baseline.machine.get('system', '?')}/"
            f"{baseline.machine.get('machine', '?')}/"
            f"py{baseline.machine.get('python', '?')}, running on "
            f"{current.machine.get('system', '?')}/"
            f"{current.machine.get('machine', '?')}/"
            f"py{current.machine.get('python', '?')} — absolute timings are "
            f"not comparable across machines"
        ),
    )
    base_by_key = baseline.by_key()
    now_by_key = current.by_key()

    for key in sorted(set(base_by_key) | set(now_by_key)):
        base = base_by_key.get(key)
        now = now_by_key.get(key)

        if base is None:
            report.comparisons.append(Comparison(key, Verdict.NEW,
                                                 "not in baseline"))
            continue
        if now is None:
            report.comparisons.append(Comparison(
                key, Verdict.MISSING,
                "in the baseline but not measured in this run — a scenario "
                "stopped being covered"))
            continue
        if base.ns_per_row <= 0:
            report.comparisons.append(Comparison(key, Verdict.NEW,
                                                 "baseline has no timing"))
            continue

        # Positive change = slower, because the metric is time per row.
        change = (now.ns_per_row - base.ns_per_row) / base.ns_per_row
        detail = (f"{change * 100:+.1f}% per-row time "
                  f"({base.ns_per_row:.0f} -> {now.ns_per_row:.0f} ns/row)")
        if change > tolerance:
            report.comparisons.append(
                Comparison(key, Verdict.REGRESSION, detail, change))
        elif change < -tolerance:
            report.comparisons.append(
                Comparison(key, Verdict.IMPROVEMENT, detail, change))
        else:
            report.comparisons.append(
                Comparison(key, Verdict.UNCHANGED,
                           f"{change * 100:+.1f}%", change))

    return report


# ── Regression confirmation ───────────────────────────────────────────────────


def confirm_regressions(
    bench: "ThroughputBench",
    baseline: SuiteResult,
    report: BenchReport,
    tolerance: float = DEFAULT_TOLERANCE,
) -> BenchReport:
    """
    Re-measure only the regressed keys and drop the ones that do not reproduce.

    Why this is necessary: a suite of 20 measurements compared independently
    hits the multiple-comparisons problem. Even at a 5% per-measurement false
    positive rate, the chance of at least one spurious failure in a run is
    1 - 0.95^20, about 64% — so a single-shot gate fails almost every time on
    unchanged code, which is indistinguishable from a broken gate.

    Requiring a regression to reproduce squares its false positive rate
    (0.05 -> 0.0025) and brings the whole suite back to roughly 5%, without
    widening the tolerance and losing the sensitivity that makes the gate
    worth running.
    """
    if not report.regressions:
        return report

    base_by_key = baseline.by_key()
    resolved: dict[str, Comparison] = {}

    for comparison in report.regressions:
        if comparison.verdict is Verdict.MISSING:
            continue                      # nothing to re-measure
        stage_name, _, scenario_name = comparison.key.partition(":")
        scenario = SCENARIOS_BY_NAME.get(scenario_name)
        base = base_by_key.get(comparison.key)
        if scenario is None or base is None or base.ns_per_row <= 0:
            continue                      # cannot re-measure; leave as reported

        retry = bench.measure(scenario, Stage(stage_name))
        change = (retry.ns_per_row - base.ns_per_row) / base.ns_per_row
        if change > tolerance:
            resolved[comparison.key] = Comparison(
                comparison.key, Verdict.REGRESSION,
                f"{comparison.detail}; confirmed on re-measure "
                f"({change * 100:+.1f}%)", change)
        else:
            resolved[comparison.key] = Comparison(
                comparison.key, Verdict.UNCHANGED,
                f"{comparison.detail} did not reproduce on re-measure "
                f"({change * 100:+.1f}%) — treated as noise", change)

    return BenchReport(
        comparisons=[resolved.get(c.key, c) for c in report.comparisons],
        tolerance=report.tolerance,
        enforced=report.enforced,
        machine_note=report.machine_note,
    )


# ── Convenience ───────────────────────────────────────────────────────────────


def run_and_compare(
    baseline_path: Optional[Path] = None,
    rows: int = DEFAULT_ROWS,
    iterations: int = DEFAULT_ITERATIONS,
    tolerance: float = DEFAULT_TOLERANCE,
) -> tuple[SuiteResult, BenchReport]:
    path = Path(baseline_path) if baseline_path else DEFAULT_BASELINE
    bench = ThroughputBench(rows=rows, iterations=iterations)
    baseline = SuiteResult.load(path)
    current = bench.run()
    report = compare(baseline, current, tolerance)
    return current, confirm_regressions(bench, baseline, report, tolerance)


def update_baseline(
    baseline_path: Optional[Path] = None,
    rows: int = DEFAULT_ROWS,
    iterations: int = DEFAULT_ITERATIONS,
) -> Path:
    path = Path(baseline_path) if baseline_path else DEFAULT_BASELINE
    return ThroughputBench(rows=rows, iterations=iterations).run().save(path)
