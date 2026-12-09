"""
Tests for ai/local/* — DBMigrateAIPro's own, self-contained AI engine.

Verifies the provider works with NO model file and NO network (the built-in
knowledge floor), that it's wired as the default provider, and that the
curated knowledge base answers the common migration questions. No GPU, no
llama-cpp, no API key required.
"""

from __future__ import annotations

import pytest

from ai.local import DBMigrateAIProvider, default_model_path, model_available
from ai.local.rules_fallback import KNOWLEDGE, RulesKnowledge
from ai.providers import (
    DEFAULT_PROVIDER,
    ProviderMessage,
    StreamEventKind,
    available_providers,
    build_provider,
    default_config,
    is_known_model,
)


def _text(events) -> str:
    return "".join(e.text for e in events if e.kind == StreamEventKind.TEXT_DELTA)


# ── Built-in knowledge engine ──────────────────────────────────────────────

class TestRulesKnowledge:
    def test_type_mapping_question(self):
        kb = RulesKnowledge()
        ans = kb.respond("how do I map Oracle NUMBER to postgres?")
        assert "NUMERIC" in ans and "INTEGER" in ans

    def test_package_question(self):
        kb = RulesKnowledge()
        ans = kb.respond("how do I convert an Oracle package?")
        assert "SCHEMA" in ans

    def test_sequence_resync_question(self):
        kb = RulesKnowledge()
        ans = kb.respond("getting duplicate key after migration")
        assert "setval" in ans

    def test_unknown_question_gets_helpful_fallback(self):
        kb = RulesKnowledge()
        ans = kb.respond("what's the weather like")
        assert "DBMigrateAIPro" in ans

    def test_every_entry_has_patterns_and_answer(self):
        for entry in KNOWLEDGE:
            assert entry.patterns and entry.answer and entry.name


# ── Provider (no model → built-in floor) ────────────────────────────────────

class TestDBMigrateAIProviderFallback:
    def test_streams_builtin_answer_without_model(self, monkeypatch):
        # Force "no model" regardless of the host environment.
        monkeypatch.setattr(DBMigrateAIProvider, "has_model", lambda self: False)
        prov = DBMigrateAIProvider(model_path="/nonexistent/model.gguf")
        msgs = [ProviderMessage(role="user", text="how do I convert a package?")]
        events = list(prov.stream_completion("sys", msgs, []))
        assert events[-1].kind == StreamEventKind.STOP
        assert "SCHEMA" in _text(events)

    def test_never_errors_on_unknown_with_fallback(self, monkeypatch):
        monkeypatch.setattr(DBMigrateAIProvider, "has_model", lambda self: False)
        prov = DBMigrateAIProvider()
        events = list(prov.stream_completion("sys", [ProviderMessage(role="user", text="hi")], []))
        assert not any(e.kind == StreamEventKind.ERROR for e in events)
        assert events[-1].kind == StreamEventKind.STOP

    def test_errors_when_no_model_and_fallback_disabled(self, monkeypatch):
        monkeypatch.setattr(DBMigrateAIProvider, "has_model", lambda self: False)
        prov = DBMigrateAIProvider(allow_fallback=False)
        events = list(prov.stream_completion("sys", [ProviderMessage(role="user", text="hi")], []))
        assert events[0].kind == StreamEventKind.ERROR

    def test_zero_cost(self):
        prov = DBMigrateAIProvider()
        assert prov.cost_estimate(10_000, 5_000) == 0
        assert is_known_model("dbmigrateai-local") is True


# ── Default wiring ──────────────────────────────────────────────────────────

class TestDefaultProvider:
    def test_dbmigrateai_is_default(self):
        assert DEFAULT_PROVIDER == "dbmigrateai"
        assert "dbmigrateai" in available_providers()

    def test_build_default_provider_no_key_needed(self):
        prov = build_provider(default_config())
        assert isinstance(prov, DBMigrateAIProvider)

    def test_default_model_path_is_a_string(self):
        # Doesn't have to exist — just resolves to a sensible location.
        path = default_model_path()
        assert isinstance(path, str) and path.endswith(".gguf")

    def test_model_available_false_for_missing_path(self):
        assert model_available("/definitely/not/here.gguf") is False
