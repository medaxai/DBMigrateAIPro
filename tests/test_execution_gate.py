"""v2.0 Stage 4 — approved execution gate. Driven entirely by fakes: a tiny
in-memory PostgreSQL stand-in with real commit/rollback semantics for
functions and non-transactional semantics for sequences (like setval)."""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from ai.copilot.audit import AuditLog
from ai.execution_gate import (
    ChangeProposal, DeployRoutineAction, ExecutionGate, PlanStore, Policy,
    ReconcileSequencesAction, is_agent_identity,
)
from core.sequence_reconcile import ReconcileReport, SeqStatus, SequenceResult


# ── fakes ────────────────────────────────────────────────────────────────────

class FakeCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def execute(self, sql, params=None):
        db = self.db
        db.log.append(sql)
        if db.fail_on and db.fail_on in sql:
            raise RuntimeError(f"boom on {db.fail_on}")
        s = sql.strip()
        if "pg_get_functiondef" in s:
            schema, name = params
            pre = f"{schema}.{name}("
            self._rows = sorted((k, v) for k, v in db.pending.items() if k.startswith(pre))
        elif "pg_depend" in s:
            self._rows = [(db.dependents,)]
        elif s.upper().startswith("SET LOCAL SEARCH_PATH TO"):
            db.search_path = s.split()[-1]
        elif re.match(r"(?i)(SET|SAVEPOINT|ROLLBACK TO|RESET)\b", s):
            pass
        elif m := re.match(r"(?is)CREATE\s+OR\s+REPLACE\s+(?:FUNCTION|PROCEDURE)\s+([\w.]+)\s*\(([^)]*)\)", s):
            name = m.group(1).lower()
            if "." not in name:
                name = f"{db.search_path}.{name}"
            args = ",".join(a.strip().split()[-1].lower() for a in m.group(2).split(",") if a.strip())
            db.pending[f"{name}({args})"] = sql
        elif m := re.match(r"(?i)DROP\s+(?:FUNCTION|PROCEDURE)\s+(.+)$", s):
            db.pending.pop(m.group(1).strip(), None)
        elif m := re.match(r"(?i)SELECT last_value, is_called FROM (.+)$", s):
            self._rows = [db.seqs[m.group(1).strip()]]
        elif s.startswith("SELECT setval(%s"):
            seq, last, called = params
            db.seqs[seq] = (last, called)          # setval ignores ROLLBACK
        else:
            raise AssertionError(f"fake does not understand: {s[:80]}")

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakePG:
    def __init__(self, functions=None, seqs=None, maxes=None):
        self.committed = dict(functions or {})
        self.pending = dict(self.committed)
        self.seqs = dict(seqs or {})
        self.maxes = dict(maxes or {})
        self.dependents = 0
        self.fail_on = ""
        self.search_path = "public"
        self.log = []
        self.commits = 0

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.committed = dict(self.pending)
        self.commits += 1

    def rollback(self):
        self.pending = dict(self.committed)

    def close(self):
        pass


class FakeReconciler:
    """Same contract as core.sequence_reconcile.SequenceReconciler."""
    lie = False

    def __init__(self, conn, schema, dry_run=False):
        self.conn, self.dry_run = conn, dry_run

    def run(self):
        rep = ReconcileReport(dry_run=self.dry_run)
        for seq, mx in sorted(self.conn.maxes.items()):
            last, called = self.conn.seqs[seq]
            if mx is None:
                if not self.dry_run and not self.lie:
                    self.conn.seqs[seq] = (1, False)
                rep.results.append(SequenceResult(seq, SeqStatus.RESET_EMPTY, "t", "id", None, 1, 1))
                continue
            nxt = last + 1 if called else last
            if nxt > mx:
                rep.results.append(SequenceResult(seq, SeqStatus.ALREADY_OK, "t", "id", mx, last, nxt))
                continue
            if not self.dry_run and not self.lie:
                self.conn.seqs[seq] = (mx, True)
            rep.results.append(SequenceResult(seq, SeqStatus.RECONCILED, "t", "id", mx, mx, mx + 1))
        return rep


class LyingReconciler(FakeReconciler):
    lie = True


OLD = "CREATE OR REPLACE FUNCTION app.get_bonus(p numeric) RETURNS numeric AS $$ BEGIN RETURN p; END $$ LANGUAGE plpgsql"
NEW = "CREATE OR REPLACE FUNCTION app.get_bonus(p numeric) RETURNS numeric AS $$ BEGIN RETURN p * 0.1; END $$ LANGUAGE plpgsql"
NEW_SIG = "CREATE OR REPLACE FUNCTION app.get_bonus(p integer) RETURNS numeric AS $$ BEGIN RETURN p * 0.1; END $$ LANGUAGE plpgsql"


class Clock:
    def __init__(self):
        self.t = datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    audit = AuditLog(tmp_path / "audit.log", session_id="s1", clock=clock)
    sandbox_errors = {}

    def sandbox_factory(conn, schema):
        return lambda sql: sandbox_errors.get("err")

    gate = ExecutionGate(
        PlanStore(tmp_path / "plans"),
        actions={"deploy_routine": DeployRoutineAction(sandbox_factory=sandbox_factory),
                 "reconcile_sequences": ReconcileSequencesAction(FakeReconciler)},
        policy=Policy(), audit=audit, clock=clock)
    return gate, clock, sandbox_errors, tmp_path


def deploy(sql=NEW, envname="dev", by="asha"):
    return ChangeProposal("deploy_routine", {"schema": "app"},
                          {"routine": "app.get_bonus", "sql": sql}, envname, by,
                          rationale="repair agent: sandbox-proven", evidence_ids=["K3", "M1"],
                          model_id="qwen2.5-coder-7b", prompt_version="repair-v2")


def audit_entries(tmp_path):
    return [json.loads(l) for l in (tmp_path / "audit.log").read_text().splitlines()]


# ── happy path + idempotency ─────────────────────────────────────────────────

def test_dev_deploy_executes_commits_and_is_idempotent(env):
    gate, _, _, _ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(), db)
    assert plan.status == "ready" and plan.sandbox == "passed"
    assert plan.preview["summary"][0] == "replace app.get_bonus"
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed", r.detail
    assert db.committed["app.get_bonus(numeric)"] == NEW
    again = gate.execute(plan.plan_id, db, "asha")
    assert again.status == "already_executed" and db.commits == 1


def test_same_proposal_same_state_gives_same_plan(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    assert gate.plan(deploy(), db).plan_id == gate.plan(deploy(), db).plan_id


# ── policy: who may approve ──────────────────────────────────────────────────

def test_prod_needs_a_second_person_who_is_a_dba(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="prod"), db)
    assert plan.status == "awaiting_approval"
    assert gate.execute(plan.plan_id, db, "asha").status == "not_approved"
    assert "agent identity" in gate.approve(plan.plan_id, "copilot", "dba").detail
    assert "second person" in gate.approve(plan.plan_id, "asha", "dba").detail
    assert "need role" in gate.approve(plan.plan_id, "ravi", "engineer").detail
    assert db.committed["app.get_bonus(numeric)"] == OLD
    assert gate.approve(plan.plan_id, "ravi", "DBA").status == "approved"
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed"
    assert db.committed["app.get_bonus(numeric)"] == NEW


def test_agent_cannot_start_an_execution(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(), db)
    assert gate.execute(plan.plan_id, db, "agent:repair").status == "refused"
    assert db.committed["app.get_bonus(numeric)"] == OLD


@pytest.mark.parametrize("name,agent", [("copilot", True), ("AI-assistant", True), ("claude", True),
                                        ("llm", True), ("ravi", False), ("aisha", False)])
def test_agent_identity_detection(name, agent):
    assert is_agent_identity(name) is agent


def test_approval_expires(env):
    gate, clock, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="staging"), db)
    gate.approve(plan.plan_id, "ravi", "engineer")
    clock.t += timedelta(hours=25)
    assert gate.execute(plan.plan_id, db, "asha").status == "not_approved"


def test_rejected_plan_never_runs(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="prod"), db)
    assert gate.approve(plan.plan_id, "ravi", "dba", decision="reject").status == "rejected"
    assert gate.approve(plan.plan_id, "mei", "dba").status == "refused"
    assert gate.execute(plan.plan_id, db, "asha").status == "refused"


# ── denial before anything runs ──────────────────────────────────────────────

def test_unlisted_action_is_denied(env):
    gate, *_ = env
    p = ChangeProposal("run_sql", {}, {"sql": "DELETE FROM emp"}, "dev", "asha")
    plan = gate.plan(p, FakePG())
    assert plan.status == "denied" and "allowlisted" in plan.denied_reason


def test_lint_denies_destructive_body(env):
    gate, *_ = env
    bad = NEW.replace("RETURN p * 0.1;", "DROP TABLE emp; RETURN p;")
    plan = gate.plan(deploy(sql=bad), FakePG())
    assert plan.status == "denied" and "DROP" in plan.denied_reason


def test_lint_denies_wrong_routine_name(env):
    gate, *_ = env
    plan = gate.plan(deploy(sql=NEW.replace("get_bonus", "get_salary")), FakePG())
    assert plan.status == "denied" and "not get_bonus" in plan.denied_reason


def test_lint_denies_wrong_schema(env):
    gate, *_ = env
    plan = gate.plan(deploy(sql=NEW.replace("app.get_bonus", "public.get_bonus")), FakePG())
    assert plan.status == "denied" and "schema public, not app" in plan.denied_reason


def test_sandbox_failure_denies(env):
    gate, _, sandbox_errors, _ = env
    sandbox_errors["err"] = 'function "nvl" does not exist'
    plan = gate.plan(deploy(), FakePG())
    assert plan.status == "denied" and "nvl" in plan.denied_reason
    assert gate.execute(plan.plan_id, FakePG(), "asha").status == "refused"


def test_unknown_environment_and_anonymous_requester_denied(env):
    gate, *_ = env
    assert gate.plan(deploy(envname="qa"), FakePG()).status == "denied"
    assert gate.plan(deploy(by=" "), FakePG()).status == "denied"


# ── approve exactly what runs ────────────────────────────────────────────────

def test_target_drift_after_approval_makes_plan_stale(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="prod"), db)
    gate.approve(plan.plan_id, "ravi", "dba")
    db.committed["app.get_bonus(numeric)"] = OLD.replace("RETURN p;", "RETURN p + 1;")
    db.rollback()
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "stale"
    assert "RETURN p + 1" in db.committed["app.get_bonus(numeric)"]


def test_edited_plan_file_is_refused(env):
    gate, _, _, tmp = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(), db)
    path = tmp / "plans" / f"{plan.plan_id}.json"
    data = json.loads(path.read_text())
    data["proposal"]["payload"]["sql"] = NEW.replace("0.1", "100")
    path.write_text(json.dumps(data))
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "refused" and "edited" in r.detail
    assert db.committed["app.get_bonus(numeric)"] == OLD


def test_concurrent_execution_is_locked_out(env):
    gate, _, _, tmp = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(), db)
    (tmp / "plans" / f"{plan.plan_id}.lock").write_text("")
    assert "in progress" in gate.execute(plan.plan_id, db, "asha").detail


# ── postconditions and undo ──────────────────────────────────────────────────

def test_signature_change_fails_postcondition_and_rolls_back(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(sql=NEW_SIG), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "no unintended overload" in r.detail
    assert "nothing was committed" in r.rollback
    assert db.committed == {"app.get_bonus(numeric)": OLD} and db.commits == 0


def test_error_mid_execute_rolls_back(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(), db)
    db.fail_on = "RETURN p * 0.1"
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and "boom" in r.detail
    assert db.committed["app.get_bonus(numeric)"] == OLD
    db.fail_on = ""
    assert gate.execute(plan.plan_id, db, "asha").status == "executed"   # retry after a clean undo


def test_post_commit_rollback_restores_previous_definition(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="prod"), db)
    gate.approve(plan.plan_id, "ravi", "dba")
    assert gate.execute(plan.plan_id, db, "asha").status == "executed"
    assert gate.rollback(plan.plan_id, db, "asha", "dba").status == "refused"   # requester
    r = gate.rollback(plan.plan_id, db, "ravi", "dba")
    assert r.status == "rolled_back", r.detail
    assert db.committed["app.get_bonus(numeric)"] == OLD
    assert gate.rollback(plan.plan_id, db, "ravi", "dba").status == "already_rolled_back"
    assert gate.store.load(plan.plan_id).status == "rolled_back"


def test_rollback_of_new_routine_drops_it(env):
    gate, *_ = env
    db = FakePG()
    plan = gate.plan(deploy(), db)
    assert plan.preview["summary"] == ["create app.get_bonus"]
    gate.execute(plan.plan_id, db, "asha")
    assert "app.get_bonus(numeric)" in db.committed
    r = gate.rollback(plan.plan_id, db, "asha", "")
    assert r.status == "rolled_back" and db.committed == {}


# ── non-transactional action: sequences ──────────────────────────────────────

def seq_db():
    return FakePG(seqs={'"app"."emp_seq"': (1, False), '"app"."dept_seq"': (500, True),
                        '"app"."log_seq"': (7, True)},
                  maxes={'"app"."emp_seq"': 1200, '"app"."dept_seq"': 40, '"app"."log_seq"': None})


def seqs(envname="dev"):
    return ChangeProposal("reconcile_sequences", {"schema": "app"}, {}, envname, "asha")


def test_sequences_execute_verify_and_compensating_rollback(env):
    gate, *_ = env
    db = seq_db()
    plan = gate.plan(seqs(), db)
    assert plan.sandbox.startswith("not applicable")
    assert sorted(s[0] for s in plan.preview["snapshot"]["sequences"]) == ['"app"."emp_seq"',
                                                                          '"app"."log_seq"']
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "executed", r.detail
    assert db.seqs['"app"."emp_seq"'] == (1200, True) and db.seqs['"app"."log_seq"'] == (1, False)
    assert db.seqs['"app"."dept_seq"'] == (500, True)          # already clear: untouched
    rb = gate.rollback(plan.plan_id, db, "asha", "")
    assert rb.status == "rolled_back"
    assert db.seqs['"app"."emp_seq"'] == (1, False) and db.seqs['"app"."log_seq"'] == (7, True)


def test_sequences_failed_postcondition_is_compensated(env):
    gate, *_ = env
    gate.actions["reconcile_sequences"] = ReconcileSequencesAction(LyingReconciler)
    db = seq_db()
    plan = gate.plan(seqs(), db)
    r = gate.execute(plan.plan_id, db, "asha")
    assert r.status == "failed" and r.rollback.startswith("compensated: restored 2")
    assert db.seqs['"app"."emp_seq"'] == (1, False)


# ── audit: enough to reconstruct why ─────────────────────────────────────────

def test_audit_records_every_step_without_the_payload(env):
    gate, _, _, tmp = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="prod"), db)
    gate.approve(plan.plan_id, "copilot", "dba")
    gate.approve(plan.plan_id, "ravi", "dba")
    gate.execute(plan.plan_id, db, "asha")
    entries = audit_entries(tmp)
    assert [(e["tool"], e["outcome"]) for e in entries] == [
        ("gate.plan", "awaiting_approval"), ("gate.approve", "refused"),
        ("gate.approve", "approve"), ("gate.execute", "executed")]
    last = entries[-1]
    assert last["plan_id"] == plan.plan_id and last["approver"] == "ravi"
    assert last["evidence_ids"] == ["K3", "M1"] and last["model_id"] == "qwen2.5-coder-7b"
    assert all(c["ok"] for c in last["checks"])
    assert "RETURN p * 0.1" not in (tmp / "audit.log").read_text()


def test_copilot_tools_have_no_path_to_the_gate():
    """The model proposes; it cannot execute. No Copilot tool reaches the gate."""
    from ai.copilot.tools import TOOL_SCHEMAS
    import inspect
    import ai.copilot.tools as tools_mod
    assert "execution_gate" not in inspect.getsource(tools_mod)
    assert not any("plan" in t.name and "execute" in t.name for t in TOOL_SCHEMAS)


def test_render_shows_decision_trail(env):
    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="prod"), db)
    gate.approve(plan.plan_id, "ravi", "dba")
    gate.execute(plan.plan_id, db, "asha")
    text = gate.store.load(plan.plan_id).render()
    assert "approve" in text and "ravi" in text and "executed" in text and "K3" in text


# ── CLI: a person drives every step ──────────────────────────────────────────

def test_cli_approve_execute_show(env, monkeypatch, tmp_path):
    from click.testing import CliRunner
    import pathlib
    import ai.execution_gate as eg
    import main

    gate, *_ = env
    db = FakePG({"app.get_bonus(numeric)": OLD})
    plan = gate.plan(deploy(envname="prod"), db)
    plans = str(gate.store.root)
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(main, "_pg", lambda *a: db)
    monkeypatch.setattr(eg, "default_actions", lambda: gate.actions)
    tgt = ["--target-host", "h", "--target-db", "d", "--target-user", "u", "--target-pass", "p"]
    run = CliRunner().invoke

    r = run(main.cli, ["change", "execute", plan.plan_id, "--executor", "asha", "--plans-dir", plans] + tgt)
    assert r.exit_code == 2 and "not_approved" in r.output
    r = run(main.cli, ["change", "approve", plan.plan_id, "--approver", "copilot", "--role", "dba",
                       "--plans-dir", plans])
    assert r.exit_code == 2 and "agent identity" in r.output
    r = run(main.cli, ["change", "approve", plan.plan_id, "--approver", "ravi", "--role", "dba",
                       "--plans-dir", plans])
    assert r.exit_code == 0, r.output
    r = run(main.cli, ["change", "execute", plan.plan_id, "--executor", "asha", "--plans-dir", plans] + tgt)
    assert r.exit_code == 0 and "executed" in r.output and "[ok] routine exists" in r.output
    r = run(main.cli, ["change", "show", plan.plan_id, "--plans-dir", plans])
    assert "ravi" in r.output and "executed" in r.output
    assert (tmp_path / ".dbmigratepro" / "audit" / "execution.log").exists()
