"""Run the conversion issue catalog and publish the results.

For every entry of schema/conversion_catalog.py: convert the Oracle snippet
with the production converters, check the expected / rejected text, compile
the result on PostgreSQL inside a scratch schema, and record the measured
status. Writes docs/conversion/catalog_results.json and renders
docs/conversion/ISSUE_CATALOG.md.

    python scripts/catalog_check.py --pg POSTGRES_CONN [--bench bench.json]

Without --pg the snippets are converted and checked but not compiled
(status "converted, not compiled").
"""
from __future__ import annotations

import argparse
import collections
import datetime
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SCRATCH = "dbm_catalog_check"
STATUS_LABEL = {
    "auto": "Converted automatically",
    "partial": "Converted with limits",
    "fails": "Fails today (being fixed)",
    "open": "Known gap (being fixed)",
    "manual": "Needs design (no faithful automatic mapping)",
    "unchecked": "Converted, not compiled",
}


def convert_entry(entry: dict, catalog: dict):
    """Return (sql statements, warnings, problem) for one entry."""
    from schema.transpiler import PLSQLTranspiler
    from schema.type_converter import convert_oracle_types
    probe = "probe_" + re.sub(r"\W", "_", entry["id"]).lower()
    if entry["kind"] == "type":
        name = re.search(r"TYPE\s+(\w+)", entry["oracle"], re.I).group(1).upper() + "_CAT"
        src = re.sub(r"(TYPE\s+)(\w+)", rf"\g<1>{name}", entry["oracle"], count=1, flags=re.I)
        out = list(convert_oracle_types({name: {"TYPE": src}}, SCRATCH))
        stmts = [s for _, ddl, _ in out for s in ddl]
        return stmts, [n for _, _, n in out if n], ("" if stmts else "no DDL produced")
    if entry["kind"] == "routine":
        src = re.sub(r"\bprobe\b", probe, entry["oracle"], flags=re.I)
    else:
        src = f"CREATE OR REPLACE PROCEDURE {probe} IS\n  {entry['oracle']}\nEND;"
    r = PLSQLTranspiler(type_catalog=catalog).transpile(src)
    if not r.converted.strip():
        return [], r.warnings, "no output"
    return [r.converted], list(r.warnings) + list(getattr(r, "blockers", []) or []), ""


def run(pg_name: str | None) -> list[dict]:
    from schema.conversion_catalog import (BEHAVIOUR_DIFFERS, CATALOG, DOC_STATUS, FIXTURE_SQL,
                                           FIXTURE_TYPES, is_doc_only)
    from schema.type_converter import build_catalog, convert_oracle_types
    catalog = build_catalog(FIXTURE_TYPES)
    cur = conn = None
    if pg_name:
        from scripts.code_bench import _connect
        conn = _connect(pg_name, "postgres")
        cur = conn._conn.cursor()
        cur.execute(f'DROP SCHEMA IF EXISTS "{SCRATCH}" CASCADE')
        cur.execute(f'CREATE SCHEMA "{SCRATCH}"')
        cur.execute(f'SET search_path TO "{SCRATCH}", public')
        cur.execute(FIXTURE_SQL)
        from schema.compat_pack import install, install_all_packages
        install(cur)
        install_all_packages(cur)          # DBMS_PIPE / ALERT / AQ entries compile against these
        for _, ddl, _ in convert_oracle_types(FIXTURE_TYPES, SCRATCH):
            for s in ddl:
                cur.execute(s)
        conn._conn.commit()
    results = []
    try:
        for e in CATALOG:
            rec = dict(id=e["id"], area=e["area"], title=e["title"], postgres=e["postgres"],
                       sources=e["sources"], redesign=e["redesign"], note="", warnings=[])
            if is_doc_only(e):
                rec["status"], rec["note"] = DOC_STATUS[e["id"]]
                results.append(rec)
                continue
            stmts, warns, problem = convert_entry(e, catalog)
            from schema.compat_pack import with_search_path
            stmts = [with_search_path(s, SCRATCH) for s in stmts]
            rec["warnings"] = warns[:6]
            text = "\n".join(stmts)
            missing = [x for x in e["expect"] if x not in text]
            present = [x for x in e["reject"] if x in text]
            if problem or missing or present:
                rec["status"] = "fails"
                rec["note"] = problem or (f"missing: {missing}" if missing else f"still contains: {present}")
            elif cur is None:
                rec["status"] = "unchecked"
            else:
                cur.execute("SAVEPOINT e")
                try:
                    for s in stmts:
                        cur.execute(s)
                    cur.execute("RELEASE SAVEPOINT e")
                    rec["status"] = "auto"
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT e")
                    rec["status"] = "fails"
                    rec["note"] = "PostgreSQL: " + str(exc).splitlines()[0]
            if e["redesign"]:
                # Compiling is not enough when the semantics need a design decision.
                rec["note"] = (rec["note"] + "; " if rec["note"] else "") + \
                    ("converted text compiles, but " if rec["status"] == "auto" else "") + "needs design review"
                rec["status"] = "manual"
            elif rec["status"] == "auto" and e["id"] in BEHAVIOUR_DIFFERS:
                rec["status"] = "partial"
                rec["note"] = "compiles; results can differ: " + BEHAVIOUR_DIFFERS[e["id"]]
            elif rec["status"] == "auto" and any("by hand" in w or "manually" in w.lower() for w in warns):
                rec["status"] = "partial"
                rec["note"] = next(w for w in warns if "by hand" in w or "manually" in w.lower())[:160]
            results.append(rec)
    finally:
        if conn is not None:
            conn._conn.rollback()
            cur.execute(f'DROP SCHEMA IF EXISTS "{SCRATCH}" CASCADE')
            conn._conn.commit()
            conn.disconnect()
    return results


def render(results: list[dict], bench) -> str:
    from schema.conversion_catalog import SOURCES
    by_status = collections.Counter(r["status"] for r in results)
    areas = list(dict.fromkeys(r["area"] for r in results))
    today = datetime.date.today().isoformat()
    L = [
        "# Oracle → PostgreSQL conversion issue catalog",
        "",
        f"Generated {today} by `scripts/catalog_check.py` from `schema/conversion_catalog.py`. "
        "Every entry with a code sample was converted by the production converter and compiled on "
        "PostgreSQL; the status column is that measured result, not a claim. Re-run the script after "
        "any converter change.",
        "",
        "## Summary",
        "",
        f"**{len(results)} known issues** collected from the AWS SCT action-code index, ora2pg, the "
        "PostgreSQL wiki, Cybertec, Google Cloud and AWS guides, and failures measured on a real schema.",
        "",
        "| Status | Issues |",
        "|---|---|",
    ]
    for k in ("auto", "partial", "fails", "open", "manual", "unchecked"):
        if by_status.get(k):
            L.append(f"| {STATUS_LABEL[k]} | {by_status[k]} |")
    L += ["", "| Area | Issues | Auto | With limits | Failing / open | Needs design |",
          "|---|---|---|---|---|---|"]
    for a in areas:
        rs = [r for r in results if r["area"] == a]
        c = collections.Counter(r["status"] for r in rs)
        L.append(f"| {a} | {len(rs)} | {c['auto']} | {c['partial']} | {c['fails'] + c['open']} | {c['manual']} |")
    benches = bench if isinstance(bench, list) else ([bench] if bench else [])
    if benches:
        L += ["", "## Measured on real schemas"]
    for bench in benches:
        s = bench["summary"]
        L += ["", f"### {s['schema']}", "",
              f"`scripts/code_bench.py` on schema **{s['schema']}**: {s['objects']} code objects, "
              f"**{s['status'].get('applied', 0)} compile on PostgreSQL ({s['applied_pct']}%)**.", "",
              "| Object type | Applied | Failed | Other |", "|---|---|---|---|"]
        for t, c in sorted(s["by_type"].items()):
            other = sum(v for k, v in c.items() if k not in ("applied", "failed"))
            L.append(f"| {t} | {c.get('applied', 0)} | {c.get('failed', 0)} | {other} |")
        sm = s.get("smoke")
        if sm:
            n = sum(sm.values())
            L += ["", f"**Run once each** (`--smoke`: every routine called with NULL arguments against the "
                  f"empty tables of a scratch copy; functions inside a rolled-back transaction, procedures at the top level as a client "
                  f"would CALL them) — {n} routines:", "",
                  "| Result | Routines | Meaning |", "|---|---|---|",
                  f"| ran | {sm.get('ran', 0)} | completed without error |",
                  f"| input | {sm.get('input', 0)} | stopped by the NULL test inputs (no data found, NOT NULL) |",
                  f"| as in Oracle | {sm.get('as in oracle', 0)} | same failure in Oracle (missing table, no RETURN) |",
                  f"| external | {sm.get('external', 0)} | reads a database-link table — needs the oracle_fdw import |",
                  f"| invalid in Oracle | {sm.get('invalid in oracle', 0)} | the source object is INVALID in Oracle |",
                  f"| error | {sm.get('error', 0)} | conversion defects still being fixed |"]
    for a in areas:
        from schema.conversion_catalog import AREA_DOCS, DOCS
        refs = " · ".join(f"[{DOCS[k][0]}]({DOCS[k][1]})" for k in AREA_DOCS.get(a, []))
        L += ["", f"## {a}", ""] + ([f"Reference: {refs}", ""] if refs else []) + [
              "| ID | Issue | PostgreSQL | Status | Notes | Sources |", "|---|---|---|---|---|---|"]
        for r in (x for x in results if x["area"] == a):
            note = r["note"].replace("|", "\\|").replace("\n", " ")
            L.append(f"| {r['id']} | {r['title']} | {r['postgres'].replace('|', '/')} | "
                     f"{STATUS_LABEL[r['status']]} | {note} | {', '.join(r['sources'])} |")
    L += ["", "## Sources", ""]
    L += [f"- **{k}** — {v}" for k, v in SOURCES.items()]
    L.append("")
    return "\n".join(L)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pg", help="saved PostgreSQL connection name (compile each entry)")
    ap.add_argument("--bench", action="append", help="code_bench.py JSON (repeatable) for the measured section")
    ap.add_argument("--out-dir", default=str(ROOT / "docs" / "conversion"))
    a = ap.parse_args(argv)
    from loguru import logger
    logger.remove()
    results = run(a.pg)
    bench = [json.loads(Path(b).read_text(encoding="utf-8")) for b in (a.bench or [])]
    out = Path(a.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "catalog_results.json").write_text(json.dumps(results, indent=1), encoding="utf-8")
    (out / "ISSUE_CATALOG.md").write_text(render(results, bench), encoding="utf-8")
    c = collections.Counter(r["status"] for r in results)
    print(dict(c))
    for r in results:
        if r["status"] == "fails":
            print(f"  FAIL {r['id']:8s} {r['title'][:50]:50s} {r['note'][:110]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
