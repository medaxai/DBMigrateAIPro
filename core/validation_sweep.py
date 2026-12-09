"""
Validation sweep — validate every table in one run, with one verdict.

Single-table validation makes the operator the aggregator. On a twenty-table
migration that is twenty invocations, twenty exit codes, and a judgement call
about whether the set passed — made by a person at the end of a cutover
window, which is exactly when judgement is worst.

The sweep inverts that: it runs the whole set, keeps going after a failure so
you learn about all of them at once rather than one per re-run, and produces a
single report and a single exit code. A migration either validated or it did
not.

Mapping to "05 VALIDATE DATA AND APPLICATIONS" of the reference architecture.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional

from loguru import logger


class TableOutcome(str, Enum):
    PASSED = "passed"
    MISMATCH = "mismatch"      # validated and the data disagrees
    ERROR = "error"            # could not be validated at all


@dataclass
class TableResult:
    source_table: str
    target_table: str
    outcome: TableOutcome
    detail: str = ""
    source_rows: Optional[int] = None
    target_rows: Optional[int] = None
    seconds: float = 0.0

    @property
    def row_delta(self) -> Optional[int]:
        if self.source_rows is None or self.target_rows is None:
            return None
        return self.target_rows - self.source_rows


@dataclass
class SweepReport:
    level: str
    results: list[TableResult] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def passed(self) -> list[TableResult]:
        return [r for r in self.results if r.outcome is TableOutcome.PASSED]

    @property
    def mismatched(self) -> list[TableResult]:
        return [r for r in self.results if r.outcome is TableOutcome.MISMATCH]

    @property
    def errored(self) -> list[TableResult]:
        return [r for r in self.results if r.outcome is TableOutcome.ERROR]

    @property
    def ok(self) -> bool:
        """An error is not a pass. A table that could not be validated is
        indistinguishable from one that failed, so it counts against us."""
        return not self.mismatched and not self.errored

    def to_dict(self) -> dict:
        return {
            "level": self.level,
            "ok": self.ok,
            "tables": len(self.results),
            "passed": len(self.passed),
            "mismatched": len(self.mismatched),
            "errored": len(self.errored),
            "seconds": round(self.seconds, 1),
            "results": [
                {
                    "source": r.source_table, "target": r.target_table,
                    "outcome": r.outcome.value, "detail": r.detail,
                    "source_rows": r.source_rows, "target_rows": r.target_rows,
                    "row_delta": r.row_delta, "seconds": round(r.seconds, 2),
                }
                for r in self.results
            ],
        }

    def render(self) -> str:
        icon = {TableOutcome.PASSED: "[ ok ]",
                TableOutcome.MISMATCH: "[DIFF]",
                TableOutcome.ERROR: "[ERR ]"}
        lines = [f"Validation sweep — level '{self.level}'", ""]
        for r in self.results:
            label = (r.source_table if r.source_table == r.target_table
                     else f"{r.source_table} -> {r.target_table}")
            lines.append(f"  {icon[r.outcome]} {label}")
            if r.outcome is not TableOutcome.PASSED and r.detail:
                lines.append(f"         {r.detail}")
            elif r.row_delta not in (None, 0):
                lines.append(f"         rows: source {r.source_rows}, "
                             f"target {r.target_rows} ({r.row_delta:+d})")
        lines.append("")
        lines.append(f"  {len(self.passed)} passed, {len(self.mismatched)} mismatched, "
                     f"{len(self.errored)} not validated  "
                     f"({self.seconds:.1f}s)")
        if self.ok:
            lines.append("  RESULT: every table validated")
        else:
            failed = len(self.mismatched) + len(self.errored)
            lines.append(f"  RESULT: {failed} of {len(self.results)} table(s) "
                         f"need attention — do not sign off")
        return "\n".join(lines)


class ValidationSweep:
    """Run one validator across many tables and aggregate the outcome."""

    def __init__(
        self,
        validate_one: Callable[[str, str], object],
        level: str = "checksum",
        on_progress: Optional[Callable[[TableResult], None]] = None,
    ):
        """`validate_one(src, tgt)` returns anything with a ``passed`` flag;
        injecting it keeps this module free of connector and CLI concerns."""
        self.validate_one = validate_one
        self.level = level
        self.on_progress = on_progress

    def run(self, table_map: dict) -> SweepReport:
        report = SweepReport(level=self.level)
        started = time.monotonic()

        for src_table, tgt_table in table_map.items():
            t0 = time.monotonic()
            try:
                outcome = self.validate_one(src_table, tgt_table)
                passed = bool(getattr(outcome, "passed", False))
                result = TableResult(
                    src_table, tgt_table,
                    TableOutcome.PASSED if passed else TableOutcome.MISMATCH,
                    detail=("" if passed else _summarise(outcome)),
                    source_rows=getattr(outcome, "source_rows", None),
                    target_rows=getattr(outcome, "target_rows", None),
                    seconds=time.monotonic() - t0,
                )
            except Exception as exc:
                # Keep going. Stopping at the first failure means learning
                # about one problem per re-run, and a cutover window has no
                # room for that.
                logger.error(f"[sweep] {src_table}: {exc}")
                result = TableResult(src_table, tgt_table, TableOutcome.ERROR,
                                     detail=str(exc),
                                     seconds=time.monotonic() - t0)

            report.results.append(result)
            if self.on_progress:
                self.on_progress(result)

        report.seconds = time.monotonic() - started
        return report


def _summarise(outcome) -> str:
    """Pull a human reason out of whatever the validator returned."""
    for attr in ("reason", "detail", "message"):
        value = getattr(outcome, attr, None)
        if value:
            return str(value)
    summary = getattr(outcome, "summary", None)
    if callable(summary):
        try:
            text = str(summary()).strip()
            return text.splitlines()[0] if text else "validation reported a mismatch"
        except Exception:
            pass
    return "validation reported a mismatch"


def parse_table_map(spec: str) -> dict:
    """``SRC.A=tgt.a,SRC.B`` -> mapping. An unmapped name keeps its own."""
    mapping: dict = {}
    for pair in spec.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" in pair:
            src, tgt = pair.split("=", 1)
            mapping[src.strip()] = tgt.strip()
        else:
            mapping[pair] = pair
    return mapping
