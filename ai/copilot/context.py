"""
Context-window management for the Migration Copilot (design §9).

A long conversation eventually outgrows the provider's context window. Rather
than let a turn fail (or silently get truncated by the provider), we fit the
message list to a token budget *before* sending:

1. Keep the system prompt + the last ``keep_recent`` messages **verbatim**.
2. Collapse everything older into a single ``SUMMARY`` message prepended to the
   kept window.
3. RAG re-runs every turn anyway (the KB is queried fresh), so we don't need to
   retain raw doc chunks across turns — dropping old context is safe.

The summarizer is **pluggable**. The default (:func:`extractive_summary`) is a
deterministic, LLM-free digest: cheap, reproducible, and good enough to preserve
the gist (who asked what, which tools ran). A provider-backed summarizer can be
injected later without touching the engine.

Two invariants make this provider-safe:

* The kept window always **starts on a ``user`` message**, so an assistant
  ``tool_use`` is never severed from its following ``tool`` result — a split
  that strict providers (e.g. Anthropic) reject.
* Truncation is a pure function of the input messages each turn. The session
  itself stays append-only and complete on disk; only the *provider view* is
  compressed.
"""

from __future__ import annotations

import json
from typing import Callable, List, Optional

from ai.providers.base import ProviderMessage

# Default policy knobs (design §9).
KEEP_RECENT = 10          # last N messages kept verbatim
SUMMARY_MARGIN = 0.15     # reserve 15% of the window as headroom
MAX_SUMMARY_LINES = 24    # cap the digest so it can't itself blow the budget
_LINE_CHARS = 90          # per-message condensation length in the digest

TokenEstimator = Callable[[str], int]
Summarizer = Callable[[List[ProviderMessage]], str]


def message_tokens(msg: ProviderMessage, estimate: TokenEstimator) -> int:
    """Approximate tokens a single normalized message contributes on the wire."""
    total = estimate(msg.text or "")
    for tc in msg.tool_calls or []:
        total += estimate(tc.name or "")
        try:
            total += estimate(json.dumps(tc.arguments, default=str))
        except Exception:
            total += estimate(str(tc.arguments))
    return total


def conversation_tokens(
    system_prompt: str,
    messages: List[ProviderMessage],
    estimate: TokenEstimator,
) -> int:
    """Estimated total prompt tokens for ``system_prompt`` + ``messages``."""
    return estimate(system_prompt or "") + sum(
        message_tokens(m, estimate) for m in messages
    )


def _condense(msg: ProviderMessage) -> str:
    """One compact line summarizing a single message for the digest."""
    text = (msg.text or "").strip().replace("\n", " ")
    if len(text) > _LINE_CHARS:
        text = text[: _LINE_CHARS - 1].rstrip() + "…"
    if msg.role == "user":
        return f"User: {text}" if text else "User: (no text)"
    if msg.role == "assistant":
        if msg.tool_calls:
            names = ", ".join(tc.name for tc in msg.tool_calls)
            lead = f"Assistant called tool(s): {names}"
            return f"{lead} — {text}" if text else lead
        return f"Assistant: {text}"
    # tool result
    return f"Tool result: {text}" if text else "Tool result: (empty)"


def extractive_summary(messages: List[ProviderMessage]) -> str:
    """Deterministic, LLM-free digest of older messages.

    Keeps the gist (turn order, what was asked, which tools ran) without a
    network call, so the offline path stays free and reproducible. Bounded to
    :data:`MAX_SUMMARY_LINES` so the summary can never itself dominate the
    budget; older-than-cap messages are noted as omitted.
    """
    n = len(messages)
    lines = [f"SUMMARY of earlier conversation ({n} earlier messages condensed):"]
    overflow = max(0, n - MAX_SUMMARY_LINES)
    kept = messages[overflow:] if overflow else messages
    if overflow:
        lines.append(f"  …({overflow} still-earlier messages omitted)")
    for m in kept:
        lines.append(f"  - {_condense(m)}")
    return "\n".join(lines)


def fit_messages(
    system_prompt: str,
    messages: List[ProviderMessage],
    *,
    estimate_tokens: TokenEstimator,
    context_window: int,
    max_output_tokens: int = 4096,
    keep_recent: int = KEEP_RECENT,
    margin: float = SUMMARY_MARGIN,
    summarize: Optional[Summarizer] = None,
) -> List[ProviderMessage]:
    """Return a provider message list that fits the context-token budget.

    No-op (returns a shallow copy) when the conversation already fits, when
    there's nothing safely droppable, or when the budget is pathological. When
    it does trim, it keeps the last ``keep_recent`` messages verbatim and
    prepends one ``SUMMARY`` message standing in for everything older.
    """
    msgs = list(messages)
    budget = int(context_window * (1.0 - margin)) - max_output_tokens
    if budget <= 0:
        # Window smaller than the output reservation — don't risk dropping the
        # user's latest turn; let the provider deal with it.
        return msgs
    if conversation_tokens(system_prompt, msgs, estimate_tokens) <= budget:
        return msgs
    if len(msgs) <= keep_recent:
        return msgs  # already at the recency floor — nothing more to shed

    # Snap the cut back to a user-message boundary so an assistant tool_use is
    # never split from its tool result.
    cut = len(msgs) - keep_recent
    while cut > 0 and msgs[cut].role != "user":
        cut -= 1
    if cut <= 0:
        return msgs  # no safe boundary found — leave it intact

    older, recent = msgs[:cut], msgs[cut:]
    summary_text = (summarize or extractive_summary)(older)
    summary_msg = ProviderMessage(role="user", text=summary_text)
    result = [summary_msg, *recent]

    # Safety shrink: if the kept window itself overflows (e.g. the recent turns
    # are unusually verbose), shed the oldest recent messages — snapping each new
    # front to a user boundary — until it fits or only the latest turn remains.
    while (
        len(recent) > 1
        and conversation_tokens(system_prompt, result, estimate_tokens) > budget
    ):
        drop = 1
        while drop < len(recent) and recent[drop].role != "user":
            drop += 1
        recent = recent[drop:]
        result = [summary_msg, *recent]
    return result
