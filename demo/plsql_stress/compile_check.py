"""
Does the converted PL/pgSQL actually compile?

A conversion report classifies objects; PostgreSQL decides whether they run.
Those are different claims and conflating them is how an automation rate comes
to mean less than it sounds like. This takes the transpiler's output, feeds
each object to a real PostgreSQL server, and counts what the server accepts.

A CREATE FUNCTION that returns without error has been parsed and its body
validated, so "compiles" here means PostgreSQL accepted the definition — not
that it behaves identically to the Oracle original, which only tests can say.

    python demo/plsql_stress/compile_check.py
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import psycopg                                            # noqa: E402

HERE = Path(__file__).resolve().parent
CONVERTED = HERE / "converted"
SCHEMA = os.environ.get("PG_SCRATCH_SCHEMA", "plsqlpg")

CONN = dict(host=os.environ.get("PG_HOST", "127.0.0.1"),
            port=int(os.environ.get("PG_PORT", "5432")),
            dbname=os.environ.get("PG_DB", "postgres"),
            user=os.environ.get("PG_USER", "postgres"),
            password=os.environ.get("PG_PASS", "postgres"))

#: Split on a dollar-quoted body boundary so a function containing semicolons
#: is not cut in half. Objects are separated by the transpiler's own banner.
BANNER = re.compile(r"^-- === (.+?) ===\s*$", re.MULTILINE)


_COMMENT_ONLY = re.compile(r"(--[^\n]*|/\*.*?\*/|\s)+\Z", re.DOTALL)


def objects(text: str):
    """Yield (label, sql) for each converted object in a file.

    A chunk that is only comments is not an object. Counting one costs
    nothing to compile and inflates the pass rate in the flattering
    direction, which is the opposite of what this script is for.
    """
    parts = BANNER.split(text)
    # parts = [preamble, label1, body1, label2, body2, ...]
    for i in range(1, len(parts) - 1, 2):
        label, body = parts[i].strip(), parts[i + 1].strip()
        if not body or _COMMENT_ONLY.match(body):
            continue
        yield label, body


def main() -> int:
    files = sorted(CONVERTED.glob("*.pg.sql"))
    if not files:
        print("no converted files — run transpile first")
        return 2

    ok = bad = 0
    failures: list[tuple[str, str]] = []
    with psycopg.connect(**CONN, autocommit=True) as cx:
        cx.execute(f"SET search_path TO {SCHEMA}, public")
        for path in files:
            print(f"\n--- {path.name}")
            for label, sql in objects(path.read_text(encoding="utf-8")):
                # Each object in its own transaction: one failure must not
                # abort the objects after it.
                try:
                    with cx.transaction():
                        cx.execute(sql)
                    ok += 1
                    print(f"    compiles   {label}")
                except Exception as exc:
                    bad += 1
                    first = str(exc).strip().splitlines()[0][:96]
                    failures.append((label, first))
                    print(f"    FAILS      {label}")
                    print(f"               {first}")

    total = ok + bad
    print("\n" + "=" * 68)
    print(f"compiled {ok}/{total} object(s) "
          f"({(100.0 * ok / total if total else 0):.0f}%)")
    if failures:
        print("\nwhat PostgreSQL rejected:")
        seen: dict[str, int] = {}
        for _, msg in failures:
            key = msg.split(":")[0][:60]
            seen[key] = seen.get(key, 0) + 1
        for key, n in sorted(seen.items(), key=lambda kv: -kv[1]):
            print(f"   {n:>2}x  {key}")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
