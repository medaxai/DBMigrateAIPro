"""
MockProvider — a scriptable :class:`Provider` for deterministic, cost-free tests
(spec §12, "Provider mocks").

It returns pre-canned :class:`StreamEvent` batches — one batch per
``stream_completion`` call — and records every call's ``system``/``messages``/
``tools`` so tests can assert on what the Copilot sent. It honours the
:class:`CancelToken` between events so cancellation paths are testable without
a real network stream.

Helper builders (:func:`text_response`, :func:`tool_response`) construct the
common event sequences so test code stays readable.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence

from .base import (
    BaseProvider,
    CancelToken,
    ProviderCapabilities,
    ProviderMessage,
    StreamEvent,
    ToolSchema,
)


def text_response(text: str, *, chunk: int = 8, stop: str = "end_turn") -> List[StreamEvent]:
    """A plain assistant message streamed as ``chunk``-sized text deltas."""
    events: List[StreamEvent] = []
    for i in range(0, len(text), chunk):
        events.append(StreamEvent.text_delta(text[i : i + chunk]))
    events.append(StreamEvent.stop(stop))
    return events


def tool_response(
    name: str,
    arguments: Dict[str, Any],
    *,
    call_id: str = "call_mock_1",
    preamble: str = "",
) -> List[StreamEvent]:
    """An assistant turn that (optionally narrates then) calls one tool.

    Emits a START, a single ARG_DELTA carrying the full JSON, then a COMPLETE
    with parsed args — exercising the same accumulation path a real adapter
    drives, but deterministically.
    """
    events: List[StreamEvent] = []
    if preamble:
        events.extend(text_response(preamble, stop="tool_use")[:-1])  # drop the STOP
    args_json = json.dumps(arguments)
    events.append(StreamEvent.tool_start(call_id, name))
    events.append(StreamEvent.tool_arg_delta(call_id, args_json))
    events.append(StreamEvent.tool_complete(call_id, name, arguments))
    events.append(StreamEvent.stop("tool_use"))
    return events


@dataclass
class RecordedCall:
    system: str
    messages: List[ProviderMessage]
    tools: List[ToolSchema]
    temperature: float
    max_tokens: int


class MockProvider(BaseProvider):
    """A provider that replays scripted event batches.

    Parameters
    ----------
    script:
        Either a flat list of :class:`StreamEvent` (replayed on every call), or
        a list-of-lists (one batch per successive call). When the script is
        exhausted the provider falls back to a terminal STOP event.
    model:
        Cosmetic; defaults to the zero-cost ``"mock-1"`` pricing entry.
    """

    name = "mock"

    capabilities = ProviderCapabilities(
        supports_tools=True,
        supports_streaming=True,
        supports_prompt_cache=False,
        context_window=200_000,
        max_output_tokens=8192,
    )

    def __init__(
        self,
        script: Optional[Sequence[Any]] = None,
        *,
        model: str = "mock-1",
    ) -> None:
        self.model = model
        self._batches: List[List[StreamEvent]] = self._normalize_script(script)
        self._call_index = 0
        self.calls: List[RecordedCall] = []

    @staticmethod
    def _normalize_script(script: Optional[Sequence[Any]]) -> List[List[StreamEvent]]:
        if not script:
            return []
        # Flat list of events → single batch.
        if isinstance(script[0], StreamEvent):
            return [list(script)]  # type: ignore[list-item]
        # List of batches.
        return [list(batch) for batch in script]

    @property
    def call_count(self) -> int:
        return self._call_index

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
        self.calls.append(
            RecordedCall(
                system=system,
                messages=list(messages),
                tools=list(tools),
                temperature=temperature,
                max_tokens=max_tokens,
            )
        )

        if self._call_index < len(self._batches):
            batch = self._batches[self._call_index]
        else:
            batch = [StreamEvent.stop("end_turn")]
        self._call_index += 1

        for event in batch:
            if cancel is not None:
                cancel.check()  # raises StreamCancelled if tripped
            yield event
