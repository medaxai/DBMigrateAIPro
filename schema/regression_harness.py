"""
Conversion Regression Harness
=============================

Locks in conversion behaviour so that every release can be validated against
the scenarios previous releases already handled.

The harness runs a corpus of Oracle objects through the real transpiler and the
real verifier, then snapshots the result. A later run is compared against that
snapshot and each case is classified.

The design problem this solves
------------------------------
A naive golden-file harness cannot tell these two situations apart, because
both look like "a rule stopped firing":

    a) the transpiler was fixed, so the defect is genuinely gone   → good
    b) the verifier broke, so the defect is no longer detected     → bad

The discriminator is the converted SQL itself. Snapshots record a hash of the
transpiler output, so:

    output changed + fewer findings  → CONVERSION_IMPROVEMENT
    output changed + worse outcome   → CONVERSION_REGRESSION
    output identical + rule lost     → DETECTION_LOSS      (the verifier broke)
    output identical + rule gained   → DETECTION_GAIN      (new rule coverage)

Only regressions and detection losses fail a run. Improvements are reported so
that the baseline can be refreshed deliberately, never silently.

Usage::

    harness = RegressionHarness()
    current = harness.run()                       # snapshot the corpus now
    report  = harness.compare(baseline, current)
    assert report.ok, report.summary()
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional

from schema.conversion_verifier import ConversionVerifier, Outcome
from schema.transpiler import PLSQLTranspiler

# Ordered best → worst. Used to decide whether an outcome moved the wrong way.
OUTCOME_RANK: dict[str, int] = {
    Outcome.CLEAN.value: 0,
    Outcome.CONVERTED_WITH_CHANGES.value: 1,
    Outcome.PARTIAL.value: 2,
    Outcome.NEEDS_REVIEW.value: 3,
    Outcome.UNSUPPORTED.value: 4,
    Outcome.FAILED.value: 5,
}

DEFAULT_CORPUS_DIR = (
    Path(__file__).resolve().parent.parent
    / "tests" / "fixtures" / "conversion_corpus"
)
DEFAULT_BASELINE = (
    Path(__file__).resolve().parent.parent
    / "tests" / "fixtures" / "conversion_baseline.json"
)

BASELINE_FORMAT = 2


class Verdict(str, Enum):
    UNCHANGED = "unchanged"
    CONVERSION_REGRESSION = "conversion_regression"
    CONVERSION_IMPROVEMENT = "conversion_improvement"
    DETECTION_LOSS = "detection_loss"
    DETECTION_GAIN = "detection_gain"
    NEW_CASE = "new_case"
    MISSING_CASE = "missing_case"


#: Verdicts that must fail a release gate.
FAILING_VERDICTS = {
    Verdict.CONVERSION_REGRESSION,
    Verdict.DETECTION_LOSS,
    Verdict.MISSING_CASE,
}


# ── Snapshots ─────────────────────────────────────────────────────────────────


@dataclass
class CaseSnapshot:
    """The observable result of converting and verifying one corpus case."""
    case: str
    object_name: str = ""
    object_type: str = "unknown"
    outcome: str = Outcome.CLEAN.value
    rule_ids: list[str] = field(default_factory=list)
    critical: int = 0
    high: int = 0
    medium: int = 0
    converted_sha: str = ""

    def to_dict(self) -> dict:
        return {
            "case": self.case,
            "object_name": self.object_name,
            "object_type": self.object_type,
            "outcome": self.outcome,
            "rule_ids": sorted(self.rule_ids),
            "critical": self.critical,
            "high": self.high,
            "medium": self.medium,
            "converted_sha": self.converted_sha,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "CaseSnapshot":
        return cls(
            case=d["case"],
            object_name=d.get("object_name", ""),
            object_type=d.get("object_type", "unknown"),
            outcome=d.get("outcome", Outcome.CLEAN.value),
            rule_ids=sorted(d.get("rule_ids", [])),
            critical=d.get("critical", 0),
            high=d.get("high", 0),
            medium=d.get("medium", 0),
            converted_sha=d.get("converted_sha", ""),
        )

    @property
    def outcome_rank(self) -> int:
        return OUTCOME_RANK.get(self.outcome, len(OUTCOME_RANK))


@dataclass
class Baseline:
    """A recorded set of snapshots, one per corpus case."""
    format: int = BASELINE_FORMAT
    created_at: str = ""
    tool_version: str = ""
    snapshots: dict[str, CaseSnapshot] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "format": self.format,
            "created_at": self.created_at,
            "tool_version": self.tool_version,
            "snapshots": {k: v.to_dict() for k, v in sorted(self.snapshots.items())},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Baseline":
        return cls(
            format=d.get("format", 1),
            created_at=d.get("created_at", ""),
            tool_version=d.get("tool_version", ""),
            snapshots={k: CaseSnapshot.from_dict(v)
                       for k, v in d.get("snapshots", {}).items()},
        )

    def save(self, path: Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2) + "\n",
                        encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "Baseline":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)

    @classmethod
    def from_snapshots(
        cls, snapshots: Iterable[CaseSnapshot], tool_version: str = "",
    ) -> "Baseline":
        return cls(
            format=BASELINE_FORMAT,
            created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            tool_version=tool_version,
            snapshots={s.case: s for s in snapshots},
        )


# ── Comparison ────────────────────────────────────────────────────────────────


@dataclass
class CaseComparison:
    case: str
    verdict: Verdict
    detail: str = ""
    baseline: Optional[CaseSnapshot] = None
    current: Optional[CaseSnapshot] = None

    @property
    def failing(self) -> bool:
        return self.verdict in FAILING_VERDICTS

    def to_dict(self) -> dict:
        return {
            "case": self.case,
            "verdict": self.verdict.value,
            "detail": self.detail,
            "failing": self.failing,
        }


@dataclass
class RegressionReport:
    comparisons: list[CaseComparison] = field(default_factory=list)

    def of(self, verdict: Verdict) -> list[CaseComparison]:
        return [c for c in self.comparisons if c.verdict is verdict]

    @property
    def failures(self) -> list[CaseComparison]:
        return [c for c in self.comparisons if c.failing]

    @property
    def ok(self) -> bool:
        return not self.failures

    @property
    def improvements(self) -> list[CaseComparison]:
        return (self.of(Verdict.CONVERSION_IMPROVEMENT)
                + self.of(Verdict.DETECTION_GAIN))

    def summary(self) -> str:
        lines = [
            "Conversion regression report",
            f"  cases compared : {len(self.comparisons)}",
            f"  status         : {'PASS' if self.ok else 'FAIL'}",
        ]
        tally: dict[str, int] = {}
        for c in self.comparisons:
            tally[c.verdict.value] = tally.get(c.verdict.value, 0) + 1
        for verdict, n in sorted(tally.items()):
            lines.append(f"    {verdict:24} {n}")

        if self.failures:
            lines.append("")
            lines.append("  REGRESSIONS:")
            for c in self.failures:
                lines.append(f"    [{c.verdict.value}] {c.case}: {c.detail}")
        if self.improvements:
            lines.append("")
            lines.append("  improvements (refresh the baseline to accept):")
            for c in self.improvements:
                lines.append(f"    [{c.verdict.value}] {c.case}: {c.detail}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "cases": len(self.comparisons),
            "failures": len(self.failures),
            "improvements": len(self.improvements),
            "comparisons": [c.to_dict() for c in self.comparisons],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


# ── Harness ───────────────────────────────────────────────────────────────────


class RegressionHarness:
    """
    Runs the corpus through the shipping transpiler and verifier.

    The harness owns no rules of its own — it exercises the real components so
    that a regression in either one surfaces here.
    """

    def __init__(
        self,
        corpus_dir: Optional[Path] = None,
        verifier: Optional[ConversionVerifier] = None,
        transpiler: Optional[PLSQLTranspiler] = None,
    ) -> None:
        self.corpus_dir = Path(corpus_dir) if corpus_dir else DEFAULT_CORPUS_DIR
        self.verifier = verifier or ConversionVerifier()
        self.transpiler = transpiler or PLSQLTranspiler()

    # ── Corpus discovery ──────────────────────────────────────────────────

    def discover(self) -> list[tuple[str, Path]]:
        """
        Every .sql file under the corpus directory, keyed by a stable
        POSIX-style relative name so baselines are portable across platforms.
        """
        if not self.corpus_dir.exists():
            return []
        found = []
        for path in sorted(self.corpus_dir.rglob("*.sql")):
            rel = path.relative_to(self.corpus_dir).as_posix()
            found.append((rel, path))
        return found

    # ── Execution ─────────────────────────────────────────────────────────

    def run_case(self, case: str, oracle_sql: str) -> CaseSnapshot:
        result = self.transpiler.transpile(oracle_sql)
        report = self.verifier.verify(
            result.original, result.converted,
            object_name=result.object_name, object_type=result.object_type,
        )
        return CaseSnapshot(
            case=case,
            object_name=result.object_name,
            object_type=result.object_type,
            outcome=report.outcome.value,
            rule_ids=sorted({f.rule_id for f in report.findings}),
            critical=report.critical,
            high=report.high,
            medium=report.medium,
            converted_sha=hashlib.sha256(
                result.converted.encode("utf-8", "replace")).hexdigest()[:16],
        )

    def run(self) -> list[CaseSnapshot]:
        snapshots = []
        for case, path in self.discover():
            sql = path.read_text(encoding="utf-8", errors="replace")
            snapshots.append(self.run_case(case, sql))
        return snapshots

    # ── Comparison ────────────────────────────────────────────────────────

    @staticmethod
    def compare(
        baseline: Baseline, current: Iterable[CaseSnapshot],
    ) -> RegressionReport:
        report = RegressionReport()
        current_by_case = {s.case: s for s in current}

        for case in sorted(set(baseline.snapshots) | set(current_by_case)):
            base = baseline.snapshots.get(case)
            now = current_by_case.get(case)

            if base is None:
                report.comparisons.append(CaseComparison(
                    case, Verdict.NEW_CASE,
                    f"not in baseline (outcome={now.outcome})",
                    baseline=None, current=now))
                continue
            if now is None:
                report.comparisons.append(CaseComparison(
                    case, Verdict.MISSING_CASE,
                    "case present in the baseline but absent from this run — "
                    "a previously supported scenario is no longer covered",
                    baseline=base, current=None))
                continue

            report.comparisons.append(
                RegressionHarness._compare_case(case, base, now))
        return report

    @staticmethod
    def _compare_case(
        case: str, base: CaseSnapshot, now: CaseSnapshot,
    ) -> CaseComparison:
        lost = sorted(set(base.rule_ids) - set(now.rule_ids))
        gained = sorted(set(now.rule_ids) - set(base.rule_ids))
        output_changed = base.converted_sha != now.converted_sha

        # The converted SQL is byte-identical, so any change in findings can
        # only come from the verifier itself.
        if not output_changed:
            if lost:
                return CaseComparison(
                    case, Verdict.DETECTION_LOSS,
                    f"converted output is unchanged but the verifier no longer "
                    f"reports {', '.join(lost)} — detection was lost",
                    base, now)
            if gained:
                return CaseComparison(
                    case, Verdict.DETECTION_GAIN,
                    f"new findings on unchanged output: {', '.join(gained)}",
                    base, now)
            return CaseComparison(case, Verdict.UNCHANGED, "", base, now)

        # The transpiler produced different SQL — judge by outcome, then by
        # the weight of what is now wrong with it.
        if now.outcome_rank > base.outcome_rank:
            return CaseComparison(
                case, Verdict.CONVERSION_REGRESSION,
                f"outcome degraded {base.outcome} -> {now.outcome}",
                base, now)
        if now.outcome_rank < base.outcome_rank:
            return CaseComparison(
                case, Verdict.CONVERSION_IMPROVEMENT,
                f"outcome improved {base.outcome} -> {now.outcome}",
                base, now)

        base_weight = (base.critical, base.high, base.medium)
        now_weight = (now.critical, now.high, now.medium)
        if now_weight > base_weight:
            return CaseComparison(
                case, Verdict.CONVERSION_REGRESSION,
                f"more severe findings: critical/high/medium "
                f"{base_weight} -> {now_weight}",
                base, now)
        if now_weight < base_weight:
            return CaseComparison(
                case, Verdict.CONVERSION_IMPROVEMENT,
                f"fewer severe findings: critical/high/medium "
                f"{base_weight} -> {now_weight}",
                base, now)

        return CaseComparison(
            case, Verdict.UNCHANGED,
            "converted output changed with no change in verdict", base, now)

    # ── Convenience ───────────────────────────────────────────────────────

    def check(self, baseline_path: Optional[Path] = None) -> RegressionReport:
        """Run the corpus and compare it against the stored baseline."""
        path = Path(baseline_path) if baseline_path else DEFAULT_BASELINE
        return self.compare(Baseline.load(path), self.run())

    def update_baseline(
        self, baseline_path: Optional[Path] = None, tool_version: str = "",
    ) -> Path:
        """Record the current behaviour as the accepted baseline."""
        path = Path(baseline_path) if baseline_path else DEFAULT_BASELINE
        return Baseline.from_snapshots(self.run(), tool_version).save(path)
