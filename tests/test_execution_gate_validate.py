"""v2.0 Stage 4 — the ``validate_constraints`` gate action.

The fake keeps constraints in a dict with real commit/rollback semantics, and
a table can be marked as holding rows that break a constraint, so VALIDATE
fails the way PostgreSQL does. The live test at the bottom runs the real
catalog SQL when DBMIGRATE_PG_TEST_DSN is set."""

from __future__ import annotations

import copy
import re
from datetime import datetime, timezone

import pytest

from ai.copilot.audit import AuditLog
from ai.execution_gate import (
    _AC_SIZE_SQL, _VC_STATE_SQL, ChangeProposal, ExecutionGate, PlanStore, Policy,
    ValidateConstraintsAction, default_actions,
)

FK_DEF = "FOREIGN KEY (customer_id) REFERENCES app.customers(id)"
CK_DEF = "CHECK ((amount >= (0)::numeric))"


class Cur:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def execute(self, sql, params=None):
        db, cat = self.db, self.db.pending
        db.log.append(sql)
        if sql == _VC_STATE_SQL:
            schema, tables = params
            self._rows = [(t, n, c["kind"], c["valid"],
                           c["def"] + ("" if c["valid"] else " NOT VALID"), c["ref"])
                          for (t, n), c in cat.items() if t in tables and schema == db.schema]
            return
        if sql == _AC_SIZE_SQL:
            self._rows = [(t, 5000, 16 << 20) for t in params[1]]
            return
        s = sql.strip()
        if db.fail_on and db.fail_on in s:
            raise RuntimeError("canceling statement due to statement timeout")
        if re.match(r"(?i)SET LOCAL statement_timeout", s):
            db.timeouts.append(int(s.split("=")[1]))
        elif m := re.match(r"ALTER TABLE app\.(\w+) VALIDATE CONSTRAINT (\w+)$", s):
            key = (m.group(1), m.group(2))
            if key in db.violations:
                raise RuntimeError(f'insert or update on table "{key[0]}" violates '
                                   f'foreign key constraint "{key[1]}"')
            cat[key]["valid"] = True
        elif m := re.match(r"ALTER TABLE app\.(\w+) DROP CONSTRAINT (\w+)$", s):
            db.dropped[(m.group(1), m.group(2))] = cat.pop((m.group(1), m.group(2)))
        elif m := re.match(r"ALTER TABLE app\.(\w+) ADD CONSTRAINT (\w+) (.+) NOT VALID$", s):
            old = db.dropped[(m.group(1), m.group(2))]
            cat[(m.group(1), m.group(2))] = {**old, "valid": False, "def": m.group(3)}
        else:
            raise AssertionError(f"fake does not understand: {s[:80]}")

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class DB:
    def __init__(self):
        self.schema = "app"
        self.committed = {
            ("orders", "orders_cust_fk"): {"kind": "f", "valid": False, "def": FK_DEF,
                                           "ref": "app.customers"},
            ("orders", "orders_amt_ck"): {"kind": "c", "valid": False, "def": CK_DEF, "ref": ""},
            ("orders", "orders_pk"): {"kind": "p", "valid": True, "def": "PRIMARY KEY (id)",
                                      "ref": ""},
        }
        self.pending = copy.deepcopy(self.committed)
        self.violations, self.dropped = set(), {}
        self.fail_on = ""
        self.timeouts, self.log = [], []
        self.commits = 0

    def cursor(self):
        return Cur(self)

    def commit(self):
        self.committed = copy.deepcopy(self.pending)
        self.commits += 1

    def rollback(self):
        self.pending = copy.deepcopy(self.committed)


class Clock:
    def __call__(self):
        return datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def gate(tmp_path):
    clock = Clock()
    return ExecutionGate(PlanStore(tmp_path / "plans"),
                         actions={"validate_constraints": ValidateConstraintsAction()},
                         policy=Policy(),
                         audit=AuditLog(tmp_path / "audit.log", session_id="s", clock=clock),
                         clock=clock)


BOTH = [{"table": "orders", "name": "orders_cust_fk"}, {"table": "orders", "name": "orders_amt_ck"}]


def proposal(items=None, envname="dev", by="asha", schema="app"):
    return ChangeProposal("validate_constraints", {"schema": schema},
                          {"constraints": list(BOTH if items is None else items)}, envname, by)


def test_registered_in_default_actions():
    assert "validate_constraints" in default_actions()


@pytest.mark.parametrize("items, why", [
    ([], "non-empty"),
    ([{"table": "orders", "name": "x; DROP TABLE orders"}], "not a plain identifier"),
    ([{"table": "orders", "name": "c", "sql": "DROP TABLE orders"}], "exactly {table, name}"),
    (["ALTER TABLE app.orders VALIDATE CONSTRAINT c"], "exactly {table, name}"),
    ([BOTH[0], BOTH[0]], "listed twice"),
])
def test_lint_accepts_only_identifier_pairs(gate, items, why):
    plan = gate.plan(proposal(items), DB())
    assert plan.status == "denied" and why in plan.denied_reason, plan.denied_reason


def test_bad_schema_denied(gate):
    assert "plain schema" in gate.plan(proposal(schema="app;x"), DB()).denied_reason


@pytest.mark.parametrize("item, why", [
    ({"table": "orders", "name": "ghost_fk"}, "has no constraint ghost_fk"),
    ({"table": "orders", "name": "orders_pk"}, "not a foreign key or check"),
])
def test_preview_refuses_missing_or_wrong_kind(gate, item, why):
    assert why in gate.plan(proposal([item]), DB()).denied_reason


def test_preview_refuses_already_valid(gate):
    db = DB()
    db.committed[("orders", "orders_amt_ck")]["valid"] = True
    db.rollback()
    assert "already valid" in gate.plan(proposal(), db).denied_reason


def test_plan_shows_light_locks_and_each_constraint(gate):
    db = DB()
    plan = gate.plan(proposal(), db)
    assert plan.status == "ready", plan.denied_reason
    assert "SHARE UPDATE EXCLUSIVE" in plan.impact["locks"]
    assert "orders (~5,000 rows, 16 MB)" in plan.impact["tables"]
    assert "validate foreign key orders_cust_fk on app.orders -> app.customers" in plan.preview["summary"]
    assert "validate check orders_amt_ck on app.orders" in plan.preview["summary"]
    assert db.commits == 0


def test_execute_validates_all_with_long_timeout(gate):
    db = DB()
    plan = gate.plan(proposal(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed", (r.detail, r.checks)
    assert all(c.ok for c in r.checks)
    assert db.committed[("orders", "orders_cust_fk")]["valid"] is True
    assert db.committed[("orders", "orders_amt_ck")]["valid"] is True
    assert db.timeouts == [3_600_000]
    assert gate.execute(plan.plan_id, db, "asha").status == "already_executed"


def test_one_violation_rolls_back_every_validation(gate):
    db = DB()
    db.violations.add(("orders", "orders_amt_ck"))
    r = gate.execute(gate.plan(proposal(), db).plan_id, db, "asha")
    assert r.status == "failed" and "orders_amt_ck" in r.detail
    assert r.rollback == "transaction rolled back; nothing was committed"
    assert db.committed[("orders", "orders_cust_fk")]["valid"] is False
    assert db.commits == 0


def test_timeout_rolls_back(gate):
    db = DB()
    db.fail_on = "orders_cust_fk"
    r = gate.execute(gate.plan(proposal(), db).plan_id, db, "asha")
    assert r.status == "failed" and "timeout" in r.detail
    assert not any(c["valid"] for k, c in db.committed.items() if k[1] != "orders_pk")


def test_postcondition_catches_an_unplanned_change(gate, monkeypatch):
    db = DB()
    plan = gate.plan(proposal([BOTH[0]]), db)
    real = Cur.execute

    def meddling(self, sql, params=None):       # someone validates the check meanwhile
        real(self, sql, params)
        if "VALIDATE CONSTRAINT orders_cust_fk" in sql:
            self.db.pending[("orders", "orders_amt_ck")]["valid"] = True
    monkeypatch.setattr(Cur, "execute", meddling)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "nothing else changed" in r.detail
    assert db.committed[("orders", "orders_cust_fk")]["valid"] is False


def test_drift_after_approval_is_stale(gate):
    db = DB()
    plan = gate.plan(proposal(envname="prod"), db)
    assert gate.execute(plan.plan_id, db, "asha").status == "not_approved"
    assert "second person" in gate.approve(plan.plan_id, "asha", "dba").detail
    assert gate.approve(plan.plan_id, "ravi", "dba").status == "approved"
    db.committed[("orders", "orders_cust_fk")]["def"] = "FOREIGN KEY (cust) REFERENCES app.c(id)"
    db.rollback()
    assert gate.execute(plan.plan_id, db, "ravi").status == "stale"


def test_post_commit_rollback_recreates_not_valid(gate):
    db = DB()
    plan = gate.plan(proposal(), db)
    assert gate.execute(plan.plan_id, db, "asha").status == "executed"
    r = gate.rollback(plan.plan_id, db, "asha", "")
    assert r.status == "rolled_back", r.detail
    assert db.committed[("orders", "orders_cust_fk")] == {
        "kind": "f", "valid": False, "def": FK_DEF, "ref": "app.customers"}
    assert db.committed[("orders", "orders_amt_ck")]["valid"] is False
    assert db.committed[("orders", "orders_pk")]["valid"] is True


def test_payload_never_reaches_sql_or_audit(gate, tmp_path):
    db = DB()
    gate.execute(gate.plan(proposal(), db).plan_id, db, "asha")
    executed = [s for s in db.log if s.startswith("ALTER")]
    assert executed == ["ALTER TABLE app.orders VALIDATE CONSTRAINT orders_cust_fk",
                        "ALTER TABLE app.orders VALIDATE CONSTRAINT orders_amt_ck"]
    text = (tmp_path / "audit.log").read_text()
    assert "gate.execute" in text and "REFERENCES" not in text


# ── live PostgreSQL (skips without DBMIGRATE_PG_TEST_DSN) ────────────────────

def test_live_postgres_validate_violate_and_rollback(tmp_path):
    import os
    import uuid
    dsn = os.environ.get("DBMIGRATE_PG_TEST_DSN")
    if not dsn:
        pytest.skip("DBMIGRATE_PG_TEST_DSN not set")
    psycopg2 = pytest.importorskip("psycopg2")
    s = f"gate_vc_{uuid.uuid4().hex[:8]}"
    conn = psycopg2.connect(dsn)
    cur = conn.cursor()
    cur.execute(f"CREATE SCHEMA {s}")
    cur.execute(f"CREATE TABLE {s}.customers (id int PRIMARY KEY)")
    cur.execute(f"CREATE TABLE {s}.orders (id int PRIMARY KEY, customer_id int, amount numeric)")
    cur.execute(f"INSERT INTO {s}.customers VALUES (1), (2)")
    cur.execute(f"INSERT INTO {s}.orders VALUES (10, 1, 5), (11, 2, 7), (12, 3, 1)")
    cur.execute(f"ALTER TABLE {s}.orders ADD CONSTRAINT orders_cust_fk FOREIGN KEY (customer_id) "
                f"REFERENCES {s}.customers (id) NOT VALID")
    cur.execute(f"ALTER TABLE {s}.orders ADD CONSTRAINT orders_amt_ck CHECK (amount >= 0) NOT VALID")
    conn.commit()

    def valid():
        c = conn.cursor()
        c.execute("SELECT conname, convalidated FROM pg_constraint c JOIN pg_namespace n "
                  "ON n.oid = c.connamespace WHERE n.nspname = %s AND contype IN ('f', 'c')", (s,))
        out = dict(c.fetchall())
        conn.rollback()
        return out

    try:
        g = ExecutionGate(PlanStore(tmp_path / "plans"), policy=Policy())
        plan = g.plan(proposal(schema=s), conn)
        assert plan.status == "ready", plan.denied_reason
        r = g.execute(plan.plan_id, conn, "asha")
        # order 12 has no customer: the FK fails and the check is not kept either
        assert r.status == "failed" and "orders_cust_fk" in r.detail, r.detail
        assert valid() == {"orders_cust_fk": False, "orders_amt_ck": False}

        conn.cursor().execute(f"DELETE FROM {s}.orders WHERE id = 12")
        conn.commit()
        plan = g.plan(proposal(schema=s), conn)
        r = g.execute(plan.plan_id, conn, "asha")
        assert r.status == "executed", (r.detail, r.checks)
        assert valid() == {"orders_cust_fk": True, "orders_amt_ck": True}

        r = g.rollback(plan.plan_id, conn, "asha", "")
        assert r.status == "rolled_back", r.detail
        assert valid() == {"orders_cust_fk": False, "orders_amt_ck": False}
    finally:
        conn.rollback()
        conn.cursor().execute(f"DROP SCHEMA {s} CASCADE")
        conn.commit()
        conn.close()
