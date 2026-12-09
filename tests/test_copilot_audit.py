"""
Tests for ai/copilot/audit.py + the ToolRouter audit wiring (design §10).

Every tool call — executed, refused, gated, or errored — must leave one JSONL
line in the audit log with timestamp, session id, tool, (redacted) arguments,
and outcome. Auditing is best-effort and must never break dispatch.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from ai.copilot import AuditLog, DemoEngineAdapter, ToolRouter
from ai.copilot.audit import _redact, default_audit_path
from ai.providers.base import ToolCall


def _fixed_clock():
    return datetime(2026, 6, 9, 12, 0, 0, tzinfo=timezone.utc)


def _read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ── AuditLog unit ─────────────────────────────────────────────────────────────

class TestAuditLog:
    def test_default_path_under_dbmigratepro(self):
        p = default_audit_path()
        assert p.name == "copilot.log"
        assert p.parent.name == "audit" and p.parent.parent.name == ".dbmigratepro"

    def test_record_appends_jsonl_line(self, tmp_path):
        log = AuditLog(path=tmp_path / "copilot.log", session_id="sess-1", clock=_fixed_clock)
        log.record(tool="discover_schema", arguments={"schema": "HR"}, outcome="executed")
        rows = _read(tmp_path / "copilot.log")
        assert len(rows) == 1
        e = rows[0]
        assert e["tool"] == "discover_schema"
        assert e["session_id"] == "sess-1"
        assert e["outcome"] == "executed"
        assert e["arguments"] == {"schema": "HR"}
        assert e["ts"] == "2026-06-09T12:00:00+00:00"

    def test_record_is_append_only(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", session_id="s", clock=_fixed_clock)
        log.record(tool="assess_table", arguments={"schema": "HR", "table": "EMP"}, outcome="executed")
        log.record(tool="execute_migration", arguments={"tables": ["EMP"]}, outcome="confirmation_required")
        rows = _read(tmp_path / "a.log")
        assert [r["outcome"] for r in rows] == ["executed", "confirmation_required"]

    def test_creates_parent_directories(self, tmp_path):
        nested = tmp_path / "deep" / "audit" / "copilot.log"
        AuditLog(path=nested).record(tool="x", arguments={}, outcome="executed")
        assert nested.is_file()

    def test_error_field_recorded_when_present(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        log.record(tool="frob", arguments={}, outcome="unknown_tool", error="unknown tool 'frob'")
        assert _read(tmp_path / "a.log")[0]["error"] == "unknown tool 'frob'"

    def test_no_error_field_when_none(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        log.record(tool="x", arguments={}, outcome="executed")
        assert "error" not in _read(tmp_path / "a.log")[0]

    def test_write_failure_is_swallowed(self, tmp_path):
        # Point at a path whose parent can't be created (a file as a dir) → the
        # mkdir/open fails, but record() must not raise.
        blocker = tmp_path / "blocker"
        blocker.write_text("i am a file", encoding="utf-8")
        log = AuditLog(path=blocker / "sub" / "copilot.log")
        # Should not raise despite the unwritable path.
        log.record(tool="x", arguments={}, outcome="executed")


# ── Redaction ─────────────────────────────────────────────────────────────────

class TestRedaction:
    def test_masks_secret_shaped_keys(self):
        out = _redact({"schema": "HR", "password": "hunter2", "api_key": "sk-1", "table": "EMP"})
        assert out["schema"] == "HR" and out["table"] == "EMP"
        assert out["password"] == "***" and out["api_key"] == "***"

    def test_handles_none_and_empty(self):
        assert _redact(None) == {}
        assert _redact({}) == {}

    def test_refused_credential_args_are_masked_end_to_end(self, tmp_path):
        # A hard-refused set_credential attempt could carry a secret — mask it.
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        r = ToolRouter(audit=log)
        r.dispatch(ToolCall("c", "set_credential", {"password": "topsecret", "user": "hr"}))
        row = _read(tmp_path / "a.log")[0]
        assert row["outcome"] == "refused"
        assert row["arguments"]["password"] == "***"
        assert row["arguments"]["user"] == "hr"


# ── ToolRouter wiring ─────────────────────────────────────────────────────────

class TestRouterAuditWiring:
    def test_no_audit_when_unset(self):
        # A router without an audit sink still works (and writes nothing).
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "discover_schema", {}))
        assert res.success is True

    def test_executed_call_audited(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", session_id="S", clock=_fixed_clock)
        r = ToolRouter(audit=log)
        r.dispatch(ToolCall("c", "assess_table", {"schema": "HR", "table": "EMP"}))
        row = _read(tmp_path / "a.log")[0]
        assert row["outcome"] == "executed" and row["tool"] == "assess_table"
        assert row["session_id"] == "S"

    def test_refused_call_audited(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        ToolRouter(audit=log).dispatch(ToolCall("c", "run_shell", {"cmd": "rm -rf /"}))
        row = _read(tmp_path / "a.log")[0]
        assert row["outcome"] == "refused"

    def test_unknown_tool_audited(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        ToolRouter(audit=log).dispatch(ToolCall("c", "frobnicate", {}))
        assert _read(tmp_path / "a.log")[0]["outcome"] == "unknown_tool"

    def test_missing_args_audited(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        ToolRouter(audit=log).dispatch(ToolCall("c", "assess_table", {"schema": "HR"}))
        assert _read(tmp_path / "a.log")[0]["outcome"] == "missing_args"

    def test_confirmation_gate_audited(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        ToolRouter(audit=log).dispatch(ToolCall("c", "execute_migration", {"tables": ["EMP"]}))
        assert _read(tmp_path / "a.log")[0]["outcome"] == "confirmation_required"

    def test_destructive_executed_audited_as_executed(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        ToolRouter(audit=log).dispatch(
            ToolCall("c", "execute_migration", {"tables": ["EMP"], "user_confirmed": True})
        )
        assert _read(tmp_path / "a.log")[0]["outcome"] == "executed"

    def test_handler_error_audited(self, tmp_path):
        class Boom(DemoEngineAdapter):
            def assess_table(self, schema, table):
                raise RuntimeError("db down")

        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        ToolRouter(adapter=Boom(), audit=log).dispatch(
            ToolCall("c", "assess_table", {"schema": "HR", "table": "EMP"})
        )
        row = _read(tmp_path / "a.log")[0]
        assert row["outcome"] == "error" and "db down" in row["error"]

    def test_one_line_per_call(self, tmp_path):
        log = AuditLog(path=tmp_path / "a.log", clock=_fixed_clock)
        r = ToolRouter(audit=log)
        r.dispatch(ToolCall("c1", "discover_schema", {}))
        r.dispatch(ToolCall("c2", "read_validation_report", {}))
        r.dispatch(ToolCall("c3", "run_shell", {}))
        assert len(_read(tmp_path / "a.log")) == 3
