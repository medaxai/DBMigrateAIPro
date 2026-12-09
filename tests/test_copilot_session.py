"""
Tests for ai/copilot/* — session model, JSONL persistence, system-prompt
builder, and the streaming turn loop. Uses MockProvider — no network, no model.
"""

from __future__ import annotations

import pytest

from ai.copilot import (
    CopilotEngine,
    CopilotSession,
    ProjectContext,
    build_system_prompt,
    prompt_hash,
)
from ai.copilot.session import AssistantBlock, ToolResult
from ai.providers import (
    CancelToken,
    MockProvider,
    StreamCancelled,
    StreamEventKind,
    ToolCall,
    ToolSchema,
    text_response,
    tool_response,
)


def _session(system_prompt: str = "sys") -> CopilotSession:
    return CopilotSession.new(
        project_id="proj1", provider_name="mock", model="mock-1", system_prompt=system_prompt
    )


# ── Session model ───────────────────────────────────────────────────────────

class TestSessionModel:
    def test_new_session_has_id(self):
        s = _session()
        assert s.session_id and s.project_id == "proj1"

    def test_turn_ids_monotonic(self):
        s = _session()
        s.add_user_turn("hi")
        s.add_assistant_turn([AssistantBlock(kind="text", text="hello")])
        s.add_user_turn("bye")
        assert [t.turn_id for t in s.turns] == [0, 1, 2]

    def test_to_provider_messages_roundtrips_roles(self):
        s = _session()
        s.add_user_turn("migrate HR")
        s.add_assistant_turn([
            AssistantBlock(kind="text", text="planning"),
            AssistantBlock(kind="tool_use", tool_call=ToolCall("c1", "assess_table", {"t": "EMP"})),
        ])
        s.add_tool_turn([ToolResult("c1", True, "95% ok")])
        msgs = s.to_provider_messages()
        assert msgs[0].role == "user"
        assert msgs[1].role == "assistant" and msgs[1].tool_calls[0].name == "assess_table"
        assert msgs[2].role == "tool" and msgs[2].tool_call_id == "c1"


# ── Persistence ───────────────────────────────────────────────────────────────

class TestPersistence:
    def test_save_load_roundtrip(self, tmp_path):
        s = _session("frozen prompt")
        s.add_user_turn("hello")
        s.add_assistant_turn([
            AssistantBlock(kind="text", text="hi there"),
            AssistantBlock(kind="tool_use", tool_call=ToolCall("c1", "discover_schema", {"x": 1})),
        ])
        s.add_tool_turn([ToolResult("c1", True, "3 tables")])
        path = tmp_path / "session.jsonl"
        s.save(path)

        loaded = CopilotSession.load(path)
        assert loaded.session_id == s.session_id
        assert loaded.system_prompt == "frozen prompt"
        assert len(loaded.turns) == 3
        assert loaded.turns[1].tool_calls()[0].name == "discover_schema"
        assert loaded.turns[2].tool_results[0].content == "3 tables"

    def test_load_rejects_headerless_file(self, tmp_path):
        bad = tmp_path / "bad.jsonl"
        bad.write_text('{"turn_id": 0, "role": "user"}\n', encoding="utf-8")
        with pytest.raises(ValueError):
            CopilotSession.load(bad)


# ── System prompt ─────────────────────────────────────────────────────────────

class TestSystemPrompt:
    def test_is_deterministic(self):
        ctx = ProjectContext(project_name="P", source_schema="HR", table_count=42)
        a = build_system_prompt(ctx)
        b = build_system_prompt(ctx)
        assert a == b and prompt_hash(a) == prompt_hash(b)

    def test_contains_identity_and_project_context(self):
        ctx = ProjectContext(project_name="Acme", source_schema="SALES", phase="conversion")
        p = build_system_prompt(ctx)
        assert "Migration Copilot" in p
        assert "SALES" in p and "conversion" in p

    def test_tool_inventory_marks_approval(self):
        tools = [
            ToolSchema("discover_schema", "list tables", {"type": "object"}),
            ToolSchema("execute_migration", "run it", {"type": "object"}, requires_approval=True),
        ]
        p = build_system_prompt(ProjectContext(), tools)
        assert "discover_schema" in p
        assert "requires user confirmation" in p

    def test_includes_quirks_from_knowledge(self):
        p = build_system_prompt(ProjectContext())
        assert "gotchas" in p.lower()

    def test_requires_validation_before_success(self):
        p = build_system_prompt(ProjectContext())
        assert "without a green validation proof" in p
        assert "read_validation_report" in p


# ── Engine turn loop ────────────────────────────────────────────────────────

class TestEngineLoop:
    def test_text_turn_persists_and_updates_ledger(self, tmp_path):
        provider = MockProvider(text_response("Hello, I can help migrate.", chunk=5))
        s = _session()
        path = tmp_path / "s.jsonl"
        engine = CopilotEngine(provider, s, autosave_path=str(path))

        reply = engine.assistant_reply("hi")
        assert reply == "Hello, I can help migrate."
        # user + assistant turns recorded
        assert [t.role for t in s.turns] == ["user", "assistant"]
        assert s.turns[1].assistant_text() == "Hello, I can help migrate."
        # ledger advanced
        assert s.metadata.total_output_tokens > 0
        assert s.metadata.last_call_at is not None
        # autosaved + reloadable
        assert CopilotSession.load(path).turns[1].assistant_text() == reply

    def test_tool_call_recorded_as_block(self):
        provider = MockProvider(tool_response("assess_table", {"schema": "HR", "table": "EMP"}))
        s = _session()
        engine = CopilotEngine(provider, s, tools=[ToolSchema("assess_table", "d", {"type": "object"})])
        list(engine.send_message("assess HR.EMP"))
        calls = s.turns[1].tool_calls()
        assert calls and calls[0].name == "assess_table"
        assert calls[0].arguments == {"schema": "HR", "table": "EMP"}

    def test_cancellation_still_finalizes_turn(self):
        provider = MockProvider(text_response("this will be cut", chunk=2))
        s = _session()
        engine = CopilotEngine(provider, s)
        token = CancelToken()
        token.cancel()
        with pytest.raises(StreamCancelled):
            list(engine.send_message("hi", cancel=token))
        # user turn + a finalized (possibly empty) assistant turn both exist
        assert [t.role for t in s.turns] == ["user", "assistant"]

    def test_multi_turn_history_grows(self):
        provider = MockProvider([text_response("first"), text_response("second")])
        s = _session()
        engine = CopilotEngine(provider, s)
        engine.assistant_reply("one")
        engine.assistant_reply("two")
        assert [t.role for t in s.turns] == ["user", "assistant", "user", "assistant"]
        # second provider call saw the full prior history (4 prior messages → +1 new user)
        assert len(provider.calls[1].messages) == 3
