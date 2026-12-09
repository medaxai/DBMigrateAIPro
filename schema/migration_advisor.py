"""
MigrationAdvisor — the "honest 5%" report.

Takes a bag of Oracle DDL / PL/SQL strings, dispatches each to the right
converter, and produces a single MigrationReport that splits the input into:

  • auto_converted  — items the engine could translate mechanically
  • gaps            — items that need human attention, each with:
                          .construct (what it was)
                          .reason    (why it didn't auto-translate)
                          .suggestion (concrete workaround)

This is the engine-side surface for the "95% / 5%" claim. UI / pitch deck /
whitepaper read off the same data structure.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional

from schema.synonym_converter import MaterializedViewConverter
from schema.partition_converter import PartitionConverter, PartitionResult
from schema.index_converter   import IndexConverter, IndexResult
from schema.transpiler        import PLSQLTranspiler, TranspileResult


# ── Result types ──────────────────────────────────────────────────────────────

@dataclass
class ConvertedItem:
    construct: str       # 'mv' | 'partition' | 'index' | 'plsql'
    name:      str
    pg_sql:    str
    warnings:  List[str] = field(default_factory=list)


@dataclass
class MigrationGap:
    construct:  str       # 'mv' | 'partition' | 'index' | 'plsql' | 'unknown'
    name:       str
    reason:     str
    suggestion: str
    original:   str = ""


@dataclass
class MigrationReport:
    auto_converted: List[ConvertedItem] = field(default_factory=list)
    gaps:           List[MigrationGap]  = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.auto_converted) + len(self.gaps)

    @property
    def auto_pct(self) -> float:
        if self.total == 0:
            return 0.0
        return round(100.0 * len(self.auto_converted) / self.total, 1)

    def summary(self) -> str:
        return (
            f"Auto-converted: {len(self.auto_converted)} / {self.total} "
            f"({self.auto_pct}%) — {len(self.gaps)} gap(s) require review."
        )


# ── Advisor ──────────────────────────────────────────────────────────────────

class MigrationAdvisor:
    """
    Drive multiple converters and roll the results into one report.

    Usage::

        advisor = MigrationAdvisor()
        report  = advisor.report(
            mvs=[("mv_x", "SELECT 1", "FAST", True)],
            partitions=[oracle_ddl_text, …],
            indexes=[oracle_index_text, …],
            plsql=[oracle_plsql_text, …],
        )
        print(report.summary())
        for gap in report.gaps:
            print(f"  - {gap.construct}/{gap.name}: {gap.reason}")
            print(f"    → {gap.suggestion}")
    """

    def __init__(self) -> None:
        self.mv_conv        = MaterializedViewConverter()
        self.partition_conv = PartitionConverter()
        self.index_conv     = IndexConverter()
        self.plsql_conv     = PLSQLTranspiler()

    # ── Public API ────────────────────────────────────────────────────────────

    def report(
        self,
        mvs:        Optional[List[tuple]] = None,
        partitions: Optional[List[str]]    = None,
        indexes:    Optional[List[str]]    = None,
        plsql:      Optional[List[str]]    = None,
    ) -> MigrationReport:
        rep = MigrationReport()

        for mv in (mvs or []):
            self._handle_mv(mv, rep)

        for ddl in (partitions or []):
            self._handle_partition(ddl, rep)

        for ddl in (indexes or []):
            self._handle_index(ddl, rep)

        for src in (plsql or []):
            self._handle_plsql(src, rep)

        return rep

    # ── Materialized views ────────────────────────────────────────────────────

    def _handle_mv(self, mv: tuple, rep: MigrationReport) -> None:
        # mv = (name, query, refresh_type, on_commit)
        name, query, refresh, on_commit = (mv + (False,))[:4]
        pg_sql = self.mv_conv.convert(name, query, refresh, on_commit)

        if refresh.upper() == "FAST":
            rep.gaps.append(MigrationGap(
                construct="mv", name=name,
                reason="FAST refresh requires Oracle MV log; PG has no equivalent.",
                suggestion=(
                    "Use a trigger on the base table to refresh the MV "
                    "incrementally, or schedule "
                    "REFRESH MATERIALIZED VIEW CONCURRENTLY via pg_cron."
                ),
                original=str(mv),
            ))
            return

        if on_commit:
            rep.gaps.append(MigrationGap(
                construct="mv", name=name,
                reason="ON COMMIT refresh has no PG equivalent.",
                suggestion=(
                    "Replace ON COMMIT with an AFTER INSERT/UPDATE/DELETE trigger "
                    "on the base table that calls REFRESH MATERIALIZED VIEW."
                ),
                original=str(mv),
            ))
            return

        rep.auto_converted.append(ConvertedItem(
            construct="mv", name=name, pg_sql=pg_sql,
        ))

    # ── Partitions ────────────────────────────────────────────────────────────

    def _handle_partition(self, ddl: str, rep: MigrationReport) -> None:
        result = self.partition_conv.convert(ddl)
        if result.auto_translated:
            rep.auto_converted.append(ConvertedItem(
                construct="partition", name=result.table,
                pg_sql=result.pg_sql, warnings=result.warnings,
            ))
            return

        # Build a single suggestion line
        suggestion = (
            "; ".join(result.suggestions)
            if result.suggestions else
            "Manual review: replicate this Oracle partitioning pattern in PG."
        )
        reason = (
            "; ".join(result.warnings)
            if result.warnings else
            f"{result.strategy} partitioning is not auto-translatable."
        )
        rep.gaps.append(MigrationGap(
            construct="partition", name=result.table,
            reason=reason, suggestion=suggestion, original=ddl,
        ))

    # ── Indexes ──────────────────────────────────────────────────────────────

    def _handle_index(self, ddl: str, rep: MigrationReport) -> None:
        result = self.index_conv.convert(ddl)
        if result.auto_translated:
            rep.auto_converted.append(ConvertedItem(
                construct="index", name=result.name,
                pg_sql=result.pg_sql, warnings=result.warnings,
            ))
            return
        suggestion = (
            "; ".join(result.suggestions)
            if result.suggestions else
            "Manual review: choose the closest PG index strategy."
        )
        reason = (
            "; ".join(result.warnings)
            if result.warnings else
            f"{result.index_kind} index is not auto-translatable."
        )
        rep.gaps.append(MigrationGap(
            construct="index", name=result.name,
            reason=reason, suggestion=suggestion, original=ddl,
        ))

    # ── PL/SQL ───────────────────────────────────────────────────────────────

    # Patterns that signal a hard-to-translate construct → produce a gap entry.
    # We always *also* emit the converted code so the user can iterate; the
    # gap is in addition to that, to make the issue visible.
    _PLSQL_BLOCKERS = (
        (
            re.compile(r"\bAUTONOMOUS_TRANSACTION\b", re.IGNORECASE),
            "Autonomous transaction has no PG equivalent.",
            "Use dblink with a separate connection, or restructure the calling "
            "code so the inner work happens in its own transaction explicitly.",
        ),
        (
            re.compile(r"\bPIPELINED\b", re.IGNORECASE),
            "Pipelined function has no PG equivalent.",
            "Rewrite as a SETOF function returning a record type, with "
            "RETURN NEXT instead of PIPE ROW().",
        ),
        (
            re.compile(r"\bMODEL\b\s+(?:DIMENSION|RETURN|PARTITION)", re.IGNORECASE),
            "MODEL clause has no PG equivalent.",
            "Re-express the analytical logic with window functions and a "
            "recursive CTE.",
        ),
        (
            re.compile(r"\bCONNECT\s+BY\b", re.IGNORECASE),
            "Hierarchical CONNECT BY syntax has no direct PG equivalent.",
            "Convert to a recursive CTE: WITH RECURSIVE cte AS (... UNION ALL ...).",
        ),
        (
            re.compile(r"\bBULK\s+COLLECT\b", re.IGNORECASE),
            "BULK COLLECT INTO has no direct PG equivalent.",
            "Replace with SELECT array_agg(col) INTO arr FROM ...; then iterate "
            "over arr with FOREACH ... IN ARRAY.",
        ),
    )

    def _handle_plsql(self, src: str, rep: MigrationReport) -> None:
        result: TranspileResult = self.plsql_conv.transpile(src)
        name = result.object_name or "anonymous"

        # Always record the converted code (even if a gap is filed alongside)
        rep.auto_converted.append(ConvertedItem(
            construct="plsql", name=name,
            pg_sql=result.converted, warnings=list(result.warnings),
        ))

        # Then file gaps for any blocker patterns we found in the original.
        for pattern, reason, suggestion in self._PLSQL_BLOCKERS:
            if pattern.search(src):
                # Demote: the auto_converted entry we just added is unsafe;
                # remove it so the report doesn't double-count, and record a gap.
                if rep.auto_converted and rep.auto_converted[-1].name == name:
                    rep.auto_converted.pop()
                rep.gaps.append(MigrationGap(
                    construct="plsql", name=name,
                    reason=reason, suggestion=suggestion, original=src,
                ))
                return  # one gap per object is enough
