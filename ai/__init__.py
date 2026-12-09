# ─────────────────────────────────────────────────────────────
#  DBMigratePro  —  Built-in AI Engine
#
#  100 % self-contained intelligence. No external APIs required.
#
#  Top-level names are exported LAZILY (PEP 562 __getattr__): importing a light
#  subpackage like `ai.providers` or `ai.copilot` no longer drags in the heavy
#  engine/connector stack. `from ai import MigrationAgent` still works — it's
#  imported on first access.
# ─────────────────────────────────────────────────────────────

from __future__ import annotations

import importlib
from typing import Any

# name → submodule it lives in
_LAZY: dict[str, str] = {
    # Self-driving engine
    "AutoPilot": "autopilot",
    "AutoPilotStatus": "autopilot",
    "Phase": "autopilot",
    "TableStatus": "autopilot",
    # Intelligent planning
    "SmartPlanner": "smart_planner",
    "MigrationPlan": "smart_planner",
    "TablePlan": "smart_planner",
    # Auto-fix engine
    "IssueDetector": "issue_registry",
    "AutoFixer": "issue_registry",
    "IssueType": "issue_registry",
    "MigrationIssue": "issue_registry",
    # AI advisory & analysis
    "SchemaAdvisor": "schema_advisor",
    "AnomalyDetector": "anomaly_detector",
    "PerformancePredictor": "performance_predictor",
    # Schema mapping
    "AutoMapper": "auto_mapper",
    "SchemaMapping": "auto_mapper",
    "TableMapping": "auto_mapper",
    "ColumnMapping": "auto_mapper",
    # CLI chat agent
    "Session": "session",
    "get_session": "session",
    "reset_session": "session",
    "MigrationAgent": "agent",
    # Intelligence engine
    "IntelligenceEngine": "intelligence",
    "IntelligenceLevel": "intelligence",
    "RootCauseChain": "intelligence",
    "IntelligenceResult": "intelligence",
    # Solution finder
    "SolutionFinder": "solution_finder",
    "SolutionResult": "solution_finder",
    "SolutionStep": "solution_finder",
}

__all__ = list(_LAZY)


def __getattr__(name: str) -> Any:  # PEP 562
    mod = _LAZY.get(name)
    if mod is None:
        raise AttributeError(f"module 'ai' has no attribute {name!r}")
    module = importlib.import_module(f".{mod}", __name__)
    return getattr(module, name)


def __dir__() -> list[str]:
    return sorted(__all__)
