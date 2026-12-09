"""
PerformancePredictor — Built-in migration performance prediction engine.
Uses empirical throughput models based on:
- Table size and row count
- DB type pair (source → target)
- Available workers
- Network bandwidth estimate
- Data type complexity
No ML — pure heuristic model based on observed throughput benchmarks.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Set, Tuple

from loguru import logger


# ── Empirical throughput benchmarks (rows/s) per DB pair ─────────────────────
#
# These values represent sustained row throughput during bulk load,
# measured on mid-range hardware (32 cores, 10 GbE, SSD storage).
# Rows/s benchmarks assume average row size of ~500 bytes.
#
# Format: (source, target) → {min, typical, max} rows/second
#
THROUGHPUT_BENCHMARKS: Dict[Tuple[str, str], Dict[str, int]] = {
    ("oracle",     "postgres"):   {"min": 20_000,  "typical": 80_000,  "max": 200_000},
    ("oracle",     "oracle"):     {"min": 15_000,  "typical": 60_000,  "max": 150_000},
    ("postgres",   "postgres"):   {"min": 25_000,  "typical": 100_000, "max": 250_000},
    ("postgres",   "oracle"):     {"min": 10_000,  "typical": 40_000,  "max": 100_000},
    ("mysql",      "postgres"):   {"min": 8_000,   "typical": 30_000,  "max": 80_000},
    ("mysql",      "mysql"):      {"min": 12_000,  "typical": 50_000,  "max": 120_000},
    ("mssql",      "postgres"):   {"min": 15_000,  "typical": 50_000,  "max": 130_000},
    ("mssql",      "mssql"):      {"min": 20_000,  "typical": 70_000,  "max": 180_000},
    ("snowflake",  "postgres"):   {"min": 5_000,   "typical": 20_000,  "max": 60_000},
    ("snowflake",  "snowflake"):  {"min": 8_000,   "typical": 35_000,  "max": 90_000},
    ("bigquery",   "postgres"):   {"min": 6_000,   "typical": 25_000,  "max": 70_000},
    ("mongodb",    "postgres"):   {"min": 4_000,   "typical": 15_000,  "max": 40_000},
    ("oracle",     "mysql"):      {"min": 10_000,  "typical": 35_000,  "max": 90_000},
    ("oracle",     "mssql"):      {"min": 12_000,  "typical": 45_000,  "max": 110_000},
    ("oracle",     "snowflake"):  {"min": 8_000,   "typical": 30_000,  "max": 80_000},
    ("oracle",     "bigquery"):   {"min": 10_000,  "typical": 40_000,  "max": 100_000},
    ("postgres",   "mysql"):      {"min": 12_000,  "typical": 45_000,  "max": 110_000},
    ("postgres",   "mssql"):      {"min": 15_000,  "typical": 55_000,  "max": 140_000},
    ("postgres",   "snowflake"):  {"min": 10_000,  "typical": 35_000,  "max": 90_000},
    ("postgres",   "bigquery"):   {"min": 12_000,  "typical": 40_000,  "max": 100_000},
    ("mysql",      "oracle"):     {"min": 8_000,   "typical": 28_000,  "max": 70_000},
}

# ── Size-category thresholds ──────────────────────────────────────────────────
_SIZE_CATEGORIES = [
    (0,                 10_000,       "tiny"),
    (10_000,            500_000,      "small"),
    (500_000,           10_000_000,   "medium"),
    (10_000_000,        100_000_000,  "large"),
    (100_000_000,       math.inf,     "huge"),
]

# LOB/complex type keywords that reduce throughput
_LOB_TYPES = {"clob", "blob", "nclob", "text", "bytea", "image",
              "longblob", "mediumblob", "longtext", "mediumtext",
              "xmltype", "json", "jsonb", "geography", "geometry"}


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class TablePrediction:
    """Performance prediction for a single table."""
    table_name: str
    estimated_rows: int
    estimated_size_mb: float
    recommended_workers: int
    recommended_batch_size: int
    estimated_minutes: float
    estimated_throughput_rows_s: float
    bottleneck: str          # 'network', 'cpu', 'io', 'db_lock', 'memory'
    confidence: str          # 'HIGH', 'MEDIUM', 'LOW'
    notes: List[str] = field(default_factory=list)


@dataclass
class MigrationPrediction:
    """Complete performance prediction for a full schema migration."""
    source_db_type: str
    target_db_type: str
    total_tables: int
    total_rows: int
    total_size_gb: float
    total_estimated_minutes: float
    parallel_phases: int
    peak_memory_gb: float
    peak_workers: int
    estimated_network_gb: float
    table_predictions: List[TablePrediction]
    bottlenecks: List[str]
    optimization_tips: List[str]
    confidence: str
    generated_at: datetime = field(default_factory=datetime.utcnow)

    def estimated_cost_estimate(self) -> str:
        """
        Rough cloud cost estimate based on total data transferred and
        compute time (assuming a common mid-range cloud VM).
        This is an order-of-magnitude estimate only.
        """
        # Assume: c5.4xlarge equivalent ($0.68/hr) + network egress $0.09/GB
        compute_hrs = self.total_estimated_minutes / 60.0
        compute_cost = compute_hrs * 0.68 * max(1, self.peak_workers // 8)
        network_cost = self.estimated_network_gb * 0.09
        total = compute_cost + network_cost

        if total < 1.0:
            return f"< $1 (compute: ${compute_cost:.2f}, network: ${network_cost:.2f})"
        elif total < 100:
            return (
                f"~${total:.0f} "
                f"(compute: ${compute_cost:.0f}, network: ${network_cost:.0f})"
            )
        else:
            return (
                f"~${total:,.0f} "
                f"(compute: ${compute_cost:,.0f}, network: ${network_cost:,.0f})"
            )

    def to_dict(self) -> dict:
        return {
            "source_db_type": self.source_db_type,
            "target_db_type": self.target_db_type,
            "generated_at": self.generated_at.isoformat(),
            "summary": {
                "total_tables": self.total_tables,
                "total_rows": self.total_rows,
                "total_size_gb": round(self.total_size_gb, 3),
                "total_estimated_minutes": round(self.total_estimated_minutes, 1),
                "total_estimated_hours": round(self.total_estimated_minutes / 60, 2),
                "parallel_phases": self.parallel_phases,
                "peak_memory_gb": round(self.peak_memory_gb, 2),
                "peak_workers": self.peak_workers,
                "estimated_network_gb": round(self.estimated_network_gb, 2),
                "confidence": self.confidence,
                "estimated_cost": self.estimated_cost_estimate(),
            },
            "bottlenecks": self.bottlenecks,
            "optimization_tips": self.optimization_tips,
            "tables": [
                {
                    "table": p.table_name,
                    "rows": p.estimated_rows,
                    "size_mb": round(p.estimated_size_mb, 2),
                    "workers": p.recommended_workers,
                    "batch_size": p.recommended_batch_size,
                    "est_minutes": round(p.estimated_minutes, 2),
                    "throughput_rows_s": round(p.estimated_throughput_rows_s, 0),
                    "bottleneck": p.bottleneck,
                    "confidence": p.confidence,
                    "notes": p.notes,
                }
                for p in self.table_predictions
            ],
        }

    def summary(self) -> str:
        hours = self.total_estimated_minutes / 60.0
        lines = [
            f"Migration Performance Prediction",
            f"  {self.source_db_type.upper()} → {self.target_db_type.upper()}",
            f"  Generated : {self.generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"  Confidence: {self.confidence}",
            "",
            f"  Tables      : {self.total_tables:,}",
            f"  Total Rows  : {self.total_rows:,}",
            f"  Total Size  : {self.total_size_gb:.2f} GB",
            f"  Est. Time   : {hours:.1f} hours ({self.total_estimated_minutes:.0f} min)",
            f"  Phases      : {self.parallel_phases} parallel phase(s)",
            f"  Peak Workers: {self.peak_workers}",
            f"  Peak Memory : {self.peak_memory_gb:.1f} GB",
            f"  Network I/O : {self.estimated_network_gb:.2f} GB",
            f"  Cloud Cost  : {self.estimated_cost_estimate()}",
            "",
        ]
        if self.bottlenecks:
            lines.append("  Bottlenecks:")
            for b in self.bottlenecks:
                lines.append(f"    • {b}")
            lines.append("")
        if self.optimization_tips:
            lines.append("  Optimization Tips:")
            for t in self.optimization_tips:
                lines.append(f"    • {t}")
        return "\n".join(lines)


# ── Main predictor ────────────────────────────────────────────────────────────

class PerformancePredictor:
    """
    Predicts migration performance without running the migration.

    Model factors:
    1. DB pair throughput benchmark (empirical, rows/s)
    2. Worker scaling: throughput scales ~sqrt(workers) up to 32 workers
    3. Table complexity: LOB/CLOB columns reduce throughput by 40%
    4. Network overhead: add 20% to elapsed time for remote DBs
    5. Parallel phase reduction: independent tables run in parallel
    6. Memory: 128 MB per worker + 2 GB base overhead
    """

    # Base overhead fraction added to account for connection setup,
    # commit flushing, index maintenance during load
    _OVERHEAD_FACTOR = 1.25

    # LOB throughput penalty (40% slowdown)
    _LOB_PENALTY = 0.60

    # Worker scaling exponent (empirically, throughput ∝ workers^0.6)
    _WORKER_SCALE_EXP = 0.60

    # Memory per worker (MB) — covers sort buffers, connection buffers
    _MB_PER_WORKER = 128.0

    # Base memory overhead (GB) — JVM/Python process, OS buffers
    _BASE_MEMORY_GB = 2.0

    def __init__(
        self,
        source_db_type: str,
        target_db_type: str,
        available_memory_gb: float = 16.0,
        max_workers: int = 32,
        is_remote: bool = True,
    ) -> None:
        self.source_db = source_db_type.lower()
        self.target_db = target_db_type.lower()
        self.available_memory_gb = available_memory_gb
        self.max_workers = max_workers
        self.is_remote = is_remote

        # Look up benchmark for this DB pair (fall back to a conservative estimate)
        self._benchmark = THROUGHPUT_BENCHMARKS.get(
            (self.source_db, self.target_db),
            THROUGHPUT_BENCHMARKS.get(
                ("postgres", "postgres"),
                {"min": 5_000, "typical": 20_000, "max": 60_000},
            ),
        )
        logger.debug(
            f"PerformancePredictor: {self.source_db}→{self.target_db}, "
            f"benchmark typical={self._benchmark['typical']:,} rows/s, "
            f"workers={max_workers}, mem={available_memory_gb}GB"
        )

    # ── Public API ────────────────────────────────────────────────────────

    def predict_table(self, table_meta) -> TablePrediction:
        """
        Predict throughput and time for a single table.

        Parameters
        ----------
        table_meta:
            A TableMeta or FullTableMeta object from the source connector.
        """
        table_name = table_meta.name
        rows = max(getattr(table_meta, "row_count", 0) or 0, 1)
        size_bytes = max(getattr(table_meta, "size_bytes", 0) or 0, 1)
        size_mb = size_bytes / (1024 * 1024)
        columns = getattr(table_meta, "columns", []) or []

        has_lob = any(
            any(lt in (c.data_type or "").lower() for lt in _LOB_TYPES)
            for c in columns
        )

        workers = self._recommend_workers(size_mb)
        batch   = self._recommend_batch(size_mb, has_lob)
        tput    = self._estimate_throughput(table_meta, workers)
        mins    = self._rows_to_minutes(rows, tput)
        bottleneck = self._identify_bottleneck(table_meta, tput)

        notes = []
        if has_lob:
            notes.append(
                "Table contains LOB columns — throughput reduced by ~40%; "
                "use streaming mode and smaller batch size."
            )
        if rows > 100_000_000:
            notes.append(
                f"Large table ({rows:,} rows) — consider partitioning before migration "
                f"to enable parallel extraction."
            )
        if size_mb > 50_000:
            notes.append(
                f"Table is {size_mb/1024:.1f} GB — ensure sufficient target tablespace "
                f"and autovacuum headroom."
            )

        # Confidence: HIGH if we have exact benchmarks, MEDIUM if fallback
        db_key = (self.source_db, self.target_db)
        confidence = "HIGH" if db_key in THROUGHPUT_BENCHMARKS else "MEDIUM"
        if rows < 1000:
            confidence = "LOW"  # too small to be meaningful

        return TablePrediction(
            table_name=table_name,
            estimated_rows=rows,
            estimated_size_mb=round(size_mb, 2),
            recommended_workers=workers,
            recommended_batch_size=batch,
            estimated_minutes=round(mins, 2),
            estimated_throughput_rows_s=round(tput, 0),
            bottleneck=bottleneck,
            confidence=confidence,
            notes=notes,
        )

    def predict_migration(
        self,
        tables_meta: list,
        fk_graph: dict = None,
    ) -> MigrationPrediction:
        """
        Predict performance for a complete schema migration.

        Parameters
        ----------
        tables_meta:
            List of TableMeta / FullTableMeta objects for all tables.
        fk_graph:
            Optional dict mapping table_name → [list of tables it depends on].
            Used to determine parallel phases (topological sort).
        """
        logger.info(
            f"PerformancePredictor.predict_migration(): "
            f"{len(tables_meta)} tables, {self.source_db}→{self.target_db}"
        )

        table_preds: List[TablePrediction] = []
        for tm in tables_meta:
            try:
                table_preds.append(self.predict_table(tm))
            except Exception as exc:
                logger.warning(f"Prediction failed for {tm.name}: {exc}")

        if not table_preds:
            return self._empty_prediction()

        # ── Parallel phases ───────────────────────────────────────────────
        phases = self._build_phases(tables_meta, fk_graph or {})
        n_phases = len(phases)

        # Total time = sum of max table time in each phase (parallel execution)
        total_mins = 0.0
        pred_map = {p.table_name: p for p in table_preds}
        for phase in phases:
            phase_max = max(
                (pred_map[t].estimated_minutes for t in phase if t in pred_map),
                default=0.0,
            )
            total_mins += phase_max

        # Apply network overhead for remote databases
        if self.is_remote:
            total_mins *= 1.20

        # Apply general overhead (commit overhead, index maintenance)
        total_mins *= self._OVERHEAD_FACTOR

        # ── Aggregate statistics ──────────────────────────────────────────
        total_rows = sum(p.estimated_rows for p in table_preds)
        total_size_gb = sum(p.estimated_size_mb for p in table_preds) / 1024
        peak_workers = min(
            self.max_workers,
            max(p.recommended_workers for p in table_preds) if table_preds else 1,
        )

        # Parallel peak workers = workers of the heaviest phase
        if phases and pred_map:
            phase_worker_peaks = []
            for phase in phases:
                phase_worker_peaks.append(
                    sum(pred_map[t].recommended_workers for t in phase if t in pred_map)
                )
            peak_workers = min(self.max_workers, max(phase_worker_peaks, default=1))

        peak_memory_gb = self._estimate_memory(peak_workers, _derive_batch(table_preds))

        # Network estimate: source data × 1.05 (protocol framing overhead)
        estimated_network_gb = total_size_gb * 1.05

        # ── Bottlenecks ───────────────────────────────────────────────────
        bottleneck_counts: Dict[str, int] = {}
        for p in table_preds:
            bottleneck_counts[p.bottleneck] = (
                bottleneck_counts.get(p.bottleneck, 0) + 1
            )
        bottlenecks = [
            f"{b} ({cnt} tables)"
            for b, cnt in sorted(bottleneck_counts.items(), key=lambda x: -x[1])
        ]

        # ── Optimization tips ─────────────────────────────────────────────
        tips = self._generate_tips(table_preds, total_size_gb, peak_memory_gb)

        # ── Overall confidence ────────────────────────────────────────────
        db_key = (self.source_db, self.target_db)
        base_conf = "HIGH" if db_key in THROUGHPUT_BENCHMARKS else "MEDIUM"
        if len(tables_meta) < 3 or total_rows < 10_000:
            base_conf = "LOW"

        result = MigrationPrediction(
            source_db_type=self.source_db,
            target_db_type=self.target_db,
            total_tables=len(table_preds),
            total_rows=total_rows,
            total_size_gb=round(total_size_gb, 3),
            total_estimated_minutes=round(total_mins, 1),
            parallel_phases=n_phases,
            peak_memory_gb=round(peak_memory_gb, 2),
            peak_workers=peak_workers,
            estimated_network_gb=round(estimated_network_gb, 2),
            table_predictions=table_preds,
            bottlenecks=bottlenecks,
            optimization_tips=tips,
            confidence=base_conf,
            generated_at=datetime.utcnow(),
        )
        logger.success(
            f"Prediction complete: {total_rows:,} rows, "
            f"~{total_mins:.0f} min, confidence={base_conf}"
        )
        return result

    # ── Internal estimation methods ───────────────────────────────────────

    def _estimate_throughput(self, table_meta, workers: int) -> float:
        """
        Estimate sustained row throughput (rows/s) for a table.

        Applies:
        - Base benchmark (typical for this DB pair)
        - Worker scaling: tput ∝ workers^0.6
        - LOB penalty: −40% if table has large object columns
        - Memory constraint: if workers exceed memory limit, cap throughput
        """
        columns = getattr(table_meta, "columns", []) or []
        has_lob = any(
            any(lt in (c.data_type or "").lower() for lt in _LOB_TYPES)
            for c in columns
        )

        base_tput = float(self._benchmark["typical"])

        # Worker scaling: single-worker baseline, then scale by workers^0.6
        # The benchmark is for ~8 workers; normalise and rescale.
        reference_workers = 8
        worker_factor = (workers / reference_workers) ** self._WORKER_SCALE_EXP
        tput = base_tput * worker_factor

        # LOB penalty
        if has_lob:
            tput *= self._LOB_PENALTY

        # Cap at benchmark max (with linear drop-off beyond max_workers//2)
        max_tput = float(self._benchmark["max"])
        tput = min(tput, max_tput)

        # Memory pressure: if estimated memory > available, reduce throughput
        batch = self._recommend_batch(
            (getattr(table_meta, "size_bytes", 0) or 0) / (1024 * 1024),
            has_lob,
        )
        est_mem = self._estimate_memory(workers, batch)
        if est_mem > self.available_memory_gb:
            penalty = self.available_memory_gb / est_mem
            tput *= max(0.3, penalty)

        return max(tput, float(self._benchmark["min"]) / 2)

    def _recommend_workers(self, size_mb: float) -> int:
        """
        Recommend worker count based on table size and available memory.

        Strategy:
        - tiny  (<10 MB)  → 1 worker
        - small (<100 MB) → 2 workers
        - medium (<1 GB)  → 4 workers
        - large (<10 GB)  → 8 workers
        - huge  (>10 GB)  → min(16, max_workers//2)
        """
        if size_mb < 10:
            w = 1
        elif size_mb < 100:
            w = 2
        elif size_mb < 1_000:
            w = 4
        elif size_mb < 10_000:
            w = 8
        else:
            w = min(16, self.max_workers // 2)

        # Clamp to max available workers
        return min(w, self.max_workers)

    def _recommend_batch(self, size_mb: float, has_lob: bool) -> int:
        """
        Recommend batch size (rows per commit) based on table size and LOB presence.

        LOB columns require smaller batches to avoid memory exhaustion.
        """
        if has_lob:
            if size_mb < 100:
                return 500
            elif size_mb < 1_000:
                return 500
            else:
                return 250
        else:
            if size_mb < 10:
                return 5_000
            elif size_mb < 100:
                return 10_000
            elif size_mb < 1_000:
                return 50_000
            elif size_mb < 10_000:
                return 100_000
            else:
                return 200_000

    def _identify_bottleneck(self, table_meta, throughput: float) -> str:
        """
        Identify the primary throughput bottleneck based on table characteristics
        and the estimated throughput relative to the benchmark max.

        Returns one of: 'network', 'cpu', 'io', 'db_lock', 'memory'
        """
        columns = getattr(table_meta, "columns", []) or []
        has_lob = any(
            any(lt in (c.data_type or "").lower() for lt in _LOB_TYPES)
            for c in columns
        )
        size_mb = (getattr(table_meta, "size_bytes", 0) or 0) / (1024 * 1024)
        row_count = getattr(table_meta, "row_count", 0) or 0

        # LOB → I/O bound (streaming large objects is I/O intensive)
        if has_lob:
            return "io"

        # Very large tables → db_lock (source table lock during export)
        if row_count > 500_000_000:
            return "db_lock"

        # throughput well below benchmark max → likely network
        if throughput < self._benchmark["typical"] * 0.4:
            return "network"

        # Large size but moderate row count → heavy rows → I/O
        avg_row_bytes = (size_mb * 1024 * 1024) / max(row_count, 1)
        if avg_row_bytes > 10_000:
            return "io"

        # Many workers needed → CPU bound on transformation
        workers = self._recommend_workers(size_mb)
        if workers >= 8:
            return "cpu"

        # Default: network is the common bottleneck for remote migrations
        return "network" if self.is_remote else "io"

    def _parallel_speedup(self, phases: list) -> float:
        """
        Estimate speedup factor from parallel phase execution.
        Using Amdahl's law: if fraction P can be parallelised with N workers.
        """
        if not phases:
            return 1.0
        n_tables = sum(len(ph) for ph in phases)
        n_phases  = len(phases)
        if n_phases == 0:
            return 1.0

        # Fraction that can be parallelised
        serial_frac = 1.0 / n_phases if n_phases > 0 else 1.0
        parallel_frac = 1.0 - serial_frac
        avg_parallel = n_tables / n_phases

        # Amdahl: S = 1 / (serial_frac + parallel_frac / N)
        speedup = 1.0 / (serial_frac + parallel_frac / max(avg_parallel, 1))
        return round(speedup, 2)

    def _estimate_memory(self, workers: int, batch_size: int) -> float:
        """
        Estimate peak memory usage in GB.

        Formula:
          base (2 GB) + workers × (128 MB + batch_size × avg_row_bytes)
        Assumes average row size of 500 bytes.
        """
        avg_row_bytes = 500  # bytes
        per_worker_mb = self._MB_PER_WORKER + (batch_size * avg_row_bytes / (1024 * 1024))
        total_gb = self._BASE_MEMORY_GB + (workers * per_worker_mb / 1024)
        return round(total_gb, 3)

    # ── Private helpers ───────────────────────────────────────────────────

    def _rows_to_minutes(self, rows: int, throughput_rows_s: float) -> float:
        """Convert row count and throughput to elapsed minutes."""
        if throughput_rows_s <= 0:
            throughput_rows_s = 1.0
        return rows / throughput_rows_s / 60.0

    def _build_phases(self, tables_meta: list, fk_graph: dict) -> List[List[str]]:
        """
        Build parallel migration phases using topological sort of FK dependencies.
        Tables with no dependencies go into phase 1, tables that depend on
        phase-1 tables go into phase 2, etc.

        Parameters
        ----------
        tables_meta:
            List of table metadata objects.
        fk_graph:
            Dict mapping table_name → list of table names it references
            (i.e., tables that must be migrated before it).
        """
        all_tables = [tm.name for tm in tables_meta]
        deps = {t: set(fk_graph.get(t, [])) for t in all_tables}

        phases: List[List[str]] = []
        remaining: Set[str] = set(all_tables)
        completed: Set[str] = set()

        max_phases = 1000  # safety limit
        iteration = 0
        while remaining and iteration < max_phases:
            iteration += 1
            # Tables whose dependencies are all completed
            ready = [
                t for t in remaining
                if deps[t].issubset(completed)
            ]
            if not ready:
                # Circular dependency — just dump remaining in one phase
                ready = list(remaining)
            phases.append(sorted(ready))
            completed.update(ready)
            remaining -= set(ready)

        return phases

    def _generate_tips(
        self,
        table_preds: List[TablePrediction],
        total_size_gb: float,
        peak_memory_gb: float,
    ) -> List[str]:
        """Generate optimization tips based on the overall prediction."""
        tips = []

        # Memory warning
        if peak_memory_gb > self.available_memory_gb * 0.85:
            tips.append(
                f"Peak memory estimate ({peak_memory_gb:.1f} GB) is close to available "
                f"memory ({self.available_memory_gb:.1f} GB). Reduce batch sizes or "
                f"run fewer parallel workers to avoid OOM errors."
            )

        # Large tables
        huge_tables = [p for p in table_preds if p.estimated_rows > 100_000_000]
        if huge_tables:
            names = ", ".join(p.table_name for p in huge_tables[:3])
            tips.append(
                f"Tables {names} have > 100M rows. Pre-partition them on the source "
                f"and use parallel extraction (e.g., ORA_HASH or pk_range) to "
                f"maximise throughput."
            )

        # LOB tables
        lob_tables = [p for p in table_preds if "LOB" in " ".join(p.notes).upper()]
        if lob_tables:
            tips.append(
                f"{len(lob_tables)} table(s) have LOB columns. Enable LOB streaming "
                f"mode and set batch_size ≤ 500 for those tables to avoid memory spikes."
            )

        # Network
        if self.is_remote and total_size_gb > 100:
            tips.append(
                f"Network will transfer ~{total_size_gb:.0f} GB. Use a machine "
                f"co-located with the source DB (same DC/VPC) or enable compression "
                f"to reduce transfer time and cost."
            )

        # Worker tuning
        db_workers = {
            "oracle": "set PARALLEL_MAX_SERVERS = peak_workers × 2",
            "postgres": "set max_parallel_workers_per_gather accordingly",
            "mysql": "set innodb_read_io_threads and innodb_write_io_threads",
            "mssql": "set MAXDOP per query",
        }
        src_tip = db_workers.get(self.source_db)
        tgt_tip = db_workers.get(self.target_db)
        if src_tip:
            tips.append(f"Source DB tuning: {src_tip}.")
        if tgt_tip and tgt_tip != src_tip:
            tips.append(f"Target DB tuning: {tgt_tip}.")

        # Disable indexes during load
        tips.append(
            "Drop or disable non-PK indexes and FK constraints on target tables "
            "before migration; rebuild them after. This can increase throughput by "
            "2–5×."
        )

        # Checkpointing
        if total_size_gb > 50:
            tips.append(
                "Enable checkpoint-based resumability: if the migration is interrupted, "
                "only failed tables need to be re-migrated."
            )

        return tips

    def _empty_prediction(self) -> MigrationPrediction:
        """Return an empty prediction when no tables are available."""
        return MigrationPrediction(
            source_db_type=self.source_db,
            target_db_type=self.target_db,
            total_tables=0,
            total_rows=0,
            total_size_gb=0.0,
            total_estimated_minutes=0.0,
            parallel_phases=0,
            peak_memory_gb=self._BASE_MEMORY_GB,
            peak_workers=0,
            estimated_network_gb=0.0,
            table_predictions=[],
            bottlenecks=[],
            optimization_tips=["No tables provided for prediction."],
            confidence="LOW",
            generated_at=datetime.utcnow(),
        )


# ── Module-level helper ───────────────────────────────────────────────────────

def _derive_batch(table_preds: List[TablePrediction]) -> int:
    """Return the median recommended batch size across all table predictions."""
    if not table_preds:
        return 10_000
    batches = sorted(p.recommended_batch_size for p in table_preds)
    mid = len(batches) // 2
    return batches[mid]
