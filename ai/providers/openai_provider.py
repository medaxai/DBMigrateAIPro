"""
OpenAI adapter (gpt-4o, gpt-4o-mini, …).

Because Groq and Ollama both expose an OpenAI-compatible chat-completions API,
this adapter doubles as the base for those providers via a ``base_url``
override (see :class:`OpenAICompatibleProvider`). The SDK is imported lazily;
the native-stream → :class:`StreamEvent` translation in
:func:`translate_openai_stream` is a pure, SDK-free, network-free function.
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


# ── Wire translation: normalized messages/tools → OpenAI shape ───────────────

def to_openai_messages(system: str, messages: List[ProviderMessage]) -> List[Dict[str, Any]]:
    """Translate to OpenAI ``messages`` (system goes in-band as the first msg)."""
    out: List[Dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        if m.role == "user":
            out.append({"role": "user", "content": m.text or ""})
        elif m.role == "assistant":
            msg: Dict[str, Any] = {"role": "assistant", "content": m.text or None}
            if m.tool_calls:
                msg["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                    }
                    for tc in m.tool_calls
                ]
            out.append(msg)
        elif m.role == "tool":
            out.append(
                {"role": "tool", "tool_call_id": m.tool_call_id or "", "content": m.text or ""}
            )
    return out


def to_openai_tools(tools: List[ToolSchema]) -> List[Dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.input_schema,
            },
        }
        for t in tools
    ]


# ── Native stream → StreamEvent ──────────────────────────────────────────────

def translate_openai_stream(
    native_chunks: Iterable[Any],
    *,
    cancel: Optional[CancelToken] = None,
) -> Iterator[StreamEvent]:
    """Normalize an OpenAI streaming-chunk sequence into StreamEvents.

    OpenAI streams tool calls as ``delta.tool_calls`` fragments keyed by
    ``index``; ``id`` and ``function.name`` arrive on the first fragment,
    ``function.arguments`` accumulates across fragments. We emit START on first
    sight of an index, ARG_DELTA per fragment, and COMPLETE for every tracked
    call once ``finish_reason`` arrives.
    """
    # index → {"id", "name", "args"}
    tool_calls: Dict[int, Dict[str, Any]] = {}
    finished = False

    for chunk in native_chunks:
        if cancel is not None:
            cancel.check()

        choices = getattr(chunk, "choices", None) or []
        if not choices:
            continue
        choice = choices[0]
        delta = getattr(choice, "delta", None)

        if delta is not None:
            content = getattr(delta, "content", None)
            if content:
                yield StreamEvent.text_delta(content)

            for tc in getattr(delta, "tool_calls", None) or []:
                idx = getattr(tc, "index", 0)
                fn = getattr(tc, "function", None)
                if idx not in tool_calls:
                    call_id = getattr(tc, "id", None) or f"call_{idx}"
                    name = getattr(fn, "name", None) or ""
                    tool_calls[idx] = {"id": call_id, "name": name, "args": ""}
                    yield StreamEvent.tool_start(call_id, name)
                arg_piece = getattr(fn, "arguments", None) if fn is not None else None
                if arg_piece:
                    tool_calls[idx]["args"] += arg_piece
                    yield StreamEvent.tool_arg_delta(tool_calls[idx]["id"], arg_piece)

        finish = getattr(choice, "finish_reason", None)
        if finish:
            for idx in sorted(tool_calls):
                blk = tool_calls[idx]
                yield StreamEvent.tool_complete(blk["id"], blk["name"], _safe_json(blk["args"]))
            yield StreamEvent.stop(finish)
            finished = True

    if not finished:
        # Stream ended without an explicit finish_reason — close it out.
        for idx in sorted(tool_calls):
            blk = tool_calls[idx]
            yield StreamEvent.tool_complete(blk["id"], blk["name"], _safe_json(blk["args"]))
        yield StreamEvent.stop("end_turn")


def _safe_json(text: str) -> Dict[str, Any]:
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except (ValueError, TypeError):
        return {}


# ── Providers ────────────────────────────────────────────────────────────────

class OpenAIProvider(BaseProvider):
    name = "openai"

    capabilities = ProviderCapabilities(
        supports_tools=True,
        supports_streaming=True,
        supports_prompt_cache=True,
        context_window=128_000,
        max_output_tokens=16_384,
    )

    # Subclasses override to point at a compatible endpoint (Groq, Ollama).
    _base_url: Optional[str] = None

    def __init__(self, model: str, api_key: str, *, base_url: Optional[str] = None) -> None:
        self.model = model
        self._api_key = api_key
        self._base_url = base_url or self._base_url
        self._client = None

    def _get_client(self):
        if self._client is None:
            try:
                import openai  # lazy
            except ImportError as exc:  # pragma: no cover - env-dependent
                raise RuntimeError(
                    "The 'openai' package is required for the OpenAI/Groq/Ollama "
                    "providers. Install it with: pip install openai"
                ) from exc
            kwargs: Dict[str, Any] = {"api_key": self._api_key}
            if self._base_url:
                kwargs["base_url"] = self._base_url
            self._client = openai.OpenAI(**kwargs)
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
            "messages": to_openai_messages(system, messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            kwargs["tools"] = to_openai_tools(tools)

        try:
            stream = client.chat.completions.create(**kwargs)
            yield from translate_openai_stream(stream, cancel=cancel)
        except Exception as exc:
            logger.error(f"OpenAI stream error: {exc}")
            yield StreamEvent.err(str(exc))


class GroqProvider(OpenAIProvider):
    """Groq exposes an OpenAI-compatible API at a different base URL."""

    name = "groq"
    _base_url = "https://api.groq.com/openai/v1"

    capabilities = ProviderCapabilities(
        supports_tools=True,
        supports_streaming=True,
        supports_prompt_cache=False,
        context_window=131_072,
        max_output_tokens=8192,
    )


class OllamaProvider(OpenAIProvider):
    """Local models via Ollama's OpenAI-compatible endpoint. No API key needed."""

    name = "ollama"
    _base_url = "http://localhost:11434/v1"

    capabilities = ProviderCapabilities(
        supports_tools=True,           # model-dependent; JSON-mode fallback is future work
        supports_streaming=True,
        supports_prompt_cache=False,
        context_window=32_768,
        max_output_tokens=4096,
    )

    def __init__(self, model: str, api_key: str = "ollama", *, base_url: Optional[str] = None) -> None:
        # Ollama ignores the key but the OpenAI SDK requires a non-empty string.
        super().__init__(model, api_key or "ollama", base_url=base_url)
