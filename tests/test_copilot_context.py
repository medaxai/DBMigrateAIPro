"""
Tests for ai/copilot/context.py — context-window truncation (design §9).

Verifies the budget math, the keep-recent + SUMMARY collapse, and the two
provider-safety invariants: the kept window starts on a user message, and an
assistant tool_use is never split from its tool result.
"""

from __future__ import annotations

from ai.copilot.context import (
    conversation_tokens,
    extractive_summary,
    fit_messages,
    message_tokens,
)
from ai.providers.base import ProviderMessage, ToolCall


def _est(text: str) -> int:
    """Same ~4-chars/token heuristic the BaseProvider uses."""
    return max(1, (len(text) + 3) // 4) if text else 0


def _user(text: str) -> ProviderMessage:
    return ProviderMessage(role="user", text=text)


def _assistant(text: str = "", tool_calls=None) -> ProviderMessage:
    return ProviderMessage(role="assistant", text=text or None, tool_calls=tool_calls or [])


def _tool(text: str, call_id: str = "c1") -> ProviderMessage:
    return ProviderMessage(role="tool", text=text, tool_call_id=call_id)


def _alternating(n_pairs: int, *, size: int = 400) -> list[ProviderMessage]:
    """n_pairs of (user, assistant) messages, each `size` chars of filler."""
    msgs: list[ProviderMessage] = []
    for i in range(n_pairs):
        msgs.append(_user(f"u{i} " + "x" * size))
        msgs.append(_assistant(f"a{i} " + "y" * size))
    return msgs


class TestTokenMath:
    def test_message_tokens_counts_tool_args(self):
        m = _assistant("hello", [ToolCall("c1", "assess_table", {"schema": "HR", "table": "EMP"})])
        # text + tool name + serialized args all contribute
        assert message_tokens(m, _est) > _est("hello")

    def test_conversation_tokens_includes_system(self):
        msgs = [_user("hi"), _assistant("there")]
        total = conversation_tokens("SYSTEM PROMPT", msgs, _est)
        assert total == _est("SYSTEM PROMPT") + _est("hi") + _est("there")


class TestNoOp:
    def test_small_conversation_untouched(self):
        msgs = _alternating(2)
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=200_000, max_output_tokens=4096
        )
        assert out == msgs

    def test_returns_copy_not_alias(self):
        msgs = _alternating(2)
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=200_000, max_output_tokens=4096
        )
        assert out is not msgs

    def test_pathological_budget_is_noop(self):
        msgs = _alternating(20)
        # window fully consumed by the output reservation → don't drop anything
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=1000, max_output_tokens=4096
        )
        assert out == msgs

    def test_below_recency_floor_is_noop(self):
        msgs = _alternating(3)  # 6 messages, below keep_recent=10
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=100, max_output_tokens=10,
            keep_recent=10,
        )
        assert out == msgs


class TestTrim:
    def test_collapses_old_into_summary(self):
        msgs = _alternating(30, size=400)  # 60 messages, ~ tens of thousands of chars
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=4_000, max_output_tokens=500,
            keep_recent=10,
        )
        # First message is the synthetic SUMMARY; the tail is kept verbatim.
        assert out[0].role == "user"
        assert out[0].text.startswith("SUMMARY of earlier conversation")
        assert out[-1] is msgs[-1]
        # Result is materially shorter than the input.
        assert len(out) < len(msgs)

    def test_result_fits_budget(self):
        msgs = _alternating(40, size=400)
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=8_000, max_output_tokens=1000,
            keep_recent=10,
        )
        budget = int(8_000 * 0.9) - 1000
        assert conversation_tokens("sys", out, _est) <= budget

    def test_kept_window_starts_on_user(self):
        msgs = _alternating(30)
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=4_000, max_output_tokens=500,
            keep_recent=10,
        )
        # The first kept (post-summary) message must be a user turn.
        assert out[1].role == "user"

    def test_tool_use_not_split_from_result(self):
        # Build: filler … assistant(tool_use) → tool(result) → assistant(text) at the tail.
        msgs = _alternating(20, size=400)
        msgs += [
            _user("run assessment"),
            _assistant("", [ToolCall("c9", "assess_table", {"schema": "HR"})]),
            _tool("auto-convertible: 92%", "c9"),
            _assistant("Looks good."),
        ]
        out = fit_messages(
            "sys", msgs, estimate_tokens=_est, context_window=4_000, max_output_tokens=500,
            keep_recent=3,  # tail = assistant(tool_use), tool, assistant — a split risk
        )
        roles = [m.role for m in out]
        # No tool message may appear without an assistant tool_use before it.
        for i, m in enumerate(out):
            if m.role == "tool":
                assert i > 0 and out[i - 1].role == "assistant"
                assert out[i - 1].tool_calls, "tool result must follow an assistant tool_use"
        # And the window still opens on a user message (after the summary).
        assert roles[0] == "user"


class TestEngineIntegration:
    """The engine must fit the provider view before each completion (design §9)."""

    def _engine(self, window: int):
        from dataclasses import replace
        from ai.copilot import CopilotEngine, CopilotSession
        from ai.providers import MockProvider, text_response

        provider = MockProvider(text_response("ok " + "z" * 300, chunk=64))
        # Shrink the window so truncation triggers within a few turns.
        provider.capabilities = replace(provider.capabilities, context_window=window)
        session = CopilotSession.new(
            project_id="p", provider_name="mock", model="mock-1",
            system_prompt="SYSTEM " + "s" * 200,
        )
        return CopilotEngine(provider, session, max_tokens=200, context_keep_recent=6), provider

    def test_long_chat_is_truncated_before_send(self):
        engine, provider = self._engine(window=1_500)
        for i in range(25):
            engine.assistant_reply(f"question {i} " + "q" * 300)
        sent = provider.calls[-1].messages
        # The latest completion saw a compressed view: a SUMMARY up front…
        assert sent[0].role == "user" and sent[0].text.startswith("SUMMARY")
        # …and far fewer messages than the full ~50-message history.
        assert len(sent) < len(engine.session.turns)
        # The on-disk session stays whole (append-only) — nothing was lost.
        assert len(engine.session.turns) == 50

    def test_short_chat_sent_whole(self):
        engine, provider = self._engine(window=200_000)
        engine.assistant_reply("just one question")
        sent = provider.calls[-1].messages
        assert all(not (m.text or "").startswith("SUMMARY") for m in sent)


class TestSummary:
    def test_summary_mentions_tool_calls(self):
        msgs = [
            _user("migrate HR"),
            _assistant("", [ToolCall("c1", "discover_schema", {})]),
            _tool("3 tables", "c1"),
        ]
        digest = extractive_summary(msgs)
        assert "discover_schema" in digest
        assert "earlier messages condensed" in digest

    def test_summary_is_bounded(self):
        msgs = _alternating(200)  # 400 messages
        digest = extractive_summary(msgs)
        # Capped line count keeps the digest from itself blowing the budget.
        assert "still-earlier messages omitted" in digest
        assert digest.count("\n") <= 60
