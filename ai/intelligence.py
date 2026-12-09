"""
IntelligenceEngine — Tiered AI intelligence for DBMigratePro.

Three levels of intelligence:
  BASIC  — Pattern-match issues + predefined fixes (current behavior)
  SMART  — Cross-reference issues, root cause analysis, prioritised fixes
  EXPERT — Internet-connected solution search + user approval workflow

No external AI model required at BASIC or SMART levels.
EXPERT level uses public API searches (StackOverflow, DB docs).
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, IntEnum
from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger

from .issue_registry import (
    AutoFixer, FixResult, IssueDetector, IssueType, MigrationIssue, Severity,
)


# ── Intelligence levels ──────────────────────────────────────────────────────

class IntelligenceLevel(IntEnum):
    """AI sophistication tier.  Higher = smarter + slower + optional internet."""
    BASIC  = 1   # Pattern-match + auto-fix (fully offline, fastest)
    SMART  = 2   # Root-cause analysis + prioritised fix chains (offline)
    EXPERT = 3   # Internet search + user-approval workflow (online)


# ── Data models ──────────────────────────────────────────────────────────────

@dataclass
class RootCauseChain:
    """A cluster of related issues that share a common root cause."""
    id: str
    primary_issue:   MigrationIssue
    related_issues:  List[MigrationIssue]
    root_cause:      str                # Human-readable explanation
    confidence:      float              # 0.0–1.0
    fix_sequence:    List[FixResult]     # Ordered fixes to apply
    category:        str = ""           # "schema", "network", "resource", "data"

    @property
    def total_issues(self) -> int:
        return 1 + len(self.related_issues)


@dataclass
class IntelligenceResult:
    """Output of IntelligenceEngine.analyze()."""
    level_used:             IntelligenceLevel
    issues:                 List[MigrationIssue]
    root_causes:            List[RootCauseChain]           # SMART+ only
    online_solutions:       list                           # EXPERT only (List[SolutionResult])
    recommended_fix_order:  List[Tuple[MigrationIssue, FixResult]]
    analysis_time_ms:       float = 0.0

    @property
    def has_critical(self) -> bool:
        return any(i.severity == Severity.CRITICAL for i in self.issues)

    @property
    def auto_fixable_count(self) -> int:
        return sum(1 for _, fr in self.recommended_fix_order if fr.success)

    def summary(self) -> str:
        lines = [
            f"Intelligence Level: {self.level_used.name}",
            f"Issues found: {len(self.issues)}",
            f"Root causes: {len(self.root_causes)}",
            f"Recommended fixes: {len(self.recommended_fix_order)}",
            f"Online solutions: {len(self.online_solutions)}",
        ]
        return "\n".join(lines)


# ── Correlation rules ────────────────────────────────────────────────────────
# Each rule is (trigger_types, related_types, scope, root_cause_template,
#               category, base_confidence).
# scope:  "table" means issues must be on the same table to correlate.
#         "global" means any occurrence anywhere.

_CORRELATION_RULES: List[Tuple] = [
    # Multiple NULL_CONSTRAINT on same table → schema mismatch
    (
        {IssueType.NULL_CONSTRAINT},
        {IssueType.NULL_CONSTRAINT},
        "table", 2,  # min_count to trigger
        "Schema mismatch — source allows NULLs that the target rejects. "
        "Consider running ALTER TABLE … ALTER COLUMN … DROP NOT NULL on the target.",
        "schema", 0.85,
    ),

    # CONNECTION_LOST followed by QUERY_TIMEOUT → network instability
    (
        {IssueType.CONNECTION_LOST},
        {IssueType.QUERY_TIMEOUT},
        "global", 1,
        "Network instability — connection drops are causing subsequent query timeouts. "
        "Check VPN/firewall rules and network latency between source and target.",
        "network", 0.90,
    ),

    # TYPE_MISMATCH + DATA_TRUNCATION on same column → type mapping incompatibility
    (
        {IssueType.TYPE_MISMATCH},
        {IssueType.DATA_TRUNCATION},
        "table", 1,
        "Type mapping incompatibility — data values do not fit the mapped target type. "
        "Review the column type mapping and consider using TEXT or a wider numeric.",
        "schema", 0.80,
    ),

    # Multiple FOREIGN_KEY_VIOLATION → wrong migration order
    (
        {IssueType.FOREIGN_KEY_VIOLATION},
        {IssueType.FOREIGN_KEY_VIOLATION},
        "global", 2,
        "Migration order does not respect FK dependencies. "
        "Parent tables must be migrated before child tables. "
        "Use SmartPlanner to rebuild the migration plan.",
        "schema", 0.92,
    ),

    # OUT_OF_MEMORY + BATCH_TOO_LARGE → resource constraint
    (
        {IssueType.OUT_OF_MEMORY},
        {IssueType.BATCH_TOO_LARGE},
        "global", 1,
        "Resource constraint — the system is running out of memory due to large batches. "
        "Reduce batch_size and worker count.",
        "resource", 0.95,
    ),

    # TOO_MANY_CONNECTIONS + CONNECTION_LOST → pool exhaustion
    (
        {IssueType.TOO_MANY_CONNECTIONS},
        {IssueType.CONNECTION_LOST},
        "global", 1,
        "Connection pool exhaustion — too many workers are saturating DB connections. "
        "Reduce worker count or increase max_connections on the target database.",
        "resource", 0.88,
    ),

    # Multiple DUPLICATE_KEY on same table → missing UPSERT or stale data
    (
        {IssueType.DUPLICATE_KEY},
        {IssueType.DUPLICATE_KEY},
        "table", 2,
        "Duplicate key violations suggest a partial prior migration or stale target data. "
        "Truncate the target table or enable ON CONFLICT DO NOTHING mode.",
        "data", 0.82,
    ),

    # ENCODING_ERROR + DATA_TRUNCATION → encoding + length combined
    (
        {IssueType.ENCODING_ERROR},
        {IssueType.DATA_TRUNCATION},
        "table", 1,
        "Multi-byte encoding inflation — UTF-8 conversion is increasing byte length, "
        "causing truncation. Increase target column lengths by 3x for NVARCHAR data.",
        "data", 0.78,
    ),

    # INSUFFICIENT_PRIVILEGES multiple → missing GRANT batch
    (
        {IssueType.INSUFFICIENT_PRIVILEGES},
        {IssueType.INSUFFICIENT_PRIVILEGES},
        "global", 2,
        "Missing privileges on multiple objects. Run a bulk GRANT on the target schema. "
        "Example: GRANT ALL ON ALL TABLES IN SCHEMA <schema> TO <user>;",
        "schema", 0.95,
    ),

    # OBJECT_LOCKED repeatedly → contention
    (
        {IssueType.OBJECT_LOCKED},
        {IssueType.OBJECT_LOCKED},
        "global", 2,
        "Repeated deadlocks suggest concurrent access contention. "
        "Consider migrating during a maintenance window or using row-level locking hints.",
        "resource", 0.75,
    ),
]


# ── Impact scoring ───────────────────────────────────────────────────────────

_SEVERITY_WEIGHT: Dict[Severity, int] = {
    Severity.CRITICAL: 100,
    Severity.HIGH:      50,
    Severity.MEDIUM:    20,
    Severity.LOW:        5,
}


def _impact_score(issue: MigrationIssue) -> int:
    """Higher = more urgent to fix first."""
    return _SEVERITY_WEIGHT.get(issue.severity, 10)


# ── Engine ───────────────────────────────────────────────────────────────────

class IntelligenceEngine:
    """Wraps IssueDetector + AutoFixer with tiered intelligence.

    Parameters
    ----------
    level : IntelligenceLevel
        Controls how deeply issues are analysed.
    solution_finder : optional
        Instance of SolutionFinder (lazy-imported at EXPERT level).
    """

    def __init__(
        self,
        level: IntelligenceLevel = IntelligenceLevel.BASIC,
        solution_finder=None,
    ):
        self.level = level
        self._detector = IssueDetector()
        self._fixer    = AutoFixer()
        self._solution_finder = solution_finder

    # ── Public API ───────────────────────────────────────────────────────

    def detect(self, error: Exception, table: str = None,
               column: str = None) -> MigrationIssue:
        """Delegate to IssueDetector — works at every level."""
        return self._detector.detect(error, table, column)

    def analyze(
        self,
        issues: List[MigrationIssue],
        config: Dict[str, Any],
        source_db: str = "",
        target_db: str = "",
    ) -> IntelligenceResult:
        """Analyse a batch of issues at the configured intelligence level.

        Returns an IntelligenceResult with root causes (SMART+),
        online solutions (EXPERT), and a prioritised fix sequence.
        """
        import time
        t0 = time.perf_counter()

        root_causes: List[RootCauseChain] = []
        online_solutions: list = []

        # SMART+: root cause correlation
        if self.level >= IntelligenceLevel.SMART and len(issues) >= 2:
            root_causes = self._correlate(issues)

        # EXPERT: online solution search for unresolved issues
        if self.level >= IntelligenceLevel.EXPERT and self._solution_finder:
            online_solutions = self._search_solutions(issues, source_db, target_db)

        # Build prioritised fix order
        fix_order = self._prioritise_fixes(issues, config, root_causes)

        elapsed_ms = (time.perf_counter() - t0) * 1000
        return IntelligenceResult(
            level_used=self.level,
            issues=issues,
            root_causes=root_causes,
            online_solutions=online_solutions,
            recommended_fix_order=fix_order,
            analysis_time_ms=round(elapsed_ms, 2),
        )

    def fix(self, issue: MigrationIssue, config: Dict[str, Any]) -> FixResult:
        """Delegate to AutoFixer — works at every level."""
        return self._fixer.fix(issue, config)

    # ── SMART: correlation ───────────────────────────────────────────────

    def _correlate(self, issues: List[MigrationIssue]) -> List[RootCauseChain]:
        """Group issues by root cause using correlation rules."""
        chains: List[RootCauseChain] = []
        used_ids: set = set()

        for rule in _CORRELATION_RULES:
            (trigger_types, related_types, scope, min_count,
             cause_template, category, base_confidence) = rule

            # Find trigger issues
            triggers = [
                i for i in issues
                if i.issue_type in trigger_types and id(i) not in used_ids
            ]
            if not triggers:
                continue

            if scope == "table":
                # Group by table
                by_table: Dict[str, List[MigrationIssue]] = defaultdict(list)
                for i in issues:
                    if i.issue_type in (trigger_types | related_types):
                        key = i.table or "__global__"
                        by_table[key].append(i)

                for table, group in by_table.items():
                    if len(group) >= min_count:
                        primary = group[0]
                        related = group[1:]
                        # Mark as used
                        for g in group:
                            used_ids.add(id(g))

                        chain_id = hashlib.md5(
                            f"{category}:{table}:{primary.issue_type.name}".encode()
                        ).hexdigest()[:8]

                        chains.append(RootCauseChain(
                            id=chain_id,
                            primary_issue=primary,
                            related_issues=related,
                            root_cause=cause_template,
                            confidence=base_confidence,
                            fix_sequence=[],
                            category=category,
                        ))
            else:
                # Global scope — any matching issues
                matching = [
                    i for i in issues
                    if i.issue_type in (trigger_types | related_types)
                    and id(i) not in used_ids
                ]
                if len(matching) >= min_count:
                    primary = matching[0]
                    related = matching[1:]
                    for m in matching:
                        used_ids.add(id(m))

                    chain_id = hashlib.md5(
                        f"{category}:global:{primary.issue_type.name}".encode()
                    ).hexdigest()[:8]

                    chains.append(RootCauseChain(
                        id=chain_id,
                        primary_issue=primary,
                        related_issues=related,
                        root_cause=cause_template,
                        confidence=base_confidence,
                        fix_sequence=[],
                        category=category,
                    ))

        # Sort by confidence descending
        chains.sort(key=lambda c: -c.confidence)
        logger.info(
            f"[Intelligence] SMART analysis: {len(chains)} root cause(s) from "
            f"{len(issues)} issue(s)"
        )
        return chains

    # ── EXPERT: online solutions ─────────────────────────────────────────

    def _search_solutions(self, issues, source_db, target_db) -> list:
        """Search online for solutions to unfixed issues."""
        if not self._solution_finder:
            return []

        unfixed = [i for i in issues if not i.fixed]
        if not unfixed:
            return []

        # Search for the most critical unfixed issues (max 3)
        sorted_issues = sorted(unfixed, key=_impact_score, reverse=True)
        all_results = []
        for issue in sorted_issues[:3]:
            try:
                results = self._solution_finder.search(
                    issue, source_db=source_db, target_db=target_db
                )
                all_results.extend(results)
            except Exception as exc:
                logger.warning(f"[Intelligence] Solution search failed: {exc}")

        # Deduplicate by URL
        seen_urls: set = set()
        unique = []
        for r in all_results:
            if r.source_url not in seen_urls:
                seen_urls.add(r.source_url)
                unique.append(r)

        logger.info(
            f"[Intelligence] EXPERT search: {len(unique)} solution(s) for "
            f"{len(unfixed)} unfixed issue(s)"
        )
        return unique

    # ── Fix prioritisation ───────────────────────────────────────────────

    def _prioritise_fixes(
        self,
        issues: List[MigrationIssue],
        config: Dict[str, Any],
        root_causes: List[RootCauseChain],
    ) -> List[Tuple[MigrationIssue, FixResult]]:
        """Sort issues by impact and compute fix for each."""
        # At SMART+, use root-cause order (fix the root cause first)
        ordered_issues: List[MigrationIssue]
        if root_causes:
            seen = set()
            ordered_issues = []
            for chain in root_causes:
                for i in [chain.primary_issue] + chain.related_issues:
                    if id(i) not in seen:
                        seen.add(id(i))
                        ordered_issues.append(i)
            # Append remaining issues not in any chain
            for i in issues:
                if id(i) not in seen:
                    ordered_issues.append(i)
        else:
            ordered_issues = sorted(issues, key=_impact_score, reverse=True)

        result = []
        for issue in ordered_issues:
            fix = self._fixer.fix(issue, config)
            result.append((issue, fix))
            # Apply successful config changes so subsequent fixes see the updated config
            if fix.success:
                config.update(fix.config_changes)

        return result
