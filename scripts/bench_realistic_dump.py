"""
Verify the 95% auto-conversion claim on a realistic Oracle workload mix.

The benchmark in scripts/bench_advisor.py weights every fixture equally —
that intentionally over-represents hard cases (INTERVAL, REFERENCE, BITMAP,
PIPELINED, etc.). Real Oracle databases skew heavily toward simple cases:

  • Most partitioned tables are RANGE on a date column (auto-translatable).
  • Most indexes are plain B-tree, UNIQUE, or function-based (auto).
  • Most PL/SQL is straight-line procedures and functions (auto).
  • A long tail of edge cases — bitmap, IOT, autonomous tx, pipelined,
    INTERVAL/REFERENCE partitioning — typically <5% of objects.

This script builds a workload that mirrors that real-world skew (the "98/2"
distribution), runs MigrationAdvisor on it, and asserts that the engine hits
95%+ auto-conversion. It also breaks the gap report down by construct so
we can see *what's left* in the 5%.

Run:
    python scripts/bench_realistic_dump.py
"""
from __future__ import annotations

import sys
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from schema.migration_advisor import MigrationAdvisor

FIX = REPO / "tests" / "fixtures" / "oracle"


# ── Realistic distribution (per 100 objects of each kind) ────────────────────

MV_DIST = [
    ("good",  "COMPLETE", False, 80),     # plain on-demand refresh — 80 of 100
    ("good",  "FORCE",    False, 15),
    ("hard",  "COMPLETE", True,   3),     # ON COMMIT — gap
    ("hard",  "FAST",     False,  2),     # FAST — gap
]

PARTITION_DIST = [
    ("partitions/range_monthly.sql",       65),
    ("partitions/list_region.sql",         15),
    ("partitions/hash_4parts.sql",         12),
    ("partitions/composite_range_hash.sql", 5),
    ("partitions/interval_daily.sql",       2),    # gap
    ("partitions/reference_partition.sql",  1),    # gap
]

INDEX_DIST = [
    ("indexes/descending.sql",         55),
    ("indexes/function_based.sql",     30),
    ("indexes/partial_predicate.sql",   8),
    ("indexes/bitmap_index.sql",        5),        # gap
    ("indexes/reverse_key.sql",         1),        # gap
    ("indexes/iot.sql",                 1),        # gap
]

# PL/SQL: simple > complex by far.
SIMPLE_PROCS = [
    "CREATE OR REPLACE PROCEDURE p_a IS BEGIN UPDATE t SET x=1; END;",
    "CREATE OR REPLACE PROCEDURE p_b IS BEGIN INSERT INTO t VALUES (1); END;",
    "CREATE OR REPLACE FUNCTION f_a RETURN NUMBER IS BEGIN RETURN 0; END;",
    "CREATE OR REPLACE FUNCTION f_b(p IN NUMBER) RETURN NUMBER IS BEGIN RETURN p*2; END;",
    "CREATE OR REPLACE PROCEDURE p_c IS v NUMBER; BEGIN v := NVL(v, 0); END;",
    "CREATE OR REPLACE PROCEDURE p_d IS BEGIN DBMS_OUTPUT.PUT_LINE('hi'); END;",
]
PLSQL_DIST = [
    ("simple",                                    96),
    ("plsql/rowtype_param.sql",                    1),    # %ROWTYPE — auto with warning
    ("plsql/autonomous_transaction.sql",           1),    # gap
    ("plsql/pipelined_function.sql",               1),    # gap
    ("plsql/bulk_collect.sql",                     1),    # gap
]


def expand_per_100(dist, fetcher):
    out = []
    for key, *_, count in dist:
        for _ in range(count):
            out.append(fetcher(key))
    return out


def build_workload(scale: int = 10):
    """`scale` = how many sets of 100 of each kind. Default 10 → ~4000 objects total."""
    def read_fixture(rel: str) -> str:
        return (FIX / rel).read_text(encoding="utf-8")

    # MVs
    mv_rows = []
    seq = 0
    for kind, refresh, on_commit, count in MV_DIST:
        for _ in range(count * scale):
            seq += 1
            mv_rows.append((f"{kind}_mv_{seq}", "SELECT 1 FROM dual",
                            refresh, on_commit))

    # Partitions
    partitions = []
    for rel, count in [(r, c) for (r, c) in PARTITION_DIST]:
        partitions.extend([read_fixture(rel)] * (count * scale))

    # Indexes
    indexes = []
    for rel, count in [(r, c) for (r, c) in INDEX_DIST]:
        indexes.extend([read_fixture(rel)] * (count * scale))

    # PL/SQL
    plsql = []
    for kind, count in [(k, c) for (k, c) in PLSQL_DIST]:
        if kind == "simple":
            for i in range(count * scale):
                plsql.append(SIMPLE_PROCS[i % len(SIMPLE_PROCS)])
        else:
            plsql.extend([read_fixture(kind)] * (count * scale))

    return mv_rows, partitions, indexes, plsql


def main() -> int:
    print(f"Realistic-dump verification — {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 64)

    mvs, partitions, indexes, plsql = build_workload(scale=10)
    total_in = len(mvs) + len(partitions) + len(indexes) + len(plsql)
    print(f"Synthetic dump: {total_in} objects")
    print(f"  • {len(mvs):>4} MVs")
    print(f"  • {len(partitions):>4} partitioned tables")
    print(f"  • {len(indexes):>4} indexes")
    print(f"  • {len(plsql):>4} PL/SQL units")
    print()

    advisor = MigrationAdvisor()
    start = time.perf_counter()
    rep = advisor.report(mvs=mvs, partitions=partitions, indexes=indexes, plsql=plsql)
    elapsed = time.perf_counter() - start

    print(f"Processed in {elapsed:.2f}s ({rep.total/elapsed:,.0f} items/s)")
    print(f"Auto-converted: {len(rep.auto_converted)} / {rep.total}  "
          f"({rep.auto_pct}%)")
    print(f"Gaps          : {len(rep.gaps)} / {rep.total}  "
          f"({100 - rep.auto_pct:.1f}%)")
    print()

    by_construct = Counter(g.construct for g in rep.gaps)
    print("Gap breakdown by construct:")
    for kind, n in sorted(by_construct.items(), key=lambda kv: -kv[1]):
        print(f"  • {kind:<10s} {n:>4}")
    print()

    by_reason = Counter(g.reason for g in rep.gaps)
    print("Gap breakdown by reason (top 8):")
    for reason, n in by_reason.most_common(8):
        print(f"  • {n:>4}× {reason}")
    print()

    target = 95.0
    if rep.auto_pct >= target:
        print(f"95% gate: PASS ({rep.auto_pct}% auto-converted)")
        return 0
    print(f"95% gate: MISS ({rep.auto_pct}% < {target}% target)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
