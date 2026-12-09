"""
ai.copilot — the Migration Copilot conversation engine (v1.2).

Sits on top of ``ai.providers`` (any backend, default = DBMigrateAIPro's own
local model) and turns single completions into a stateful, persisted, multi-turn
assistant.

    from ai.copilot import CopilotSession, CopilotEngine, build_system_prompt

Tool *dispatch* (executing engine tools the model requests) is Week 3; this
module covers the session model, JSONL persistence, the frozen cacheable system
prompt, and the streaming turn loop.
"""

from __future__ import annotations

from .session import (
    AssistantBlock,
    CopilotSession,
    SessionMetadata,
    ToolResult,
    Turn,
)
from .system_prompt import ProjectContext, build_system_prompt, prompt_hash
from .tools import (
    REFUSED_TOOLS,
    TOOL_SCHEMAS,
    DemoEngineAdapter,
    EngineAdapter,
    ToolRouter,
)
from .live_adapter import LiveEngineAdapter
from .audit import AuditLog, default_audit_path
from .licensing import (
    can_use_provider,
    conversation_limit_exceeded,
    conversation_limit_message,
    gated_provider,
    is_premium_provider,
    upgrade_message,
)
from .allowance import (
    allowance_exceeded,
    allowance_message,
    allowance_status,
    monthly_allowance,
    record_usage,
    remaining_tokens,
)
from .kb import (
    Document,
    KnowledgeBase,
    Retrieved,
    build_default_kb,
    gather_default_corpus,
)
from .engine import CopilotEngine
from .factory import build_live_copilot, default_session_path
from .commands import SlashResult, handle_slash, is_slash, list_sessions

__all__ = [
    "CopilotSession",
    "Turn",
    "AssistantBlock",
    "ToolResult",
    "SessionMetadata",
    "ProjectContext",
    "build_system_prompt",
    "prompt_hash",
    "CopilotEngine",
    "ToolRouter",
    "EngineAdapter",
    "DemoEngineAdapter",
    "LiveEngineAdapter",
    "AuditLog",
    "default_audit_path",
    "can_use_provider",
    "is_premium_provider",
    "gated_provider",
    "upgrade_message",
    "conversation_limit_exceeded",
    "conversation_limit_message",
    "allowance_exceeded",
    "allowance_message",
    "allowance_status",
    "monthly_allowance",
    "remaining_tokens",
    "record_usage",
    "KnowledgeBase",
    "Document",
    "Retrieved",
    "build_default_kb",
    "gather_default_corpus",
    "build_live_copilot",
    "default_session_path",
    "is_slash",
    "handle_slash",
    "list_sessions",
    "SlashResult",
    "TOOL_SCHEMAS",
    "REFUSED_TOOLS",
]
