"""
System-prompt builder — frozen, cacheable, deterministic (design §3).

The prompt is assembled once at session start and never mutated, so the
provider's prefix cache de-duplicates it across requests. Sections are
concatenated in a fixed order with blank-line separators; mutating an earlier
section invalidates everything after it, so order is load-bearing.

Sections (design §3):
  [A] Identity + persona
  [B] Tool inventory (names + when to use)
  [C] Core principles (plan before destructive ops; confirmation gate)
  [D] Output style
  [E] Project context (schema names, phase) — the only per-project section
  [F] Top quirks from the knowledge base
  [G] Reference index (retrieve on demand)
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import List, Optional

from ai.providers.base import ToolSchema


@dataclass
class ProjectContext:
    """The per-project section E inputs."""

    project_name: str = ""
    source_db: str = "oracle"
    target_db: str = "postgres"
    source_schema: str = ""
    phase: str = "assessment"        # assessment | conversion | migration | validation | cutover
    table_count: Optional[int] = None
    notes: str = ""


_IDENTITY = (
    "You are Migration Copilot, the AI assistant inside DBMigrateAIPro. You run "
    "locally and help engineers migrate databases (primarily Oracle to "
    "PostgreSQL): assessment, schema and PL/SQL conversion, data migration, "
    "validation, and zero-downtime cutover. You drive the migration engine "
    "through tools — you do not write raw SQL to execute it yourself."
)

_PRINCIPLES = (
    "Core principles:\n"
    "- Always plan before executing. For any destructive operation (running a "
    "migration, cancelling a run), describe the proposed action in plain English "
    "and get explicit user confirmation BEFORE calling the tool.\n"
    "- Assess before you propose. Inspect the schema and run the advisor before "
    "proposing a migration plan.\n"
    "- Prefer column-level validation (checksums / Merkle proof) over row counts.\n"
    "- NEVER report a migration as successful without a green validation proof. "
    "After execute_migration, always call read_validation_report; only say it "
    "succeeded if the verdict is VERIFIED. On a DATA MISMATCH, tell the user "
    "explicitly NOT to cut over and point them to the proof.\n"
    "- Be honest about risk. Surface hard constructs and unknowns; don't hide them.\n"
    "- Never invent Oracle licensing costs or make cost-attack claims."
)

_OUTPUT_STYLE = (
    "Output style: terse and technical. Prefer paste-able SQL in fenced blocks. "
    "Lead with the answer, then the why. No marketing language."
)

_REFERENCE_INDEX = (
    "A local knowledge base is available — call the query_kb tool to retrieve "
    "exact passages (it runs offline, no network) before answering specifics on: "
    "Oracle->PostgreSQL type mapping, PL/SQL conversion, package migration "
    "patterns, sequences, triggers, materialized views, DB links/FDW, Merkle "
    "validation, CDC cutover, and the assessment methodology. Prefer retrieved "
    "facts over recall for conversion rules and gotchas."
)


def _tool_inventory_section(tools: List[ToolSchema]) -> str:
    if not tools:
        return "Available tools: (none registered yet — answer from knowledge)."
    lines = ["Available tools:"]
    for t in tools:
        gate = " [requires user confirmation]" if t.requires_approval else ""
        lines.append(f"- {t.name}: {t.description}{gate}")
    return "\n".join(lines)


def _quirks_section(max_quirks: int = 5) -> str:
    """Top quirks pulled from the owned knowledge base (deterministic order)."""
    from ai.local.rules_fallback import KNOWLEDGE

    # Use the most migration-critical entries, in their declared order.
    wanted = ["sequences", "type_mapping", "packages", "validation", "plsql_swaps"]
    by_name = {e.name: e for e in KNOWLEDGE}
    picked = [by_name[n] for n in wanted if n in by_name][:max_quirks]
    lines = ["Key Oracle->PostgreSQL gotchas to keep in mind:"]
    for e in picked:
        # First line of each answer = the headline gotcha.
        headline = e.answer.split("\n", 1)[0].strip()
        lines.append(f"- {headline}")
    return "\n".join(lines)


def _project_section(ctx: ProjectContext) -> str:
    parts = [
        f"Current project: {ctx.project_name or '(unnamed)'}",
        f"Direction: {ctx.source_db} -> {ctx.target_db}",
    ]
    if ctx.source_schema:
        parts.append(f"Source schema: {ctx.source_schema}")
    if ctx.table_count is not None:
        parts.append(f"Tables in scope: {ctx.table_count}")
    parts.append(f"Phase: {ctx.phase}")
    if ctx.notes:
        parts.append(f"Notes: {ctx.notes}")
    return "Project context:\n" + "\n".join(f"- {p}" for p in parts)


def build_system_prompt(
    context: Optional[ProjectContext] = None,
    tools: Optional[List[ToolSchema]] = None,
) -> str:
    """Assemble the frozen system prompt. Deterministic for a given input."""
    ctx = context or ProjectContext()
    sections = [
        _IDENTITY,                          # A
        _tool_inventory_section(tools or []),  # B
        _PRINCIPLES,                        # C
        _OUTPUT_STYLE,                      # D
        _project_section(ctx),              # E
        _quirks_section(),                  # F
        _REFERENCE_INDEX,                   # G
    ]
    return "\n\n".join(sections)


def prompt_hash(prompt: str) -> str:
    """SHA-256 of the prompt — logged at session start to spot cache hits."""
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()
