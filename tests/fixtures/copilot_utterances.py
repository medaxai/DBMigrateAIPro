"""
50-utterance fixture set for the Migration Copilot (design §14).

A realistic Oracle→PostgreSQL migration conversation: assessment, schema and
type questions, PL/SQL conversion, validation, and execution. Used by the
cost-regression suite to assert the offline path stays within its per-turn token
budget, and reusable by future intent / tool-sequence tests.

Each entry is a single user utterance. Ordering loosely follows a real session
(discovery → planning → conversion → validation → run) so the conversation
grows naturally and exercises context-window truncation.
"""

from __future__ import annotations

from typing import List

UTTERANCES: List[str] = [
    # ── discovery / assessment ──────────────────────────────────────────────
    "Hi — I need to migrate an Oracle HR schema to PostgreSQL. Where do I start?",
    "Can you assess the HR schema and tell me what's hard to migrate?",
    "How many tables and objects are in the HR schema?",
    "Which objects can't be auto-converted?",
    "What's the estimated effort for this migration?",
    "Show me the gap report for the EMPLOYEES table.",
    "Are there any unsupported data types in this schema?",
    "Does HR use any Oracle-specific features I should worry about?",
    "How big is the data — will this fit in a maintenance window?",
    "What's the risk level on this migration overall?",
    # ── data types ──────────────────────────────────────────────────────────
    "How do I map Oracle NUMBER to PostgreSQL?",
    "What about NUMBER without precision or scale?",
    "How should I handle Oracle DATE vs PostgreSQL TIMESTAMP?",
    "What happens to Oracle's empty-string-is-NULL behavior in Postgres?",
    "How do I migrate a VARCHAR2(4000) column?",
    "What's the right target type for Oracle CLOB?",
    "How are RAW and BLOB columns handled?",
    "Do I need to worry about character set conversion to UTF-8?",
    "How do I convert an Oracle TIMESTAMP WITH TIME ZONE?",
    "What about the Oracle ROWID pseudo-column?",
    # ── schema objects ──────────────────────────────────────────────────────
    "How do I migrate Oracle sequences to PostgreSQL?",
    "What's the best way to convert Oracle triggers?",
    "How are Oracle synonyms represented in PostgreSQL?",
    "Can you convert this Oracle materialized view?",
    "How do I handle Oracle database links — is there a Postgres equivalent?",
    "What happens to my Oracle indexes during migration?",
    "How are check constraints migrated?",
    "Do Oracle identity / GENERATED columns carry over?",
    "How do I migrate a partitioned table?",
    "What about function-based indexes?",
    # ── PL/SQL conversion ───────────────────────────────────────────────────
    "Can you convert an Oracle PL/SQL package to PL/pgSQL?",
    "How are PL/SQL stored procedures handled?",
    "What about Oracle packages with private functions?",
    "How do I translate Oracle's DBMS_OUTPUT calls?",
    "Does the tool convert Oracle cursors automatically?",
    "How are exceptions like NO_DATA_FOUND translated?",
    "What happens to Oracle's CONNECT BY hierarchical queries?",
    "Can it convert an Oracle function that returns a SYS_REFCURSOR?",
    "How are autonomous transactions handled?",
    "What about Oracle's NVL, DECODE, and other built-ins?",
    # ── planning / validation / execution ───────────────────────────────────
    "Propose a migration plan for the whole HR schema.",
    "Can I skip the AUDIT_LOG table in this run?",
    "How does validation work — how do I know the data matches?",
    "Explain the Merkle per-partition validation.",
    "What does the validation report tell me?",
    "I'm ready — migrate the EMPLOYEES and DEPARTMENTS tables.",
    "Did the migration succeed? Show me the summary.",
    "How do I roll back if something goes wrong?",
    "Can you sync this migration project to GitHub?",
    "What are my next steps after this migration completes?",
]

assert len(UTTERANCES) == 50, f"expected 50 utterances, got {len(UTTERANCES)}"
