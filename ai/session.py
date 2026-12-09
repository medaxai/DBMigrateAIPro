"""
Session — Lightweight state manager for the CLI chat assistant.

Stores connection configs, active connectors, and migration preferences
across the lifetime of a single CLI chat session. No external API needed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from connectors.base import ConnectionConfig
from .intelligence import IntelligenceLevel


@dataclass
class Session:
    """Holds active connection state for the interactive CLI agent."""

    source_config: Optional[ConnectionConfig] = None
    target_config: Optional[ConnectionConfig] = None
    source_type: str = ""          # "oracle", "postgres", "mysql", …
    target_type: str = ""
    source_schema: str = ""
    target_schema: str = ""
    selected_tables: list[str] = field(default_factory=list)
    options: Dict[str, Any] = field(default_factory=dict)

    intelligence_level: IntelligenceLevel = IntelligenceLevel.BASIC

    # Project context
    project_path: Optional[str] = None
    project_name: str = ""

    # Per-column type mapping overrides {"TABLE.COLUMN": "BIGINT"}
    type_overrides: Dict[str, str] = field(default_factory=dict)

    # Kept for backward-compat with main.py, but no external key is needed.
    api_key: str = ""


_session: Optional[Session] = None


def get_session() -> Session:
    """Return the process-wide session, creating one on first call."""
    global _session
    if _session is None:
        _session = Session(
            api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        )
    return _session


def reset_session() -> Session:
    """Discard current session and return a fresh one."""
    global _session
    _session = Session()
    return _session
