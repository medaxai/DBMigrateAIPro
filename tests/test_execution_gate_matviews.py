"""v2.0 Stage 4 — the ``refresh_matviews`` gate action.

The fake models what the action relies on, each observed on PostgreSQL 17.3:
REFRESH is transactional; both plain and CONCURRENTLY refresh rewrite the
view's pg_class row (so ``age(xmin) = 0`` inside the transaction); refreshing
a view that reads an empty materialized view fails; ``WITH NO DATA`` empties
a view again. The live test at the bottom runs the real catalog SQL when
DBMIGRATE_PG_TEST_DSN is set."""

from __future__ import annotations

import copy
import re
from datetime import datetime, timezone

import pytest

from ai.copilot.audit import AuditLog
from ai.execution_gate import (
    _MV_DEPS_SQL, _MV_DONE_SQL, _MV_IMPACT_SQL, _MV_SHAPE_SQL, ChangeProposal, ExecutionGate,
    PlanStore, Policy, RefreshMatviewsAction, default_actions,
)


class Cur:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def execute(self, sql, params=None):
        db = self.db
        rels = db.work
        db.log.append(sql)
        if sql == _MV_SHAPE_SQL:
            schema, names = params
            self._rows = [(n, r["kind"], r["kind"] == "m" and r["pop"], r["cols"], r["def"], r["uniq"])
                          for n, r in rels.items() if n in names and schema == "app"]
            return
        if sql == _MV_DEPS_SQL:
            self._rows = [(n, ns, ref, db.populated(ns, ref)) for n, r in rels.items()
                          if n in params[1] for ns, ref in r.get("deps", [])]
            return
        if sql == _MV_IMPACT_SQL:
            self._rows = [(n, r["tuples"], 16 << 20) for n, r in rels.items() if n in params[1]]
            return
        if sql == _MV_DONE_SQL:
            self._rows = [(n, r["pop"], r.get("xmin") == db.txn) for n, r in rels.items()
                          if n in params[1]]
            return
        s = sql.strip()
        if db.fail_on and db.fail_on in s:
            raise RuntimeError("canceling statement due to statement timeout")
        if re.match(r"(?i)SET LOCAL statement_timeout", s):
            db.timeouts.append(int(s.split("=")[1]))
        elif m := re.match(r"REFRESH MATERIALIZED VIEW( CONCURRENTLY)? app\.(\w+)( WITH NO DATA)?$", s):
            conc, name, nodata = m.groups()
            r = rels[name]
            if nodata:
                r["pop"] = False
            else:
                for ns, ref in r.get("deps", []):
                    if not db.populated(ns, ref):
                        raise RuntimeError(f'materialized view "{ref}" has not been populated')
                if conc and not (r["pop"] and r["uniq"]):
                    raise RuntimeError("cannot refresh materialized view concurrently")
                r["pop"] = True
            r["xmin"] = db.txn
            db.refreshed.append((name, bool(conc), bool(nodata)))
        else:
            raise AssertionError(f"fake does not understand: {s[:80]}")

    def fetchall(self):
        return list(self._rows)


class DB:
    def __init__(self):
        self.rels = {
            "mv_daily": {"kind": "m", "pop": False, "cols": "day,total", "def": "h1",
                         "uniq": True, "tuples": -1},
            "mv_monthly": {"kind": "m", "pop": False, "cols": "month,total", "def": "h2",
                           "uniq": False, "tuples": -1, "deps": [("app", "mv_daily")]},
            "mv_top": {"kind": "m", "pop": True, "cols": "id,score", "def": "h3",
                       "uniq": True, "tuples": 500},
            "orders": {"kind": "r", "pop": False, "cols": "id", "def": "", "uniq": True,
                       "tuples": 10},
            "mv_ref_other": {"kind": "m", "pop": False, "cols": "x", "def": "h4",
                             "uniq": False, "tuples": -1, "deps": [("rpt", "mv_base")]},
        }
        self.other = {("rpt", "mv_base"): False}
        self.work = copy.deepcopy(self.rels)
        self.txn = 1
        self.fail_on = ""
        self.timeouts, self.log, self.refreshed = [], [], []
        self.commits = 0

    def populated(self, ns, ref):
        if ns == "app":
            return self.work[ref]["pop"]
        return self.other[(ns, ref)]

    def cursor(self):
        return Cur(self)

    def commit(self):
        self.rels = copy.deepcopy(self.work)
        self.commits += 1
        self.txn += 1

    def rollback(self):
        self.work = copy.deepcopy(self.rels)
        self.txn += 1

    def set(self, name, **kw):          # an out-of-band change, committed
        self.rels[name].update(kw)
        self.work = copy.deepcopy(self.rels)


class Clock:
    def __call__(self):
        return datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def gate(tmp_path):
    clock = Clock()
    return ExecutionGate(PlanStore(tmp_path / "plans"),
                         actions={"refresh_matviews": RefreshMatviewsAction()},
                         policy=Policy(),
                         audit=AuditLog(tmp_path / "audit.log", session_id="s", clock=clock),
                         clock=clock)


def proposal(views=("mv_monthly", "mv_daily"), envname="dev", by="asha", schema="app", **extra):
    return ChangeProposal("refresh_matviews", {"schema": schema},
                          {"views": list(views), **extra}, envname, by)


def test_registered_in_default_actions():
    assert "refresh_matviews" in default_actions()


@pytest.mark.parametrize("views, extra, why", [
    ([], {}, "non-empty list"),
    (["mv_daily; DROP TABLE orders"], {}, "not a plain view name"),
    (["app.mv_daily"], {}, "not a plain view name"),
    ([{"view": "mv_daily"}], {}, "not a plain view name"),
    (["mv_daily", "MV_DAILY"], {}, "listed twice"),
    (["mv_daily"], {"sql": "TRUNCATE orders"}, "unknown payload field"),
    (["mv_daily"], {"label": "x'; DROP"}, "label must be"),
    (["mv_daily"], {"concurrently": "yes"}, "true or false"),
])
def test_lint_accepts_only_view_names(gate, views, extra, why):
    plan = gate.plan(proposal(views, **extra), DB())
    assert plan.status == "denied" and why in plan.denied_reason, plan.denied_reason


def test_bad_schema_denied(gate):
    assert "plain schema" in gate.plan(proposal(schema="app;x"), DB()).denied_reason


@pytest.mark.parametrize("views, extra, why", [
    (["ghost"], {}, "not found in app: ghost"),
    (["orders"], {}, "not a materialized view: orders (r)"),
    (["mv_monthly"], {}, "mv_monthly reads app.mv_daily"),
    (["mv_ref_other"], {}, "mv_ref_other reads rpt.mv_base"),
    (["mv_daily"], {"concurrently": True}, "already holds rows"),
])
def test_preview_refuses_what_would_fail(gate, views, extra, why):
    plan = gate.plan(proposal(views, **extra), DB())
    assert plan.status == "denied" and why in plan.denied_reason, plan.denied_reason


def test_concurrently_needs_a_unique_index(gate):
    db = DB()
    db.set("mv_monthly", pop=True)
    db.set("mv_daily", pop=True)
    why = gate.plan(proposal(concurrently=True), db).denied_reason
    assert "unique index" in why and "mv_monthly" in why and "mv_daily" not in why.split(":")[-1]


def test_plan_orders_by_dependency_and_states_locks(gate):
    db = DB()
    plan = gate.plan(proposal(("mv_monthly", "mv_daily", "mv_top")), db)
    assert plan.status == "ready", plan.denied_reason
    assert plan.preview["summary"] == [
        "refresh materialized view app.mv_daily (empty, populate)",
        "refresh materialized view app.mv_monthly (empty, populate; after mv_daily)",
        "refresh materialized view app.mv_top (holds rows, refresh)",
    ]
    assert "mv_daily (no rows yet, 16 MB)" in plan.impact["detail"]
    assert "mv_top (~500 rows, 16 MB)" in plan.impact["detail"]
    assert "ACCESS EXCLUSIVE" in plan.impact["locks"]
    assert db.refreshed == [] and db.commits == 0


def test_execute_refreshes_in_order_and_verifies(gate):
    db = DB()
    plan = gate.plan(proposal(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed", (r.detail, r.checks)
    assert [x[0] for x in db.refreshed] == ["mv_daily", "mv_monthly"]
    assert [c.name for c in r.checks] == ["mv_monthly refreshed", "mv_daily refreshed",
                                          "view definitions unchanged"]
    assert all(c.ok for c in r.checks)
    assert db.rels["mv_daily"]["pop"] and db.rels["mv_monthly"]["pop"]
    assert db.timeouts == [3_600_000]
    assert gate.execute(plan.plan_id, db, "asha").status == "already_executed"


def test_concurrent_refresh_of_populated_view(gate):
    db = DB()
    plan = gate.plan(proposal(["mv_top"], concurrently=True), db)
    assert plan.status == "ready", plan.denied_reason
    assert "queries keep reading" in plan.impact["locks"]
    assert gate.execute(plan.plan_id, db, "asha").status == "executed"
    assert db.refreshed == [("mv_top", True, False)]


def test_refresh_that_did_not_happen_fails_the_check(gate, monkeypatch):
    db = DB()
    plan = gate.plan(proposal(["mv_top"]), db)
    real = Cur.execute

    def skip(self, sql, params=None):
        if sql.strip().startswith("REFRESH"):
            self.db.log.append(sql)
            return
        real(self, sql, params)
    monkeypatch.setattr(Cur, "execute", skip)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "mv_top refreshed" in r.detail
    assert [c.detail for c in r.checks if not c.ok] == ["not rewritten by this transaction"]
    assert r.rollback == "transaction rolled back; nothing was committed"


def test_timeout_rolls_everything_back_and_retry_works(gate):
    db = DB()
    db.fail_on = "app.mv_monthly"
    plan = gate.plan(proposal(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "timeout" in r.detail
    assert not db.rels["mv_daily"]["pop"]          # the earlier refresh rolled back too
    db.fail_on = ""
    assert gate.execute(plan.plan_id, db, "asha").status == "executed"


def test_definition_change_after_approval_is_stale(gate):
    db = DB()
    plan = gate.plan(proposal(envname="prod"), db)
    assert gate.execute(plan.plan_id, db, "asha").status == "not_approved"
    assert gate.approve(plan.plan_id, "ravi", "dba").status == "approved"
    db.set("mv_daily", **{"def": "h1-changed"})
    assert gate.execute(plan.plan_id, db, "ravi").status == "stale"


def test_out_of_band_population_after_approval_is_stale(gate):
    """Whether a view held rows decides whether this plan can be undone, so a
    change to it is a change to what was approved."""
    db = DB()
    plan = gate.plan(proposal(envname="prod"), db)
    gate.approve(plan.plan_id, "ravi", "dba")
    db.set("mv_daily", pop=True)
    assert gate.execute(plan.plan_id, db, "ravi").status == "stale"


def test_rollback_of_previously_empty_views_is_proved(gate):
    db = DB()
    plan = gate.plan(proposal(), db)
    gate.execute(plan.plan_id, db, "asha")
    r = gate.rollback(plan.plan_id, db, "asha", "")
    assert r.status == "rolled_back", (r.detail, r.checks)
    assert "WITH NO DATA" in r.detail
    assert [x[0] for x in db.refreshed[-2:]] == ["mv_monthly", "mv_daily"]   # reverse order
    assert not db.rels["mv_daily"]["pop"] and not db.rels["mv_monthly"]["pop"]
    assert gate.store.load(plan.plan_id).status == "rolled_back"


def test_rollback_refused_when_a_view_held_rows(gate):
    db = DB()
    plan = gate.plan(proposal(("mv_daily", "mv_top")), db)
    gate.execute(plan.plan_id, db, "asha")
    r = gate.rollback(plan.plan_id, db, "asha", "")
    assert r.status == "rollback_failed"
    assert "cannot restore mv_top" in r.detail and "business data" in r.detail
    assert db.rels["mv_daily"]["pop"]              # nothing half-undone
    assert gate.store.load(plan.plan_id).status == "executed"


def test_rerun_of_populated_views_needs_a_new_label(gate):
    db = DB()
    first = gate.plan(proposal(["mv_top"]), db)
    gate.execute(first.plan_id, db, "asha")
    assert gate.plan(proposal(["mv_top"]), db).plan_id == first.plan_id
    again = gate.plan(proposal(["mv_top"], label="after cdc catch-up"), db)
    assert again.plan_id != first.plan_id
    assert gate.execute(again.plan_id, db, "asha").status == "executed"


def test_payload_never_reaches_sql_as_text(gate, tmp_path):
    db = DB()
    gate.execute(gate.plan(proposal(label="post-load"), db).plan_id, db, "asha")
    assert [s for s in db.log if s.startswith("REFRESH")] == [
        "REFRESH MATERIALIZED VIEW app.mv_daily", "REFRESH MATERIALIZED VIEW app.mv_monthly"]
    assert not any("post-load" in s for s in db.log)
    assert "gate.execute" in (tmp_path / "audit.log").read_text()


# ── live PostgreSQL (skips without DBMIGRATE_PG_TEST_DSN) ────────────────────

def test_live_postgres_refresh_order_and_rollback(tmp_path):
    import os
    import uuid
    dsn = os.environ.get("DBMIGRATE_PG_TEST_DSN")
    if not dsn:
        pytest.skip("DBMIGRATE_PG_TEST_DSN not set")
    psycopg2 = pytest.importorskip("psycopg2")
    s = f"gate_mv_{uuid.uuid4().hex[:8]}"
    conn = psycopg2.connect(dsn)
    cur = conn.cursor()
    cur.execute(f"CREATE SCHEMA {s}")
    cur.execute(f"CREATE TABLE {s}.orders (id int, day date, amount numeric)")
    cur.execute(f"INSERT INTO {s}.orders SELECT g, date '2026-01-01' + g % 60, g "
                f"FROM generate_series(1, 3000) g")
    cur.execute(f"CREATE MATERIALIZED VIEW {s}.mv_daily AS SELECT day, sum(amount) total "
                f"FROM {s}.orders GROUP BY day WITH NO DATA")
    cur.execute(f"CREATE UNIQUE INDEX ON {s}.mv_daily (day)")
    cur.execute(f"CREATE MATERIALIZED VIEW {s}.mv_monthly AS SELECT date_trunc('month', day) m, "
                f"sum(total) total FROM {s}.mv_daily GROUP BY 1 WITH NO DATA")
    conn.commit()

    def populated():
        c = conn.cursor()
        c.execute("SELECT matviewname, ispopulated FROM pg_matviews WHERE schemaname = %s", (s,))
        out = dict(c.fetchall())
        conn.rollback()
        return out

    try:
        g = ExecutionGate(PlanStore(tmp_path / "plans"), policy=Policy())
        assert "mv_monthly reads" in g.plan(proposal(["mv_monthly"], schema=s), conn).denied_reason
        conn.rollback()
        assert "unique index" in g.plan(proposal(["mv_monthly"], schema=s, concurrently=True),
                                        conn).denied_reason
        conn.rollback()

        plan = g.plan(proposal(("mv_monthly", "mv_daily"), schema=s), conn)
        assert plan.status == "ready", plan.denied_reason
        assert plan.preview["snapshot"]["order"] == ["mv_daily", "mv_monthly"]
        conn.rollback()
        r = g.execute(plan.plan_id, conn, "asha")
        assert r.status == "executed", (r.detail, [(c.name, c.ok, c.detail) for c in r.checks])
        assert populated() == {"mv_daily": True, "mv_monthly": True}

        conc = g.plan(proposal(["mv_daily"], schema=s, concurrently=True), conn)
        assert conc.status == "ready", conc.denied_reason
        conn.rollback()
        r = g.execute(conc.plan_id, conn, "asha")
        assert r.status == "executed", (r.detail, [(c.name, c.ok, c.detail) for c in r.checks])
        assert "cannot restore mv_daily" in g.rollback(conc.plan_id, conn, "asha", "").detail

        r = g.rollback(plan.plan_id, conn, "asha", "")
        assert r.status == "rolled_back", (r.detail, r.checks)
        assert populated() == {"mv_daily": False, "mv_monthly": False}
    finally:
        conn.rollback()
        conn.cursor().execute(f"DROP SCHEMA {s} CASCADE")
        conn.commit()
        conn.close()
