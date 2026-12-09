"""v2.0 Stage 4 — the ``apply_constraints`` gate action.

Driven by a small catalog fake with real commit/rollback semantics: tables,
indexes and constraints live in a dict that is copied on commit and restored
on rollback, and a table can be marked as holding data that violates a key,
so ADD CONSTRAINT fails the way PostgreSQL does."""

from __future__ import annotations

import copy
import re
from datetime import datetime, timezone

import pytest

from ai.copilot.audit import AuditLog
from ai.execution_gate import (
    _AC_RELS_SQL, _AC_SIZE_SQL, _AC_STATE_SQL, ApplyConstraintsAction, ChangeProposal,
    ExecutionGate, PlanStore, Policy, default_actions,
)


class CatalogCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def execute(self, sql, params=None):
        db = self.db
        db.log.append(sql)
        cat = db.pending
        if sql == _AC_RELS_SQL:
            schema, names = params
            rels = {t: "r" for t in cat["tables"]}
            rels.update({n: "i" for (_t, n) in cat["indexes"]})
            self._rows = [(n, rels[n]) for n in names if n in rels and schema == db.schema]
            return
        if sql == _AC_STATE_SQL:
            schema, tables, _s2, _t2 = params
            rows = [(t, "index", n, v) for (t, n), v in cat["indexes"].items() if t in tables]
            rows += [(t, "constraint", n, v) for (t, n), v in cat["constraints"].items() if t in tables]
            self._rows = rows if schema == db.schema else []
            return
        if sql == _AC_SIZE_SQL:
            _schema, tables = params
            self._rows = [(t, 1000, 8 << 20) for t in tables if t in cat["tables"]]
            return
        s = sql.strip()
        if db.fail_on and db.fail_on in s:
            raise RuntimeError(f"canceling statement due to statement timeout ({db.fail_on})")
        if re.match(r"(?i)SET LOCAL statement_timeout", s):
            db.timeouts.append(int(s.split("=")[1]))
        elif re.match(r"(?i)SET LOCAL search_path TO \w+$", s):
            db.search_path = s.split()[-1]
        elif m := re.match(r"(?is)CREATE\s+(UNIQUE\s+)?INDEX\s+(\w+)\s+ON\s+(?:\w+\.)?(\w+)", s):
            t, n = m.group(3).lower(), m.group(2).lower()
            if m.group(1) and t in db.dupes:
                raise RuntimeError(f'could not create unique index "{n}"')
            cat["indexes"][(t, n)] = True
        elif m := re.match(r"(?is)ALTER\s+TABLE\s+(?:\w+\.)?(\w+)\s+ADD\s+CONSTRAINT\s+(\w+)\s+(PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK)", s):
            t, n, kind = m.group(1).lower(), m.group(2).lower(), m.group(3).upper()
            not_valid = bool(re.search(r"(?i)NOT\s+VALID$", s))
            if t in db.violations and not not_valid:
                raise RuntimeError(f'insert or update on table "{t}" violates constraint "{n}"')
            cat["constraints"][(t, n)] = not not_valid
            if kind.startswith(("PRIMARY", "UNIQUE")):
                cat["indexes"][(t, n)] = True
        elif m := re.match(r"(?i)DROP INDEX IF EXISTS \w+\.(\w+)$", s):
            for k in [k for k in cat["indexes"] if k[1] == m.group(1)]:
                del cat["indexes"][k]
        elif m := re.match(r"(?i)ALTER TABLE \w+\.(\w+) DROP CONSTRAINT IF EXISTS (\w+)$", s):
            cat["constraints"].pop((m.group(1), m.group(2)), None)
            cat["indexes"].pop((m.group(1), m.group(2)), None)
        else:
            raise AssertionError(f"fake does not understand: {s[:80]}")

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class CatalogPG:
    def __init__(self, tables=("orders", "customers"), schema="app"):
        self.schema = schema
        self.committed = {"tables": set(tables), "indexes": {}, "constraints": {}}
        self.pending = copy.deepcopy(self.committed)
        self.violations, self.dupes = set(), set()
        self.fail_on = ""
        self.timeouts, self.log = [], []
        self.commits = 0

    def cursor(self):
        return CatalogCursor(self)

    def commit(self):
        self.committed = copy.deepcopy(self.pending)
        self.commits += 1

    def rollback(self):
        self.pending = copy.deepcopy(self.committed)

    def close(self):
        pass


class Clock:
    def __init__(self):
        self.t = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


GOOD = [
    "ALTER TABLE app.customers ADD CONSTRAINT customers_pk PRIMARY KEY (id)",
    "ALTER TABLE app.orders ADD CONSTRAINT orders_pk PRIMARY KEY (id)",
    "CREATE INDEX orders_cust_ix ON app.orders (customer_id)",
    "ALTER TABLE app.orders ADD CONSTRAINT orders_cust_fk FOREIGN KEY (customer_id) "
    "REFERENCES app.customers (id);",
    "ALTER TABLE orders ADD CONSTRAINT orders_amt_ck CHECK (amount >= 0 AND status <> 'X;Y')",
]


@pytest.fixture
def gate(tmp_path):
    clock = Clock()
    audit = AuditLog(tmp_path / "audit.log", session_id="s1", clock=clock)
    return ExecutionGate(PlanStore(tmp_path / "plans"),
                         actions={"apply_constraints": ApplyConstraintsAction()},
                         policy=Policy(), audit=audit, clock=clock)


def proposal(stmts=None, envname="dev", by="asha", schema="app"):
    return ChangeProposal("apply_constraints", {"schema": schema},
                          {"statements": list(GOOD if stmts is None else stmts)}, envname, by,
                          rationale="post-load keys from the converted DDL",
                          model_id="", prompt_version="")


# ── allowlist + lint ─────────────────────────────────────────────────────────

def test_registered_in_default_actions():
    assert "apply_constraints" in default_actions()


@pytest.mark.parametrize("stmt, why", [
    ("DROP TABLE app.orders", "only CREATE"),
    ("CREATE INDEX CONCURRENTLY o_ix ON app.orders (a)", "CONCURRENTLY"),
    ("CREATE INDEX IF NOT EXISTS o_ix ON app.orders (a)", "IF NOT EXISTS"),
    ("CREATE INDEX o_ix ON app.orders (a); DROP TABLE app.orders", "one plain statement"),
    ("CREATE INDEX o_ix ON app.orders (a) -- sneaky", "one plain statement"),
    ("ALTER TABLE app.orders ADD CONSTRAINT c CHECK ($$x$$ <> '')", "one plain statement"),
    ('CREATE INDEX "O_IX" ON app.orders (a)', "one plain statement"),
    ("CREATE INDEX o_ix ON other.orders (a)", "not in schema app"),
    ("ALTER TABLE app.orders ADD CONSTRAINT pk PRIMARY KEY USING INDEX o_ix", "USING INDEX"),
    ("ALTER TABLE app.orders ADD CONSTRAINT u UNIQUE (a) NOT VALID", "NOT VALID applies only"),
    ("ALTER TABLE app.orders DROP CONSTRAINT orders_pk", "only CREATE"),
    ("ALTER TABLE app.orders ADD COLUMN x int", "only CREATE"),
])
def test_lint_refuses_anything_but_named_index_and_constraint(gate, stmt, why):
    plan = gate.plan(proposal([stmt]), CatalogPG())
    assert plan.status == "denied"
    assert why in plan.denied_reason, plan.denied_reason


def test_lint_refuses_empty_and_duplicate_names(gate):
    assert "non-empty" in gate.plan(proposal([]), CatalogPG()).denied_reason
    dup = ["CREATE INDEX a_ix ON app.orders (a)", "CREATE INDEX a_ix ON app.customers (a)"]
    assert "used twice" in gate.plan(proposal(dup), CatalogPG()).denied_reason


def test_semicolon_inside_a_literal_is_fine(gate):
    plan = gate.plan(proposal([GOOD[4]]), CatalogPG())
    assert plan.status == "ready", plan.denied_reason


# ── plan: impact + preview ───────────────────────────────────────────────────

def test_plan_shows_locks_sizes_and_each_object(gate):
    db = CatalogPG()
    plan = gate.plan(proposal(), db)
    assert plan.status == "ready", plan.denied_reason
    assert plan.sandbox.startswith("not applicable (validated against the real data")
    assert "ACCESS EXCLUSIVE" in plan.impact["locks"] and "SHARE ROW EXCLUSIVE" in plan.impact["locks"]
    assert "orders (~1,000 rows, 8 MB)" in plan.impact["tables"]
    assert plan.impact["foreign keys reference"] == "app.customers"
    assert "add foreign key orders_cust_fk on app.orders -> app.customers" in plan.preview["summary"]
    assert db.commits == 0 and not db.committed["constraints"]


def test_plan_denied_when_table_missing_or_name_taken(gate):
    assert "not found" in gate.plan(proposal(["CREATE INDEX x_ix ON app.ghost (a)"]),
                                    CatalogPG()).denied_reason
    db = CatalogPG()
    db.committed["indexes"][("orders", "orders_cust_ix")] = True
    db.rollback()
    assert "already in use" in gate.plan(proposal(), db).denied_reason


# ── execute: all-or-nothing ──────────────────────────────────────────────────

def test_dev_execute_commits_everything_with_long_timeout(gate):
    db = CatalogPG()
    plan = gate.plan(proposal(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed", (r.detail, r.checks)
    assert all(c.ok for c in r.checks)
    assert db.committed["constraints"][("orders", "orders_cust_fk")] is True
    assert ("orders", "orders_cust_ix") in db.committed["indexes"]
    assert db.timeouts == [3_600_000]
    assert gate.execute(plan.plan_id, db, "asha").status == "already_executed"


def test_key_violation_rolls_back_every_statement(gate):
    db = CatalogPG()
    db.violations.add("orders")
    plan = gate.plan(proposal(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "violates constraint" in r.detail
    assert r.rollback == "transaction rolled back; nothing was committed"
    assert db.committed["indexes"] == {} and db.committed["constraints"] == {}
    assert db.commits == 0


def test_unique_index_on_duplicates_and_timeout_both_roll_back(gate):
    db = CatalogPG()
    db.dupes.add("orders")
    stmts = GOOD[:2] + ["CREATE UNIQUE INDEX orders_ref_ux ON app.orders (ref)"]
    r = gate.execute(gate.plan(proposal(stmts), db).plan_id, db, "asha")
    assert r.status == "failed" and db.committed["constraints"] == {}

    db2 = CatalogPG()
    db2.fail_on = "orders_cust_fk"
    r2 = gate.execute(gate.plan(proposal(), db2).plan_id, db2, "asha")
    assert r2.status == "failed" and "timeout" in r2.detail
    assert db2.committed["indexes"] == {}


def test_not_valid_fk_is_accepted_as_not_validated(gate):
    db = CatalogPG()
    db.violations.add("orders")
    stmt = ("ALTER TABLE app.orders ADD CONSTRAINT orders_cust_fk FOREIGN KEY (customer_id) "
            "REFERENCES app.customers (id) NOT VALID")
    plan = gate.plan(proposal([stmt]), db)
    assert plan.preview["summary"][0].endswith("(NOT VALID)")
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed", r.detail
    assert db.committed["constraints"][("orders", "orders_cust_fk")] is False


def test_postcondition_catches_an_object_that_was_not_validated(gate, monkeypatch):
    db = CatalogPG()
    plan = gate.plan(proposal(["ALTER TABLE app.orders ADD CONSTRAINT orders_ck CHECK (a > 0)"]), db)
    real = CatalogCursor.execute

    def lying(self, sql, params=None):      # the catalog says not validated
        real(self, sql, params)
        if "ADD CONSTRAINT orders_ck" in sql:
            self.db.pending["constraints"][("orders", "orders_ck")] = False
    monkeypatch.setattr(CatalogCursor, "execute", lying)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "orders_ck valid" in r.detail
    assert db.committed["constraints"] == {}


def test_target_drift_since_approval_is_refused(gate):
    db = CatalogPG()
    plan = gate.plan(proposal(envname="prod"), db)
    assert gate.approve(plan.plan_id, "ravi", "dba").status == "approved"
    db.committed["indexes"][("orders", "someone_elses_ix")] = True
    db.rollback()
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "stale"
    assert ("orders", "orders_cust_fk") not in db.committed["constraints"]


def test_prod_needs_dba_second_person(gate):
    db = CatalogPG()
    plan = gate.plan(proposal(envname="prod"), db)
    assert gate.execute(plan.plan_id, db, "asha").status == "not_approved"
    assert "second person" in gate.approve(plan.plan_id, "asha", "dba").detail
    assert "agent identity" in gate.approve(plan.plan_id, "copilot", "dba").detail


# ── rollback after commit ────────────────────────────────────────────────────

def test_post_commit_rollback_drops_only_what_the_plan_created(gate):
    db = CatalogPG()
    db.committed["indexes"][("orders", "orders_legacy_ix")] = True
    db.rollback()
    plan = gate.plan(proposal(), db)
    assert gate.execute(plan.plan_id, db, "asha").status == "executed"
    r = gate.rollback(plan.plan_id, db, "asha", "")
    assert r.status == "rolled_back", r.detail
    assert db.committed["indexes"] == {("orders", "orders_legacy_ix"): True}
    assert db.committed["constraints"] == {}
    # FK dropped before the PK it depends on
    drops = [s for s in db.log if "DROP" in s]
    assert drops.index(next(s for s in drops if "orders_cust_fk" in s)) < \
        drops.index(next(s for s in drops if "customers_pk" in s))


def test_audit_never_carries_the_statements(gate, tmp_path):
    db = CatalogPG()
    gate.execute(gate.plan(proposal(), db).plan_id, db, "asha")
    text = (tmp_path / "audit.log").read_text()
    assert "gate.execute" in text and "REFERENCES" not in text and "PRIMARY KEY" not in text


# ── live PostgreSQL (skips without DBMIGRATE_PG_TEST_DSN) ────────────────────
# The fakes above match the catalog SQL by identity; this runs it for real.

def test_live_postgres_apply_violate_and_rollback(tmp_path):
    import os
    import uuid
    dsn = os.environ.get("DBMIGRATE_PG_TEST_DSN")
    if not dsn:
        pytest.skip("DBMIGRATE_PG_TEST_DSN not set")
    psycopg2 = pytest.importorskip("psycopg2")
    schema = f"gate_ac_{uuid.uuid4().hex[:8]}"
    conn = psycopg2.connect(dsn)
    cur = conn.cursor()
    cur.execute(f"CREATE SCHEMA {schema}")
    cur.execute(f"CREATE TABLE {schema}.customers (id int NOT NULL)")
    cur.execute(f"CREATE TABLE {schema}.orders (id int NOT NULL, customer_id int, amount numeric, "
                f"status text)")
    cur.execute(f"INSERT INTO {schema}.customers VALUES (1), (2)")
    cur.execute(f"INSERT INTO {schema}.orders VALUES (10, 1, 5, 'A'), (11, 2, 7, 'A'), "
                f"(12, 3, 1, 'B')")
    conn.commit()
    try:
        g = ExecutionGate(PlanStore(tmp_path / "plans"), policy=Policy())
        stmts = [s.replace("app.", f"{schema}.") for s in GOOD]
        # order 12 points at a customer that does not exist: the FK must fail
        # and take every other statement with it.
        plan = g.plan(proposal(stmts, schema=schema), conn)
        assert plan.status == "ready", plan.denied_reason
        assert "orders (~" in plan.impact["tables"]
        r = g.execute(plan.plan_id, conn, "asha")
        assert r.status == "failed" and "orders_cust_fk" in r.detail, r.detail
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = %s", (schema,))
        assert cur.fetchone()[0] == 0
        conn.rollback()

        cur.execute(f"DELETE FROM {schema}.orders WHERE id = 12")
        conn.commit()
        plan = g.plan(proposal(stmts, schema=schema), conn)
        r = g.execute(plan.plan_id, conn, "asha")
        assert r.status == "executed", (r.detail, r.checks)
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM pg_constraint c JOIN pg_namespace n "
                    "ON n.oid = c.connamespace WHERE n.nspname = %s AND c.contype <> 'n'",
                    (schema,))
        assert cur.fetchone()[0] == 4
        conn.rollback()

        r = g.rollback(plan.plan_id, conn, "asha", "")
        assert r.status == "rolled_back", r.detail
        cur = conn.cursor()
        cur.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = %s", (schema,))
        assert cur.fetchone()[0] == 0
        conn.rollback()
    finally:
        conn.rollback()
        conn.cursor().execute(f"DROP SCHEMA {schema} CASCADE")
        conn.commit()
        conn.close()
