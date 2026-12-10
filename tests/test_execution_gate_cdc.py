"""v2.0 Stage 4 — the ``cdc_start`` / ``cdc_stop`` gate actions.

PostgreSQL is real (DBMIGRATE_PG_TEST_DSN, also set in CI). The CDC engine is
replaced by a small real process with the same outside behaviour: it writes
its pid and a RUNNING status into its run folder, watches control.json, and on
"stop" records a checkpoint row and exits. So the gate's process launch,
liveness, graceful stop and undo all run for real. The real engine against
Oracle is the last test, when DBMIGRATE_ORACLE_CDC_SOURCE is set
(``user/password@host:port/service``, DBMIGRATE_ORACLE_CDC_TABLE ``SCHEMA.TABLE``,
DBMIGRATE_PG_CDC_DSN for its target database)."""

from __future__ import annotations

import os
import re
import sys
import time
import uuid
from pathlib import Path

import pytest

from ai.execution_gate import ChangeProposal, Endpoints, ExecutionGate, PlanStore, default_actions
from ai.gate_data_actions import CdcStartAction, CdcStopAction

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")
live = pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")

FAKE_CDC = r'''
import json, os, sys, time
run_dir, dsn, link, mode = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
assert os.environ.get("SOURCE_PASSWORD") == "ora-secret"          # passed by environment
if mode == "fail":
    print("ORA-01031: insufficient privileges"); sys.exit(2)
open(os.path.join(run_dir, "pid"), "w").write(str(os.getpid()))
json.dump({"status": "RUNNING"}, open(os.path.join(run_dir, "status.json"), "w"))
ctl = os.path.join(run_dir, "control.json")
while True:
    if os.path.exists(ctl) and json.load(open(ctl)).get("action") == "stop":
        if mode != "hang":
            import psycopg2
            c = psycopg2.connect(dsn); cur = c.cursor()
            cur.execute("CREATE TABLE IF NOT EXISTS _cdc_checkpoint (link_name text PRIMARY KEY, "
                        "commit_scn numeric NOT NULL, restart_scn numeric, updated_at timestamptz)")
            cur.execute("INSERT INTO _cdc_checkpoint VALUES (%s, 777, NULL, now()) ON CONFLICT "
                        "(link_name) DO UPDATE SET commit_scn = 777", [link]); c.commit()
            json.dump({"status": "STOPPED"}, open(os.path.join(run_dir, "status.json"), "w"))
            sys.exit(0)
    time.sleep(0.2)
'''


@pytest.fixture
def env(tmp_path):
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    schema = f"zz_cdc_{uuid.uuid4().hex[:8]}"
    cur = conn.cursor()
    cur.execute(f'CREATE SCHEMA "{schema}"')
    cur.execute(f'CREATE TABLE "{schema}".account (id int PRIMARY KEY)')
    conn.autocommit = False
    fake = tmp_path / "fake_cdc.py"
    fake.write_text(FAKE_CDC, encoding="utf-8")
    ep = Endpoints(source={"host": "ora", "port": 1521, "database": f"svc_{schema}",
                           "username": "app", "password": "ora-secret"},
                   target={"host": "pg", "port": 5432, "database": "db", "username": "u",
                           "password": "pg-secret"})
    calls = []
    mode = {"v": "ok"}

    def command(self_action):
        def build(src, tables, tgt_schema, run_dir, start_scn):
            calls.append(start_scn)
            return [sys.executable, str(fake), str(run_dir), DSN,
                    self_action._link(src, tables), mode["v"]]
        return build

    def make(cls, **kw):
        a = cls(runs_root=tmp_path / "runs", preflight=lambda s, t: [], **kw)
        a._command = command(a)
        a.startup_seconds, a.stop_seconds = 20.0, 6.0
        return a

    start, stop = make(CdcStartAction), make(CdcStopAction)
    actions = default_actions()
    actions.update({"cdc_start": start, "cdc_stop": stop})
    gate = ExecutionGate(PlanStore(tmp_path / "plans"), actions=actions)
    yield dict(conn=conn, schema=schema, gate=gate, ep=ep, calls=calls, mode=mode,
               start=start, stop=stop, plans=tmp_path / "plans")
    for a in (start, stop):                       # never leave a process behind
        for d in (tmp_path / "runs").glob("*"):
            a._stop(d) if a._running(d) else None
    conn.rollback()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(f'DROP SCHEMA "{schema}" CASCADE')
    cur.execute("SELECT to_regclass('_cdc_checkpoint') IS NOT NULL")
    if cur.fetchone()[0]:
        cur.execute("DELETE FROM _cdc_checkpoint WHERE link_name LIKE 'oracle_to_pg_%%' AND commit_scn = 777")
    conn.close()


def _p(action, schema, **payload):
    return ChangeProposal(action, {"schema": schema},
                          dict({"source_schema": "SRC", "tables": ["ACCOUNT"]}, **payload),
                          "dev", "rakesh")


@pytest.mark.parametrize("payload,needle", [
    ({"start_scn": -5}, "positive integer"),
    ({"start_scn": "58935704"}, "positive integer"),
    ({"tables": ["A; DROP"]}, "not a plain table name"),
    ({"command": "rm -rf"}, "unknown payload field"),
])
def test_lint(payload, needle):
    p = ChangeProposal("cdc_start", {"schema": "app"},
                       dict({"source_schema": "SRC", "tables": ["A"]}, **payload), "dev", "r")
    assert any(needle in x for x in CdcStartAction().lint(p))


def test_actions_are_allowlisted():
    assert {"cdc_start", "cdc_stop"} <= set(default_actions())


@live
def test_first_start_needs_the_load_scn(env):
    plan = env["gate"].plan(_p("cdc_start", env["schema"]), env["conn"], env["ep"])
    assert plan.status == "denied" and "give start_scn" in plan.denied_reason


@live
def test_start_stop_resume_lifecycle(env):
    g, conn, schema, ep = env["gate"], env["conn"], env["schema"], env["ep"]
    plan = g.plan(_p("cdc_start", schema, start_scn=5000), conn, ep)
    assert plan.status == "ready", plan.denied_reason
    assert "ora-secret" not in (env["plans"] / f"{plan.plan_id}.json").read_text()
    r = g.execute(plan.plan_id, conn, "rakesh", ep)
    assert r.status == "executed", (r.detail, r.checks)
    assert env["calls"] == [5000] and "status RUNNING" in r.detail
    # a second start of the same stream is refused while it runs
    again = g.plan(_p("cdc_start", schema, start_scn=5001), conn, ep)
    assert "already running" in again.denied_reason

    sp = g.plan(_p("cdc_stop", schema), conn, ep)
    assert sp.status == "ready", sp.denied_reason
    r = g.execute(sp.plan_id, conn, "rakesh", ep)
    assert r.status == "executed", (r.detail, r.checks)
    assert "graceful" in r.detail and "applied through SCN 777" in r.checks[1].detail

    # it has a checkpoint now: an explicit SCN is refused, a plain start resumes
    bad = g.plan(_p("cdc_start", schema, start_scn=5000), conn, ep)
    assert "omit start_scn to resume" in bad.denied_reason
    plan2 = g.plan(_p("cdc_start", schema, label="resume"), conn, ep)
    assert "resume from checkpoint SCN 777" in "\n".join(plan2.preview["summary"])
    r = g.execute(plan2.plan_id, conn, "rakesh", ep)
    assert r.status == "executed" and env["calls"][-1] is None       # no --start-scn


@live
def test_start_that_fails_is_reported_with_the_log(env):
    env["mode"]["v"] = "fail"
    g = env["gate"]
    plan = g.plan(_p("cdc_start", env["schema"], start_scn=5000), env["conn"], env["ep"])
    r = g.execute(plan.plan_id, env["conn"], "rakesh", env["ep"])
    assert r.status == "failed" and not r.checks[0].ok
    assert "ORA-01031" in r.checks[0].detail or "ORA-01031" in r.detail


@live
def test_rollback_of_start_stops_the_stream(env):
    g, conn, schema, ep = env["gate"], env["conn"], env["schema"], env["ep"]
    plan = g.plan(_p("cdc_start", schema, start_scn=5000), conn, ep)
    assert g.execute(plan.plan_id, conn, "rakesh", ep).status == "executed"
    rb = g.rollback(plan.plan_id, conn, "rakesh", "", ep)
    assert rb.status in ("rolled_back", "rollback_unverified"), rb.detail
    assert "stopped pid" in rb.detail
    run_dir = Path(plan.preview["snapshot"]["run_dir"])
    assert not env["start"]._running(run_dir)


@live
def test_stop_when_not_running_is_refused_and_a_hung_stream_is_terminated(env):
    g, conn, schema, ep = env["gate"], env["conn"], env["schema"], env["ep"]
    assert "is not running" in g.plan(_p("cdc_stop", schema), conn, ep).denied_reason
    env["mode"]["v"] = "hang"
    plan = g.plan(_p("cdc_start", schema, start_scn=5000), conn, ep)
    assert g.execute(plan.plan_id, conn, "rakesh", ep).status == "executed"
    sp = g.plan(_p("cdc_stop", schema), conn, ep)
    r = g.execute(sp.plan_id, conn, "rakesh", ep)
    assert r.status == "executed" and "terminated" in r.detail     # said how it stopped
    assert r.checks[0].ok                                           # the process is gone
    assert "had not applied a change yet" in r.checks[1].detail     # no checkpoint: reported


@live
def test_plan_with_endpoints_missing_is_denied(env):
    plan = env["gate"].plan(_p("cdc_stop", env["schema"]), env["conn"], None)
    assert plan.status == "denied" and "connection settings" in plan.denied_reason


# ── the real CDC engine, Oracle -> PostgreSQL ────────────────────────────────

ORA = os.environ.get("DBMIGRATE_ORACLE_CDC_SOURCE")
ORA_TABLE = os.environ.get("DBMIGRATE_ORACLE_CDC_TABLE", "")
PG_CDC = os.environ.get("DBMIGRATE_PG_CDC_DSN")


@pytest.mark.skipif(not (ORA and "." in ORA_TABLE and PG_CDC),
                    reason="DBMIGRATE_ORACLE_CDC_SOURCE/_TABLE and DBMIGRATE_PG_CDC_DSN not set")
def test_real_cdc_replicates_an_insert(tmp_path):
    """Starts the real engine through the gate, inserts one row into the
    Oracle table, waits for it on PostgreSQL, stops the stream, then deletes
    the row on Oracle (CDC is stopped, so the delete is applied on the next
    start; the test removes it from PostgreSQL too)."""
    import oracledb
    import psycopg2
    from urllib.parse import urlparse
    m = re.match(r"(?P<u>[^/]+)/(?P<p>[^@]+)@(?P<h>[^:/]+):(?P<port>\d+)/(?P<svc>.+)", ORA)
    owner, table = ORA_TABLE.upper().split(".")
    pgu = urlparse(PG_CDC)
    ep = Endpoints(source=dict(host=m["h"], port=int(m["port"]), database=m["svc"],
                               username=m["u"], password=m["p"]),
                   target=dict(host=pgu.hostname, port=pgu.port or 5432, database=pgu.path[1:],
                               username=pgu.username, password=pgu.password))
    gate = ExecutionGate(PlanStore(tmp_path / "plans"),
                         actions={"cdc_start": CdcStartAction(runs_root=tmp_path / "runs"),
                                  "cdc_stop": CdcStopAction(runs_root=tmp_path / "runs")})
    pg = psycopg2.connect(PG_CDC)
    ora = oracledb.connect(user=m["u"], password=m["p"], host=m["h"], port=int(m["port"]),
                           service_name=m["svc"])
    oc = ora.cursor()
    oc.execute("SELECT CURRENT_SCN FROM V$DATABASE")
    scn = int(oc.fetchone()[0])
    payload = {"source_schema": owner, "tables": [table]}
    start = ChangeProposal("cdc_start", {"schema": owner.lower()}, dict(payload, start_scn=scn),
                           "dev", "rakesh")
    plan = gate.plan(start, pg, ep)
    if plan.status == "denied" and "omit start_scn" in plan.denied_reason:
        plan = gate.plan(ChangeProposal("cdc_start", {"schema": owner.lower()}, payload,
                                        "dev", "rakesh"), pg, ep)
    assert plan.status == "ready", plan.denied_reason
    marker = int(time.time())
    cols = []
    try:
        r = gate.execute(plan.plan_id, pg, "rakesh", ep)
        assert r.status == "executed", (r.detail, r.checks)
        oc.execute("SELECT column_name, data_type, nullable FROM all_tab_columns "
                   "WHERE owner = :1 AND table_name = :2 ORDER BY column_id", [owner, table])
        meta = oc.fetchall()
        cols = [c[0] for c in meta]
        # the first column carries the marker; other NOT NULL columns get a filler
        fill = {"NUMBER": 0, "DATE": None, "VARCHAR2": "gate-cdc-test", "CHAR": "g"}
        ins = [(meta[0][0], marker)] + [(n, fill.get(t, "g")) for n, t, nl in meta[1:] if nl == "N"]
        oc.execute(f'INSERT INTO "{owner}"."{table}" ({", ".join(chr(34) + n + chr(34) for n, _ in ins)}) '
                   f'VALUES ({", ".join(":" + str(i + 1) for i in range(len(ins)))})', [v for _, v in ins])
        ora.commit()
        cur = pg.cursor()
        deadline = time.monotonic() + 120
        found = False
        while time.monotonic() < deadline and not found:
            cur.execute(f'SELECT count(*) FROM "{owner.lower()}"."{table.lower()}" '
                        f'WHERE "{cols[0].lower()}" = %s', [marker])
            found = cur.fetchone()[0] == 1
            pg.rollback()
            time.sleep(2)
        assert found, "the inserted row did not reach PostgreSQL within 120 s"
    finally:
        stop = gate.plan(ChangeProposal("cdc_stop", {"schema": owner.lower()}, payload,
                                        "dev", "rakesh"), pg, ep)
        if stop.status == "ready":
            rs = gate.execute(stop.plan_id, pg, "rakesh", ep)
            assert rs.status == "executed", (rs.detail, rs.checks)
        if cols:
            oc.execute(f'DELETE FROM "{owner}"."{table}" WHERE "{cols[0]}" = :1', [marker])
            ora.commit()
            cur = pg.cursor()
            cur.execute(f'DELETE FROM "{owner.lower()}"."{table.lower()}" WHERE "{cols[0].lower()}" = %s',
                        [marker])
            pg.commit()
        ora.close()
        pg.close()
