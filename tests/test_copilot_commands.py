"""
Tests for ai/copilot/commands.py — slash commands + session management.
No network, no model.
"""

from __future__ import annotations

import pytest

from ai.copilot import (
    CopilotEngine,
    CopilotSession,
    ToolRouter,
    handle_slash,
    is_slash,
    list_sessions,
)
from ai.copilot.commands import SLASH_HELP
from ai.providers import MockProvider, text_response


def _engine(tmp_path=None, autosave=False):
    session = CopilotSession.new(
        project_id="proj", provider_name="mock", model="mock-1", system_prompt="sys"
    )
    provider = MockProvider([text_response("a"), text_response("b"), text_response("c")])
    autosave_path = str(tmp_path / "s.jsonl") if (tmp_path and autosave) else None
    return CopilotEngine(provider, session, router=ToolRouter(), autosave_path=autosave_path)


class TestIsSlash:
    def test_detects_slash(self):
        assert is_slash("/help") and is_slash("  /cost") and not is_slash("hello")


class TestSlashCommands:
    def test_help(self):
        res = handle_slash(_engine(), "/help")
        assert res.handled and res.message == SLASH_HELP

    def test_exit_action(self):
        assert handle_slash(_engine(), "/exit").action == "exit"

    def test_cost_summary(self):
        eng = _engine()
        eng.assistant_reply("hi")  # advances the ledger
        res = handle_slash(eng, "/cost")
        assert "output tokens" in res.message and "est. cost" in res.message

    def test_clear_starts_new_session(self):
        eng = _engine()
        eng.assistant_reply("hello")
        old_id = eng.session.session_id
        res = handle_slash(eng, "/clear")
        assert res.action == "cleared"
        assert eng.session.session_id != old_id
        assert eng.session.turns == []

    def test_retry_returns_last_user_message(self):
        eng = _engine()
        eng.assistant_reply("convert my package")
        res = handle_slash(eng, "/retry")
        assert res.action == "retry" and res.retry_text == "convert my package"

    def test_retry_with_no_history(self):
        res = handle_slash(_engine(), "/retry")
        assert "Nothing to retry" in res.message

    def test_unknown_command(self):
        res = handle_slash(_engine(), "/frobnicate")
        assert "Unknown command" in res.message

    def test_model_shows_current_and_available(self):
        res = handle_slash(_engine(), "/model")
        assert "Active provider: mock" in res.message and "Available:" in res.message

    def test_model_switch_to_keyless_provider(self):
        eng = _engine()
        res = handle_slash(eng, "/model dbmigrateai")
        assert "Switched provider" in res.message
        assert eng.provider.name == "dbmigrateai"
        assert eng.session.provider_name == "dbmigrateai"

    def test_model_switch_missing_key_reports_clearly(self, monkeypatch):
        # The license gate (design §12) fires before the key check, so grant the
        # LLM entitlement (Pro) to exercise the missing-key path specifically.
        import core.license as lic_mod

        class _Pro:
            def can_use_copilot_llm(self):
                return True

        monkeypatch.setattr(lic_mod.License, "current", classmethod(lambda cls: _Pro()))
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setattr("ai.providers.registry.resolve_api_key", lambda c: None)
        res = handle_slash(_engine(), "/model anthropic")
        assert "Couldn't switch to anthropic" in res.message

    def test_model_switch_not_license_blocked(self, monkeypatch):
        # Licensing removed — switching to a BYO-key provider is never blocked
        # by a plan gate. Without an API key the switch may still fail, but not
        # with a licensing/upgrade message.
        import core.license as lic_mod
        lic_mod.License._instance = None
        res = handle_slash(_engine(), "/model anthropic")
        assert "pricing" not in res.message.lower()
        assert "upgrade" not in res.message.lower()

    def test_model_unknown_provider(self):
        res = handle_slash(_engine(), "/model frobdb")
        assert "Unknown provider" in res.message

    def test_model_save_persists_provider(self, tmp_path, monkeypatch):
        cfg_path = tmp_path / "copilot.toml"
        monkeypatch.setattr("ai.copilot.config.DEFAULT_CONFIG_PATH", cfg_path)
        eng = _engine()  # active provider is 'mock'
        res = handle_slash(eng, "/model save")
        assert "Saved" in res.message and cfg_path.exists()
        from ai.copilot.config import load_copilot_config
        saved = load_copilot_config(cfg_path)
        assert saved.provider == "mock"

    def test_save_and_load_roundtrip(self, tmp_path):
        eng = _engine()
        eng.assistant_reply("remember this")
        target = tmp_path / "saved.jsonl"
        save_res = handle_slash(eng, f"/save {target}")
        assert "Saved session" in save_res.message and target.exists()

        # Fresh engine, then load the saved file back.
        eng2 = _engine()
        load_res = handle_slash(eng2, f"/load {target}")
        assert load_res.action == "loaded"
        assert eng2.last_user_message() == "remember this"

    def test_sessions_listing(self, tmp_path, monkeypatch):
        # Point the sessions dir at tmp and drop a saved session there.
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        monkeypatch.setenv("HOME", str(tmp_path))
        sdir = tmp_path / ".dbmigratepro" / "sessions"
        sdir.mkdir(parents=True)
        eng = _engine()
        eng.assistant_reply("hi")
        eng.session.save(sdir / f"{eng.session.session_id}.jsonl")

        rows = list_sessions()
        assert len(rows) >= 1 and rows[0]["project"] == "proj"
        res = handle_slash(eng, "/sessions")
        assert "Saved sessions" in res.message
