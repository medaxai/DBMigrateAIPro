"""v2.0 Stage 4 — the ``cutover_check`` gate action (go / no-go).

PostgreSQL is real (DBMIGRATE_PG_TEST_DSN, also set in CI): the drain reads the
real ``_cdc_checkpoint`` row and counts real tables. Oracle is a stand-in that
records the heartbeat MERGE and answers ORA_ROWSCN and COUNT(*). The stream's
liveness is stubbed (the process lifecycle is covered by test_execution_gate_cdc).
The real engine on Oracle is the last test, when DBMIGRATE_ORACLE_CDC_SOURCE,
DBMIGRATE_ORACLE_CUTOVER_TABLES (``SCHEMA.T1,SCHEMA.HEARTBEAT``) and
DBMIGRATE_PG_CDC_DSN are set."""

from __future__ import annotations

import os
import re
import time
import uuid

import pytest

from ai.execution_gate import ChangeProposal, Endpoints, ExecutionGate, PlanStore, default_actions
from ai.gate_data_actions import CdcStartAction, CdcStopAction, CutoverCheckAction

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")
live = pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")


class FakeOracle:
    def __init__(self, counts, marker_scn=9000):
        self.counts, self.marker_scn, self.log = counts, marker_scn, []

    def cursor(self):
        return self

    def execute(self, sql, params=None, **kw):
        self.log.append(sql)
        if sql.startswith("MERGE INTO"):
            self._row = None
        elif "ORA_ROWSCN" in sql:
            self._row = (self.marker_scn,)
        elif m := re.match(r'SELECT COUNT\(\*\) FROM "SRC"\."(\w+)"$', sql):
            self._row = (self.counts[m.group(1)],)
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self._row

    def commit(self):
        self.log.append("COMMIT")

    def close(self):
        pass


@pytest.fixture
def env(tmp_path):
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    schema = f"zz_cut_{uuid.uuid4().hex[:8]}"
    cur = conn.cursor()
    cur.execute(f'CREATE SCHEMA "{schema}"')
    cur.execute(f'CREATE TABLE "{schema}".account (id int)')
    cur.execute(f'INSERT INTO "{schema}".account SELECT generate_series(1, 5)')
    cur.execute(f'CREATE TABLE "{schema}".dbm_heartbeat (marker_id int, beat_at timestamp, beats int)')
    cur.execute("CREATE TABLE IF NOT EXISTS _cdc_checkpoint (link_name text PRIMARY KEY, "
                "commit_scn numeric NOT NULL, restart_scn numeric, updated_at timestamptz)")
    conn.autocommit = False
    ep = Endpoints(source={"host": "ora", "port": 1521, "database": f"svc_{schema}",
                           "username": "app", "password": "ora-secret"},
                   target={"host": "pg", "port": 5432, "database": "db", "username": "u",
                           "password": "pg-secret"})
    links = []

    def make(oracle, running=True):
        a = CutoverCheckAction(runs_root=tmp_path / "runs", oracle_connect=lambda cfg: oracle,
                               poll_seconds=0.5)
        a._running = lambda run_dir: running
        a._pid = lambda run_dir: 4242 if running else None
        actions = default_actions()
        actions["cutover_check"] = a
        return a, ExecutionGate(PlanStore(tmp_path / "plans"), actions=actions)

    def set_checkpoint(action, scn):
        action.endpoints = ep
        link = action._link("SRC", ["ACCOUNT", "DBM_HEARTBEAT"])
        action.endpoints = None
        links.append(link)
        c = conn.cursor()
        c.execute("INSERT INTO _cdc_checkpoint VALUES (%s, %s, NULL, now()) ON CONFLICT (link_name) "
                  "DO UPDATE SET commit_scn = EXCLUDED.commit_scn", [link, scn])
        conn.commit()

    yield dict(conn=conn, schema=schema, ep=ep, make=make, set_checkpoint=set_checkpoint)
    conn.rollback()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(f'DROP SCHEMA "{schema}" CASCADE')
    for link in links:
        cur.execute("DELETE FROM _cdc_checkpoint WHERE link_name = %s", [link])
    conn.close()


def _p(schema, **payload):
    return ChangeProposal("cutover_check", {"schema": schema},
                          dict({"source_schema": "SRC", "tables": ["ACCOUNT", "DBM_HEARTBEAT"],
                                "heartbeat_table": "DBM_HEARTBEAT"}, **payload), "prod", "rakesh")


@pytest.mark.parametrize("payload,needle", [
    ({"heartbeat_table": None}, "drain cannot be decided"),
    ({"heartbeat_table": "OTHER"}, "must be one of the stream's tables"),
    ({"drain_seconds": 5}, "drain_seconds must be"),
    ({"drain_seconds": "900"}, "drain_seconds must be"),
])
def test_lint(payload, needle):
    p = _p("app", **payload)
    assert any(needle in x for x in CutoverCheckAction().lint(p))


def test_cutover_check_is_allowlisted():
    assert "cutover_check" in default_actions()


@live
def test_stream_not_running_is_refused(env):
    action, gate = env["make"](FakeOracle({"ACCOUNT": 5}), running=False)
    plan = gate.plan(_p(env["schema"]), env["conn"], env["ep"])
    assert plan.status == "denied" and "is not running" in plan.denied_reason


def _approve_and_run(gate, plan, env):
    assert plan.status == "awaiting_approval", plan.denied_reason      # production
    assert gate.approve(plan.plan_id, "dba-anna", "dba").status == "approved"
    return gate.execute(plan.plan_id, env["conn"], "rakesh", env["ep"])


@live
def test_go_when_drained_and_counts_match(env):
    ora = FakeOracle({"ACCOUNT": 5}, marker_scn=9000)
    action, gate = env["make"](ora)
    env["set_checkpoint"](action, 9000)
    r = _approve_and_run(gate, gate.plan(_p(env["schema"]), env["conn"], env["ep"]), env)
    assert r.status == "executed", (r.detail, r.checks)
    assert r.detail.startswith("GO: boundary SCN 9000")
    assert [c.ok for c in r.checks] == [True, True]
    assert any(q.startswith("MERGE INTO \"SRC\".\"DBM_HEARTBEAT\"") for q in ora.log) and "COMMIT" in ora.log


@live
def test_no_go_when_the_stream_has_not_drained(env):
    action, gate = env["make"](FakeOracle({"ACCOUNT": 5}, marker_scn=9000))
    env["set_checkpoint"](action, 8999)
    r = _approve_and_run(gate, gate.plan(_p(env["schema"], drain_seconds=10), env["conn"], env["ep"]),
                         env)
    assert r.status == "failed" and "CDC drained" in r.detail
    assert "1 SCN still to apply" in r.checks[0].detail and "Do NOT switch" in r.checks[0].detail
    assert r.rollback.startswith("compensated: nothing to undo")


@live
def test_no_go_when_a_count_differs(env):
    action, gate = env["make"](FakeOracle({"ACCOUNT": 6}, marker_scn=9000))
    env["set_checkpoint"](action, 9100)
    r = _approve_and_run(gate, gate.plan(_p(env["schema"]), env["conn"], env["ep"]), env)
    assert r.status == "failed" and "account row count" in r.detail
    assert r.checks[1].detail == "source 6, target 5"


@live
def test_production_needs_a_dba_other_than_the_requester(env):
    action, gate = env["make"](FakeOracle({"ACCOUNT": 5}))
    plan = gate.plan(_p(env["schema"]), env["conn"], env["ep"])
    assert gate.approve(plan.plan_id, "rakesh", "dba").status == "refused"
    assert gate.execute(plan.plan_id, env["conn"], "rakesh", env["ep"]).status == "not_approved"


# ── the real CDC engine on Oracle ────────────────────────────────────────────

ORA = os.environ.get("DBMIGRATE_ORACLE_CDC_SOURCE")
ORA_TABLES = os.environ.get("DBMIGRATE_ORACLE_CUTOVER_TABLES", "")
PG_CDC = os.environ.get("DBMIGRATE_PG_CDC_DSN")


@pytest.mark.skipif(not (ORA and "," in ORA_TABLES and PG_CDC),
                    reason="DBMIGRATE_ORACLE_CDC_SOURCE / _CUTOVER_TABLES / DBMIGRATE_PG_CDC_DSN not set")
def test_real_cutover_check(tmp_path):
    """cdc_start -> cutover_check (GO) -> cdc_stop on the real engine. The last
    listed table is the heartbeat table."""
    import oracledb
    import psycopg2
    from urllib.parse import urlparse
    m = re.match(r"(?P<u>[^/]+)/(?P<p>[^@]+)@(?P<h>[^:/]+):(?P<port>\d+)/(?P<svc>.+)", ORA)
    qualified = [t.strip().upper() for t in ORA_TABLES.split(",")]
    owner = qualified[0].split(".")[0]
    tables = [t.split(".")[1] for t in qualified]
    pgu = urlparse(PG_CDC)
    ep = Endpoints(source=dict(host=m["h"], port=int(m["port"]), database=m["svc"],
                               username=m["u"], password=m["p"]),
                   target=dict(host=pgu.hostname, port=pgu.port or 5432, database=pgu.path[1:],
                               username=pgu.username, password=pgu.password))
    runs = tmp_path / "runs"
    gate = ExecutionGate(PlanStore(tmp_path / "plans"),
                         actions={"cdc_start": CdcStartAction(runs_root=runs),
                                  "cdc_stop": CdcStopAction(runs_root=runs),
                                  "cutover_check": CutoverCheckAction(runs_root=runs)})
    pg = psycopg2.connect(PG_CDC)
    ora = oracledb.connect(user=m["u"], password=m["p"], host=m["h"], port=int(m["port"]),
                           service_name=m["svc"])
    oc = ora.cursor()
    oc.execute("SELECT CURRENT_SCN FROM V$DATABASE")
    scn = int(oc.fetchone()[0])
    ora.close()
    base = {"source_schema": owner, "tables": tables}
    tgt = {"schema": owner.lower()}
    plan = gate.plan(ChangeProposal("cdc_start", tgt, dict(base, start_scn=scn), "dev", "rakesh"), pg, ep)
    if plan.status == "denied" and "omit start_scn" in plan.denied_reason:
        plan = gate.plan(ChangeProposal("cdc_start", tgt, base, "dev", "rakesh"), pg, ep)
    assert plan.status == "ready", plan.denied_reason
    try:
        r = gate.execute(plan.plan_id, pg, "rakesh", ep)
        assert r.status == "executed", (r.detail, r.checks)
        cut = gate.plan(ChangeProposal("cutover_check", tgt, dict(base, heartbeat_table=tables[-1],
                                                                  drain_seconds=180),
                                       "dev", "rakesh"), pg, ep)
        assert cut.status == "ready", cut.denied_reason
        r = gate.execute(cut.plan_id, pg, "rakesh", ep)
        assert r.status == "executed" and r.detail.startswith("GO"), (r.detail, r.checks)
    finally:
        stop = gate.plan(ChangeProposal("cdc_stop", tgt, base, "dev", "rakesh"), pg, ep)
        if stop.status == "ready":
            gate.execute(stop.plan_id, pg, "rakesh", ep)
        pg.close()
