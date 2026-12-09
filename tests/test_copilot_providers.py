"""
Tests for ai/providers/* — the Migration Copilot provider abstraction (v1.2 wk1).

Covers the MockProvider contract, the text/tool helper builders, the pricing
table, the registry/factory + key resolution, and the SDK-free native-stream
translation for both the Anthropic and OpenAI adapters. No network, no API key,
no LLM SDK required.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from ai.providers import (
    CancelToken,
    MockProvider,
    ProviderConfig,
    ProviderError,
    ProviderMessage,
    StreamCancelled,
    StreamEvent,
    StreamEventKind,
    ToolCall,
    ToolSchema,
    available_providers,
    build_provider,
    cost_for,
    is_known_model,
    resolve_api_key,
    text_response,
    tool_response,
)
from ai.providers.anthropic_provider import (
    to_anthropic_messages,
    to_anthropic_tools,
    translate_anthropic_stream,
)
from ai.providers.openai_provider import (
    to_openai_messages,
    to_openai_tools,
    translate_openai_stream,
)


def _kinds(events):
    return [e.kind for e in events]


# ── Helper builders ───────────────────────────────────────────────────────────

class TestHelperBuilders:
    def test_text_response_chunks_and_stops(self):
        events = text_response("hello world", chunk=4)
        assert _kinds(events)[-1] == StreamEventKind.STOP
        text = "".join(e.text for e in events if e.kind == StreamEventKind.TEXT_DELTA)
        assert text == "hello world"

    def test_tool_response_sequence(self):
        events = tool_response("assess_table", {"schema": "HR", "table": "EMP"})
        kinds = _kinds(events)
        assert kinds == [
            StreamEventKind.TOOL_CALL_START,
            StreamEventKind.TOOL_CALL_ARG_DELTA,
            StreamEventKind.TOOL_CALL_COMPLETE,
            StreamEventKind.STOP,
        ]
        complete = events[2]
        assert complete.tool_call_name == "assess_table"
        assert complete.tool_call_args == {"schema": "HR", "table": "EMP"}

    def test_tool_response_with_preamble(self):
        events = tool_response("x", {"a": 1}, preamble="Let me check.")
        assert events[0].kind == StreamEventKind.TEXT_DELTA
        assert any(e.kind == StreamEventKind.TOOL_CALL_START for e in events)


# ── MockProvider ────────────────────────────────────────────────────────────

class TestMockProvider:
    def test_replays_flat_script(self):
        p = MockProvider(text_response("hi", chunk=1))
        out = list(p.stream_completion("sys", [], []))
        assert _kinds(out)[-1] == StreamEventKind.STOP
        assert p.call_count == 1

    def test_records_call_inputs(self):
        p = MockProvider(text_response("ok"))
        tools = [ToolSchema("t", "desc", {"type": "object"})]
        msgs = [ProviderMessage(role="user", text="go")]
        list(p.stream_completion("SYSTEM", msgs, tools, temperature=0.2, max_tokens=99))
        rec = p.calls[0]
        assert rec.system == "SYSTEM"
        assert rec.messages[0].text == "go"
        assert rec.tools[0].name == "t"
        assert rec.temperature == 0.2
        assert rec.max_tokens == 99

    def test_multi_batch_script_advances_per_call(self):
        p = MockProvider([tool_response("a", {"x": 1}), text_response("done")])
        first = list(p.stream_completion("s", [], []))
        second = list(p.stream_completion("s", [], []))
        assert any(e.kind == StreamEventKind.TOOL_CALL_COMPLETE for e in first)
        assert "".join(e.text for e in second if e.kind == StreamEventKind.TEXT_DELTA) == "done"

    def test_exhausted_script_falls_back_to_stop(self):
        p = MockProvider(text_response("one"))
        list(p.stream_completion("s", [], []))      # consume the only batch
        out = list(p.stream_completion("s", [], []))  # past the end
        assert len(out) == 1 and out[0].kind == StreamEventKind.STOP

    def test_cancellation_raises_midstream(self):
        p = MockProvider(text_response("abcdef", chunk=1))
        token = CancelToken()
        token.cancel()
        gen = p.stream_completion("s", [], [], cancel=token)
        with pytest.raises(StreamCancelled):
            next(gen)

    def test_estimate_tokens_heuristic(self):
        p = MockProvider()
        assert p.estimate_tokens("") == 0
        assert p.estimate_tokens("abcd") == 1
        assert p.estimate_tokens("a" * 400) == 100


# ── Pricing ───────────────────────────────────────────────────────────────────

class TestPricing:
    def test_known_model_cost(self):
        # gpt-4o-mini: $0.15 / 1M input, $0.60 / 1M output
        assert cost_for("gpt-4o-mini", 1_000_000, 0) == Decimal("0.150000")
        assert cost_for("gpt-4o-mini", 0, 1_000_000) == Decimal("0.600000")

    def test_cached_tokens_priced_lower(self):
        # gpt-4o-mini cached input: $0.075 / 1M
        assert cost_for("gpt-4o-mini", 0, 0, cached_tokens=1_000_000) == Decimal("0.075000")

    def test_unknown_model_is_free_and_flagged(self):
        assert cost_for("does-not-exist", 1_000_000, 1_000_000) == Decimal("0")
        assert is_known_model("does-not-exist") is False
        assert is_known_model("gpt-4o") is True


# ── Registry / factory ────────────────────────────────────────────────────────

class TestRegistry:
    def test_mock_provider_builds_without_key(self):
        prov = build_provider(ProviderConfig(provider="mock", model="mock-1"))
        assert isinstance(prov, MockProvider)
        assert "mock" in available_providers()

    def test_unknown_provider_raises(self):
        with pytest.raises(ProviderError):
            build_provider(ProviderConfig(provider="nope", model="x"))

    def test_anthropic_without_key_raises(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        cfg = ProviderConfig(provider="anthropic", model="claude-haiku-4-5",
                             api_key_env="ANTHROPIC_API_KEY")
        # resolve_api_key may still hit a keyring; force the env path to be empty
        monkeypatch.setattr("ai.providers.registry.resolve_api_key", lambda c: None)
        with pytest.raises(ProviderError):
            build_provider(cfg)

    def test_resolve_api_key_from_env(self, monkeypatch):
        monkeypatch.setenv("MY_LLM_KEY", "sk-test-123")
        cfg = ProviderConfig(provider="openai", model="gpt-4o", api_key_env="MY_LLM_KEY")
        assert resolve_api_key(cfg) == "sk-test-123"


# ── Anthropic adapter ───────────────────────────────────────────────────────

class TestAnthropicTranslation:
    def test_text_stream(self):
        native = [
            NS(type="content_block_delta", index=0,
               delta=NS(type="text_delta", text="Hi")),
            NS(type="message_delta", delta=NS(stop_reason="end_turn")),
            NS(type="message_stop"),
        ]
        out = list(translate_anthropic_stream(native))
        assert out[0].kind == StreamEventKind.TEXT_DELTA and out[0].text == "Hi"
        assert out[-1].kind == StreamEventKind.STOP and out[-1].stop_reason == "end_turn"

    def test_tool_call_accumulates_and_parses(self):
        native = [
            NS(type="content_block_start", index=0,
               content_block=NS(type="tool_use", id="toolu_1", name="assess_table")),
            NS(type="content_block_delta", index=0,
               delta=NS(type="input_json_delta", partial_json='{"schema": "HR", ')),
            NS(type="content_block_delta", index=0,
               delta=NS(type="input_json_delta", partial_json='"table": "EMP"}')),
            NS(type="content_block_stop", index=0),
            NS(type="message_delta", delta=NS(stop_reason="tool_use")),
            NS(type="message_stop"),
        ]
        out = list(translate_anthropic_stream(native))
        assert _kinds(out) == [
            StreamEventKind.TOOL_CALL_START,
            StreamEventKind.TOOL_CALL_ARG_DELTA,
            StreamEventKind.TOOL_CALL_ARG_DELTA,
            StreamEventKind.TOOL_CALL_COMPLETE,
            StreamEventKind.STOP,
        ]
        complete = out[3]
        assert complete.tool_call_id == "toolu_1"
        assert complete.tool_call_args == {"schema": "HR", "table": "EMP"}

    def test_error_event(self):
        native = [NS(type="error", error=NS(message="overloaded"))]
        out = list(translate_anthropic_stream(native))
        assert out[0].kind == StreamEventKind.ERROR and out[0].error == "overloaded"

    def test_cancellation(self):
        native = [NS(type="content_block_delta", index=0,
                     delta=NS(type="text_delta", text="x"))]
        token = CancelToken()
        token.cancel()
        with pytest.raises(StreamCancelled):
            next(translate_anthropic_stream(native, cancel=token))

    def test_message_translation_shapes(self):
        msgs = [
            ProviderMessage(role="user", text="migrate HR"),
            ProviderMessage(role="assistant", text="planning",
                            tool_calls=[ToolCall("toolu_1", "assess_table", {"table": "EMP"})]),
            ProviderMessage(role="tool", text="95% ok", tool_call_id="toolu_1"),
        ]
        wire = to_anthropic_messages(msgs)
        assert wire[0] == {"role": "user", "content": "migrate HR"}
        assert wire[1]["role"] == "assistant"
        assert wire[1]["content"][1]["type"] == "tool_use"
        # tool result is encoded as a user-role tool_result block
        assert wire[2]["role"] == "user"
        assert wire[2]["content"][0]["type"] == "tool_result"
        assert wire[2]["content"][0]["tool_use_id"] == "toolu_1"

    def test_tool_schema_translation(self):
        tools = [ToolSchema("assess_table", "desc", {"type": "object"})]
        wire = to_anthropic_tools(tools)
        assert wire[0]["name"] == "assess_table"
        assert wire[0]["input_schema"] == {"type": "object"}


# ── OpenAI adapter ────────────────────────────────────────────────────────────

class TestOpenAITranslation:
    def test_text_stream(self):
        native = [
            NS(choices=[NS(delta=NS(content="Hello", tool_calls=None), finish_reason=None)]),
            NS(choices=[NS(delta=NS(content=None, tool_calls=None), finish_reason="stop")]),
        ]
        out = list(translate_openai_stream(native))
        assert out[0].kind == StreamEventKind.TEXT_DELTA and out[0].text == "Hello"
        assert out[-1].kind == StreamEventKind.STOP and out[-1].stop_reason == "stop"

    def test_tool_call_accumulates_across_fragments(self):
        native = [
            NS(choices=[NS(delta=NS(content=None, tool_calls=[
                NS(index=0, id="call_1", function=NS(name="assess_table", arguments=""))
            ]), finish_reason=None)]),
            NS(choices=[NS(delta=NS(content=None, tool_calls=[
                NS(index=0, id=None, function=NS(name=None, arguments='{"schema":"HR"}'))
            ]), finish_reason=None)]),
            NS(choices=[NS(delta=NS(content=None, tool_calls=None), finish_reason="tool_calls")]),
        ]
        out = list(translate_openai_stream(native))
        assert _kinds(out) == [
            StreamEventKind.TOOL_CALL_START,
            StreamEventKind.TOOL_CALL_ARG_DELTA,
            StreamEventKind.TOOL_CALL_COMPLETE,
            StreamEventKind.STOP,
        ]
        assert out[2].tool_call_args == {"schema": "HR"}
        assert out[-1].stop_reason == "tool_calls"

    def test_stream_without_finish_reason_still_closes(self):
        native = [
            NS(choices=[NS(delta=NS(content="hi", tool_calls=None), finish_reason=None)]),
        ]
        out = list(translate_openai_stream(native))
        assert out[-1].kind == StreamEventKind.STOP

    def test_cancellation(self):
        native = [NS(choices=[NS(delta=NS(content="x", tool_calls=None), finish_reason=None)])]
        token = CancelToken()
        token.cancel()
        with pytest.raises(StreamCancelled):
            next(translate_openai_stream(native, cancel=token))

    def test_message_translation_shapes(self):
        msgs = [
            ProviderMessage(role="user", text="migrate HR"),
            ProviderMessage(role="assistant", text="planning",
                            tool_calls=[ToolCall("call_1", "assess_table", {"table": "EMP"})]),
            ProviderMessage(role="tool", text="95% ok", tool_call_id="call_1"),
        ]
        wire = to_openai_messages("SYS", msgs)
        assert wire[0] == {"role": "system", "content": "SYS"}
        assert wire[1]["role"] == "user"
        assert wire[2]["tool_calls"][0]["function"]["name"] == "assess_table"
        assert wire[3]["role"] == "tool" and wire[3]["tool_call_id"] == "call_1"

    def test_tool_schema_translation(self):
        tools = [ToolSchema("assess_table", "desc", {"type": "object"})]
        wire = to_openai_tools(tools)
        assert wire[0]["type"] == "function"
        assert wire[0]["function"]["name"] == "assess_table"
        assert wire[0]["function"]["parameters"] == {"type": "object"}
