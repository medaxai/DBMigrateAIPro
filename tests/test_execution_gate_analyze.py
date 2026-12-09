"""v2.0 Stage 4 — the ``analyze_tables`` gate action.

The fake reproduces the two PostgreSQL behaviours the action depends on,
both observed on PostgreSQL 17.3: the last-analyze time is written in place
(it survives a rollback), and statistics reads are cached per transaction
until ``pg_stat_clear_snapshot()``. The live test at the bottom runs the real
catalog SQL when DBMIGRATE_PG_TEST_DSN is set."""

from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

from ai.copilot.audit import AuditLog
from ai.execution_gate import (
    _AN_FRESH_SQL, _AN_IMPACT_SQL, _AN_SHAPE_SQL, AnalyzeTablesAction, ChangeProposal,
    ExecutionGate, PlanStore, Policy, default_actions,
)


class Cur:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def execute(self, sql, params=None):
        db = self.db
        db.log.append(sql)
        if sql == _AN_SHAPE_SQL:
            schema, tables = params
            self._rows = [(t, r["kind"], r["cols"]) for t, r in db.rels.items()
                          if t in tables and schema == "app"]
            return
        if sql == _AN_IMPACT_SQL:
            self._rows = [(t, r["tuples"], 8 << 20, r["last"], 100)
                          for t, r in db.rels.items() if t in params[1]]
            return
        if sql == _AN_FRESH_SQL:
            self._rows = [(t, db.cleared and db.analyzed_in.get(t) == db.txn)
                          for t, r in db.rels.items() if t in params[1]]
            return
        s = sql.strip()
        if db.fail_on and db.fail_on in s:
            raise RuntimeError("canceling statement due to statement timeout")
        if re.match(r"(?i)SET LOCAL statement_timeout", s):
            db.timeouts.append(int(s.split("=")[1]))
        elif s == "SELECT pg_stat_clear_snapshot()":
            db.cleared = True
        elif m := re.match(r"ANALYZE app\.(\w+)$", s):
            db.analyzed_in[m.group(1)] = db.txn      # in place: survives rollback
            db.pending_stats.add(m.group(1))
        else:
            raise AssertionError(f"fake does not understand: {s[:80]}")

    def fetchall(self):
        return list(self._rows)


class DB:
    def __init__(self):
        self.rels = {
            "orders": {"kind": "r", "cols": "id,customer_id,amount", "tuples": -1, "last": None},
            "customers": {"kind": "r", "cols": "id,name", "tuples": 2000,
                          "last": datetime(2026, 11, 20, 8, 30)},
            "sales": {"kind": "p", "cols": "id,sold_on", "tuples": -1, "last": None},
            "orders_v": {"kind": "v", "cols": "id", "tuples": -1, "last": None},
        }
        self.txn = 1
        self.cleared = False
        self.analyzed_in = {}
        self.stats, self.pending_stats = set(), set()
        self.fail_on = ""
        self.timeouts, self.log = [], []
        self.commits = 0

    def cursor(self):
        return Cur(self)

    def _end(self):
        self.txn += 1
        self.cleared = False

    def commit(self):
        self.stats |= self.pending_stats
        self.pending_stats = set()
        self.commits += 1
        self._end()

    def rollback(self):
        self.pending_stats = set()
        self._end()


class Clock:
    def __call__(self):
        return datetime(2026, 11, 26, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def gate(tmp_path):
    clock = Clock()
    return ExecutionGate(PlanStore(tmp_path / "plans"),
                         actions={"analyze_tables": AnalyzeTablesAction()},
                         policy=Policy(),
                         audit=AuditLog(tmp_path / "audit.log", session_id="s", clock=clock),
                         clock=clock)


def proposal(tables=("orders", "customers"), envname="dev", by="asha", schema="app", **extra):
    return ChangeProposal("analyze_tables", {"schema": schema},
                          {"tables": list(tables), **extra}, envname, by)


def test_registered_in_default_actions():
    assert "analyze_tables" in default_actions()


@pytest.mark.parametrize("tables, extra, why", [
    ([], {}, "non-empty list"),
    (["orders; DROP TABLE orders"], {}, "not a plain table name"),
    (["app.orders"], {}, "not a plain table name"),
    ([{"table": "orders"}], {}, "not a plain table name"),
    (["orders", "ORDERS"], {}, "listed twice"),
    (["orders"], {"sql": "VACUUM FULL"}, "unknown payload field"),
    (["orders"], {"label": "x'; DROP"}, "label must be"),
])
def test_lint_accepts_only_table_names(gate, tables, extra, why):
    plan = gate.plan(proposal(tables, **extra), DB())
    assert plan.status == "denied" and why in plan.denied_reason, plan.denied_reason


def test_bad_schema_denied(gate):
    assert "plain schema" in gate.plan(proposal(schema="app;x"), DB()).denied_reason


@pytest.mark.parametrize("tables, why", [
    (["ghost"], "not found in app: ghost"),
    (["orders_v"], "orders_v (v)"),
])
def test_preview_refuses_missing_or_views(gate, tables, why):
    assert why in gate.plan(proposal(tables), DB()).denied_reason


def test_plan_shows_sample_locks_and_staleness(gate):
    db = DB()
    plan = gate.plan(proposal(("orders", "customers", "sales")), db)
    assert plan.status == "ready", plan.denied_reason
    assert "orders (never analyzed, 8 MB, no statistics yet)" in plan.impact["detail"]
    assert "customers (~2,000 rows, 8 MB, last analyzed 2026-11-20 08:30)" in plan.impact["detail"]
    assert "30,000 rows per table" in plan.impact["reads"]
    assert "SHARE UPDATE EXCLUSIVE" in plan.impact["locks"]
    assert "analyze partitioned table app.sales and its partitions" in plan.preview["summary"]
    assert db.commits == 0 and not db.analyzed_in


def test_execute_analyzes_each_table_and_verifies_freshness(gate):
    db = DB()
    plan = gate.plan(proposal(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed", (r.detail, r.checks)
    assert [c.name for c in r.checks] == ["orders analyzed", "customers analyzed",
                                          "table definitions unchanged"]
    assert all(c.ok for c in r.checks)
    assert db.stats == {"orders", "customers"}
    assert db.timeouts == [3_600_000]
    assert gate.execute(plan.plan_id, db, "asha").status == "already_executed"


def test_postcondition_needs_the_snapshot_cleared(gate):
    """Without pg_stat_clear_snapshot the transaction sees its cached stats
    and every table looks unanalyzed — the check must not pass vacuously
    either way, so prove the action clears it."""
    db = DB()
    plan = gate.plan(proposal(), db)
    gate.execute(plan.plan_id, db, "asha")
    assert "SELECT pg_stat_clear_snapshot()" in db.log
    i = db.log.index("SELECT pg_stat_clear_snapshot()")
    assert db.log.index(_AN_FRESH_SQL) > i


def test_table_not_analyzed_fails_and_rolls_back(gate, monkeypatch):
    db = DB()
    plan = gate.plan(proposal(), db)
    real = Cur.execute

    def skip_customers(self, sql, params=None):
        if sql.strip() == "ANALYZE app.customers":
            self.db.log.append(sql)
            return
        real(self, sql, params)
    monkeypatch.setattr(Cur, "execute", skip_customers)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "customers analyzed" in r.detail
    assert r.rollback == "transaction rolled back; nothing was committed"
    assert db.stats == set() and db.commits == 0


def test_timeout_rolls_back_and_retry_is_not_stale(gate):
    db = DB()
    db.fail_on = "app.customers"
    plan = gate.plan(proposal(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "timeout" in r.detail
    assert db.stats == set()
    assert "orders" in db.analyzed_in          # written in place, like PostgreSQL
    db.fail_on = ""
    r = gate.execute(plan.plan_id, db, "asha")  # the in-place leftovers do not make it stale
    assert r.status == "executed", (r.detail, r.checks)


def test_column_added_after_approval_is_stale(gate):
    db = DB()
    plan = gate.plan(proposal(envname="prod"), db)
    assert gate.execute(plan.plan_id, db, "asha").status == "not_approved"
    assert gate.approve(plan.plan_id, "ravi", "dba").status == "approved"
    db.rels["orders"]["cols"] += ",note"
    assert gate.execute(plan.plan_id, db, "ravi").status == "stale"


def test_autoanalyze_after_approval_is_not_stale(gate):
    db = DB()
    plan = gate.plan(proposal(envname="prod"), db)
    gate.approve(plan.plan_id, "ravi", "dba")
    db.rels["orders"].update(tuples=1_000_000, last=datetime(2026, 11, 26, 8, 0))
    assert gate.execute(plan.plan_id, db, "ravi").status == "executed"


def test_rerun_needs_a_new_label(gate):
    db = DB()
    first = gate.plan(proposal(), db)
    gate.execute(first.plan_id, db, "asha")
    assert gate.plan(proposal(), db).plan_id == first.plan_id
    again = gate.plan(proposal(label="pre-cutover"), db)
    assert again.plan_id != first.plan_id and again.status == "ready"
    assert gate.execute(again.plan_id, db, "asha").status == "executed"


def test_post_commit_rollback_is_refused_honestly(gate):
    db = DB()
    plan = gate.plan(proposal(), db)
    gate.execute(plan.plan_id, db, "asha")
    r = gate.rollback(plan.plan_id, db, "asha", "")
    assert r.status == "rollback_failed"
    assert "cannot be restored" in r.detail and "sampled column values" in r.detail
    assert gate.store.load(plan.plan_id).status == "executed"


def test_payload_never_reaches_sql_as_text(gate, tmp_path):
    db = DB()
    gate.execute(gate.plan(proposal(label="post-load"), db).plan_id, db, "asha")
    assert [s for s in db.log if s.startswith("ANALYZE")] == ["ANALYZE app.orders",
                                                              "ANALYZE app.customers"]
    assert not any("post-load" in s for s in db.log)
    assert "gate.execute" in (tmp_path / "audit.log").read_text()


# ── live PostgreSQL (skips without DBMIGRATE_PG_TEST_DSN) ────────────────────

def test_live_postgres_analyze_and_refused_rollback(tmp_path):
    import os
    import uuid
    dsn = os.environ.get("DBMIGRATE_PG_TEST_DSN")
    if not dsn:
        pytest.skip("DBMIGRATE_PG_TEST_DSN not set")
    psycopg2 = pytest.importorskip("psycopg2")
    s = f"gate_an_{uuid.uuid4().hex[:8]}"
    conn = psycopg2.connect(dsn)
    cur = conn.cursor()
    cur.execute(f"CREATE SCHEMA {s}")
    cur.execute(f"CREATE TABLE {s}.orders (id int, amount numeric)")
    cur.execute(f"INSERT INTO {s}.orders SELECT g, g FROM generate_series(1, 5000) g")
    cur.execute(f"CREATE TABLE {s}.empty_t (id int)")
    cur.execute(f"CREATE TABLE {s}.sales (id int) PARTITION BY RANGE (id)")
    cur.execute(f"CREATE TABLE {s}.sales_1 PARTITION OF {s}.sales FOR VALUES FROM (0) TO (10000)")
    cur.execute(f"INSERT INTO {s}.sales SELECT g FROM generate_series(1, 300) g")
    cur.execute(f"CREATE VIEW {s}.orders_v AS SELECT id FROM {s}.orders")
    conn.commit()

    def stats():
        c = conn.cursor()
        c.execute("SELECT tablename, count(*) FROM pg_stats WHERE schemaname = %s "
                  "GROUP BY tablename", (s,))
        out = dict(c.fetchall())
        conn.rollback()
        return out

    try:
        g = ExecutionGate(PlanStore(tmp_path / "plans"), policy=Policy())
        assert "orders_v (v)" in g.plan(proposal(["orders_v"], schema=s), conn).denied_reason
        conn.rollback()

        plan = g.plan(proposal(("orders", "empty_t", "sales"), schema=s), conn)
        assert plan.status == "ready", plan.denied_reason
        assert "never analyzed" in plan.impact["detail"]
        conn.rollback()
        assert stats() == {}
        r = g.execute(plan.plan_id, conn, "asha")
        assert r.status == "executed", (r.detail, [(c.name, c.ok, c.detail) for c in r.checks])
        assert stats() == {"orders": 2, "sales": 1, "sales_1": 1}

        r = g.rollback(plan.plan_id, conn, "asha", "")
        assert r.status == "rollback_failed" and "cannot be restored" in r.detail
        assert stats() == {"orders": 2, "sales": 1, "sales_1": 1}
    finally:
        conn.rollback()
        conn.cursor().execute(f"DROP SCHEMA {s} CASCADE")
        conn.commit()
        conn.close()
