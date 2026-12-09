"""
Provider abstraction — the swappable LLM backend behind Migration Copilot.

Implements the structures from ``docs/specs/v1.2_copilot_llm_structures.md``
§5 (provider abstraction) and §9 (streaming + cancellation), with one
deliberate deviation: ``stream_completion`` is a **synchronous** generator
(``Iterator[StreamEvent]``) rather than ``async``. The rest of the engine and
the entire test-suite are synchronous, the CLI agent already yields text
chunks synchronously, and the PyQt UI streams from a worker thread — so a sync
generator integrates cleanly and stays trivially testable. The normalized
``StreamEvent`` shape, ``CancelToken`` semantics, ``ToolSchema``,
``ProviderMessage`` and ``ProviderCapabilities`` are all faithful to the spec.

Nothing in this module performs network I/O. Concrete adapters
(``anthropic_provider``, ``openai_provider``, ``ollama_provider`` …) translate
their native SDK stream into the ``StreamEvent`` enum defined here. The
``MockProvider`` yields scripted events for cost-free, deterministic tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, Iterator, List, Literal, Optional, Protocol, runtime_checkable


# ── Cancellation ─────────────────────────────────────────────────────────────

class StreamCancelled(Exception):
    """Raised inside a provider stream when its CancelToken is tripped."""


class CancelToken:
    """A one-shot cancellation flag handed to every stream.

    The UI (or a parent task) calls :meth:`cancel`; the provider adapter calls
    :meth:`check` between chunks. Cancellation is cooperative — the provider is
    responsible for closing its underlying HTTP stream on the next yield point.
    """

    __slots__ = ("_cancelled",)

    def __init__(self) -> None:
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def check(self) -> None:
        """Raise :class:`StreamCancelled` if cancellation was requested."""
        if self._cancelled:
            raise StreamCancelled()


# ── Tool + message shapes (provider-agnostic) ────────────────────────────────

@dataclass(frozen=True)
class ToolSchema:
    """A tool the Copilot may call, expressed as provider-agnostic JSONSchema.

    Adapters translate this into each provider's native tool format
    (Anthropic ``input_schema``, OpenAI ``function.parameters``, …).
    """

    name: str
    description: str
    input_schema: Dict[str, Any]
    # Side-effecting tools gate every call regardless of prior approval; see
    # spec §4 "confirmation gate". The dispatch layer enforces this — it is
    # surfaced here so the system-prompt builder can describe it.
    requires_approval: bool = False


@dataclass(frozen=True)
class ToolCall:
    """A tool invocation the model requested."""

    id: str
    name: str
    arguments: Dict[str, Any]


@dataclass
class ProviderMessage:
    """One normalized chat message, translatable to any provider's wire shape.

    Exactly one of the content fields is meaningful per role:
      * ``user``      → ``text``
      * ``assistant`` → ``text`` and/or ``tool_calls``
      * ``tool``      → ``text`` (the result) + ``tool_call_id`` it answers
    """

    role: Literal["user", "assistant", "tool"]
    text: Optional[str] = None
    tool_calls: List[ToolCall] = field(default_factory=list)
    tool_call_id: Optional[str] = None


# ── Streaming events (the normalized union, spec §5) ─────────────────────────

class StreamEventKind(str, Enum):
    TEXT_DELTA = "text_delta"
    TOOL_CALL_START = "tool_call_start"
    TOOL_CALL_ARG_DELTA = "tool_call_arg_delta"
    TOOL_CALL_COMPLETE = "tool_call_complete"
    STOP = "stop"
    ERROR = "error"


@dataclass
class StreamEvent:
    """The unified stream chunk every adapter normalizes its native stream to."""

    kind: StreamEventKind
    text: Optional[str] = None                       # TEXT_DELTA
    tool_call_id: Optional[str] = None               # TOOL_CALL_*
    tool_call_name: Optional[str] = None             # TOOL_CALL_START
    tool_call_args_delta: Optional[str] = None       # TOOL_CALL_ARG_DELTA (partial JSON)
    tool_call_args: Optional[Dict[str, Any]] = None  # TOOL_CALL_COMPLETE (parsed)
    stop_reason: Optional[str] = None                # STOP
    error: Optional[str] = None                      # ERROR

    # ── ergonomic constructors ───────────────────────────────────────────
    @classmethod
    def text_delta(cls, text: str) -> "StreamEvent":
        return cls(kind=StreamEventKind.TEXT_DELTA, text=text)

    @classmethod
    def tool_start(cls, call_id: str, name: str) -> "StreamEvent":
        return cls(kind=StreamEventKind.TOOL_CALL_START, tool_call_id=call_id, tool_call_name=name)

    @classmethod
    def tool_arg_delta(cls, call_id: str, partial_json: str) -> "StreamEvent":
        return cls(kind=StreamEventKind.TOOL_CALL_ARG_DELTA, tool_call_id=call_id,
                   tool_call_args_delta=partial_json)

    @classmethod
    def tool_complete(cls, call_id: str, name: str, args: Dict[str, Any]) -> "StreamEvent":
        return cls(kind=StreamEventKind.TOOL_CALL_COMPLETE, tool_call_id=call_id,
                   tool_call_name=name, tool_call_args=args)

    @classmethod
    def stop(cls, reason: str = "end_turn") -> "StreamEvent":
        return cls(kind=StreamEventKind.STOP, stop_reason=reason)

    @classmethod
    def err(cls, message: str) -> "StreamEvent":
        return cls(kind=StreamEventKind.ERROR, error=message)


# ── Capabilities + configuration ─────────────────────────────────────────────

@dataclass(frozen=True)
class ProviderCapabilities:
    supports_tools: bool
    supports_streaming: bool
    supports_prompt_cache: bool
    context_window: int
    max_output_tokens: int


@dataclass
class ProviderConfig:
    """Mirrors one ``[providers.*]`` block in ``~/.dbmigratepro/copilot.toml``."""

    provider: str                         # "anthropic" | "openai" | "groq" | "ollama" | "mock"
    model: str
    api_key_env: str = ""                 # env var holding the key (BYOK)
    endpoint: str = ""                    # for ollama / custom gateways
    max_tokens: int = 4096
    temperature_planning: float = 0.0
    temperature_narration: float = 0.3
    prompt_caching: bool = True


# ── The Provider interface ───────────────────────────────────────────────────

@runtime_checkable
class Provider(Protocol):
    """Single internal interface; concrete adapters implement it.

    Copilot logic never branches on which provider is active.
    """

    name: str
    model: str
    capabilities: ProviderCapabilities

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
        ...

    def estimate_tokens(self, text: str) -> int:
        ...

    def cost_estimate(
        self, input_tokens: int, output_tokens: int, cached_tokens: int = 0
    ) -> Decimal:
        ...


class BaseProvider:
    """Shared behaviour for concrete adapters (token heuristic, costing).

    Subclasses set ``name``, ``model``, ``capabilities`` and implement
    :meth:`stream_completion`.
    """

    name: str = "base"
    model: str = ""
    capabilities: ProviderCapabilities = ProviderCapabilities(
        supports_tools=True, supports_streaming=True, supports_prompt_cache=False,
        context_window=128_000, max_output_tokens=4096,
    )

    def estimate_tokens(self, text: str) -> int:
        """Cheap, provider-independent estimate (~4 chars/token).

        Adapters with a real tokenizer should override. This is only used for
        pre-send context-window checks and rough cost display, where a ±15%
        error is acceptable.
        """
        if not text:
            return 0
        return max(1, (len(text) + 3) // 4)

    def cost_estimate(
        self, input_tokens: int, output_tokens: int, cached_tokens: int = 0
    ) -> Decimal:
        # Imported lazily to avoid a circular import at module load.
        from .pricing import cost_for
        return cost_for(self.model, input_tokens, output_tokens, cached_tokens)

    def stream_completion(  # pragma: no cover - abstract
        self,
        system: str,
        messages: List[ProviderMessage],
        tools: List[ToolSchema],
        *,
        temperature: float = 0.0,
        max_tokens: int = 4096,
        cancel: Optional[CancelToken] = None,
    ) -> Iterator[StreamEvent]:
        raise NotImplementedError
