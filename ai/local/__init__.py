"""
ai.local — DBMigrateAIPro's own, self-contained AI engine.

This package is the product's *owned* intelligence: a local LLM that runs
in-process (no external API, no key, no data leaving the machine) with a
deterministic built-in knowledge engine as the always-available floor.

    from ai.local import DBMigrateAIProvider, default_model_path, model_available

The provider implements the same ``ai.providers.Provider`` interface as the
optional cloud adapters, so the rest of the Copilot never branches on which
brain is active — but ``dbmigrateai`` is the default identity.
"""

from __future__ import annotations

from .dbmigrateai import DBMigrateAIProvider, default_model_path, model_available
from .rules_fallback import RulesKnowledge

__all__ = [
    "DBMigrateAIProvider",
    "default_model_path",
    "model_available",
    "RulesKnowledge",
]
