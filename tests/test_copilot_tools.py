"""
Tests for ai/copilot/tools.py + the engine's agentic loop (Week 3).

Covers the safety gate (hard refusals, arg validation, the confirmation gate
that fires on EVERY destructive call) and the dispatch loop where the model
calls a tool, the engine runs it, and the conversation continues.
"""

from __future__ import annotations

import pytest

from ai.copilot import (
    CopilotEngine,
    CopilotSession,
    DemoEngineAdapter,
    ToolRouter,
)
from ai.copilot.tools import REFUSED_TOOLS
from ai.providers import (
    MockProvider,
    StreamEvent,
    StreamEventKind,
    ToolCall,
    text_response,
    tool_response,
)


def _session() -> CopilotSession:
    return CopilotSession.new(
        project_id="p", provider_name="mock", model="mock-1", system_prompt="sys"
    )


# ── Safety gate ───────────────────────────────────────────────────────────────

class TestToolRouterSafetyGate:
    def test_hard_refusal_independent_of_registry(self):
        r = ToolRouter()
        for name in ["run_shell", "read_file", "modify_license", "set_credential"]:
            assert name in REFUSED_TOOLS
            res = r.dispatch(ToolCall("c", name, {}))
            assert res.success is False and "refused" in (res.error or "")

    def test_unknown_tool_returns_error_with_options(self):
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "frobnicate", {}))
        assert res.success is False and "unknown tool" in (res.error or "")

    def test_missing_required_argument(self):
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "assess_table", {"schema": "HR"}))  # no 'table'
        assert res.success is False and "table" in (res.error or "")

    def test_readonly_tool_runs_without_confirmation(self):
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "assess_table", {"schema": "HR", "table": "EMP"}))
        assert res.success is True and "95%" in res.content

    def test_destructive_tool_blocked_without_confirmation(self):
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "execute_migration", {"tables": ["EMP"]}))
        assert res.success is False and res.error == "confirmation_gate"

    def test_destructive_tool_allowed_with_user_confirmed(self):
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "execute_migration", {"tables": ["EMP"], "user_confirmed": True}))
        assert res.success is True and "completed" in res.content

    def test_destructive_tool_allowed_via_approval_callback(self):
        r = ToolRouter()
        res = r.dispatch(
            ToolCall("c", "execute_migration", {"tables": ["EMP"]}),
            approval_callback=lambda call: True,
        )
        assert res.success is True

    def test_approval_callback_denial_keeps_gate_closed(self):
        r = ToolRouter()
        res = r.dispatch(
            ToolCall("c", "execute_migration", {"tables": ["EMP"]}),
            approval_callback=lambda call: False,
        )
        assert res.success is False and res.error == "confirmation_gate"

    def test_handler_exception_becomes_structured_failure(self):
        class Boom(DemoEngineAdapter):
            def assess_table(self, schema, table):
                raise RuntimeError("db down")

        r = ToolRouter(adapter=Boom())
        res = r.dispatch(ToolCall("c", "assess_table", {"schema": "HR", "table": "EMP"}))
        assert res.success is False and "db down" in (res.error or "")

    def test_router_exposes_schemas(self):
        r = ToolRouter()
        names = {s.name for s in r.schemas}
        assert {"discover_schema", "assess_table", "execute_migration"} <= names

    def test_sync_to_github_is_readonly_no_approval(self):
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "sync_to_github", {"message": "snapshot"}))
        assert res.success is True and "Versioned" in res.content


# ── Agentic dispatch loop ─────────────────────────────────────────────────────

class TestAgenticLoop:
    def test_tool_call_then_final_answer(self):
        # Step 1: model calls assess_table. Step 2: model answers with text.
        provider = MockProvider([
            tool_response("assess_table", {"schema": "HR", "table": "EMP"}),
            text_response("EMP is 95% auto-convertible; ready to plan."),
        ])
        s = _session()
        engine = CopilotEngine(provider, s, router=ToolRouter())
        list(engine.converse("assess HR.EMP"))

        roles = [t.role for t in s.turns]
        assert roles == ["user", "assistant", "tool", "assistant"]
        # tool turn carries the successful result
        assert s.turns[2].tool_results[0].success is True
        assert "95%" in s.turns[2].tool_results[0].content
        # final assistant answer present
        assert "ready to plan" in s.turns[3].assistant_text()

    def test_destructive_call_gated_then_model_continues(self):
        # Model tries execute_migration without confirmation; gate blocks it; the
        # tool result tells the model to ask; step 2 it asks in text.
        provider = MockProvider([
            tool_response("execute_migration", {"tables": ["EMP"]}),
            text_response("This will write to the target. Confirm to proceed?"),
        ])
        s = _session()
        engine = CopilotEngine(provider, s, router=ToolRouter())
        list(engine.converse("migrate EMP now"))

        gated = s.turns[2].tool_results[0]
        assert gated.success is False and gated.error == "confirmation_gate"
        assert "Confirm" in s.turns[3].assistant_text()

    def test_converse_requires_router(self):
        engine = CopilotEngine(MockProvider(text_response("hi")), _session())
        with pytest.raises(ValueError):
            list(engine.converse("hi"))

    def test_step_budget_caps_tool_loops(self):
        # Model keeps calling a tool forever; max_tool_steps must stop it.
        always_tool = [tool_response("discover_schema", {})] * 20
        provider = MockProvider(always_tool)
        s = _session()
        engine = CopilotEngine(provider, s, router=ToolRouter(), max_tool_steps=3)
        list(engine.converse("loop"))
        # 3 steps → 3 assistant + 3 tool turns + 1 user
        assert sum(1 for t in s.turns if t.role == "assistant") == 3

    def test_no_tool_call_single_step(self):
        provider = MockProvider(text_response("Just answering directly."))
        s = _session()
        engine = CopilotEngine(provider, s, router=ToolRouter())
        list(engine.converse("hi"))
        assert [t.role for t in s.turns] == ["user", "assistant"]
