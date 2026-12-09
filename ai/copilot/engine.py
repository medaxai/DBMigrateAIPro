"""
CopilotEngine — the streaming turn loop (design §9, §2).

Ties a :class:`~ai.providers.base.Provider` to a :class:`CopilotSession`:
appends the user turn, streams the provider's completion, accumulates the
deltas into an assistant turn (text blocks + tool-use blocks), updates the cost
ledger, and persists the session.

Tool *dispatch* (actually executing the tools the model requests) is Week 3.
This loop records requested tool calls into the assistant turn so the dispatch
layer can pick them up — but does not execute them. With the default
DBMigrateAIPro local provider (no tools yet), it's a clean conversational loop.
"""

from __future__ import annotations

from typing import Callable, Iterator, List, Optional, Tuple

from loguru import logger

from ai.providers.base import (
    CancelToken,
    Provider,
    StreamEvent,
    StreamEventKind,
    ToolCall,
    ToolSchema,
)
from .session import AssistantBlock, CopilotSession, ToolResult
from .tools import ApprovalCallback, ToolRouter


class CopilotEngine:
    def __init__(
        self,
        provider: Provider,
        session: CopilotSession,
        *,
        tools: Optional[List[ToolSchema]] = None,
        router: Optional[ToolRouter] = None,
        autosave_path: Optional[str] = None,
        temperature: float = 0.0,
        max_tokens: int = 2048,
        max_tool_steps: int = 6,
        context_keep_recent: int = 10,
    ) -> None:
        self.provider = provider
        self.session = session
        self.router = router
        # If a router is supplied but no explicit tool list, expose the router's
        # tools to the model.
        if tools is not None:
            self.tools = tools
        elif router is not None:
            self.tools = router.schemas
        else:
            self.tools = []
        self.autosave_path = autosave_path
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.max_tool_steps = max_tool_steps
        self.context_keep_recent = context_keep_recent

    def send_message(
        self,
        text: str,
        *,
        cancel: Optional[CancelToken] = None,
    ) -> Iterator[StreamEvent]:
        """Stream a response to *text*, persisting both turns. Yields events.

        The caller consumes the StreamEvents (e.g. to render text live). When the
        generator finishes, the session has a new user turn and assistant turn,
        the cost ledger is updated, and the session is saved if autosave is on.
        """
        self.session.add_user_turn(text)
        messages = self._fit(self.session.to_provider_messages())

        # Accumulators for the assistant turn.
        blocks: List[AssistantBlock] = []
        text_buf: List[str] = []
        # in-flight tool calls keyed by call_id
        pending_tools: dict[str, dict] = {}

        def _flush_text() -> None:
            if text_buf:
                blocks.append(AssistantBlock(kind="text", text="".join(text_buf)))
                text_buf.clear()

        try:
            for event in self.provider.stream_completion(
                self.session.system_prompt,
                messages,
                self.tools,
                temperature=self.temperature,
                max_tokens=self.max_tokens,
                cancel=cancel,
            ):
                if event.kind == StreamEventKind.TEXT_DELTA:
                    text_buf.append(event.text or "")

                elif event.kind == StreamEventKind.TOOL_CALL_START:
                    _flush_text()
                    pending_tools[event.tool_call_id or ""] = {
                        "name": event.tool_call_name or "",
                        "args": {},
                    }

                elif event.kind == StreamEventKind.TOOL_CALL_COMPLETE:
                    cid = event.tool_call_id or ""
                    name = event.tool_call_name or pending_tools.get(cid, {}).get("name", "")
                    args = event.tool_call_args or {}
                    blocks.append(
                        AssistantBlock(
                            kind="tool_use",
                            tool_call=ToolCall(id=cid, name=name, arguments=args),
                        )
                    )
                    pending_tools.pop(cid, None)

                elif event.kind == StreamEventKind.ERROR:
                    logger.error(f"[Copilot] provider error: {event.error}")

                yield event  # pass through to the caller (live rendering)
        finally:
            # Always finalize what we have, even on cancellation.
            _flush_text()
            self._finalize(text_buf_joined="".join(b.text or "" for b in blocks if b.kind == "text"),
                           blocks=blocks, messages_text=self._messages_text(messages))

    # ── session lifecycle ────────────────────────────────────────────────────
    def reset(self) -> "CopilotSession":
        """Start a fresh conversation, preserving provider + frozen prompt.

        Append-only sessions can't be truncated, so "clear" = a new session.
        If autosave is on, it repoints to the new session's file.
        """
        from .session import CopilotSession
        old = self.session
        self.session = CopilotSession.new(
            project_id=old.project_id,
            provider_name=old.provider_name,
            model=old.model,
            system_prompt=old.system_prompt,
        )
        if self.autosave_path:
            from .factory import default_session_path
            self.autosave_path = default_session_path(self.session.session_id)
        return self.session

    def last_user_message(self) -> Optional[str]:
        """The most recent user turn's text, or None."""
        for turn in reversed(self.session.turns):
            if turn.role == "user" and turn.user_message:
                return turn.user_message
        return None

    # ── agentic loop (Week 3: tool dispatch + safety gate) ───────────────────
    def converse(
        self,
        text: str,
        *,
        approval_callback: Optional[ApprovalCallback] = None,
        on_tool_result: Optional["Callable[[ToolResult], None]"] = None,
        cancel: Optional[CancelToken] = None,
    ) -> Iterator[StreamEvent]:
        """Full agentic turn: stream → if the model calls tools, dispatch them
        (through the safety gate), feed results back, and continue until the
        model answers without requesting a tool (or the step budget is hit).

        Requires a ``router`` (raises if none). Yields every provider StreamEvent
        across all steps so the UI can render the whole exchange live.

        ``on_tool_result`` (optional) is invoked with each :class:`ToolResult`
        right after it's produced, so a UI can render the tool's output live.
        Kept as a callback to keep the engine UI-agnostic.
        """
        if self.router is None:
            raise ValueError("converse() needs a ToolRouter; pass router= to CopilotEngine")

        self.session.add_user_turn(text)

        for _step in range(self.max_tool_steps):
            messages = self._fit(self.session.to_provider_messages())
            blocks, assistant_text = yield from self._stream_once(messages, cancel)
            self.session.add_assistant_turn(blocks)
            self._update_ledger(in_text=self._messages_text(messages), out_text=assistant_text)

            tool_calls = [b.tool_call for b in blocks if b.kind == "tool_use" and b.tool_call]
            if not tool_calls:
                break

            results = []
            for tc in tool_calls:
                result = self.router.dispatch(tc, approval_callback=approval_callback)
                results.append(result)
                if on_tool_result is not None:
                    on_tool_result(result)
            self.session.add_tool_turn(results)
            # Loop continues: the provider now sees the tool results and can
            # narrate / decide next steps. A confirmation_gate result makes the
            # model ask the user instead of proceeding.

        self._autosave()

    def _stream_once(
        self,
        messages,
        cancel: Optional[CancelToken],
    ) -> Iterator[StreamEvent]:
        """Stream one provider completion, accumulating blocks. Yields events and
        returns ``(blocks, assistant_text)`` via StopIteration (use ``yield from``).
        """
        blocks: List[AssistantBlock] = []
        text_buf: List[str] = []
        pending: dict[str, dict] = {}

        def _flush() -> None:
            if text_buf:
                blocks.append(AssistantBlock(kind="text", text="".join(text_buf)))
                text_buf.clear()

        for event in self.provider.stream_completion(
            self.session.system_prompt, messages, self.tools,
            temperature=self.temperature, max_tokens=self.max_tokens, cancel=cancel,
        ):
            if event.kind == StreamEventKind.TEXT_DELTA:
                text_buf.append(event.text or "")
            elif event.kind == StreamEventKind.TOOL_CALL_START:
                _flush()
                pending[event.tool_call_id or ""] = {"name": event.tool_call_name or ""}
            elif event.kind == StreamEventKind.TOOL_CALL_COMPLETE:
                cid = event.tool_call_id or ""
                name = event.tool_call_name or pending.get(cid, {}).get("name", "")
                blocks.append(
                    AssistantBlock(
                        kind="tool_use",
                        tool_call=ToolCall(id=cid, name=name, arguments=event.tool_call_args or {}),
                    )
                )
                pending.pop(cid, None)
            elif event.kind == StreamEventKind.ERROR:
                logger.error(f"[Copilot] provider error: {event.error}")
            yield event

        _flush()
        if not blocks:
            blocks = [AssistantBlock(kind="text", text="")]
        assistant_text = "".join(b.text or "" for b in blocks if b.kind == "text")
        return blocks, assistant_text

    def _update_ledger(self, *, in_text: str, out_text: str) -> None:
        in_tokens = self.provider.estimate_tokens(self.session.system_prompt + "\n" + in_text)
        out_tokens = self.provider.estimate_tokens(out_text)
        meta = self.session.metadata
        meta.total_input_tokens += in_tokens
        meta.total_output_tokens += out_tokens
        meta.total_estimated_cost_usd += self.provider.cost_estimate(in_tokens, out_tokens)
        from datetime import datetime, timezone
        meta.last_call_at = datetime.now(timezone.utc)

    def _autosave(self) -> None:
        if self.autosave_path:
            try:
                self.session.save(self.autosave_path)
            except Exception as exc:
                logger.error(f"[Copilot] session autosave failed: {exc}")

    # ── internals ─────────────────────────────────────────────────────────
    def _fit(self, messages):
        """Compress the provider view to the context-window budget (design §9).

        Append-only history stays whole on disk; only what we *send* is trimmed:
        last N messages verbatim, everything older folded into one SUMMARY.
        """
        from .context import fit_messages
        caps = getattr(self.provider, "capabilities", None)
        context_window = getattr(caps, "context_window", 0) or 128_000
        return fit_messages(
            self.session.system_prompt,
            messages,
            estimate_tokens=self.provider.estimate_tokens,
            context_window=context_window,
            max_output_tokens=self.max_tokens,
            keep_recent=self.context_keep_recent,
        )

    def _messages_text(self, messages) -> str:
        return "\n".join(m.text or "" for m in messages)

    def _finalize(self, *, text_buf_joined: str, blocks: List[AssistantBlock], messages_text: str) -> None:
        if not blocks:
            # Nothing produced (e.g. immediate cancel before any delta) — record
            # an empty assistant turn so the transcript stays consistent.
            blocks = [AssistantBlock(kind="text", text="")]
        self.session.add_assistant_turn(blocks)

        # Cost ledger (design §8). Token counts are estimates from the provider.
        in_tokens = self.provider.estimate_tokens(self.session.system_prompt + "\n" + messages_text)
        out_tokens = self.provider.estimate_tokens(text_buf_joined)
        meta = self.session.metadata
        meta.total_input_tokens += in_tokens
        meta.total_output_tokens += out_tokens
        meta.total_estimated_cost_usd += self.provider.cost_estimate(in_tokens, out_tokens)
        from datetime import datetime, timezone
        meta.last_call_at = datetime.now(timezone.utc)

        if self.autosave_path:
            try:
                self.session.save(self.autosave_path)
            except Exception as exc:  # persistence must never crash a turn
                logger.error(f"[Copilot] session autosave failed: {exc}")

    def assistant_reply(self, text: str, *, cancel: Optional[CancelToken] = None) -> str:
        """Convenience: run a turn and return the full assistant text."""
        parts = [
            e.text for e in self.send_message(text, cancel=cancel)
            if e.kind == StreamEventKind.TEXT_DELTA and e.text
        ]
        return "".join(parts)
