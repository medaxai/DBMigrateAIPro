"""v2.0 Stage 4 — the ``load_tables`` gate action.

PostgreSQL is real (DBMIGRATE_PG_TEST_DSN, also set in CI); the Oracle side
is a stand-in that answers the catalog and COUNT queries, and the loader is a
stand-in that inserts rows, so the gate's own SQL, transaction handling and
undo run for real. The full Oracle -> PostgreSQL path through the real loader
is the last test, when DBMIGRATE_ORACLE_LOAD_SOURCE is set
(``user/password@host:port/service`` and DBMIGRATE_ORACLE_LOAD_TABLE as
``SCHEMA.TABLE``)."""

from __future__ import annotations

import os
import re
import uuid

import pytest

from ai.execution_gate import ChangeProposal, Endpoints, ExecutionGate, PlanStore, default_actions
from ai.gate_data_actions import LoadTablesAction

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")
live = pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")

ENDPOINTS = Endpoints(source={"host": "ora", "port": 1521, "database": "svc", "username": "app",
                              "password": "secret-never-stored"},
                      target={"host": "pg", "port": 5432, "database": "db", "username": "u",
                              "password": "pg-secret"})


class FakeOracle:
    """Tables -> row counts; answers what the action asks Oracle."""

    def __init__(self, tables, scn=5000):
        self.tables, self.scn, self.queries = tables, scn, []

    def __call__(self, cfg):
        assert cfg["password"] == "secret-never-stored"
        return self

    def fetchone(self, sql, params=None):
        self.queries.append(sql)
        if "FROM all_tables" in sql:
            owner, name = params
            if name not in self.tables or owner != "SRC":
                return None
            return (self.tables[name],) if "num_rows" in sql else (1,)
        if "CURRENT_SCN" in sql:
            return (self.scn,)
        m = re.match(r'SELECT COUNT\(\*\) FROM "SRC"\."(\w+)"( AS OF SCN (\d+))?$', sql)
        if m:
            return (self.tables[m.group(1)],)
        raise AssertionError(sql)

    def disconnect(self):
        pass


@pytest.fixture
def pg():
    psycopg2 = pytest.importorskip("psycopg2")
    c = psycopg2.connect(DSN)
    c.autocommit = True
    schema = f"zz_load_{uuid.uuid4().hex[:8]}"
    cur = c.cursor()
    cur.execute(f'CREATE SCHEMA "{schema}"')
    cur.execute(f'CREATE TABLE "{schema}".account (id int PRIMARY KEY, name text)')
    cur.execute(f'CREATE TABLE "{schema}".txn (id int, account_id int REFERENCES "{schema}".account)')
    c.autocommit = False
    yield c, schema
    c.rollback()
    c.autocommit = True
    c.cursor().execute(f'DROP SCHEMA "{schema}" CASCADE')
    c.close()


def _loader(conn, rows=None, fail=None):
    """Inserts `rows[table]` rows (default: the source count) like the engine would."""
    calls = []

    def load(src_cfg, tgt_cfg, src_schema, table, tgt_schema, scn):
        calls.append((table, scn))
        if fail == table:
            return "ORA-01555: snapshot too old"
        n = rows.get(table) if rows else None
        n = SOURCE[table] if n is None else n
        cur = conn.cursor()
        if table == "ACCOUNT":
            cur.execute(f'INSERT INTO "{tgt_schema}".account SELECT g, \'a\' || g FROM generate_series(1, %s) g', [n])
        else:
            cur.execute(f'INSERT INTO "{tgt_schema}".txn SELECT g, 1 FROM generate_series(1, %s) g', [n])
        conn.commit()                       # the engine commits in batches
        return ""
    load.calls = calls
    return load


SOURCE = {"ACCOUNT": 5, "TXN": 12}


def _gate(tmp_path, action):
    actions = default_actions()
    actions["load_tables"] = action
    return ExecutionGate(PlanStore(tmp_path), actions=actions)


def _proposal(schema, tables=("ACCOUNT", "TXN"), **payload):
    return ChangeProposal("load_tables", {"schema": schema},
                          dict({"source_schema": "SRC", "tables": list(tables)}, **payload),
                          "dev", "rakesh", rationale="initial load")


# ── lint and endpoints (no database) ─────────────────────────────────────────

@pytest.mark.parametrize("payload,needle", [
    ({"source_schema": "SRC", "tables": []}, "non-empty list"),
    ({"source_schema": "SRC", "tables": ["A; DROP TABLE x"]}, "not a plain table name"),
    ({"source_schema": "SRC", "tables": ["A", "a"]}, "listed twice"),
    ({"source_schema": "SRC", "tables": ["A"], "sql": "DELETE"}, "unknown payload field"),
    ({"source_schema": "S-1", "tables": ["A"]}, "not a plain source schema"),
    ({"source_schema": "SRC", "tables": ["A"], "consistent": "yes"}, "true or false"),
])
def test_lint_takes_names_only(payload, needle):
    p = ChangeProposal("load_tables", {"schema": "app"}, payload, "dev", "r")
    assert any(needle in x for x in LoadTablesAction().lint(p))


def test_plan_without_endpoints_is_denied(tmp_path):
    plan = _gate(tmp_path, LoadTablesAction()).plan(_proposal("app"), conn=None)
    assert plan.status == "denied" and "connection settings from the operator" in plan.denied_reason


def test_load_tables_is_allowlisted():
    assert "load_tables" in default_actions()


# ── against PostgreSQL ───────────────────────────────────────────────────────

@live
def test_load_plan_execute_and_counts(pg, tmp_path):
    conn, schema = pg
    ora = FakeOracle(dict(SOURCE))
    loader = _loader(conn)
    gate = _gate(tmp_path, LoadTablesAction(loader=loader, oracle_connect=ora))
    plan = gate.plan(_proposal(schema), conn, ENDPOINTS)
    assert plan.status == "ready", plan.denied_reason
    assert plan.impact["source rows (optimizer estimate)"] == 17
    # the password is nowhere in the stored plan
    assert "secret" not in (tmp_path / f"{plan.plan_id}.json").read_text()
    r = gate.execute(plan.plan_id, conn, "rakesh", ENDPOINTS)
    assert r.status == "executed", (r.detail, r.checks, r.rollback)
    assert "at SCN 5000" in r.detail
    assert loader.calls == [("ACCOUNT", 5000), ("TXN", 5000)]          # one SCN for all
    assert [c.ok for c in r.checks] == [True, True]
    assert any('"SRC"."TXN" AS OF SCN 5000' in q for q in ora.queries)  # counted at that SCN
    # executes once
    assert gate.execute(plan.plan_id, conn, "rakesh", ENDPOINTS).status == "already_executed"


@live
def test_target_with_rows_or_missing_is_refused(pg, tmp_path):
    conn, schema = pg
    cur = conn.cursor()
    cur.execute(f'INSERT INTO "{schema}".account VALUES (1, \'x\')')
    conn.commit()
    gate = _gate(tmp_path, LoadTablesAction(loader=_loader(conn), oracle_connect=FakeOracle(dict(SOURCE))))
    plan = gate.plan(_proposal(schema), conn, ENDPOINTS)
    assert plan.status == "denied" and "already hold rows" in plan.denied_reason
    plan = gate.plan(_proposal(schema, tables=("NOPE",)), conn, ENDPOINTS)
    assert "not in the source schema SRC: NOPE" in plan.denied_reason
    gate2 = _gate(tmp_path, LoadTablesAction(loader=_loader(conn),
                                             oracle_connect=FakeOracle(dict(SOURCE, EXTRA=1))))
    plan = gate2.plan(_proposal(schema, tables=("EXTRA",)), conn, ENDPOINTS)
    assert "not in the target schema" in plan.denied_reason


@live
def test_count_mismatch_truncates_everything_loaded(pg, tmp_path):
    conn, schema = pg
    loader = _loader(conn, rows={"TXN": 11})                    # one row short
    gate = _gate(tmp_path, LoadTablesAction(loader=loader, oracle_connect=FakeOracle(dict(SOURCE))))
    plan = gate.plan(_proposal(schema), conn, ENDPOINTS)
    r = gate.execute(plan.plan_id, conn, "rakesh", ENDPOINTS)
    assert r.status == "failed" and "txn row count" in r.detail
    assert r.rollback.startswith("compensated: truncated 2 table(s)")
    cur = conn.cursor()
    cur.execute(f'SELECT (SELECT count(*) FROM "{schema}".account), (SELECT count(*) FROM "{schema}".txn)')
    assert cur.fetchone() == (0, 0)


@live
def test_loader_error_is_undone_and_reported(pg, tmp_path):
    conn, schema = pg
    gate = _gate(tmp_path, LoadTablesAction(loader=_loader(conn, fail="TXN"),
                                            oracle_connect=FakeOracle(dict(SOURCE))))
    plan = gate.plan(_proposal(schema), conn, ENDPOINTS)
    r = gate.execute(plan.plan_id, conn, "rakesh", ENDPOINTS)
    assert r.status == "failed" and "TXN: ORA-01555" in r.detail
    cur = conn.cursor()
    cur.execute(f'SELECT count(*) FROM "{schema}".account')
    assert cur.fetchone()[0] == 0


@live
def test_table_altered_after_approval_is_stale(pg, tmp_path):
    conn, schema = pg
    gate = _gate(tmp_path, LoadTablesAction(loader=_loader(conn), oracle_connect=FakeOracle(dict(SOURCE))))
    plan = gate.plan(_proposal(schema), conn, ENDPOINTS)
    conn.cursor().execute(f'ALTER TABLE "{schema}".txn ADD COLUMN note text')
    conn.commit()
    assert gate.execute(plan.plan_id, conn, "rakesh", ENDPOINTS).status == "stale"


@live
def test_other_source_makes_the_plan_stale(pg, tmp_path):
    conn, schema = pg
    gate = _gate(tmp_path, LoadTablesAction(loader=_loader(conn), oracle_connect=FakeOracle(dict(SOURCE))))
    plan = gate.plan(_proposal(schema), conn, ENDPOINTS)
    other = Endpoints(source=dict(ENDPOINTS.source, host="other-ora"), target=ENDPOINTS.target)
    assert gate.execute(plan.plan_id, conn, "rakesh", other).status == "stale"


@live
def test_rollback_after_commit_empties_and_proves_it(pg, tmp_path):
    conn, schema = pg
    gate = _gate(tmp_path, LoadTablesAction(loader=_loader(conn), oracle_connect=FakeOracle(dict(SOURCE))))
    plan = gate.plan(_proposal(schema, consistent=False), conn, ENDPOINTS)
    r = gate.execute(plan.plan_id, conn, "rakesh", ENDPOINTS)
    assert r.status == "executed" and "SCN" not in r.detail
    rb = gate.rollback(plan.plan_id, conn, "rakesh", "", ENDPOINTS)
    assert rb.status == "rolled_back" and rb.checks[0].ok
    # committed, seen from another session (the re-preview runs inside the undo's
    # transaction, and once discarded the TRUNCATE it had just verified)
    import psycopg2
    other = psycopg2.connect(DSN)
    cur = other.cursor()
    cur.execute(f'SELECT (SELECT count(*) FROM "{schema}".account), (SELECT count(*) FROM "{schema}".txn)')
    assert cur.fetchone() == (0, 0)
    other.close()


# ── Oracle -> PostgreSQL through the real loader ─────────────────────────────

ORA = os.environ.get("DBMIGRATE_ORACLE_LOAD_SOURCE")
ORA_TABLE = os.environ.get("DBMIGRATE_ORACLE_LOAD_TABLE", "")


@live
@pytest.mark.skipif(not (ORA and "." in ORA_TABLE), reason="DBMIGRATE_ORACLE_LOAD_SOURCE/_TABLE not set")
def test_real_oracle_load(tmp_path):
    """Read-only on Oracle. The target table is created LIKE the migrated one."""
    import psycopg2
    from urllib.parse import urlparse
    m = re.match(r"(?P<u>[^/]+)/(?P<p>[^@]+)@(?P<h>[^:/]+):(?P<port>\d+)/(?P<svc>.+)", ORA)
    src_schema, table = ORA_TABLE.upper().split(".")
    pgu = urlparse(DSN)
    ep = Endpoints(source=dict(host=m["h"], port=int(m["port"]), database=m["svc"],
                               username=m["u"], password=m["p"]),
                   target=dict(host=pgu.hostname, port=pgu.port or 5432, database=pgu.path[1:],
                               username=pgu.username, password=pgu.password))
    conn = psycopg2.connect(DSN)
    conn.autocommit = True
    schema = f"zz_oload_{uuid.uuid4().hex[:8]}"
    cur = conn.cursor()
    cur.execute(f'CREATE SCHEMA "{schema}"')
    try:
        # structure first, as the migration creates it (partitions included)
        from connectors import get_connector
        from core.engine import FlashMigrationEngine, MigrationConfig
        FlashMigrationEngine(MigrationConfig(
            source_connector_cls=get_connector("oracle"), source_config=dict(ep.source, schema=src_schema),
            source_schema=src_schema, source_table=table,
            target_connector_cls=get_connector("postgres"), target_config=dict(ep.target, schema=schema),
            target_schema=schema, target_table=table.lower(), source_db_type="oracle",
            target_db_type="postgres", schema_only=True, skip_post_data=True)).run()
        conn.autocommit = False
        gate = ExecutionGate(PlanStore(tmp_path))
        p = ChangeProposal("load_tables", {"schema": schema},
                           {"source_schema": src_schema, "tables": [table]}, "dev", "rakesh")
        plan = gate.plan(p, conn, ep)
        assert plan.status == "ready", plan.denied_reason
        r = gate.execute(plan.plan_id, conn, "rakesh", ep)
        assert r.status == "executed", (r.detail, r.checks, r.rollback)
        assert r.checks[0].ok and "SCN" in r.detail
    finally:
        conn.rollback()
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(f'DROP SCHEMA "{schema}" CASCADE')
        conn.close()
