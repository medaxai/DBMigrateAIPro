"""
Corpus sources — extract fine-tuning examples from DBMigrateAIPro's owned assets.

Each function returns a list of :class:`TrainingExample`, grounded in real code
the product already ships:

  * :func:`transpiler_examples`  — runs the PL/SQL→PL/pgSQL transpiler over the
    Oracle fixtures to produce *real* before/after conversion pairs.
  * :func:`type_mapping_examples` — per-type Q&A from ``core.type_mapper.ORACLE_TO_PG``.
  * :func:`issue_examples`       — error→fix pairs from the self-healing IssueRegistry taxonomy.

All are GPU-free and pure-Python. Missing inputs degrade to an empty list, so
the builder never crashes on an environment without the fixtures.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from loguru import logger

from ai.issue_registry import IssueType
from .dataset_builder import TrainingExample

# Repo root = three levels up from ai/training/corpus_sources.py
_REPO_ROOT = Path(__file__).resolve().parents[2]
_FIXTURE_ROOT = _REPO_ROOT / "tests" / "fixtures" / "oracle"
_DEFAULT_PLSQL_FIXTURES = _FIXTURE_ROOT / "plsql"
_DEFAULT_POSTS_TS = _REPO_ROOT / "website" / "lib" / "posts.ts"


# ── 1. Transpiler before/after pairs ─────────────────────────────────────────

def transpiler_examples(fixtures_dir: Optional[Path] = None) -> List[TrainingExample]:
    """Transpile every Oracle PL/SQL fixture and emit conversion training pairs."""
    src_dir = Path(fixtures_dir) if fixtures_dir else _DEFAULT_PLSQL_FIXTURES
    if not src_dir.is_dir():
        logger.debug(f"[corpus] PL/SQL fixtures not found at {src_dir}; skipping")
        return []

    try:
        from schema.transpiler import PLSQLTranspiler
    except Exception as exc:  # pragma: no cover - import-env dependent
        logger.debug(f"[corpus] transpiler unavailable: {exc}")
        return []

    transpiler = PLSQLTranspiler()
    examples: List[TrainingExample] = []
    for sql_file in sorted(src_dir.glob("*.sql")):
        original = sql_file.read_text(encoding="utf-8").strip()
        if not original:
            continue
        result = transpiler.transpile(original)
        if not result.success:
            continue
        response = result.converted.strip()
        if result.warnings:
            notes = "\n".join(f"-- note: {w}" for w in result.warnings)
            response = f"{response}\n\n{notes}"
        examples.append(
            TrainingExample(
                instruction=(
                    "Convert this Oracle PL/SQL to PostgreSQL PL/pgSQL:\n\n" + original
                ),
                response=response,
                tags=["plsql", "transpile", result.object_type],
            )
        )
    return examples


# ── 1b. DDL conversion pairs (indexes, partitioned tables) ───────────────────

def _build_notes(result) -> str:
    notes = [f"-- note: {w}" for w in getattr(result, "warnings", [])]
    notes += [f"-- suggestion: {s}" for s in getattr(result, "suggestions", [])]
    return "\n".join(notes)


def _convert_fixture_dir(subdir: str, label: str, convert) -> List[TrainingExample]:
    """Run a converter over every .sql fixture in a dir → before/after pairs."""
    src = _FIXTURE_ROOT / subdir
    if not src.is_dir():
        logger.debug(f"[corpus] DDL fixtures not found at {src}; skipping")
        return []
    examples: List[TrainingExample] = []
    for sql_file in sorted(src.glob("*.sql")):
        ddl = sql_file.read_text(encoding="utf-8").strip()
        if not ddl:
            continue
        try:
            result = convert(ddl)
        except Exception as exc:  # a converter raising must not abort the build
            logger.debug(f"[corpus] {subdir}/{sql_file.name} convert failed: {exc}")
            continue
        pg = (getattr(result, "pg_sql", "") or "").strip()
        if not pg:
            continue
        notes = _build_notes(result)
        response = f"{pg}\n\n{notes}" if notes else pg
        kind = (getattr(result, "index_kind", "") or getattr(result, "strategy", "") or "").lower()
        desc = f"{kind} {label}".strip()
        examples.append(
            TrainingExample(
                instruction=f"Convert this Oracle {desc} DDL to PostgreSQL:\n\n{ddl}",
                response=response,
                tags=["ddl", subdir.rstrip("s"), "transpile"],
            )
        )
    return examples


def ddl_conversion_examples() -> List[TrainingExample]:
    """Before/after pairs for Oracle index + partition DDL, via our converters."""
    examples: List[TrainingExample] = []
    try:
        from schema.index_converter import IndexConverter
        conv = IndexConverter()
        examples += _convert_fixture_dir("indexes", "index", conv.convert)
    except Exception as exc:  # pragma: no cover - import-env dependent
        logger.debug(f"[corpus] index converter unavailable: {exc}")
    try:
        from schema.partition_converter import PartitionConverter
        conv = PartitionConverter()
        examples += _convert_fixture_dir("partitions", "partitioned table", conv.convert)
    except Exception as exc:  # pragma: no cover
        logger.debug(f"[corpus] partition converter unavailable: {exc}")
    return examples


# ── 2. Type-mapping Q&A ──────────────────────────────────────────────────────

def type_mapping_examples() -> List[TrainingExample]:
    """One Q&A per Oracle→PostgreSQL type mapping."""
    try:
        from core.type_mapper import ORACLE_TO_PG
    except Exception as exc:  # pragma: no cover
        logger.debug(f"[corpus] type_mapper unavailable: {exc}")
        return []

    examples: List[TrainingExample] = []
    for ora_type, pg_type in ORACLE_TO_PG.items():
        examples.append(
            TrainingExample(
                instruction=f"What does the Oracle type {ora_type} map to in PostgreSQL?",
                response=f"Oracle {ora_type} maps to PostgreSQL {pg_type}.",
                tags=["types", "schema"],
            )
        )
    return examples


# ── 4. Published blog corpus (our own articles) ──────────────────────────────

# Matches a JS/TS string literal in either quote style, honouring escapes.
_JS_STR = r"(['\"])((?:\\.|(?!\1).)*)\1"


def _first_quoted(key: str, segment: str) -> Optional[str]:
    m =re.search(re.escape(key) + r"\s*" + _JS_STR, segment)
    if not m:
        return None
    return (
        m.group(2)
        .replace('\\"', '"')
        .replace("\\'", "'")
        .replace("\\\\", "\\")
    )


@dataclass(frozen=True)
class BlogPost:
    """One published post as ``posts.ts`` declares it."""

    slug: str
    title: str
    excerpt: str


def blog_posts(posts_path: Optional[Path] = None) -> List[BlogPost]:
    """Every published post (slug, title, excerpt), newest first.

    Parses ``website/lib/posts.ts`` (the single source of truth for posts).
    Tolerant of single/double quotes; degrades to [] if the file's absent.
    The slug is the post's stable identity — its position in the file moves
    every time a post is published.
    """
    path = Path(posts_path) if posts_path else _DEFAULT_POSTS_TS
    if not path.is_file():
        logger.debug(f"[corpus] posts.ts not found at {path}; skipping blog corpus")
        return []
    text = path.read_text(encoding="utf-8")

    posts: List[BlogPost] = []
    seen: set[str] = set()
    # Each post object begins at a `slug:` key; segment 0 is the preamble/interface.
    for segment in text.split("slug:")[1:]:
        m = re.match(r"\s*" + _JS_STR, segment)
        slug = m.group(2) if m else None
        title = _first_quoted("title:", segment)
        excerpt = _first_quoted("excerpt:", segment)
        if not slug or not title or not excerpt or title in seen:
            continue
        seen.add(title)
        posts.append(BlogPost(slug=slug, title=title, excerpt=excerpt))
    return posts


def blog_examples(posts_path: Optional[Path] = None) -> List[TrainingExample]:
    """Q&A pairs from our published blog posts (title → excerpt).

    Turns each post's headline into an instruction and its excerpt into the
    answer. Pure-Python, GPU-free.
    """
    return [
        TrainingExample(
            instruction=f"Give me a quick rundown on: {p.title}",
            response=p.excerpt,
            tags=["blog", "migration"],
        )
        for p in blog_posts(posts_path)
    ]


# ── 3. Self-healing issue → fix pairs ────────────────────────────────────────
# A representative error symptom + the house explanation for each key issue the
# IssueRegistry auto-detects. Grounded in ai/issue_registry.py's taxonomy.

ISSUE_EXPLANATIONS: dict[IssueType, tuple[str, str]] = {
    IssueType.NULL_CONSTRAINT: (
        "null value in column \"email\" violates not-null constraint",
        "A source row has NULL (or Oracle treats an empty string as NULL) in a "
        "column the target marks NOT NULL. DBMigrateAIPro either makes the column "
        "nullable on the target or enables NULL coercion, then retries the batch.",
    ),
    IssueType.DATA_TRUNCATION: (
        "value too long for type character varying(50) (ORA-12899 equivalent)",
        "Target column is narrower than the source data — often an Oracle CHAR/"
        "VARCHAR2 byte-vs-char length difference. The fix is to widen the column "
        "(commonly to TEXT) or enable truncation mode, then retry.",
    ),
    IssueType.TYPE_MISMATCH: (
        "invalid input syntax for type numeric",
        "A value doesn't parse into the mapped target type — frequently an Oracle "
        "NUMBER that should be NUMERIC, or a date stored as text. DBMigrateAIPro "
        "enables loose casting (fall back to TEXT) and flags the column for review.",
    ),
    IssueType.NUMBER_OVERFLOW: (
        "numeric field overflow",
        "An Oracle NUMBER exceeds the precision/scale of the mapped target type. "
        "The fix is to widen the target to NUMERIC (or BIGINT) so the full value fits.",
    ),
    IssueType.INVALID_DATE: (
        "date/time field value out of range",
        "Oracle allows zero/placeholder dates PostgreSQL rejects. Invalid dates are "
        "replaced with NULL (logged) so the load proceeds; review them post-migration.",
    ),
    IssueType.DUPLICATE_KEY: (
        "duplicate key value violates unique constraint",
        "Almost always an un-resynced sequence after a data load. Run "
        "setval('<seq>', (SELECT MAX(id) FROM <table>)) for each sequence, or let "
        "DBMigrateAIPro switch to UPSERT (ON CONFLICT DO NOTHING) for the retry.",
    ),
    IssueType.SCHEMA_NOT_FOUND: (
        "schema \"hr\" does not exist",
        "The target schema hasn't been created yet. DBMigrateAIPro creates the "
        "schema on the target and retries — PostgreSQL schemas are created explicitly.",
    ),
    IssueType.SEQUENCE_CONFLICT: (
        "relation \"employees_id_seq\" already exists",
        "A sequence of that name already exists on the target. The fix is to drop "
        "and re-create it (or keep it if already correct) and continue.",
    ),
    IssueType.FOREIGN_KEY_VIOLATION: (
        "insert or update on table violates foreign key constraint",
        "Child rows loaded before their parents, or a circular FK cluster. "
        "DBMigrateAIPro defers FK checks for the bulk load (session_replication_role) "
        "and re-validates afterward — map the dependency graph in assessment to avoid it.",
    ),
    IssueType.OUT_OF_MEMORY: (
        "out of memory / cannot allocate",
        "The batch is too large for available memory. DBMigrateAIPro reduces the "
        "batch size and worker count, then resumes from the last checkpoint.",
    ),
    IssueType.TOO_MANY_CONNECTIONS: (
        "remaining connection slots are reserved / too many clients already",
        "Worker count exceeds the target's max_connections. The fix is to reduce "
        "parallel workers (or raise the server limit / use a pooler like PgBouncer).",
    ),
    IssueType.SNAPSHOT_TOO_OLD: (
        "ORA-01555: snapshot too old: rollback segment number 9 too small",
        "A long read of a busy Oracle table needed undo that was already "
        "overwritten. DBMigrateAIPro halves the chunk size and worker count so "
        "each read finishes inside undo retention, then retries; if it recurs, "
        "raise UNDO_RETENTION to the load time or pause heavy DML on that table.",
    ),
    IssueType.COLUMN_LIMIT: (
        "tables can have at most 1600 columns",
        "PostgreSQL's hard limit is 1,600 columns, while Oracle 23ai/26ai with "
        "MAX_COLUMNS=EXTENDED allows 4,096. This needs a design change: split the "
        "table vertically on its primary key or move sparse columns into jsonb.",
    ),
    IssueType.TLS_REQUIRED: (
        "DPY-6005: cannot connect to database [SSL: CERTIFICATE_VERIFY_FAILED]",
        "Oracle Autonomous Database refuses plain TCP. DBMigrateAIPro retries over "
        "TCPS; for a wallet (mTLS) connection give the unzipped wallet folder "
        "(tnsnames.ora + ewallet.pem), its password and the TNS alias such as "
        "mydb_high. An expired wallet must be downloaded again.",
    ),
    IssueType.SUPPLEMENTAL_LOGGING: (
        "ORA-31541: Supplemental logging is not enabled in CDB$ROOT",
        "CDC needs supplemental logging. On-premises run ALTER DATABASE ADD "
        "SUPPLEMENTAL LOG DATA; on Autonomous Database run ALTER PLUGGABLE DATABASE "
        "ADD SUPPLEMENTAL LOG DATA as ADMIN (Always Free has none), then add "
        "table-level logging and re-run cdc-preflight.",
    ),
    IssueType.AUTONOMOUS_TXN_LINK: (
        "function dblink_connect(unknown, text) does not exist",
        "Oracle PRAGMA AUTONOMOUS_TRANSACTION routines are converted to a body run in "
        "a second session through dblink, so their COMMIT survives the caller's "
        "rollback. The target needs CREATE EXTENSION dblink; if the second session "
        "needs a password, create a dblink foreign server with a user mapping and "
        "set dbmigrate.atx_conn to its name.",
    ),
    IssueType.REDO_UNAVAILABLE: (
        "ORA-01291: missing logfile",
        "The archived redo CDC still needed has been purged — Autonomous Database "
        "keeps it 7 days. Restart with a fresh initial load and start CDC from its "
        "SCN; keep CDC outages shorter than the retention.",
    ),
}


def issue_examples() -> List[TrainingExample]:
    """Error→explanation pairs from the self-healing taxonomy."""
    examples: List[TrainingExample] = []
    for issue_type, (symptom, explanation) in ISSUE_EXPLANATIONS.items():
        examples.append(
            TrainingExample(
                instruction=(
                    "During an Oracle to PostgreSQL migration I hit this error:\n  "
                    f"{symptom}\nWhat does it mean and how does DBMigrateAIPro handle it?"
                ),
                response=explanation,
                tags=["issue", "self-heal", issue_type.name.lower()],
            )
        )
    return examples


# ── 4. Conversion issue catalog ──────────────────────────────────────────────
# Every entry of schema/conversion_catalog.py (178 at the 2026-11-17 web sweep),
# with the status scripts/catalog_check.py measured on PostgreSQL. The same
# entries feed the copilot knowledge base, so the model and RAG agree.

def catalog_examples() -> List[TrainingExample]:
    """'How is Oracle X converted?' → mapping + measured status, per catalog entry."""
    import json
    from schema.conversion_catalog import BEHAVIOUR_DIFFERS, CATALOG

    labels = {"auto": "converted automatically", "partial": "converted with limits",
              "open": "a known gap still being fixed", "manual": "needs a design decision",
              "fails": "fails today", "unchecked": "converted, not compiled"}
    measured = {}
    results = Path(__file__).resolve().parents[2] / "docs" / "conversion" / "catalog_results.json"
    try:
        measured = {r["id"]: r for r in json.loads(results.read_text(encoding="utf-8"))}
    except Exception:
        pass
    out: List[TrainingExample] = []
    for e in CATALOG:
        m = measured.get(e["id"], {})
        answer = f"In PostgreSQL: {e['postgres']}."
        if m.get("status"):
            answer += f" DBMigrateAIPro status: {labels.get(m['status'], m['status'])}."
        if e["id"] in BEHAVIOUR_DIFFERS:
            answer += f" Behaviour difference: {BEHAVIOUR_DIFFERS[e['id']]}."
        if e.get("redesign"):
            answer += " There is no faithful automatic mapping; this needs a design decision."
        question = (f"Oracle to PostgreSQL migration — {e['title']}: how does it "
                    f"convert, and what does DBMigrateAIPro do?")
        if not e["oracle"].upper().startswith("BEGIN NULL;"):
            question += f"\n\nOracle example:\n{e['oracle']}"
        out.append(TrainingExample(instruction=question, response=answer,
                                   tags=["catalog", e["area"].lower(), e["id"].lower()]))
    return out
