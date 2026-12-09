"""
Anthropic adapter (claude-* models).

The SDK is imported lazily inside :meth:`stream_completion`, so importing this
module never requires the ``anthropic`` package — tests and other providers
load fine without it. The native-stream → :class:`StreamEvent` translation
lives in :func:`translate_anthropic_stream`, a pure function over duck-typed
event objects, so it is unit-testable with no SDK and no network.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, Iterator, List, Optional

from loguru import logger

from .base import (
    BaseProvider,
    CancelToken,
    ProviderCapabilities,
    ProviderMessage,
    StreamEvent,
    ToolSchema,
)


# ── Wire translation: normalized messages/tools → Anthropic shape ────────────

def to_anthropic_messages(messages: List[ProviderMessage]) -> List[Dict[str, Any]]:
    """Translate normalized :class:`ProviderMessage` list to Anthropic ``messages``.

    Anthropic encodes tool calls as ``tool_use`` content blocks on assistant
    turns and tool results as ``tool_result`` blocks on *user* turns.
    """
    out: List[Dict[str, Any]] = []
    for m in messages:
        if m.role == "user":
            out.append({"role": "user", "content": m.text or ""})
        elif m.role == "assistant":
            blocks: List[Dict[str, Any]] = []
            if m.text:
                blocks.append({"type": "text", "text": m.text})
            for tc in m.tool_calls:
                blocks.append(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments}
                )
            out.append({"role": "assistant", "content": blocks or ""})
        elif m.role == "tool":
            out.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": m.tool_call_id or "",
                            "content": m.text or "",
                        }
                    ],
                }
            )
    return out


def to_anthropic_tools(tools: List[ToolSchema]) -> List[Dict[str, Any]]:
    return [
        {"name": t.name, "description": t.description, "input_schema": t.input_schema}
        for t in tools
    ]


# ── Native stream → StreamEvent ──────────────────────────────────────────────

def translate_anthropic_stream(
    native_events: Iterable[Any],
    *,
    cancel: Optional[CancelToken] = None,
) -> Iterator[StreamEvent]:
    """Normalize an Anthropic streaming-event sequence into StreamEvents.

    Handles the event types: ``content_block_start`` / ``content_block_delta``
    (text_delta, input_json_delta) / ``content_block_stop`` / ``message_delta``
    (stop_reason) / ``message_stop`` / ``error``. Tool-call JSON arguments are
    accumulated per content-block index and parsed on block stop.
    """
    # index → {"id", "name", "json"} for in-flight tool_use blocks
    tool_blocks: Dict[int, Dict[str, Any]] = {}
    stop_reason = "end_turn"

    for ev in native_events:
        if cancel is not None:
            cancel.check()

        etype = getattr(ev, "type", None)

        if etype == "content_block_start":
            block = getattr(ev, "content_block", None)
            btype = getattr(block, "type", None)
            if btype == "tool_use":
                idx = getattr(ev, "index", 0)
                call_id = getattr(block, "id", f"call_{idx}")
                name = getattr(block, "name", "")
                tool_blocks[idx] = {"id": call_id, "name": name, "json": ""}
                yield StreamEvent.tool_start(call_id, name)

        elif etype == "content_block_delta":
            delta = getattr(ev, "delta", None)
            dtype = getattr(delta, "type", None)
            if dtype == "text_delta":
                yield StreamEvent.text_delta(getattr(delta, "text", "") or "")
            elif dtype == "input_json_delta":
                idx = getattr(ev, "index", 0)
                partial = getattr(delta, "partial_json", "") or ""
                if idx in tool_blocks:
                    tool_blocks[idx]["json"] += partial
                    yield StreamEvent.tool_arg_delta(tool_blocks[idx]["id"], partial)

        elif etype == "content_block_stop":
            idx = getattr(ev, "index", 0)
            blk = tool_blocks.pop(idx, None)
            if blk is not None:
                args = _safe_json(blk["json"])
                yield StreamEvent.tool_complete(blk["id"], blk["name"], args)

        elif etype == "message_delta":
            delta = getattr(ev, "delta", None)
            sr = getattr(delta, "stop_reason", None)
            if sr:
                stop_reason = sr

        elif etype == "message_stop":
            yield StreamEvent.stop(stop_reason)

        elif etype == "error":
            err = getattr(ev, "error", None)
            msg = getattr(err, "message", None) or str(err) or "anthropic stream error"
            yield StreamEvent.err(msg)


def _safe_json(text: str) -> Dict[str, Any]:
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (ValueError, TypeError):
        return {}


# ── Provider ─────────────────────────────────────────────────────────────────

class AnthropicProvider(BaseProvider):
    name = "anthropic"

    capabilities = ProviderCapabilities(
        supports_tools=True,
        supports_streaming=True,
        supports_prompt_cache=True,
        context_window=200_000,
        max_output_tokens=8192,
    )

    def __init__(self, model: str, api_key: str, *, prompt_caching: bool = True) -> None:
        self.model = model
        self._api_key = api_key
        self._prompt_caching = prompt_caching
        self._client = None  # lazily constructed

    def _get_client(self):
        if self._client is None:
            try:
                import anthropic  # lazy — not a hard dependency of this module
            except ImportError as exc:  # pragma: no cover - env-dependent
                raise RuntimeError(
                    "The 'anthropic' package is required for the Anthropic provider. "
                    "Install it with: pip install anthropic"
                ) from exc
            self._client = anthropic.Anthropic(api_key=self._api_key)
        return self._client

    def stream_completion(
        self,
        system: str,
        messages: List[ProviderMessage],
        tools: List[ToolSchema],
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        cancel: Optional[CancelToken] = None,
    ) -> Iterator[StreamEvent]:
        client = self._get_client()
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "system": system,
            "messages": to_anthropic_messages(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if tools:
            kwargs["tools"] = to_anthropic_tools(tools)

        try:
            with client.messages.stream(**kwargs) as stream:
                yield from translate_anthropic_stream(stream, cancel=cancel)
        except Exception as exc:  # network / SDK errors surface as ERROR events
            logger.error(f"Anthropic stream error: {exc}")
            yield StreamEvent.err(str(exc))
