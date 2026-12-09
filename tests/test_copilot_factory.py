"""
Tests for ai/copilot/factory.py and the `copilot` CLI command.

Exercises the real wiring path the app uses — default local provider + live
adapter + router — with no database and no network.
"""

from __future__ import annotations

import pytest

from ai.copilot import CopilotEngine, build_live_copilot, default_session_path
from ai.providers import StreamEventKind, ToolCall


class TestFactory:
    def test_builds_wired_engine(self):
        engine = build_live_copilot(autosave=False)
        assert isinstance(engine, CopilotEngine)
        assert engine.router is not None
        # default provider is our own local engine
        assert engine.provider.name == "dbmigrateai"
        # tools are exposed to the model
        assert any(s.name == "execute_migration" for s in engine.tools)

    def test_conversation_works_without_db(self):
        engine = build_live_copilot(autosave=False)
        reply = "".join(
            ev.text for ev in engine.converse("how do I convert an Oracle package?")
            if ev.kind == StreamEventKind.TEXT_DELTA and ev.text
        )
        assert "SCHEMA" in reply  # came from the built-in knowledge engine

    def test_engine_tool_without_source_fails_gracefully(self):
        engine = build_live_copilot(autosave=False)
        res = engine.router.dispatch(ToolCall("c", "discover_schema", {}))
        assert res.success is False and "no source database connected" in (res.error or "")

    def test_system_prompt_mentions_confirmation_gate(self):
        engine = build_live_copilot(autosave=False, project_name="Acme", source_schema="HR")
        assert "requires user confirmation" in engine.session.system_prompt
        assert "HR" in engine.session.system_prompt

    def test_default_session_path_shape(self):
        p = default_session_path("abc123")
        assert p.endswith("abc123.jsonl") and "sessions" in p


class TestCopilotCLI:
    def test_single_shot_knowledge_answer(self, tmp_path, monkeypatch):
        # Redirect session autosave under tmp (factory writes to ~/.dbmigratepro).
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))
        from click.testing import CliRunner
        from main import cli

        result = CliRunner().invoke(
            cli, ["copilot", "-m", "how do I migrate an Oracle package to postgres?"]
        )
        assert result.exit_code == 0
        assert "SCHEMA" in result.output
        assert "Copilot" in result.output
