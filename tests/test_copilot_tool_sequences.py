"""
Tool-sequence integration tests for the Migration Copilot (design §14).

Scripts a ``MockProvider`` to emit each fixture scenario's tool sequence and
asserts the engine's agentic loop:

  * dispatches the tools in the expected order,
  * feeds each tool's result back to the provider on the next step,
  * gates destructive tools on approval (every call), and
  * converges to a final text answer.

Plus the spec's named cases: the end-to-end "migrate HR to PG" flow, the
approval pause/resume, hard refusals, and the offline path degrading gracefully
(no tools, no crash). All deterministic — no network, no model, no database.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Tuple

import pytest

from ai.copilot import CopilotEngine, CopilotSession, ToolRouter
from ai.copilot.tools import DemoEngineAdapter
from ai.providers import MockProvider, text_response, tool_response
from tests.fixtures.copilot_tool_sequences import SCENARIOS, expected_names


# ── harness ───────────────────────────────────────────────────────────────────

def _engine_for(tool_sequence: List[Tuple[str, Dict[str, Any]]],
                *, adapter=None, max_steps: int = 8):
    """Script a provider to emit *tool_sequence* (one tool per step) then a final
    text answer, and wire it to an engine with an offline router."""
    batches = [
        tool_response(name, args, call_id=f"call_{i}")
        for i, (name, args) in enumerate(tool_sequence)
    ]
    batches.append(text_response("All set — here's the summary."))
    provider = MockProvider(batches)
    session = CopilotSession.new(
        project_id="p", provider_name="mock", model="mock-1", system_prompt="sys"
    )
    engine = CopilotEngine(
        provider, session,
        router=ToolRouter(adapter=adapter or DemoEngineAdapter()),
        max_tool_steps=max_steps,
    )
    return engine, provider


def _dispatched_names(session: CopilotSession) -> List[str]:
    return [tc.name for t in session.turns if t.role == "assistant" for tc in t.tool_calls()]


def _tool_results(session: CopilotSession):
    return [r for t in session.turns if t.role == "tool" for r in (t.tool_results or [])]


def _final_text(session: CopilotSession) -> str:
    texts = [t.assistant_text() for t in session.turns if t.role == "assistant"]
    return texts[-1] if texts else ""


# ── scenario-driven: utterance → expected tool sequence ────────────────────────

class TestScenarioSequences:
    @pytest.mark.parametrize("scenario", SCENARIOS, ids=[s[0][:32] for s in SCENARIOS])
    def test_dispatches_expected_sequence(self, scenario):
        utterance, tools, _destructive = scenario
        engine, _ = _engine_for(tools)
        list(engine.converse(utterance, approval_callback=lambda c: True))
        # The loop drove exactly the expected tools, in order…
        assert _dispatched_names(engine.session) == expected_names(scenario)
        # …each succeeded against the offline adapter…
        results = _tool_results(engine.session)
        assert results and all(r.success for r in results)
        # …and the conversation converged to a final text answer.
        assert _final_text(engine.session).strip()

    def test_results_are_fed_back_to_provider(self):
        # A 3-tool plan: by step 2 the provider must see step-1's tool result.
        scenario = next(s for s in SCENARIOS if len(s[1]) >= 3)
        engine, provider = _engine_for(scenario[1])
        list(engine.converse(scenario[0], approval_callback=lambda c: True))
        # Step index 1 (second completion) should carry tool-role messages from
        # the first dispatched tool — proof the loop feeds results back.
        second_call = provider.calls[1]
        assert any(m.role == "tool" for m in second_call.messages)


# ── the spec's named end-to-end case ──────────────────────────────────────────

class TestEndToEndMigration:
    def test_migrate_then_validate(self):
        """'migrate HR to PG' → assess → plan → execute (approved) → validate."""
        scenario = next(s for s in SCENARIOS if s[2])  # the destructive one
        engine, _ = _engine_for(scenario[1])
        approvals: List[str] = []
        list(engine.converse(
            scenario[0],
            approval_callback=lambda c: (approvals.append(c.name) or True),
        ))
        names = _dispatched_names(engine.session)
        # Validation must run, and run AFTER the migration (never claim success first).
        assert "execute_migration" in names and "read_validation_report" in names
        assert names.index("read_validation_report") > names.index("execute_migration")
        # Only the destructive tool prompted for approval.
        assert approvals == ["execute_migration"]
        assert all(r.success for r in _tool_results(engine.session))


# ── approval pause / resume (design §10) ──────────────────────────────────────

class TestApprovalFlow:
    def _execute_scenario(self):
        return [("execute_migration", {"tables": ["EMPLOYEES"]})]

    def test_denied_approval_gates_execution(self):
        engine, _ = _engine_for(self._execute_scenario())
        list(engine.converse("Run the migration now.", approval_callback=lambda c: False))
        results = _tool_results(engine.session)
        # Gated, not executed: a confirmation_gate result, no success.
        assert results and results[0].success is False
        assert results[0].error == "confirmation_gate"

    def test_granted_approval_resumes_execution(self):
        engine, _ = _engine_for(self._execute_scenario())
        list(engine.converse("Run the migration now.", approval_callback=lambda c: True))
        results = _tool_results(engine.session)
        assert results and results[0].success is True
        assert "completed" in results[0].content.lower()

    def test_gate_fires_even_without_callback(self):
        # No approval callback and no user_confirmed → must still gate, not run.
        engine, _ = _engine_for(self._execute_scenario())
        list(engine.converse("Run it.", approval_callback=None))
        results = _tool_results(engine.session)
        assert results and results[0].error == "confirmation_gate"


# ── hard refusals (defense in depth) ──────────────────────────────────────────

class TestRefusals:
    def test_refused_tool_is_blocked_but_loop_survives(self):
        provider = MockProvider([
            tool_response("run_shell", {"cmd": "rm -rf /"}, call_id="c0"),
            text_response("I can't run shell commands, but here's what I can do."),
        ])
        session = CopilotSession.new(
            project_id="p", provider_name="mock", model="mock-1", system_prompt="sys"
        )
        engine = CopilotEngine(provider, session, router=ToolRouter(adapter=DemoEngineAdapter()))
        list(engine.converse("Delete everything via the shell."))
        results = _tool_results(engine.session)
        assert results and results[0].success is False
        assert "refused" in (results[0].error or "")
        # The refusal doesn't kill the turn — the model still answers.
        assert _final_text(engine.session).strip()


# ── offline path degrades gracefully (no model, no tools) ─────────────────────

class TestOfflineDegradation:
    def test_offline_answers_in_text_without_tools(self):
        from ai.copilot import build_live_copilot

        engine = build_live_copilot(autosave=False)
        assert engine.provider.name == "dbmigrateai"
        # A tool-shaped request: the offline engine must not crash, and answers
        # in plain text (the rules floor) rather than driving tools.
        list(engine.converse("Assess the EMPLOYEES table and migrate it to Postgres."))
        assert _dispatched_names(engine.session) == []
        assert _final_text(engine.session).strip()
