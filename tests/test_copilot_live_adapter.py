"""
Tests for ai/copilot/live_adapter.py — the Copilot tools wired to the real
engine surface. Uses injected fakes for connectors/planner/engine so the logic
is exercised with no live database.
"""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

from ai.copilot import (
    CopilotEngine,
    CopilotSession,
    LiveEngineAdapter,
    ToolRouter,
)
from ai.providers import MockProvider, ToolCall, text_response, tool_response


# ── Fakes ─────────────────────────────────────────────────────────────────────

class FakeConnector:
    def __init__(self, tables):
        self._tables = tables

    def list_tables(self, schema):
        return list(self._tables)

    def get_full_table_meta(self, schema, table):
        return NS(
            row_count=1_500_000,
            columns=[
                NS(name="ID", data_type="NUMBER"),
                NS(name="HIRED", data_type="DATE"),
                NS(name="NAME", data_type="VARCHAR2(100)"),
                NS(name="DOC", data_type="XMLTYPE"),
            ],
        )


class FakePlan:
    source_db_type = "oracle"
    target_db_type = "postgres"
    tables = [NS(), NS()]
    total_rows = 3_000_000
    total_size_gb = 4.2
    risk_level = "MEDIUM"
    estimated_minutes = 12.5
    total_workers = 8
    phases = [["DEPARTMENTS"], ["EMPLOYEES"]]
    pre_checks = ["enable supplemental logging"]


class FakePlanner:
    def __init__(self, **kwargs):
        self.kwargs = kwargs

    def build_plan(self, tables=None):
        return FakePlan()


class FakeEngine:
    def __init__(self, config):
        self.config = config

    def run(self):
        return NS(rows_loaded=1_500_000, merkle_match=True, error=None)


def _adapter(**overrides):
    defaults = dict(
        source_connector=FakeConnector(["EMPLOYEES", "DEPARTMENTS"]),
        source_schema="HR",
        planner_factory=lambda **kw: FakePlanner(**kw),
        engine_factory=lambda config: FakeEngine(config),
        source_connector_cls=object,
        target_connector_cls=object,
    )
    defaults.update(overrides)
    return LiveEngineAdapter(**defaults)


# ── Read-only tools ───────────────────────────────────────────────────────────

class TestLiveReadOnly:
    def test_discover_schema(self):
        out = _adapter().discover_schema("HR")
        assert "2 table(s)" in out and "EMPLOYEES" in out

    def test_discover_without_connector_raises(self):
        with pytest.raises(RuntimeError):
            LiveEngineAdapter().discover_schema("HR")

    def test_assess_flags_tricky_types(self):
        out = _adapter().assess_table("HR", "EMPLOYEES")
        assert "1,500,000" in out
        assert "DATE carries time" in out      # DATE flagged
        assert "XML/JSONB" in out              # XMLTYPE flagged
        # 4 cols, 3 flagged (NUMBER unscaled, DATE, XMLTYPE) → 1 clean (VARCHAR2)
        assert "need review" in out

    def test_propose_plan_formats_summary(self):
        out = _adapter().propose_migration_plan(["EMPLOYEES", "DEPARTMENTS"])
        assert "oracle → postgres" in out
        assert "risk: MEDIUM" in out
        assert "phase 1:" in out


# ── Execution + validation + cancel ────────────────────────────────────────────

class TestLiveExecution:
    def test_execute_runs_engine_per_table(self):
        out = _adapter().execute_migration(["EMPLOYEES", "DEPARTMENTS"])
        assert "Migrated 2 table(s)" in out
        assert "3,000,000 rows total" in out
        assert "✓ VERIFIED" in out and "Safe to cut over" in out

    def test_execute_verdict_mismatch(self):
        class MismatchEngine:
            def __init__(self, config): pass
            def run(self):
                return NS(rows_loaded=10, merkle_match=False, error=None)
        out = _adapter(engine_factory=lambda c: MismatchEngine(c)).execute_migration(["EMP"])
        assert "✗ DATA MISMATCH" in out and "DO NOT cut over" in out

    def test_execute_verdict_not_verified_when_no_merkle(self):
        class NoMerkleEngine:
            def __init__(self, config): pass
            def run(self):
                return NS(rows_loaded=10, merkle_match=None, error=None)
        out = _adapter(engine_factory=lambda c: NoMerkleEngine(c)).execute_migration(["EMP"])
        assert "⚠ NOT VERIFIED" in out

    def test_execute_includes_proof_path_when_present(self, tmp_path):
        vdir = tmp_path / "05_validation"
        vdir.mkdir()
        (vdir / "compare_report.json").write_text('{"partitions": [{"match": true}]}', encoding="utf-8")
        out = _adapter(project_dir=str(tmp_path)).execute_migration(["EMP"])
        assert "Proof:" in out and "compare_report.json" in out

    def test_execute_without_connector_classes_raises(self):
        a = _adapter(source_connector_cls=None, target_connector_cls=None)
        with pytest.raises(RuntimeError):
            a.execute_migration(["EMPLOYEES"])

    def test_read_validation_report_mismatch_verdict(self, tmp_path):
        vdir = tmp_path / "05_validation"
        vdir.mkdir()
        (vdir / "compare_report.json").write_text(
            json.dumps({"partitions": [{"match": True}, {"match": False}]}), encoding="utf-8"
        )
        out = _adapter(project_dir=str(tmp_path)).read_validation_report()
        assert "✗ DATA MISMATCH" in out and "DO NOT cut over" in out and "Proof:" in out

    def test_read_validation_report_verified_verdict(self, tmp_path):
        vdir = tmp_path / "05_validation"
        vdir.mkdir()
        (vdir / "compare_report.json").write_text(
            json.dumps({"partitions": [{"match": True}, {"match": True}]}), encoding="utf-8"
        )
        out = _adapter(project_dir=str(tmp_path)).read_validation_report()
        assert "✓ VERIFIED" in out and "all 2 partitions match" in out

    def test_read_validation_report_missing(self):
        assert "No validation report" in _adapter().read_validation_report()

    def test_cancel_run_message(self):
        assert "Cancel requested" in _adapter().cancel_run()

    def test_sync_to_github_commits_artifacts(self, tmp_path):
        (tmp_path / "02_schema_ddl").mkdir()
        (tmp_path / "02_schema_ddl" / "t.sql").write_text("CREATE TABLE t(...)", encoding="utf-8")
        out = _adapter(project_dir=str(tmp_path)).sync_to_github("snapshot")
        assert "Versioned" in out and "commit" in out

    def test_sync_to_github_without_project_raises(self):
        with pytest.raises(RuntimeError):
            _adapter(project_dir=None).sync_to_github()


# ── End-to-end: agentic loop driving the REAL adapter through the gate ─────────

class TestLiveAgenticLoop:
    def test_assess_then_gated_execute(self):
        provider = MockProvider([
            tool_response("assess_table", {"schema": "HR", "table": "EMPLOYEES"}),
            tool_response("execute_migration", {"tables": ["EMPLOYEES"], "user_confirmed": True}),
            text_response("Done — EMPLOYEES migrated, Merkle green."),
        ])
        session = CopilotSession.new(
            project_id="p", provider_name="mock", model="mock-1", system_prompt="sys"
        )
        router = ToolRouter(adapter=_adapter())
        engine = CopilotEngine(provider, session, router=router)
        list(engine.converse("assess then migrate EMPLOYEES"))

        roles = [t.role for t in session.turns]
        assert roles == ["user", "assistant", "tool", "assistant", "tool", "assistant"]
        # assess result and execute result both came from the live adapter
        assert "map mechanically" in session.turns[2].tool_results[0].content
        assert "Migrated 1 table(s)" in session.turns[4].tool_results[0].content
