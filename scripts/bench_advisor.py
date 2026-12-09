"""
Benchmark the engine's transpilation pipeline on a 1k-construct synthetic
workload. Targets the perf gate from yesterday's plan:

  > Performance: a 1k-table assessment + transpilation completes in under
  > 30 seconds on the dev laptop (current baseline unknown — measure first).

This script doesn't touch a live Oracle DB (`SchemaAssessor.run()` needs
one). Instead it loads the Oracle fixture files, multiplies them up to 1000
items spread across MVs / partitions / indexes / PL/SQL, and times
`MigrationAdvisor.report()` end-to-end.

Run from repo root:
    python scripts/bench_advisor.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from schema.migration_advisor import MigrationAdvisor

FIX = REPO / "tests" / "fixtures" / "oracle"


def load_fixtures():
    """Read every fixture once so the benchmark itself doesn't measure I/O."""
    return {
        "mv":         {p.stem: p.read_text() for p in (FIX / "mv").glob("*.sql")},
        "partitions": {p.stem: p.read_text() for p in (FIX / "partitions").glob("*.sql")},
        "indexes":    {p.stem: p.read_text() for p in (FIX / "indexes").glob("*.sql")},
        "plsql":      {p.stem: p.read_text() for p in (FIX / "plsql").glob("*.sql")},
    }


def build_workload(target_total: int = 1000):
    """Roughly 25% MV, 25% partitions, 25% indexes, 25% PL/SQL."""
    fx = load_fixtures()
    per_bucket = target_total // 4

    mv_seeds = [
        ("good_mv",  "SELECT 1",  "COMPLETE", False),
        ("good_mv2", "SELECT 1",  "FORCE",    False),
        ("hard_mv",  "SELECT 1",  "FAST",     False),
        ("hard_mv2", "SELECT 1",  "COMPLETE", True),
    ]

    plsql_seeds = list(fx["plsql"].values()) + [
        "CREATE OR REPLACE PROCEDURE p_simple IS BEGIN NULL; END;",
        "CREATE OR REPLACE FUNCTION f_simple RETURN NUMBER IS BEGIN RETURN 1; END;",
    ]
    partition_seeds = list(fx["partitions"].values())
    index_seeds     = list(fx["indexes"].values())

    def cycle(seeds, n):
        out, i = [], 0
        while len(out) < n:
            out.append(seeds[i % len(seeds)])
            i += 1
        return out

    return dict(
        mvs=[
            (f"{seed[0]}_{i}", seed[1], seed[2], seed[3])
            for i, seed in enumerate(cycle(mv_seeds, per_bucket))
        ],
        partitions=cycle(partition_seeds, per_bucket),
        indexes=cycle(index_seeds, per_bucket),
        plsql=cycle(plsql_seeds, per_bucket),
    )


def run(label: str, n: int):
    workload = build_workload(n)
    advisor  = MigrationAdvisor()

    # warm-up — load any lazy modules
    advisor.report(plsql=["CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; END;"])

    start = time.perf_counter()
    rep = advisor.report(**workload)
    elapsed = time.perf_counter() - start

    print(f"[{label}] {rep.total} items in {elapsed:.2f}s "
          f"({rep.total/elapsed:,.0f} items/s)")
    print(f"           auto-converted: {len(rep.auto_converted)} "
          f"({rep.auto_pct}%)  gaps: {len(rep.gaps)}")
    return elapsed, rep


if __name__ == "__main__":
    print(f"Engine bench — {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60)

    e100,  _ = run("100  items", 100)
    e500,  _ = run("500  items", 500)
    e1000, r = run("1000 items", 1000)

    print()
    print(f"1000-item gate: {'OK' if e1000 < 30 else 'MISS'} "
          f"({e1000:.2f}s < 30.00s target)")
    print(f"Per-item avg  : {1000 * e1000:.2f} ms / 1000 items "
          f"= {e1000:.4f} ms each")
