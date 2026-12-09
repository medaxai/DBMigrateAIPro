"""
CopilotSession + Turn model with append-only JSONL persistence (design §2, §7).

The full state of a conversation lives in a :class:`CopilotSession`. Turns are
**append-only** — never mutated in place — because retraction would break the
provider's prompt-prefix cache (a "redo" opens a new branch instead).

Persistence is JSONL: a header line (session metadata + frozen system prompt)
followed by one line per turn. Append-only and durable across crashes; on
reconnect the session is rebuilt by replaying the file.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from ai.providers.base import ProviderMessage, ToolCall


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ── Building blocks ───────────────────────────────────────────────────────────

@dataclass
class AssistantBlock:
    """One assistant turn may emit multiple blocks (text + tool_use + text…)."""

    kind: Literal["text", "tool_use"]
    text: Optional[str] = None
    tool_call: Optional[ToolCall] = None

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"kind": self.kind, "text": self.text}
        if self.tool_call is not None:
            d["tool_call"] = {
                "id": self.tool_call.id,
                "name": self.tool_call.name,
                "arguments": self.tool_call.arguments,
            }
        return d

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "AssistantBlock":
        tc = d.get("tool_call")
        return cls(
            kind=d["kind"],
            text=d.get("text"),
            tool_call=ToolCall(tc["id"], tc["name"], tc["arguments"]) if tc else None,
        )


@dataclass
class ToolResult:
    """The engine's answer to a tool call."""

    call_id: str
    success: bool
    content: str
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "call_id": self.call_id,
            "success": self.success,
            "content": self.content,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ToolResult":
        return cls(d["call_id"], d["success"], d["content"], d.get("error"))


@dataclass
class Turn:
    """One conversation turn. Exactly one content field is populated per role."""

    turn_id: int
    role: Literal["user", "assistant", "tool"]
    timestamp: datetime = field(default_factory=_utcnow)
    user_message: Optional[str] = None
    assistant_blocks: Optional[List[AssistantBlock]] = None
    tool_results: Optional[List[ToolResult]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "role": self.role,
            "timestamp": _iso(self.timestamp),
            "user_message": self.user_message,
            "assistant_blocks": (
                [b.to_dict() for b in self.assistant_blocks]
                if self.assistant_blocks is not None
                else None
            ),
            "tool_results": (
                [r.to_dict() for r in self.tool_results]
                if self.tool_results is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Turn":
        blocks = d.get("assistant_blocks")
        results = d.get("tool_results")
        return cls(
            turn_id=d["turn_id"],
            role=d["role"],
            timestamp=_parse_iso(d["timestamp"]),
            user_message=d.get("user_message"),
            assistant_blocks=[AssistantBlock.from_dict(b) for b in blocks] if blocks else None,
            tool_results=[ToolResult.from_dict(r) for r in results] if results else None,
        )

    # convenience
    def assistant_text(self) -> str:
        if not self.assistant_blocks:
            return ""
        return "".join(b.text or "" for b in self.assistant_blocks if b.kind == "text")

    def tool_calls(self) -> List[ToolCall]:
        if not self.assistant_blocks:
            return []
        return [b.tool_call for b in self.assistant_blocks if b.kind == "tool_use" and b.tool_call]


@dataclass
class SessionMetadata:
    total_input_tokens: int = 0
    total_cached_tokens: int = 0
    total_output_tokens: int = 0
    total_estimated_cost_usd: Decimal = Decimal("0")
    last_call_at: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_input_tokens": self.total_input_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_estimated_cost_usd": str(self.total_estimated_cost_usd),
            "last_call_at": _iso(self.last_call_at) if self.last_call_at else None,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "SessionMetadata":
        return cls(
            total_input_tokens=d.get("total_input_tokens", 0),
            total_cached_tokens=d.get("total_cached_tokens", 0),
            total_output_tokens=d.get("total_output_tokens", 0),
            total_estimated_cost_usd=Decimal(d.get("total_estimated_cost_usd", "0")),
            last_call_at=_parse_iso(d["last_call_at"]) if d.get("last_call_at") else None,
        )


# ── Session ─────────────────────────────────────────────────────────────────

@dataclass
class CopilotSession:
    session_id: str
    project_id: str
    provider_name: str
    model: str
    system_prompt: str
    started_at: datetime = field(default_factory=_utcnow)
    turns: List[Turn] = field(default_factory=list)
    metadata: SessionMetadata = field(default_factory=SessionMetadata)

    # ── construction ──────────────────────────────────────────────────────
    @classmethod
    def new(
        cls,
        *,
        project_id: str,
        provider_name: str,
        model: str,
        system_prompt: str,
    ) -> "CopilotSession":
        return cls(
            session_id=str(uuid.uuid4()),
            project_id=project_id,
            provider_name=provider_name,
            model=model,
            system_prompt=system_prompt,
        )

    # ── append-only mutation ────────────────────────────────────────────────
    def _next_turn_id(self) -> int:
        return self.turns[-1].turn_id + 1 if self.turns else 0

    def add_user_turn(self, text: str) -> Turn:
        turn = Turn(turn_id=self._next_turn_id(), role="user", user_message=text)
        self.turns.append(turn)
        return turn

    def add_assistant_turn(self, blocks: List[AssistantBlock]) -> Turn:
        turn = Turn(turn_id=self._next_turn_id(), role="assistant", assistant_blocks=blocks)
        self.turns.append(turn)
        return turn

    def add_tool_turn(self, results: List[ToolResult]) -> Turn:
        turn = Turn(turn_id=self._next_turn_id(), role="tool", tool_results=results)
        self.turns.append(turn)
        return turn

    # ── provider view ────────────────────────────────────────────────────────
    def to_provider_messages(self) -> List[ProviderMessage]:
        """Flatten turns into the provider's normalized message list."""
        msgs: List[ProviderMessage] = []
        for t in self.turns:
            if t.role == "user":
                msgs.append(ProviderMessage(role="user", text=t.user_message or ""))
            elif t.role == "assistant":
                msgs.append(
                    ProviderMessage(
                        role="assistant",
                        text=t.assistant_text() or None,
                        tool_calls=t.tool_calls(),
                    )
                )
            elif t.role == "tool" and t.tool_results:
                for r in t.tool_results:
                    msgs.append(
                        ProviderMessage(role="tool", text=r.content, tool_call_id=r.call_id)
                    )
        return msgs

    # ── persistence (JSONL, append-only) ──────────────────────────────────────
    def _header_dict(self) -> Dict[str, Any]:
        return {
            "_type": "header",
            "session_id": self.session_id,
            "project_id": self.project_id,
            "provider_name": self.provider_name,
            "model": self.model,
            "system_prompt": self.system_prompt,
            "started_at": _iso(self.started_at),
            "metadata": self.metadata.to_dict(),
        }

    def save(self, path: str | Path) -> Path:
        """Write the whole session (header + all turns) as JSONL."""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(self._header_dict(), ensure_ascii=False) + "\n")
            for t in self.turns:
                fh.write(json.dumps(t.to_dict(), ensure_ascii=False) + "\n")
        return out

    @classmethod
    def load(cls, path: str | Path) -> "CopilotSession":
        """Rebuild a session by replaying its JSONL file."""
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        if not lines:
            raise ValueError("empty session file")
        header = json.loads(lines[0])
        if header.get("_type") != "header":
            raise ValueError("session file missing header line")
        session = cls(
            session_id=header["session_id"],
            project_id=header["project_id"],
            provider_name=header["provider_name"],
            model=header["model"],
            system_prompt=header["system_prompt"],
            started_at=_parse_iso(header["started_at"]),
            metadata=SessionMetadata.from_dict(header.get("metadata", {})),
        )
        for line in lines[1:]:
            line = line.strip()
            if line:
                session.turns.append(Turn.from_dict(json.loads(line)))
        return session
