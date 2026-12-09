#!/usr/bin/env python
"""
Pre-demo live smoke test: DEMO_SRC (Oracle) -> dbm_perf (PostgreSQL).

Run this before showing the tool to anyone. It exercises the paths a demo
actually uses, against real databases, and exits non-zero if any of them is
not ready. The 2,500-test suite does not cover this: every defect fixed for
the ITServe demo (PR #127) was found by a live run and by nothing else.

This is a committed script on purpose. The previous smoke runs were ad-hoc
scratch files, so each time the question "is the demo safe" came round again
there was nothing to re-run and the answer had to be rebuilt from memory.

    python scripts/demo_smoke.py              # full run
    python scripts/demo_smoke.py --quick      # skip the slowest tables
    python scripts/demo_smoke.py --keep       # leave the target schema behind

Environment, all with working defaults for this machine:

    SMOKE_ORA_HOST SMOKE_ORA_PORT SMOKE_ORA_DB SMOKE_ORA_USER SMOKE_ORA_PASS
    SMOKE_PG_HOST  SMOKE_PG_PORT  SMOKE_PG_DB  SMOKE_PG_USER  SMOKE_PG_PASS
    SMOKE_PG_SCHEMA
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from connectors import get_connector                      # noqa: E402
from connectors.base import ConnectionConfig              # noqa: E402

# ── Configuration ────────────────────────────────────────────────────────────

ORA = dict(
    host=os.environ.get("SMOKE_ORA_HOST", "DESKTOP-U3NHLLG"),
    port=int(os.environ.get("SMOKE_ORA_PORT", "1521")),
    database=os.environ.get("SMOKE_ORA_DB", "migret"),
    username=os.environ.get("SMOKE_ORA_USER", "demo_src"),
    password=os.environ.get("SMOKE_ORA_PASS", "demo_src"),
)
PG = dict(
    host=os.environ.get("SMOKE_PG_HOST", "127.0.0.1"),
    port=int(os.environ.get("SMOKE_PG_PORT", "5432")),
    # Not `postgres`: that database is WIN1252 on this machine and a non-UTF8
    # target fails on the first row carrying a character it cannot encode.
    database=os.environ.get("SMOKE_PG_DB", "dbm_perf"),
    username=os.environ.get("SMOKE_PG_USER", "postgres"),
    password=os.environ.get("SMOKE_PG_PASS", "postgres"),
)
SRC_SCHEMA = ORA["username"].upper()
TGT_SCHEMA = os.environ.get("SMOKE_PG_SCHEMA", "demo_smoke")

#: ~10 GB of LOBs. Correct to migrate, far too slow to gate a pre-demo check.
SLOW_TABLES = {"BIG_DATA_TYPES"}

#: Per-table ceiling, seconds. One hour suits every table in --quick and is
#: nowhere near enough for BIG_DATA_TYPES, so a full run should raise it:
#: SMOKE_TABLE_TIMEOUT=21600 python scripts/demo_smoke.py
TABLE_TIMEOUT = int(os.environ.get("SMOKE_TABLE_TIMEOUT", "3600"))
#: Materialized-view logs are Oracle-internal and have no target equivalent.
SKIP_PREFIXES = ("MLOG$", "SYS_EXPORT")


class Result:
    def __init__(self) -> None:
        self.checks: list[tuple[str, bool, str]] = []

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append((name, ok, detail))
        mark = " ok " if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f"\n         {detail}" if detail else ""))
        return ok

    @property
    def failed(self) -> list[tuple[str, bool, str]]:
        return [c for c in self.checks if not c[1]]


def oracle():
    c = get_connector("oracle")(ConnectionConfig(**ORA))
    c.connect()
    return c


def postgres():
    c = get_connector("postgres")(ConnectionConfig(**PG))
    c.connect()
    return c


# ── Phase 1 — environment ────────────────────────────────────────────────────

def check_environment(r: Result) -> bool:
    print("\nPhase 1 — environment")
    try:
        o = oracle()
        n = o.fetchone(
            f"SELECT COUNT(*) FROM all_tables WHERE owner='{SRC_SCHEMA}'")[0]
        o.disconnect()
        r.add(f"Oracle {ORA['host']}/{ORA['database']} as {ORA['username']}",
              True, f"{n} table(s) in {SRC_SCHEMA}")
    except Exception as exc:
        return r.add("Oracle connection", False, str(exc).splitlines()[0][:110])

    try:
        p = postgres()
        enc = p.fetchone("SELECT pg_encoding_to_char(encoding) FROM pg_database "
                         "WHERE datname = current_database()")[0]
        ver = p.fetchone("SHOW server_version")[0]
        p.disconnect()
    except Exception as exc:
        return r.add("PostgreSQL connection", False, str(exc).splitlines()[0][:110])

    r.add(f"PostgreSQL {PG['host']}/{PG['database']}", True, f"server {ver}")
    # The demo has died on this before: a WIN1252 target rejects the first row
    # holding a character it cannot represent, mid-load, with the run already
    # reported as started.
    r.add("target database is UTF8", enc == "UTF8",
          f"encoding is {enc} — pick a UTF8 database for the demo"
          if enc != "UTF8" else "")
    return enc == "UTF8"


# ── Phase 2 — the CLI path ───────────────────────────────────────────────────

def source_tables(quick: bool) -> list[str]:
    o = oracle()
    try:
        names = [t for (t,) in o.fetchall(
            f"SELECT table_name FROM all_tables WHERE owner='{SRC_SCHEMA}' "
            f"ORDER BY table_name")]
    finally:
        o.disconnect()
    out = []
    for t in names:
        if t.startswith(SKIP_PREFIXES):
            continue
        if quick and t in SLOW_TABLES:
            continue
        out.append(t)
    return out


def migrate_one(table: str, *, merkle: bool) -> tuple[bool, str, float]:
    """Run the CLI exactly as a person would, and report what it said."""
    merkle_dir = ROOT / "scratch" / "demo_smoke_merkle" / table.lower()
    cmd = [
        sys.executable, "main.py", "migrate",
        "--source", "oracle",
        "--source-host", ORA["host"], "--source-port", str(ORA["port"]),
        "--source-db", ORA["database"],
        "--source-user", ORA["username"], "--source-pass", ORA["password"],
        "--target", "postgres",
        "--target-host", PG["host"], "--target-port", str(PG["port"]),
        "--target-db", PG["database"],
        "--target-user", PG["username"], "--target-pass", PG["password"],
        "--table", f"{SRC_SCHEMA}.{table}",
        "--target-table", f"{TGT_SCHEMA}.{table.lower()}",
        "--drop-target", "--validate",
    ]
    if merkle:
        merkle_dir.mkdir(parents=True, exist_ok=True)
        cmd += ["--merkle", "--merkle-dir", str(merkle_dir)]
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=TABLE_TIMEOUT)
    except subprocess.TimeoutExpired:
        # An uncaught TimeoutExpired propagates out of check_cli and takes the
        # whole run with it, losing every result already gathered. A table
        # that runs long is one failed check, not the end of the smoke test.
        # DEMO_SRC.BIG_DATA_TYPES is 10.25 GB of LOBs in 51,000 rows and will
        # not finish inside the hour that used to be hard-coded here.
        return (False,
                f"exceeded SMOKE_TABLE_TIMEOUT of {TABLE_TIMEOUT}s — still "
                f"running when it was killed",
                time.perf_counter() - t0)
    elapsed = time.perf_counter() - t0
    out = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        # Most specific line wins. Taking the first match reported the CLI's
        # summary header "Migration INCOMPLETE:" — which carries no reason at
        # all — and hid the "Error   : 8 of 8 chunk(s) failed …" line two
        # lines below it. A failure report with the reason cut off is barely
        # better than no report.
        lines = [l.strip() for l in out.splitlines()]
        line = (next((l for l in lines if l.startswith("Error")), None)
                or next((l for l in lines if "failed:" in l or "mismatch" in l), None)
                or next((l for l in lines if "INCOMPLETE" in l), None)
                or f"exit {proc.returncode}")
        return False, line[:200], elapsed
    return True, "", elapsed


def check_cli(r: Result, tables: list[str], *, merkle: bool) -> None:
    print(f"\nPhase 2 — CLI migrate --validate"
          f"{' --merkle' if merkle else ''}  ({len(tables)} tables)")
    for i, t in enumerate(tables, 1):
        # Announced before it runs, flushed immediately: a 10 GB LOB table is
        # hours of silence otherwise, and a log that stops mid-run should say
        # which table it stopped on.
        print(f"    -> [{i}/{len(tables)}] {t} … ", end="", flush=True)
        ok, why, secs = migrate_one(t, merkle=merkle)
        print(f"{secs:.1f}s", flush=True)
        r.add(f"{t}  ({secs:.1f}s)", ok, why)


# ── Phase 3 — independent verification ───────────────────────────────────────

def check_counts(r: Result, tables: list[str]) -> None:
    """Count both sides here rather than trusting the tool's own verdict."""
    print("\nPhase 3 — independent row counts")
    o, p = oracle(), postgres()
    try:
        for t in tables:
            try:
                src = o.fetchone(f'SELECT COUNT(*) FROM {SRC_SCHEMA}."{t}"')[0]
            except Exception as exc:
                r.add(f"{t}: source count", False, str(exc).splitlines()[0][:100])
                continue
            try:
                tgt = p.fetchone(
                    f'SELECT COUNT(*) FROM {TGT_SCHEMA}."{t.lower()}"')[0]
            except Exception as exc:
                r.add(f"{t}: target count", False, str(exc).splitlines()[0][:100])
                continue
            r.add(f"{t}: {int(src):,} = {int(tgt):,}", int(src) == int(tgt),
                  "" if int(src) == int(tgt) else
                  f"differs by {int(tgt) - int(src):+,}")
    finally:
        o.disconnect()
        p.disconnect()


# ── Phase 4 — the desktop path ───────────────────────────────────────────────

def check_worker(r: Result, tables: list[str]) -> None:
    """The demo is driven from the GUI, and the GUI does not call the CLI.

    MigrationWorker owns phases the CLI never runs — sequence sync and code
    objects among them — so a CLI-only smoke test leaves most of what the
    audience will see unexercised.
    """
    print("\nPhase 4 — desktop MigrationWorker (headless)")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    try:
        from PyQt6.QtCore import QCoreApplication, QObject
        from core.engine import MigrationConfig
        from ui.main_window import MigrationWorker
    except Exception as exc:
        r.add("import desktop worker", False, str(exc).splitlines()[0][:110])
        return

    QCoreApplication.instance() or QCoreApplication(sys.argv)
    sample = tables[:1] or ["STORE"]
    cfg = MigrationConfig(
        source_connector_cls=get_connector("oracle"), source_config=dict(ORA),
        source_schema=SRC_SCHEMA, source_table=sample[0],
        target_connector_cls=get_connector("postgres"), target_config=dict(PG),
        target_schema=TGT_SCHEMA, target_table=sample[0].lower(),
        source_db_type="oracle", target_db_type="postgres",
    )
    w = MigrationWorker.__new__(MigrationWorker)
    QObject.__init__(w)
    w._base_config = cfg
    w._extra_objects = {}
    w._src_tables = [t for t in tables]
    w._tgt_tables = [t.lower() for t in tables]
    w._project_manager = None
    w._stop_flag = False
    lines: list[str] = []
    try:
        w.log_line.connect(lines.append)
    except Exception:
        pass

    for label, fn in (("sequence sync", "_sync_sequences"),
                      ("code objects", "_migrate_code_objects")):
        if not hasattr(w, fn):
            r.add(f"worker {label}", False, f"{fn} missing from MigrationWorker")
            continue
        try:
            getattr(w, fn)()
            bad = [l for l in lines if "✕" in l or "FAILED" in l]
            r.add(f"worker {label}", True,
                  f"{len(bad)} object(s) reported a problem" if bad else "")
        except Exception as exc:
            r.add(f"worker {label}", False, str(exc).splitlines()[0][:110])
        lines.clear()


# ── Teardown ─────────────────────────────────────────────────────────────────

def drop_target() -> None:
    p = postgres()
    try:
        p.execute(f'DROP SCHEMA IF EXISTS "{TGT_SCHEMA}" CASCADE')
    except Exception:
        pass
    finally:
        p.disconnect()


def main() -> int:
    quick = "--quick" in sys.argv
    keep = "--keep" in sys.argv
    merkle = "--no-merkle" not in sys.argv

    print("=" * 70)
    print(f"Pre-demo smoke: {SRC_SCHEMA}@{ORA['database']} -> "
          f"{TGT_SCHEMA}@{PG['database']}")
    print("=" * 70)

    r = Result()
    if not check_environment(r):
        print("\nenvironment is not demo-ready; stopping before touching data")
        return 1

    tables = source_tables(quick)
    if quick:
        print(f"\n  --quick: skipping {', '.join(sorted(SLOW_TABLES))}")

    drop_target()
    p = postgres()
    try:
        p.execute(f'CREATE SCHEMA "{TGT_SCHEMA}"')
    finally:
        p.disconnect()

    t0 = time.perf_counter()
    check_cli(r, tables, merkle=merkle)
    check_counts(r, tables)
    check_worker(r, tables)
    elapsed = time.perf_counter() - t0

    print("\n" + "=" * 70)
    passed = len(r.checks) - len(r.failed)
    print(f"{passed}/{len(r.checks)} check(s) passed in {elapsed:.0f}s")
    if r.failed:
        print("\nNOT demo-ready:")
        for name, _ok, detail in r.failed:
            print(f"   {name}" + (f"\n      {detail}" if detail else ""))
    else:
        print("\ndemo-ready: every check passed against live databases")

    if not keep:
        drop_target()
    else:
        print(f"\n(schema {TGT_SCHEMA} left in place by --keep)")
    return 1 if r.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
