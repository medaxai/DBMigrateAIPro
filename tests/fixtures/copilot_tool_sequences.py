"""
Tool-sequence scenarios for the Migration Copilot integration tests (design §14).

Each scenario pairs a user utterance with the tool sequence the assistant is
expected to drive for it. The tests script a ``MockProvider`` to emit each
sequence and assert the engine's agentic loop dispatches it in order, feeds
results back, gates destructive calls, and converges — the orchestration the
real LLM relies on, verified deterministically (no network, no model, no DB).

The tool names and argument shapes match ``ai.copilot.tools.TOOL_SCHEMAS``
exactly (the spec §14 used placeholder names like ``introspect_schema`` /
``predict_runtime`` / ``migrate_tables`` — the real tools are
``discover_schema`` / ``propose_migration_plan`` / ``execute_migration``).

Each scenario:
  * ``utterance``  — what the user types.
  * ``tools``      — ordered ``(name, args)`` the model is scripted to emit.
  * ``destructive`` — whether the sequence includes an approval-gated tool.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

# A scenario: (utterance, [(tool_name, args), ...], destructive?)
Scenario = Tuple[str, List[Tuple[str, Dict[str, Any]]], bool]

SCENARIOS: List[Scenario] = [
    (
        "What tables are in the HR schema?",
        [("discover_schema", {"schema": "HR"})],
        False,
    ),
    (
        "Assess the EMPLOYEES table in HR for migration.",
        [("assess_table", {"schema": "HR", "table": "EMPLOYEES"})],
        False,
    ),
    (
        "Look up how to migrate Oracle sequences to PostgreSQL.",
        [("query_kb", {"query": "migrate Oracle sequences to PostgreSQL"})],
        False,
    ),
    (
        "Plan a migration for EMPLOYEES and DEPARTMENTS.",
        [
            ("discover_schema", {"schema": "HR"}),
            ("assess_table", {"schema": "HR", "table": "EMPLOYEES"}),
            ("propose_migration_plan", {"tables": ["EMPLOYEES", "DEPARTMENTS"]}),
        ],
        False,
    ),
    (
        "Migrate the HR schema to PostgreSQL — assess, plan, run, and verify.",
        [
            ("assess_table", {"schema": "HR", "table": "EMPLOYEES"}),
            ("propose_migration_plan", {"tables": ["EMPLOYEES", "DEPARTMENTS"]}),
            ("execute_migration", {"tables": ["EMPLOYEES", "DEPARTMENTS"]}),
            ("read_validation_report", {}),
        ],
        True,
    ),
    (
        "Commit this migration project to GitHub.",
        [("sync_to_github", {"message": "HR schema migration"})],
        False,
    ),
]


def expected_names(scenario: Scenario) -> List[str]:
    """The ordered tool names a scenario should dispatch."""
    return [name for name, _ in scenario[1]]
