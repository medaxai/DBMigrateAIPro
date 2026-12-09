"""Code-conversion bench: convert every PL/SQL object of an Oracle schema the
way a migration does, compile each one in a scratch PostgreSQL schema, and
record PostgreSQL's full verdict per object.

The scratch schema gets the target's table structures first (cloned with
LIKE from --tables-from, no rows), so routines see the same tables they will
see after a real migration. Each object is applied inside its own savepoint:
one failure never hides the next.

    python scripts/code_bench.py --oracle ORACLE_CONN --pg PG_CONN \
        --schema SCOTT --tables-from dbm_scott --out bench.json

Saved connection names come from the app's connection store. Output JSON:
{"summary": {...}, "objects": [{name, type, status, error, sql}]}.
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _connect(name: str, kind: str):
    from connectors import get_connector
    from connectors.base import ConnectionConfig
    from ui.connection_store import load_all, to_node_config
    nc = to_node_config({c["name"]: c for c in load_all()}[name])
    conn = get_connector(kind)(ConnectionConfig(
        **{k: nc.get(k) for k in ("host", "port", "database", "username", "password")}))
    conn.connect()
    return conn


def _register_gtts(pg, scratch: str, gtts: dict) -> None:
    """Make the cloned copies of Oracle's global temporary tables templates,
    as the schema migration does."""
    from schema.gtt import register_sql
    cur = pg._conn.cursor()
    for name, delete_rows in gtts.items():
        cur.execute("SELECT to_regclass(%s)", (f'"{scratch}"."{name.lower()}"',))
        if cur.fetchone()[0]:
            cur.execute(register_sql(scratch, name.lower(), delete_rows))
    pg._conn.commit()


def _clone_tables(pg, src_schema: str, scratch: str) -> int:
    cur = pg._conn.cursor()
    cur.execute(f'DROP SCHEMA IF EXISTS "{scratch}" CASCADE')
    cur.execute(f'CREATE SCHEMA "{scratch}"')
    n = 0
    if src_schema:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = %s", (src_schema,))
        for (t,) in cur.fetchall():
            cur.execute(f'CREATE TABLE "{scratch}"."{t}" (LIKE "{src_schema}"."{t}" '
                        f'INCLUDING DEFAULTS INCLUDING CONSTRAINTS)')
            n += 1
        cur.execute("SELECT sequencename FROM pg_sequences WHERE schemaname = %s", (src_schema,))
        for (s,) in cur.fetchall():
            cur.execute(f'CREATE SEQUENCE "{scratch}"."{s}"')
    pg._conn.commit()
    return n


def collect_objects(ora, schema: str) -> list[tuple[str, str, str]]:
    """[(name, type, source)] for every code object, in ALL_SOURCE order."""
    src = collections.defaultdict(list)
    for name, otype, text in ora.fetchall(
            "SELECT name, type, text FROM all_source WHERE owner = UPPER(:s) "
            "AND type IN ('TYPE','TYPE BODY','PROCEDURE','FUNCTION','TRIGGER',"
            "'PACKAGE','PACKAGE BODY') ORDER BY name, type, line", {"s": schema}):
        src[(name, otype)].append(text or "")
    return [(n, t, "".join(v)) for (n, t), v in src.items()]


def convert_all(objects, scratch: str, trigger_tables: dict, column_resolver=None,
                column_types=None, gtt_tables=(), cc_settings=None, synonyms=None) -> list[dict]:
    """Convert like ui.main_window.MigrationWorker._migrate_code_objects.
    Returns [{name, type, stmts: [sql], status, error, source}] (status
    pending/needs review; ``source`` is the Oracle text, absent for package
    routines, which have no standalone source)."""
    from schema.package_calls import package_routines, rewrite_package_calls
    from schema.transpiler import PLSQLTranspiler
    from schema.trigger_converter import convert_oracle_trigger, parse_oracle_trigger
    try:
        from schema.type_converter import build_catalog, convert_oracle_types
    except ImportError:                          # before type support existed
        build_catalog = convert_oracle_types = None
    from schema.package_converter import PackageConverter

    packages, standalone, types = {}, [], {}
    for name, otype, text in objects:
        if otype in ("PACKAGE", "PACKAGE BODY"):
            packages.setdefault(name, {})[otype] = text
        elif otype in ("TYPE", "TYPE BODY"):
            types.setdefault(name, {})[otype] = text
        else:
            standalone.append((name, otype, text))
    pkg_routines = {p: package_routines(parts.get("PACKAGE", ""), parts.get("PACKAGE BODY", ""))
                    for p, parts in packages.items()}
    from schema.compat_pack import with_search_path
    from schema.type_repair import repair as type_repair
    fix = lambda s: with_search_path(type_repair(rewrite_package_calls(s, pkg_routines, scratch),
                                                 column_types or {})[0], scratch, gtt_tables)
    out = []

    if types:
        if convert_oracle_types is None:
            for n in types:
                out.append(dict(name=n, type="TYPE", stmts=[], status="unsupported",
                                error="type conversion not implemented"))
        else:
            for n, stmts, err in convert_oracle_types(types, scratch):
                out.append(dict(name=n, type="TYPE", stmts=stmts,
                                status="pending" if stmts else "needs review", error=err or "",
                                source="\n/\n".join(v for v in types.get(n, {}).values())))

    catalog = build_catalog(types) if build_catalog else {}
    txn = PLSQLTranspiler.txn_procedures({n: t for n, o, t in standalone if o == "PROCEDURE"})
    tp = PLSQLTranspiler(type_catalog=catalog, txn_procedures=txn, synonyms=synonyms)
    cc_flags = None
    if cc_settings:                              # $IF: source version + each unit's PLSQL_CCFLAGS
        tp.oracle_version, cc_flags = cc_settings
    for name, otype, text in standalone:
        rec = dict(name=name, type=otype, stmts=[], status="pending", error="", source=text)
        try:
            if otype == "TRIGGER":
                if re.search(r"\bCOMPOUND\s+TRIGGER\b", text, re.I):
                    from schema.compound_trigger import convert_compound_trigger, parse_compound
                    pc_ = parse_compound(text)
                    tbl = trigger_tables.get(name.upper(), pc_[2] if pc_ else "").lower()
                    cstmts, cnotes = convert_compound_trigger(text, scratch, tbl, tp)
                    if cstmts is None:
                        rec.update(status="needs review", error="; ".join(cnotes))
                    else:
                        rec["stmts"] = [fix(s) for s in cstmts]
                else:
                    p = parse_oracle_trigger(text)
                    if p is None:
                        raise ValueError("unrecognised trigger source")
                    tbl = trigger_tables.get(name.upper(), p.table).lower()
                    rec["stmts"] = [fix(s) for s in convert_oracle_trigger(text, scratch, tbl)]
            else:
                if cc_flags is not None:
                    tp.ccflags = cc_flags.get(name.upper(), {})
                r = tp.transpile(text)
                if r.success and r.converted.strip():
                    rec["stmts"] = [fix(r.converted)]
                else:
                    rec.update(status="needs review",
                               error="; ".join(getattr(r, "blockers", []) or []) or "no output")
        except Exception as exc:
            rec.update(status="convert error", error=str(exc))
        out.append(rec)

    pc = PackageConverter()
    for pname, parts in packages.items():
        try:
            res = pc.convert(pname, parts.get("PACKAGE", ""), parts.get("PACKAGE BODY", ""),
                             target_schema=scratch, type_catalog=catalog,
                             column_resolver=column_resolver, synonyms=synonyms)
        except Exception as exc:
            out.append(dict(name=pname, type="PACKAGE", stmts=[], status="convert error", error=str(exc)))
            continue
        for rname, rsql in res.routines:
            out.append(dict(name=f"{pname}.{rname}", type="PACKAGE ROUTINE",
                            stmts=[fix(rsql)], status="pending", error=""))
        for ov in res.overloaded:
            out.append(dict(name=f"{pname}.{ov}", type="PACKAGE ROUTINE", stmts=[],
                            status="needs review", error="overload with identical PostgreSQL argument types"))
    return out


def apply_all(pg, scratch: str, recs: list[dict], nls_date_format: str = "DD-MON-RR") -> None:
    cur = pg._conn.cursor()
    cur.execute(f'SET search_path TO "{scratch}", public')
    from schema.compat_pack import install
    for problem in install(cur, nls_date_format=nls_date_format):          # what a migration installs first
        print("compat pack:", problem)
    # Types first, then routines/triggers — the order a migration must use.
    order = sorted(range(len(recs)), key=lambda i: recs[i]["type"] != "TYPE")
    for i in order:
        rec = recs[i]
        if rec["status"] != "pending":
            continue
        from schema.compat_pack import ensure_packages
        for problem in ensure_packages(cur, "\n".join(rec["stmts"])):    # DBMS_PIPE/ALERT/AQ when used
            print("package support:", problem)
        cur.execute("SAVEPOINT obj")
        try:
            for s in rec["stmts"]:
                cur.execute(s)
            cur.execute("RELEASE SAVEPOINT obj")
            rec["status"] = "applied"
        except Exception as exc:
            cur.execute("ROLLBACK TO SAVEPOINT obj")
            rec.update(status="failed", error=str(exc).strip())
    pg._conn.commit()


def smoke(pg, scratch: str) -> list[dict]:
    """Call every function in the scratch schema once, NULL for each argument,
    inside a rolled-back savepoint, against the (empty) cloned tables.

    PL/pgSQL only parses at CREATE time; unknown columns, missing functions,
    type mismatches and bad operators surface at run time. A NULL call
    reaches most of them: it runs every statement up to the first branch the
    NULLs skip. Errors that the NULL inputs themselves cause (no data found,
    a NOT NULL violation) are classified as "input" — not a conversion defect.
    """
    cur = pg._conn.cursor()
    cur.execute(f'SET search_path TO "{scratch}", public')
    cur.execute("SET statement_timeout = '5s'")
    cur.execute("""
        SELECT p.oid::regprocedure::text, p.proname, p.proretset, p.pronargs, p.prokind,
               -- a procedure is CALLed with every argument, OUT ones included
               coalesce(array_to_string(array(SELECT format_type(t, NULL)
                   FROM unnest(CASE WHEN p.prokind = 'p' AND p.proallargtypes IS NOT NULL
                                    THEN p.proallargtypes ELSE p.proargtypes::oid[] END) t), '|'), '')
          FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname = %s AND p.prokind IN ('f', 'p')
           AND p.prorettype <> 'trigger'::regtype
         ORDER BY 2""", (scratch,))
    procs = cur.fetchall()
    input_errors = ("no_data_found", "too_many_rows", "not_null_violation", "P0002", "P0003",
                    "23502", "22004", "raise_exception", "P0001", "U0", "UE", "query returned no rows",
                    "query returned more than one row", "null value", "57014")
    out = []
    for sig, name, retset, nargs, kind, argtypes in procs:
        types = [t for t in argtypes.split("|") if t] if nargs else []
        args = ", ".join(f"NULL::{t}" for t in types)
        if kind == "p":
            sql = f'CALL "{scratch}"."{name}"({args})'
        elif retset:
            sql = f'SELECT * FROM "{scratch}"."{name}"({args})'
        else:
            sql = f'SELECT "{scratch}"."{name}"({args})'
        # A procedure may COMMIT, which PostgreSQL allows only when CALL is
        # not inside a transaction block — run it the way a client would, in
        # autocommit (it can only touch the scratch schema's empty tables).
        top_level = kind == "p"
        if top_level:
            pg._conn.commit()
            pg._conn.autocommit = True
        else:
            cur.execute("SAVEPOINT s")
        try:
            cur.execute(sql)
            status, err, code = "ran", "", ""
        except Exception as exc:
            code = getattr(getattr(exc, "diag", None), "sqlstate", "") or ""
            err = str(exc).strip().splitlines()[0]
            status = "input" if any(k in code or k in err for k in input_errors) else "error"
            rel = re.match(r'relation "([^"]+)" does not exist', err)
            if rel and "." in rel.group(1):
                status = "external"        # a database-link table: needs the oracle_fdw import
            elif rel or "control reached end of function without RETURN" in err:
                status = "as in oracle"    # missing table / no RETURN fails in Oracle too (ORA-00942/06503)
        if top_level:
            pg._conn.autocommit = False
            cur.execute(f'SET search_path TO "{scratch}", public')
            cur.execute("SET statement_timeout = '5s'")
        else:
            cur.execute("ROLLBACK TO SAVEPOINT s")
        out.append(dict(routine=sig, status=status, sqlstate=code, error=err))
    pg._conn.rollback()
    return out


def ai_repair(pg, ora, a, recs, smoke_res, objects) -> list[dict]:
    """Run the AI repair agent on every genuine failure — compile failures and
    smoke-call errors — and report which got a sandbox-validated fix."""
    from ai.copilot.config import load_copilot_config
    from ai.providers.registry import build_provider
    from ai.repair_agent import RepairAgent, pg_sandbox
    from schema.compat_pack import search_path
    cfg = load_copilot_config()
    if cfg is None or cfg.provider in ("dbmigrateai", "mock"):
        print("ai-repair: no AI provider configured in the Copilot — skipped")
        return []
    try:
        provider = build_provider(cfg)
    except Exception as exc:
        print(f"ai-repair: provider not usable ({exc}) — skipped")
        return []
    try:
        from ai.copilot.kb import build_default_kb
        kb = build_default_kb()
    except Exception:
        kb = None
    agent = RepairAgent(provider, kb)
    sandbox = pg_sandbox(pg._conn.cursor(), search_path(a.scratch))
    src = {n.upper(): t for n, o, t in objects}
    todo = [(r["name"], r["stmts"][0], r["error"]) for r in recs
            if r["status"] == "failed" and r["type"] in ("PROCEDURE", "FUNCTION", "PACKAGE ROUTINE") and r["stmts"]]
    by_routine = {r["name"].lower(): r for r in recs}
    for s in smoke_res:
        if s["status"] == "error":
            nm = s["routine"].split("(")[0].split(".")[-1]
            rec = by_routine.get(nm)
            if rec and rec["stmts"]:
                todo.append((rec["name"], rec["stmts"][0], s["error"]))
    out = []
    for name, sql, err in todo:
        routine = name.split(".")[-1].lower() if "." not in name else \
            f"{name.split('.')[0].lower()}__{name.split('.')[-1].lower()}"
        res = agent.repair(routine, src.get(name.split(".")[0].upper(), ""), sql, err, sandbox)
        print(f"  ai-repair {res.summary()}")
        out.append(dict(name=name, status=res.status, explanation=res.explanation,
                        attempts=len(res.attempts), sql=res.sql))
    pg._conn.rollback()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--oracle", required=True, help="saved Oracle connection name")
    ap.add_argument("--pg", required=True, help="saved PostgreSQL connection name")
    ap.add_argument("--schema", required=True, help="Oracle schema")
    ap.add_argument("--tables-from", default="", help="PG schema whose tables are cloned (no rows)")
    ap.add_argument("--scratch", default="dbm_code_bench")
    ap.add_argument("--out", default="code_bench.json")
    ap.add_argument("--keep", action="store_true", help="keep the scratch schema")
    ap.add_argument("--smoke", action="store_true", help="also call every routine once (NULL args)")
    ap.add_argument("--ai-repair", action="store_true",
                    help="send failures to the AI repair agent (Copilot's configured provider)")
    a = ap.parse_args(argv)

    from loguru import logger
    logger.remove()
    t0 = time.time()
    ora, pg = _connect(a.oracle, "oracle"), _connect(a.pg, "postgres")
    job_res: list = []
    syn_res: list = []
    try:
        objects = collect_objects(ora, a.schema)
        trig_tables = dict(ora.fetchall("SELECT trigger_name, table_name FROM all_triggers "
                                        "WHERE owner = UPPER(:s)", {"s": a.schema}))
        n_tab = _clone_tables(pg, a.tables_from, a.scratch)
        from schema.gtt import oracle_gtt_tables
        gtts = oracle_gtt_tables(ora, a.schema)
        from schema.cond_compile import oracle_cc_settings
        cc = oracle_cc_settings(ora, a.schema)
        from schema.synonyms import code_map, read_synonyms
        syns = read_synonyms(ora, a.schema)
        from schema.package_types import make_column_resolver
        from schema.type_repair import load_column_types
        col_types = load_column_types(pg._conn.cursor(), a.scratch)
        recs = convert_all(objects, a.scratch, trig_tables, make_column_resolver(ora, a.schema),
                           col_types, gtts, cc, code_map(syns))
        from schema.compat_pack import source_nls_date_format
        # The migration's order: views before routines/triggers (an INSTEAD
        # OF trigger needs its view), and again after them for views that
        # call a function.
        from schema.view_converter import migrate_views
        from schema.compat_pack import install as _install
        _install(pg._conn.cursor(), nls_date_format=source_nls_date_format(ora))
        _register_gtts(pg, a.scratch, gtts)
        first = migrate_views(ora, pg._conn.cursor(), a.schema, a.scratch)
        pg._conn.commit()
        apply_all(pg, a.scratch, recs, source_nls_date_format(ora))
        retry = {v.name: v for v in migrate_views(ora, pg._conn.cursor(), a.schema, a.scratch,
                                                  only={v.name for v in first if v.status != "applied"})}
        pg._conn.commit()
        for vr in first:
            vr = retry.get(vr.name, vr)
            recs.append(dict(name=vr.name, type="VIEW", stmts=[vr.ddl], status=vr.status, error=vr.error))
        smoke_res = smoke(pg, a.scratch) if a.smoke else []
        from schema.synonyms import apply as _apply_syn
        syn_res = [dict(name=n, status=st, detail=m)
                   for n, st, m in _apply_syn(pg._conn.cursor(), syns, a.schema, a.scratch)]
        pg._conn.commit()
        # Scheduler jobs -> pg_cron (DBMS-07): kept apart from the object
        # counts so earlier runs stay comparable.
        from schema import scheduler_jobs as _sj
        job_res = [dict(name=n, status=st, detail=m) for n, st, m in
                   _sj.apply(pg._conn.cursor(), _sj.plan_jobs(_sj.read_oracle_jobs(ora, a.schema),
                                                             a.scratch, a.schema), a.scratch)]
        pg._conn.commit()
        # Objects Oracle itself marks INVALID do not work in the source
        # either; their failures are not conversion defects.
        invalid = {r[0].upper() for r in ora.fetchall(
            "SELECT object_name FROM all_objects WHERE owner = UPPER(:s) AND status = 'INVALID'",
            {"s": a.schema})}
        for r in recs:
            if r["status"] == "failed" and r["name"].split(".")[0].upper() in invalid:
                r["status"] = "invalid in oracle"
        for r in smoke_res:
            base = r["routine"].split("(")[0].split("__")[0].upper()
            if r["status"] == "error" and base in invalid:
                r["status"] = "invalid in oracle"
        ai_res = ai_repair(pg, ora, a, recs, smoke_res, objects) if a.ai_repair else []
        if not a.keep:
            pg.execute(f'DROP SCHEMA IF EXISTS "{a.scratch}" CASCADE')
    finally:
        ora.disconnect()
        pg.disconnect()

    by_type = collections.defaultdict(collections.Counter)
    for r in recs:
        by_type[r["type"]][r["status"]] += 1
    total = collections.Counter(r["status"] for r in recs)
    summary = {"schema": a.schema, "objects": len(recs), "tables_cloned": n_tab,
               "status": dict(total), "by_type": {k: dict(v) for k, v in by_type.items()},
               "applied_pct": round(100 * total["applied"] / max(len(recs), 1), 1),
               "seconds": round(time.time() - t0, 1)}
    if syn_res:
        summary["synonyms"] = dict(collections.Counter(r["status"] for r in syn_res))
    if job_res:
        summary["jobs"] = dict(collections.Counter(r["status"] for r in job_res))
    if smoke_res:
        summary["smoke"] = dict(collections.Counter(r["status"] for r in smoke_res))
    if a.ai_repair:
        summary["ai_repair"] = dict(collections.Counter(r["status"] for r in ai_res))
    Path(a.out).write_text(json.dumps({"summary": summary, "objects": recs, "smoke": smoke_res, "jobs": job_res,
                                       "synonyms": syn_res}, indent=1, default=str),
                           encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
