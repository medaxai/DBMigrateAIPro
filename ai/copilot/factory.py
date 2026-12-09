"""
Factory — assemble a ready-to-use Copilot from app state.

One call both the CLI and the GUI use to build a fully-wired
:class:`~ai.copilot.engine.CopilotEngine`: the default DBMigrateAIPro local
provider, a frozen system prompt with project context, a fresh persisted
session, and a :class:`~ai.copilot.tools.ToolRouter` backed by the
:class:`~ai.copilot.live_adapter.LiveEngineAdapter` (real engine surface).

Live database connectors are optional. With none, the conversational engine and
knowledge still work; tools that need a source return a clear "not connected"
result through the safety gate rather than crashing.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from ai.providers import build_provider, default_config
from ai.providers.base import Provider

from .audit import AuditLog
from .engine import CopilotEngine
from .live_adapter import LiveEngineAdapter
from .session import CopilotSession
from .system_prompt import ProjectContext, build_system_prompt
from .tools import ToolRouter


def default_session_path(session_id: str) -> str:
    """Where session JSONL is autosaved (design §7): ~/.dbmigratepro/sessions/."""
    base = Path.home() / ".dbmigratepro" / "sessions"
    return str(base / f"{session_id}.jsonl")


def _default_provider() -> Provider:
    """The startup provider: saved copilot.toml choice, else the local model.

    A saved BYO-key provider whose key is unavailable falls back to local — the
    Copilot must always start.
    """
    from ai.providers import ProviderError
    from .config import load_copilot_config

    saved = load_copilot_config()
    if saved is not None:
        from .licensing import can_use_provider
        # License gate (design §12): a saved LLM-mode provider on a Hobby (or
        # lapsed) license degrades to the built-in engine rather than refusing
        # to start — the Copilot always launches.
        if not can_use_provider(saved.provider):
            from loguru import logger
            logger.info(
                f"[Copilot] saved provider '{saved.provider}' needs a Pro license; "
                "using the built-in offline assistant."
            )
        else:
            try:
                return build_provider(saved)
            except ProviderError as exc:
                from loguru import logger
                # A missing key is a standing configuration state, not an
                # incident: it recurs on every launch and warning about it each
                # time trains people to ignore the log. Say what to do instead.
                logger.info(
                    f"[Copilot] saved provider '{saved.provider}' is not usable "
                    f"({exc}). Running on the built-in local model — set "
                    f"{saved.api_key_env or 'the provider API key env var'} to "
                    f"use '{saved.provider}', or switch permanently with "
                    f"/model inside the Copilot."
                )
    return build_provider(default_config())


def build_live_copilot(
    *,
    project_id: str = "cli",
    project_name: str = "",
    source_connector: Any = None,
    target_connector: Any = None,
    source_db_type: str = "oracle",
    target_db_type: str = "postgres",
    source_schema: str = "",
    target_schema: str = "",
    source_connector_cls: Optional[type] = None,
    target_connector_cls: Optional[type] = None,
    source_config: Optional[dict] = None,
    target_config: Optional[dict] = None,
    project_dir: Optional[str] = None,
    phase: str = "assessment",
    table_count: Optional[int] = None,
    provider: Optional[Provider] = None,
    autosave: bool = True,
    enable_merkle: bool = True,
) -> CopilotEngine:
    """Construct a wired CopilotEngine.

    When no ``provider`` is passed, use the saved default from
    ``~/.dbmigratepro/copilot.toml`` if present; otherwise the local model. If
    the saved provider needs a BYO key that isn't available, fall back to the
    local model so the Copilot always starts.
    """
    if provider is None:
        provider = _default_provider()

    adapter = LiveEngineAdapter(
        source_connector=source_connector,
        target_connector=target_connector,
        source_db_type=source_db_type,
        target_db_type=target_db_type,
        source_schema=source_schema,
        target_schema=target_schema or source_schema,
        source_connector_cls=source_connector_cls,
        target_connector_cls=target_connector_cls,
        source_config=source_config,
        target_config=target_config,
        project_dir=project_dir,
        enable_merkle=enable_merkle,
    )
    router = ToolRouter(adapter=adapter)

    context = ProjectContext(
        project_name=project_name,
        source_db=source_db_type,
        target_db=target_db_type,
        source_schema=source_schema,
        phase=phase,
        table_count=table_count,
    )
    system_prompt = build_system_prompt(context, router.schemas)

    session = CopilotSession.new(
        project_id=project_id,
        provider_name=provider.name,
        model=provider.model,
        system_prompt=system_prompt,
    )

    # Attach the audit sink now that the session id exists — every tool call this
    # session makes is recorded to ~/.dbmigratepro/audit/copilot.log (design §10).
    router.audit = AuditLog(session_id=session.session_id)

    autosave_path = default_session_path(session.session_id) if autosave else None
    return CopilotEngine(provider, session, router=router, autosave_path=autosave_path)
