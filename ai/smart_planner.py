"""
SmartPlanner — Intelligent migration planning engine.

Analyzes source schema to produce an optimal, dependency-aware
migration plan with auto-tuned worker counts and partition strategies.
No external AI API required — pure rule-based intelligence.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from loguru import logger


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class TablePlan:
    """Migration plan for a single table."""
    table_name:      str
    schema:          str
    estimated_rows:  int
    size_bytes:      int
    has_pk:          bool
    has_fk:          bool          # this table has outbound FKs
    is_fk_target:    bool          # other tables reference this table
    depends_on:      List[str]     # tables that must migrate before this
    recommended_workers:    int
    recommended_batch_size: int
    partition_strategy:     str    # "ora_hash" | "pk_range" | "offset" | "full"
    migration_order:        int    # lower = earlier
    size_category:          str    # "tiny" | "small" | "medium" | "large" | "huge"
    warnings:               List[str] = field(default_factory=list)

    @property
    def size_mb(self) -> float:
        return round(self.size_bytes / 1_048_576, 2)

    @property
    def size_gb(self) -> float:
        return round(self.size_bytes / 1_073_741_824, 3)


@dataclass
class MigrationPlan:
    """Complete migration plan for a schema."""
    source_db_type:   str
    target_db_type:   str
    source_schema:    str
    target_schema:    str
    tables:           List[TablePlan]
    total_rows:       int
    total_size_bytes: int
    total_workers:    int
    phases:           List[List[str]]   # groups of tables that can run in parallel
    pre_checks:       List[str]         # things to verify before starting
    post_steps:       List[str]         # things to do after migration (indexes, FKs)
    estimated_minutes: float
    risk_level:       str               # "LOW" | "MEDIUM" | "HIGH"
    warnings:         List[str]

    @property
    def total_size_gb(self) -> float:
        return round(self.total_size_bytes / 1_073_741_824, 2)

    def ordered_tables(self) -> List[TablePlan]:
        """Return tables sorted by migration_order."""
        return sorted(self.tables, key=lambda t: t.migration_order)


# ── Size thresholds ───────────────────────────────────────────────────────────

SIZE_TINY   = 1_000          # < 1K rows
SIZE_SMALL  = 100_000        # < 100K rows
SIZE_MEDIUM = 5_000_000      # < 5M rows
SIZE_LARGE  = 50_000_000     # < 50M rows
# SIZE_HUGE = 50M+ rows

# ── Worker / batch recommendations ───────────────────────────────────────────

WORKER_MAP = {
    "tiny":   1,
    "small":  2,
    "medium": 4,
    "large":  8,
    "huge":   16,
}

BATCH_MAP = {
    "tiny":   5_000,
    "small":  10_000,
    "medium": 50_000,
    "large":  100_000,
    "huge":   200_000,
}


# ── SmartPlanner ──────────────────────────────────────────────────────────────

class SmartPlanner:
    """
    Builds an optimal, dependency-aware migration plan.

    Algorithm:
    1. Collect metadata for all tables (rows, size, PKs, FKs)
    2. Build dependency graph from foreign key relationships
    3. Topological sort → determines safe migration order
    4. Assign parallel phases (tables with no shared deps can run together)
    5. Tune workers/batch per table based on size
    6. Identify pre-checks and post-migration steps
    """

    def __init__(self, source_connector, source_db_type: str,
                 target_db_type: str, source_schema: str, target_schema: str):
        self._src   = source_connector
        self._src_type = source_db_type
        self._tgt_type = target_db_type
        self._src_schema = source_schema
        self._tgt_schema = target_schema

    # ── Public ────────────────────────────────────────────────────────────────

    def build_plan(self, tables: Optional[List[str]] = None,
                   progress_cb=None) -> MigrationPlan:
        """
        Build the full migration plan.

        Args:
            tables:      Specific tables to include (None = all)
            progress_cb: Optional fn(step, message) for status updates
        """
        def _log(step, msg):
            if progress_cb:
                progress_cb(step, msg)

        _log("discover", "Discovering tables and metadata…")
        all_tables = self._discover_tables(tables)

        _log("analyze", f"Analyzing {len(all_tables)} tables…")
        fk_graph = self._build_fk_graph(all_tables)

        _log("plan", "Building dependency-aware execution plan…")
        ordered = self._topological_sort(all_tables, fk_graph)
        phases  = self._build_phases(ordered, fk_graph)

        _log("tune", "Auto-tuning performance parameters…")
        table_plans = self._create_table_plans(ordered, fk_graph)

        warnings   = self._collect_warnings(table_plans)
        pre_checks = self._build_pre_checks(table_plans)
        post_steps = self._build_post_steps(table_plans)

        total_rows  = sum(t.estimated_rows for t in table_plans)
        total_bytes = sum(t.size_bytes     for t in table_plans)
        total_workers = min(32, max(4, sum(t.recommended_workers for t in table_plans) // 2))

        est_minutes = self._estimate_duration(total_bytes, total_workers)
        risk_level  = self._assess_risk(table_plans, warnings)

        _log("done", f"Plan ready — {len(table_plans)} tables, "
                     f"{total_rows:,} rows, {total_bytes/1e9:.1f} GB")

        return MigrationPlan(
            source_db_type=self._src_type,
            target_db_type=self._tgt_type,
            source_schema=self._src_schema,
            target_schema=self._tgt_schema,
            tables=table_plans,
            total_rows=total_rows,
            total_size_bytes=total_bytes,
            total_workers=total_workers,
            phases=phases,
            pre_checks=pre_checks,
            post_steps=post_steps,
            estimated_minutes=est_minutes,
            risk_level=risk_level,
            warnings=warnings,
        )

    # ── Discovery ─────────────────────────────────────────────────────────────

    def _discover_tables(self, filter_tables: Optional[List[str]]) -> List[dict]:
        """Fetch table metadata from source DB.

        ``list_tables`` returns plain table NAMES (``list[str]``) per the
        connector contract — it carries no row counts, sizes or columns. We
        therefore introspect each table with ``get_full_table_meta`` (falling
        back to the lighter ``get_table_meta``) to populate the plan. The fetched
        meta is cached under ``"meta"`` so ``_build_fk_graph`` can reuse it
        instead of introspecting a second time.
        """
        try:
            listed = self._src.list_tables(self._src_schema)
        except Exception as e:
            logger.error(f"[SmartPlanner] list_tables('{self._src_schema}') failed: {e}")
            return []

        # Tolerant of both the real contract (names) and any wrapper objects.
        def _name_of(item) -> str:
            if isinstance(item, str):
                return item
            return (getattr(item, "table_name", None)
                    or getattr(item, "name", None)
                    or str(item))

        names = [_name_of(m) for m in listed]

        if not names:
            logger.warning(
                f"[SmartPlanner] No tables found for schema '{self._src_schema}'. "
                f"Check that the schema/owner name matches exactly."
            )

        if filter_tables:
            wanted = {t.upper() for t in filter_tables}
            names = [n for n in names if n.upper() in wanted]

        result = []
        for name in names:
            meta = self._fetch_table_meta(name)
            result.append({
                "name":     name,
                "rows":     (getattr(meta, "row_count",  0) or 0) if meta else 0,
                "bytes":    (getattr(meta, "size_bytes", 0) or 0) if meta else 0,
                "columns":  (getattr(meta, "columns",   []) or []) if meta else [],
                "meta":     meta,
            })
        return result

    def _fetch_table_meta(self, table: str):
        """Return full table metadata, falling back to the lighter variant.

        Returns None (and logs) if neither introspection method is available
        or both raise — the table still appears in the plan, just with zeroed
        size/column data.
        """
        last_err = None
        for method in ("get_full_table_meta", "get_table_meta"):
            fn = getattr(self._src, method, None)
            if fn is None:
                continue
            try:
                return fn(self._src_schema, table)
            except Exception as e:
                last_err = e
        if last_err is not None:
            logger.warning(
                f"[SmartPlanner] metadata fetch for "
                f"'{self._src_schema}.{table}' failed: {last_err}"
            )
        return None

    def _build_fk_graph(self, tables: List[dict]) -> Dict[str, Set[str]]:
        """
        Returns {table_name: {tables_it_depends_on}}.
        A table depends on another if it has a FK pointing to it.
        """
        graph: Dict[str, Set[str]] = {t["name"]: set() for t in tables}
        table_names = {t["name"].upper() for t in tables}

        for t in tables:
            # Reuse the meta fetched during discovery; only the full meta carries
            # foreign keys (the lighter get_table_meta does not).
            full_meta = t.get("meta")
            for fk in getattr(full_meta, "foreign_keys", []) or []:
                # ForeignKeyMeta exposes the referenced table as ``ref_table``.
                ref = getattr(fk, "ref_table", None) or getattr(fk, "referenced_table", None)
                if ref and ref.upper() in table_names and ref.upper() != t["name"].upper():
                    graph[t["name"]].add(ref)

        return graph

    # ── Topology ──────────────────────────────────────────────────────────────

    def _topological_sort(self, tables: List[dict],
                          fk_graph: Dict[str, Set[str]]) -> List[dict]:
        """
        Kahn's algorithm: tables with no unresolved dependencies go first.
        Tables without FKs are ordered by size (small first for quick wins).
        """
        name_to_meta = {t["name"]: t for t in tables}
        in_degree = {t["name"]: 0 for t in tables}
        dependents: Dict[str, List[str]] = {t["name"]: [] for t in tables}

        for tbl, deps in fk_graph.items():
            for dep in deps:
                if dep in in_degree:
                    in_degree[tbl] = in_degree.get(tbl, 0) + 1
                    dependents[dep].append(tbl)

        # Queue: tables with no dependencies, ordered small → large
        queue = sorted(
            [t for t in tables if in_degree[t["name"]] == 0],
            key=lambda t: t["rows"]
        )

        result = []
        while queue:
            node = queue.pop(0)
            result.append(node)
            for dep in dependents.get(node["name"], []):
                in_degree[dep] -= 1
                if in_degree[dep] == 0:
                    queue.append(name_to_meta[dep])
                    queue.sort(key=lambda t: t["rows"])

        # Any remaining (cycles) — append at end
        migrated = {t["name"] for t in result}
        for t in tables:
            if t["name"] not in migrated:
                result.append(t)

        return result

    def _build_phases(self, ordered_tables: List[dict],
                      fk_graph: Dict[str, Set[str]]) -> List[List[str]]:
        """
        Group tables into parallel phases.
        Tables in the same phase have no dependencies on each other.
        """
        phases: List[List[str]] = []
        assigned: Set[str] = set()

        for t in ordered_tables:
            name = t["name"]
            deps = fk_graph.get(name, set())
            # Find earliest phase where all deps are already assigned
            placed = False
            for i, phase in enumerate(phases):
                phase_set = set(phase)
                if not deps.intersection(phase_set):  # no conflicts in this phase
                    # Check no table in this phase depends on us
                    conflict = any(
                        name in fk_graph.get(p, set()) for p in phase
                    )
                    if not conflict:
                        phase.append(name)
                        placed = True
                        break
            if not placed:
                phases.append([name])
            assigned.add(name)

        return phases

    # ── Table plans ───────────────────────────────────────────────────────────

    def _create_table_plans(self, ordered: List[dict],
                             fk_graph: Dict[str, Set[str]]) -> List[TablePlan]:
        plans = []
        fk_targets: Set[str] = set()
        for deps in fk_graph.values():
            fk_targets.update(deps)

        for order_idx, t in enumerate(ordered):
            name  = t["name"]
            rows  = t["rows"]
            bytes_ = t["bytes"]
            cols  = t["columns"]

            size_cat = self._size_category(rows)
            workers  = WORKER_MAP[size_cat]
            batch    = BATCH_MAP[size_cat]
            # Prefer the full meta's primary_key name list (most reliable);
            # fall back to scanning per-column is_primary_key flags.
            pk_list  = getattr(t.get("meta"), "primary_key", None)
            has_pk   = bool(pk_list) if pk_list else self._has_pk(cols)
            strategy = self._partition_strategy(rows, cols, has_pk)
            has_fk   = bool(fk_graph.get(name))

            warns = []
            if rows > 10_000_000 and not has_pk:
                warns.append(f"{name}: Large table with no PK — will use OFFSET partitioning (slower)")
            if rows > 100_000_000:
                warns.append(f"{name}: Very large table ({rows:,} rows) — consider incremental migration")

            # Check for LOB/CLOB columns
            for col in cols:
                ctype = str(getattr(col, "data_type", "")).upper()
                if any(x in ctype for x in ("CLOB", "BLOB", "NCLOB", "TEXT", "BYTEA")):
                    warns.append(f"{name}: Contains LOB column '{getattr(col,'name','')}' — batch size auto-reduced")
                    batch = min(batch, 5_000)
                    break

            plans.append(TablePlan(
                table_name=name,
                schema=self._src_schema,
                estimated_rows=rows,
                size_bytes=bytes_,
                has_pk=has_pk,
                has_fk=has_fk,
                is_fk_target=(name in fk_targets),
                depends_on=list(fk_graph.get(name, [])),
                recommended_workers=workers,
                recommended_batch_size=batch,
                partition_strategy=strategy,
                migration_order=order_idx,
                size_category=size_cat,
                warnings=warns,
            ))

        return plans

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _size_category(self, rows: int) -> str:
        if rows < SIZE_TINY:   return "tiny"
        if rows < SIZE_SMALL:  return "small"
        if rows < SIZE_MEDIUM: return "medium"
        if rows < SIZE_LARGE:  return "large"
        return "huge"

    def _partition_strategy(self, rows: int, cols: list,
                            has_pk: Optional[bool] = None) -> str:
        if self._src_type == "oracle":
            return "ora_hash"
        if has_pk is None:
            has_pk = self._has_pk(cols)
        if rows < SIZE_SMALL:
            return "full"
        return "pk_range" if has_pk else "offset"

    def _has_pk(self, cols: list) -> bool:
        # ColumnMeta exposes the per-column flag as ``is_primary_key``.
        for col in cols:
            if getattr(col, "is_primary_key", False) or getattr(col, "primary_key", False):
                return True
        return False

    def _collect_warnings(self, plans: List[TablePlan]) -> List[str]:
        warnings = []
        for p in plans:
            warnings.extend(p.warnings)
        total_gb = sum(p.size_bytes for p in plans) / 1e9
        if total_gb > 100:
            warnings.insert(0, f"Large migration: {total_gb:.1f} GB — ensure network bandwidth ≥ 1 Gbps")
        lob_tables = [p.table_name for p in plans if any("LOB" in w or "lob" in w for w in p.warnings)]
        if lob_tables:
            warnings.append(f"LOB columns detected in: {', '.join(lob_tables[:5])}")
        return warnings

    def _build_pre_checks(self, plans: List[TablePlan]) -> List[str]:
        checks = [
            "Verify source database connectivity",
            "Verify target database connectivity",
            "Check target schema exists (auto-create if missing)",
            "Verify sufficient disk space on target (estimate: ×1.5 source size)",
            "Check user privileges on source (SELECT on all tables)",
            "Check user privileges on target (CREATE TABLE, INSERT, COPY)",
        ]
        has_fks = any(p.has_fk for p in plans)
        if has_fks:
            checks.append("Disable FK constraints on target during bulk load (auto-managed)")
        has_lobs = any(any("LOB" in w for w in p.warnings) for p in plans)
        if has_lobs:
            checks.append("LOB columns detected — ensure LOB read privileges on source")
        if self._src_type == "oracle":
            checks.append("Verify Oracle supplemental logging (required for CDC)")
        return checks

    def _build_post_steps(self, plans: List[TablePlan]) -> List[str]:
        steps = []
        has_fks = any(p.has_fk for p in plans)
        if has_fks:
            steps.append("Re-enable foreign key constraints on target")
        steps += [
            "Rebuild indexes on target (auto-created post-data for performance)",
            "Update table statistics on target (ANALYZE / UPDATE STATISTICS)",
            "Run post-migration validation (row count comparison)",
            "Generate migration summary report",
        ]
        if self._src_type == "oracle" and self._tgt_type == "postgres":
            steps.append("Deploy transpiled PL/SQL → PL/pgSQL code objects")
            steps.append("Migrate sequences with correct current values")
        return steps

    def _estimate_duration(self, total_bytes: int, workers: int) -> float:
        """Rough estimate: assume 100 MB/s per worker throughput on LAN."""
        if total_bytes == 0:
            return 0.0
        mb_per_sec = 80 * workers  # conservative: 80 MB/s per worker
        seconds = total_bytes / (mb_per_sec * 1_048_576)
        return round(seconds / 60, 1)

    def _assess_risk(self, plans: List[TablePlan], warnings: List[str]) -> str:
        score = 0
        total_gb = sum(p.size_bytes for p in plans) / 1e9
        if total_gb > 500:     score += 3
        elif total_gb > 100:   score += 2
        elif total_gb > 10:    score += 1

        no_pk = sum(1 for p in plans if not p.has_pk)
        if no_pk > 5:          score += 2
        elif no_pk > 0:        score += 1

        score += min(3, len(warnings) // 3)

        huge = sum(1 for p in plans if p.size_category == "huge")
        score += huge

        if score >= 6:   return "HIGH"
        elif score >= 3: return "MEDIUM"
        return "LOW"
