"""
RulesKnowledge — DBMigrateAIPro's deterministic, built-in migration brain.

This is the always-available floor under the local LLM. It needs no model
file, no GPU, no network — pure owned code + a curated Oracle→PostgreSQL
knowledge base. When the fine-tuned local model isn't present (or
``llama-cpp`` isn't installed), :class:`DBMigrateAIProvider` answers from here,
so the assistant is *never* dead and *never* depends on an external service.

The same curated Q&A also seeds the fine-tuning corpus (see
``ai/training/dataset_builder.py``) — every entry here becomes training data,
so the local model learns the house answers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional


@dataclass(frozen=True)
class KnowledgeEntry:
    """One curated Q&A unit: trigger patterns + the house answer + tags."""

    name: str
    patterns: List[str]          # regex fragments, matched case-insensitively
    answer: str
    tags: List[str]

    def matches(self, text: str) -> bool:
        return any(re.search(p, text, re.IGNORECASE) for p in self.patterns)


# ── The curated knowledge base ───────────────────────────────────────────────
# Keep answers tight, technical, paste-able. These are the "house answers" the
# local model is fine-tuned to reproduce.

KNOWLEDGE: List[KnowledgeEntry] = [
    KnowledgeEntry(
        name="greeting",
        patterns=[r"^\s*(hi|hello|hey|yo)\b", r"\bgood (morning|afternoon|evening)\b"],
        answer=(
            "Hi — I'm the DBMigrateAIPro assistant. I run locally on your machine. "
            "Ask me about assessing a database, planning a migration, converting "
            "PL/SQL, mapping data types, validation, or zero-downtime cutover."
        ),
        tags=["meta"],
    ),
    KnowledgeEntry(
        name="capabilities",
        patterns=[r"\b(help|what can you|capabilities|commands)\b"],
        answer=(
            "I can help you with the whole Oracle→PostgreSQL migration:\n"
            "  • assess    — inventory objects, data volume, PL/SQL surface, hard constructs\n"
            "  • plan      — dependency-aware migration order + risk\n"
            "  • convert   — PL/SQL → PL/pgSQL, type mapping, sequences, packages\n"
            "  • validate  — row counts, checksums, Merkle cryptographic proof\n"
            "  • cutover   — CDC for near-zero-downtime switchover\n"
            "Connect a source database and ask, e.g. 'assess the HR schema'."
        ),
        tags=["meta"],
    ),
    KnowledgeEntry(
        name="type_mapping",
        patterns=[r"\b(type|datatype|data type)\b.*\bmap", r"\bNUMBER\b", r"\bVARCHAR2\b"],
        answer=(
            "Core Oracle→PostgreSQL type mappings:\n"
            "  NUMBER(p,0)   → INTEGER / BIGINT   (keep keys/counters as integers — faster)\n"
            "  NUMBER(p,s)   → NUMERIC(p,s)\n"
            "  NUMBER        → NUMERIC            (unscaled)\n"
            "  VARCHAR2(n)   → VARCHAR(n)\n"
            "  CLOB          → TEXT\n"
            "  BLOB / RAW    → BYTEA\n"
            "  DATE          → TIMESTAMP          (Oracle DATE carries a time component!)\n"
            "  XMLTYPE       → XML or JSONB\n"
            "Mapping every NUMBER to NUMERIC is the classic mistake — it works but "
            "loses integer index/arithmetic performance."
        ),
        tags=["schema", "types"],
    ),
    KnowledgeEntry(
        name="plsql_swaps",
        patterns=[r"\bPL/?SQL\b", r"\bpl/?pgsql\b", r"\bNVL\b", r"\bDECODE\b", r"\bROWNUM\b"],
        answer=(
            "Most PL/SQL maps cleanly to PL/pgSQL. The common swaps:\n"
            "  NVL(x,y)            → COALESCE(x,y)\n"
            "  DECODE(x,a,b,c)     → CASE WHEN x=a THEN b ELSE c END\n"
            "  SYSDATE             → NOW()\n"
            "  ROWNUM              → LIMIT n\n"
            "  SYS_GUID()          → gen_random_uuid()\n"
            "  DBMS_OUTPUT.PUT_LINE→ RAISE NOTICE\n"
            "  EXECUTE IMMEDIATE   → EXECUTE\n"
            "  CONNECT BY          → WITH RECURSIVE (a real rewrite, not find-replace)\n"
            "Expect ~95% to convert automatically; budget review time for the rest."
        ),
        tags=["plsql"],
    ),
    KnowledgeEntry(
        name="packages",
        patterns=[r"\bpackage", r"\bCREATE PACKAGE\b"],
        answer=(
            "PostgreSQL has no CREATE PACKAGE. Translate each construct:\n"
            "  • Package      → a SCHEMA; its functions live inside the schema\n"
            "  • Package state→ GUC variables (set_config/current_setting) or a session temp table\n"
            "  • Init block   → an idempotent _ensure_initialized() called on first use\n"
            "  • Private fns  → underscore-prefix + REVOKE EXECUTE FROM PUBLIC\n"
            "  • Constants    → an IMMUTABLE function returning the value\n"
            "Don't emulate packages — translate them. Emulation layers add overhead "
            "and become permanent maintenance debt."
        ),
        tags=["plsql", "packages"],
    ),
    KnowledgeEntry(
        name="sequences",
        patterns=[r"\bsequence", r"\bNEXTVAL\b", r"\bduplicate key\b", r"\bidentity\b"],
        answer=(
            "Sequences are mostly portable, but two things bite:\n"
            "  • Prefer IDENTITY columns over the legacy sequence+trigger pattern.\n"
            "  • RESYNC after data load — the #1 cause of 'duplicate key value violates "
            "unique constraint' at cutover:\n"
            "      SELECT setval('hr.employees_id_seq', (SELECT MAX(id) FROM hr.employees));\n"
            "Do this for every sequence before you let the app write."
        ),
        tags=["schema", "sequences"],
    ),
    KnowledgeEntry(
        name="validation",
        patterns=[r"\bvalidat", r"\bchecksum\b", r"\bmerkle\b", r"\bverify\b", r"\bdata loss\b"],
        answer=(
            "Row counts are NOT validation — they match even when numerics were "
            "truncated or NULLs became empty strings. Validate at the column level:\n"
            "  • Row counts        — necessary, not sufficient\n"
            "  • Column checksums  — SHA-256 per column (O(N))\n"
            "  • Merkle proof      — per-partition cryptographic roots, O(log N) to "
            "localise a mismatch down to the exact divergent row\n"
            "DBMigrateAIPro computes the Merkle roots inline during COPY on both sides."
        ),
        tags=["validation"],
    ),
    KnowledgeEntry(
        name="cdc_cutover",
        patterns=[r"\bcdc\b", r"\bzero.?downtime\b", r"\bcutover\b", r"\blogminer\b", r"\breplicat"],
        answer=(
            "Near-zero-downtime cutover uses Change Data Capture:\n"
            "  1. Bulk-load the data while the app keeps running on Oracle.\n"
            "  2. Start CDC (Oracle LogMiner) from the SCN captured before the load.\n"
            "  3. Both databases stay in sync for as long as you need to validate.\n"
            "  4. Cutover = flip the connection string (seconds), then stop CDC.\n"
            "Downtime collapses from the full re-load time to a few seconds."
        ),
        tags=["cdc", "cutover"],
    ),
    KnowledgeEntry(
        name="assessment",
        patterns=[r"\bassess", r"\bwhere (do|should) i (start|begin)\b", r"\bbefore .*migrat"],
        answer=(
            "Start every migration with an assessment — it's the highest-leverage hour:\n"
            "  1. Object inventory (tables vs packages ratio = data job vs code job)\n"
            "  2. Data profile (segment sizes, LOB volume, partitions → runtime)\n"
            "  3. PL/SQL surface (line count → conversion effort)\n"
            "  4. Hard constructs (packages-with-state, autonomous txns, CONNECT BY, AQ)\n"
            "  5. Dependencies (circular FKs, cross-schema refs → load order)\n"
            "Then turn the findings into a risk score before committing a timeline."
        ),
        tags=["assessment", "planning"],
    ),
    KnowledgeEntry(
        name="timeline",
        patterns=[r"\bhow long\b", r"\bestimat", r"\btimeline\b", r"\bhow many (weeks|days)\b"],
        answer=(
            "Don't estimate from data size — it's rarely the bottleneck. Budget seven "
            "phases: data move, code conversion (PL/SQL lines × (1−automation rate)), "
            "hard constructs (count × hours), application-layer SQL changes, validation "
            "cycles, and cutover rehearsals — then apply a ×1.3 contingency (×1.5 if "
            "hard-construct density is high). The data move is usually the smallest term."
        ),
        tags=["planning", "estimation"],
    ),
    KnowledgeEntry(
        name="triggers",
        patterns=[r"\btrigger", r"\b:new\b", r"\b:old\b", r"\bbefore insert\b", r"\bafter update\b"],
        answer=(
            "Oracle triggers map to PostgreSQL, but the shape differs:\n"
            "  • PG splits it: a trigger FUNCTION (RETURNS trigger) + a CREATE TRIGGER "
            "that binds it. Oracle inlines the body.\n"
            "  • :NEW / :OLD  → NEW / OLD record variables.\n"
            "  • Row-level: FOR EACH ROW (same idea); statement-level supported too.\n"
            "  • A row trigger must RETURN NEW (BEFORE) or the row is dropped.\n"
            "  • :NEW.col := ... assignments work in BEFORE triggers via NEW.col := ...\n"
            "  • Compound triggers / FOLLOWS ordering → split into separate triggers; "
            "PG fires triggers in name order."
        ),
        tags=["plsql", "triggers"],
    ),
    KnowledgeEntry(
        name="materialized_views",
        patterns=[r"\bmaterialized view", r"\bmview\b", r"\bfast refresh\b", r"\bon commit\b"],
        answer=(
            "Materialized views convert, but refresh semantics need attention:\n"
            "  • CREATE MATERIALIZED VIEW carries across.\n"
            "  • Oracle FAST refresh (MV logs) has NO PG equivalent — use a trigger on "
            "the base tables for incremental upkeep, or schedule a full refresh.\n"
            "  • REFRESH ON COMMIT → an AFTER INSERT/UPDATE/DELETE trigger that calls "
            "REFRESH MATERIALIZED VIEW.\n"
            "  • REFRESH COMPLETE → REFRESH MATERIALIZED VIEW [CONCURRENTLY] on a "
            "schedule (pg_cron). CONCURRENTLY needs a UNIQUE index on the MV."
        ),
        tags=["schema", "materialized_views"],
    ),
    KnowledgeEntry(
        name="db_links_fdw",
        patterns=[r"\bdb ?link", r"\bdatabase link\b", r"\bfdw\b", r"\bforeign data wrapper\b",
                  r"\bdblink\b"],
        answer=(
            "Oracle DB links → PostgreSQL Foreign Data Wrappers (FDW):\n"
            "  • To another Postgres: postgres_fdw. To Oracle: oracle_fdw.\n"
            "  • Pattern: CREATE EXTENSION → CREATE SERVER → CREATE USER MAPPING → "
            "CREATE FOREIGN TABLE (or IMPORT FOREIGN SCHEMA).\n"
            "  • remote_table@dblink references become a foreign table you query "
            "like a local one.\n"
            "  • For one-off cross-DB calls, dblink() (the extension) mirrors Oracle's "
            "ad-hoc style; FDW is the cleaner, declarative choice for ongoing access."
        ),
        tags=["schema", "fdw"],
    ),
    KnowledgeEntry(
        name="synonyms",
        patterns=[r"\bsynonym"],
        answer=(
            "PostgreSQL has no SYNONYM. Replacements by intent:\n"
            "  • Cross-schema access → set search_path, or schema-qualify names.\n"
            "  • A stable alias for an object → a VIEW (for tables/views) or a "
            "wrapper FUNCTION (for procedures).\n"
            "  • PUBLIC synonyms → put the object in a schema that's on everyone's "
            "search_path.\n"
            "Most synonyms simply disappear once search_path is set correctly."
        ),
        tags=["schema", "synonyms"],
    ),
    KnowledgeEntry(
        name="dates_timezones",
        patterns=[r"\bdate\b.*\btime\b", r"\bsysdate\b", r"\btimestamp", r"\btimezone\b",
                  r"\btime zone\b"],
        answer=(
            "The Oracle DATE trap: Oracle DATE includes a time component.\n"
            "  • Map Oracle DATE → PostgreSQL TIMESTAMP (NOT date) or you silently "
            "drop hours/minutes/seconds.\n"
            "  • SYSDATE → NOW() / CURRENT_TIMESTAMP; TRUNC(d) → DATE_TRUNC('day', d).\n"
            "  • TIMESTAMP WITH TIME ZONE → TIMESTAMPTZ (stored as UTC).\n"
            "  • TO_DATE/TO_CHAR format masks mostly carry over; check RR/YY year "
            "and fractional-second masks."
        ),
        tags=["types", "dates"],
    ),
    KnowledgeEntry(
        name="nulls_empty_strings",
        patterns=[r"\bnull\b.*\bempty\b", r"\bempty string\b", r"''", r"\bnull handling\b"],
        answer=(
            "The single nastiest data-correctness gotcha: Oracle treats an empty "
            "string '' as NULL; PostgreSQL does NOT ('' is a real, distinct value).\n"
            "  • Code relying on \"col IS NULL\" for empty Oracle strings behaves "
            "differently once data lands in PG.\n"
            "  • Decide the mapping per column and assert it in validation: "
            "(NULL,'foo') and ('','foo') are DIFFERENT rows in PG.\n"
            "  • This is exactly what column-level (Merkle) validation catches that "
            "row counts miss."
        ),
        tags=["data", "nulls"],
    ),
    KnowledgeEntry(
        name="character_set",
        patterns=[r"\bcharacter set\b", r"\bcharset\b", r"\bencoding\b", r"\bAL32UTF8\b",
                  r"\bUTF-?8\b", r"\bcollation\b"],
        answer=(
            "Character set / encoding for Oracle→PostgreSQL:\n"
            "  • Target PostgreSQL with UTF-8 (createdb ENCODING 'UTF8'); it's the "
            "safe default and matches Oracle AL32UTF8.\n"
            "  • Migrating from a single-byte Oracle charset (e.g. WE8MSWIN1252): "
            "data expands — VARCHAR2(n BYTE) semantics differ from PG's character "
            "length, so widen columns or use character semantics.\n"
            "  • Watch for invalid byte sequences; clean or transcode on extract.\n"
            "  • Collation/sort order differs — set lc_collate or per-column COLLATE "
            "if ordering matters."
        ),
        tags=["data", "encoding"],
    ),
    KnowledgeEntry(
        name="query_optimization",
        patterns=[r"\bslow quer", r"\bquery optim", r"\bperformance tun", r"\bpg_stat_statements\b",
                  r"\bwork_mem\b", r"\bafter migration.*slow\b"],
        answer=(
            "Post-migration query optimization (PostgreSQL):\n"
            "  • Day 1: run ANALYZE across the DB. A bulk COPY loads rows but leaves "
            "the planner with no stats, so it guesses badly (seq scans, wrong joins).\n"
            "  • Find the real slow queries with pg_stat_statements (order by "
            "total_exec_time) — don't optimize by hunch.\n"
            "  • Read plans with EXPLAIN (ANALYZE, BUFFERS): watch for a Seq Scan where "
            "Oracle used an index, or a row estimate off by orders of magnitude.\n"
            "  • Tune cost inputs for SSD: random_page_cost=1.1, "
            "effective_cache_size≈50-75% RAM, raise work_mem.\n"
            "  • Check pg_stat_user_indexes for unused indexes (write overhead)."
        ),
        tags=["performance", "postgres"],
    ),
    KnowledgeEntry(
        name="optimizer_hints",
        patterns=[r"\bhint", r"/\*\+", r"\bplanner\b", r"\benable_seqscan\b",
                  r"\bcreate statistics\b", r"\bpg_hint_plan\b"],
        answer=(
            "Oracle optimizer hints → PostgreSQL: PostgreSQL has NO query hints by "
            "design — you fix the planner's inputs, not its output.\n"
            "  • INDEX/FULL hints → ensure the index exists + ANALYZE; the planner uses "
            "it when it pays.\n"
            "  • LEADING/USE_NL/USE_HASH → better stats; CREATE STATISTICS for "
            "correlated columns (the usual cause of a huge row mis-estimate).\n"
            "  • PARALLEL → max_parallel_workers_per_gather (config, not per-query).\n"
            "  • enable_seqscan/enable_nestloop = off → DIAGNOSIS only (session-wide, "
            "blunt); if the forced plan is faster, fix stats/indexes instead.\n"
            "  • Last resort: the pg_hint_plan extension adds hint syntax back."
        ),
        tags=["performance", "postgres"],
    ),
    KnowledgeEntry(
        name="parallel_query",
        patterns=[r"\bparallel quer", r"\bparallel\b", r"\bmax_parallel", r"\bgather\b",
                  r"\bworkers? planned\b"],
        answer=(
            "Parallel query — Oracle (PARALLEL hint) vs PostgreSQL (automatic):\n"
            "  • Modern PostgreSQL parallelizes seq/index scans, joins, and aggregates "
            "automatically when the cost model says it pays — no hint needed.\n"
            "  • Knobs: max_parallel_workers_per_gather (default 2 — raise it), "
            "max_parallel_workers (server pool), min_parallel_table_scan_size (8MB).\n"
            "  • A query stays serial if: table too small, it writes data, it uses a "
            "parallel-unsafe (VOLATILE) function, or serial is simply cheaper.\n"
            "  • Bonus for migrations: parallel B-tree index builds "
            "(max_parallel_maintenance_workers + maintenance_work_mem) make the "
            "post-data index step much faster."
        ),
        tags=["performance", "postgres"],
    ),
    KnowledgeEntry(
        name="connection_pooling",
        patterns=[r"\bconnection pool", r"\bpgbouncer\b", r"\bdrcp\b", r"\bshared server\b",
                  r"\bconnection manager\b", r"\bmax_connections\b", r"\bcman\b"],
        answer=(
            "Connection pooling — Oracle multiplexes; PostgreSQL forks a process "
            "per connection (realistic max_connections is low hundreds):\n"
            "  • Put PgBouncer in front — Oracle apps often open far more "
            "connections than PG can afford.\n"
            "  • Mapping: Shared Server → PgBouncer transaction mode; DRCP → "
            "PgBouncer transaction pooling (closest analog); Connection Manager "
            "(CMAN) → PgBouncer + HAProxy for routing/failover.\n"
            "  • Pool modes: session (safest), transaction (the workhorse — server "
            "conn returns to pool each txn, huge fan-out), statement (aggressive).\n"
            "  • Transaction mode breaks per-session state: server-side prepared "
            "statements (OK in PgBouncer 1.21+), session SET/search_path, advisory "
            "locks, LISTEN/NOTIFY, session temp tables — plan for these.\n"
            "  • Size it: max_client_conn (thousands) >> default_pool_size (a few "
            "dozen); keep PG max_connections modest."
        ),
        tags=["performance", "postgres", "ops"],
    ),
    KnowledgeEntry(
        name="dynamic_sql",
        patterns=[r"\bdynamic sql\b", r"\bexecute immediate\b", r"\bdbms_sql\b", r"\bref ?cursor\b"],
        answer=(
            "Dynamic SQL maps cleanly:\n"
            "  • EXECUTE IMMEDIATE 'sql'            → EXECUTE 'sql';\n"
            "  • EXECUTE IMMEDIATE ... INTO v       → EXECUTE ... INTO v;\n"
            "  • EXECUTE IMMEDIATE ... USING x      → EXECUTE ... USING x;  (params)\n"
            "  • Build identifiers safely with format() + %I (identifier) / %L "
            "(literal) to avoid injection.\n"
            "  • DBMS_SQL (the verbose API) → usually collapses to a single PL/pgSQL "
            "EXECUTE; SYS_REFCURSOR → refcursor with OPEN ref FOR ..."
        ),
        tags=["plsql", "dynamic_sql"],
    ),
]


_FALLBACK = (
    "I'm the local DBMigrateAIPro assistant. I focus on Oracle→PostgreSQL "
    "migration: assessment, planning, PL/SQL conversion, type mapping, "
    "validation, and zero-downtime cutover. Try 'help' to see what I can do, "
    "or ask something like 'how do I convert an Oracle package?'."
)


class RulesKnowledge:
    """Deterministic responder over the curated knowledge base."""

    def __init__(self, entries: Optional[List[KnowledgeEntry]] = None) -> None:
        self.entries = entries if entries is not None else KNOWLEDGE

    def best_entry(self, text: str) -> Optional[KnowledgeEntry]:
        for entry in self.entries:
            if entry.matches(text):
                return entry
        return None

    def respond(self, text: str) -> str:
        """Return the house answer for *text*, or a helpful fallback."""
        entry = self.best_entry(text or "")
        return entry.answer if entry else _FALLBACK
