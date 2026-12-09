"""Training data v2 for the first GPU run (docs/specs/v2.1_model_training_run.md §3).

Every example is produced by a deterministic engine or proven in a sandbox,
and is rendered in exactly the prompt format the model meets at runtime, so
what is learned is what is used:

* **Grounded Q&A** from the conversion catalog: the system prompt carries the
  retrieved passages the way ``DBMigrateAIProvider._ground_system`` injects
  them (a distractor passage included, so the model learns to pick the one
  that answers), and the answer cites what it relied on. Questions the
  passages do not cover get a decline, never an invented answer.
* **CDC explanations**: synthetic status snapshots run through the real rules
  diagnosis and the real ``CDCDiagnosticsAgent`` prompt; the target is the
  structured JSON the agent validates, built from the findings. Each target
  is checked with ``validate_answer`` before it may enter the set.
* **Conversion review**: Oracle/PL/pgSQL pairs from our own SCOTT run, the
  target being the conversion verifier's findings.
* **Verified conversions and repair tasks** (needs a PostgreSQL sandbox,
  ``DBMIGRATE_PG_TEST_DSN``): a converted routine that compiles is a training
  pair; one that fails becomes a repair *task* (prompt only), whose answers
  are produced later by sandbox-filtered sampling on the GPU box.
* The curated house answers, type mappings and issue fixes of v1, with blog
  excerpts capped.

Rules (§3.1): only code we own (SCOTT, demo, fixtures, catalog; never ERAS
unless the owner approves), no row data, no credentials. Held-out membership
is decided by a stable hash of each example's *group* (object name, catalog
id, scenario), so a routine and everything derived from it land on the same
side; ``tests/fixtures/conversion_corpus`` is never trained on.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from loguru import logger

from .dataset_builder import SYSTEM_PROMPT

_REPO = Path(__file__).resolve().parents[2]

#: Fraction of groups held out for evaluation.
HELDOUT_FRACTION = 0.2
#: Sources the owner has not cleared for training a distributed model.
EXCLUDED_SCHEMAS = frozenset({"eras"})
BLOG_CAP = 30


@dataclass
class Example:
    messages: List[dict]
    source: str
    group: str                       # held-out unit: same group, same side
    meta: Dict[str, object] = field(default_factory=dict)

    def to_record(self) -> dict:
        return {"messages": self.messages, "source": self.source, "group": self.group}


def is_heldout(group: str, fraction: float = HELDOUT_FRACTION) -> bool:
    """Stable across runs and machines: a hash, not a random draw."""
    h = int(hashlib.sha256(group.encode("utf-8")).hexdigest()[:8], 16)
    return (h % 10_000) < fraction * 10_000


# ── the runtime grounding format ─────────────────────────────────────────────

GROUNDING_PREAMBLE = ("Retrieved from the migration knowledge base for this "
                      "question. Prefer it over recollection, and say so when you "
                      "rely on it:\n")


def grounded_system(passages: Sequence[tuple]) -> str:
    """The system prompt the local model gets for a grounded question.

    Mirrors ``DBMigrateAIProvider._ground_system`` + ``KnowledgeBase.
    format_context`` exactly (a test pins the two together)."""
    from ai.copilot.kb import KnowledgeBase
    block = KnowledgeBase.format_context(
        [SimpleNamespace(title=t, text=x) for t, x in passages])
    return f"{SYSTEM_PROMPT}\n\n{GROUNDING_PREAMBLE}{block}" if block else SYSTEM_PROMPT


# ── grounded Q&A from the conversion catalog ─────────────────────────────────

_STATUS = {"auto": "DBMigrateAIPro converts this automatically",
           "partial": "DBMigrateAIPro converts this with limits",
           "open": "this is a known gap in DBMigrateAIPro, being fixed",
           "manual": "this needs a design decision; it is not converted automatically",
           "fails": "DBMigrateAIPro does not convert this correctly today",
           "unchecked": "DBMigrateAIPro converts this, but the result has not been compiled"}

_QUESTIONS = ["How is Oracle {t} converted to PostgreSQL?",
              "What does {t} become when migrating from Oracle to PostgreSQL?",
              "We use {t} in our Oracle code. What is the PostgreSQL equivalent?"]

_OFF_TOPIC = ["What is the capital of France?", "Write me a poem about autumn.",
              "How do I configure Kubernetes ingress?", "What is the best pizza topping?"]


def _catalog_passage(e: dict, status: dict) -> tuple:
    from schema.conversion_catalog import BEHAVIOUR_DIFFERS
    lines = [f"Oracle {e['title']} converts to PostgreSQL as: {e['postgres']}."]
    st = status.get(e["id"], {}).get("status")
    if st in _STATUS:
        lines.append(f"Status: {_STATUS[st]}.")
    if e["id"] in BEHAVIOUR_DIFFERS:
        lines.append(f"Behaviour difference: {BEHAVIOUR_DIFFERS[e['id']]}.")
    return (f"Oracle→PostgreSQL: {e['title']}", "\n".join(lines))


def catalog_examples(seed: int = 7) -> List[Example]:
    from schema.conversion_catalog import CATALOG
    results = _REPO / "docs" / "conversion" / "catalog_results.json"
    try:
        status = {r["id"]: r for r in json.loads(results.read_text(encoding="utf-8"))}
    except Exception:
        status = {}
    rng = random.Random(seed)
    entries = list(CATALOG)
    out: List[Example] = []
    for i, e in enumerate(entries):
        title, text = _catalog_passage(e, status)
        other = entries[(i + 1 + rng.randrange(len(entries) - 1)) % len(entries)]
        distractor = _catalog_passage(other, status)
        passages = [(title, text), distractor]
        rng.shuffle(passages)
        q = rng.choice(_QUESTIONS).format(t=e["title"])
        st = status.get(e["id"], {}).get("status")
        answer = [f"In PostgreSQL, Oracle {e['title']} becomes: {e['postgres']}."]
        if st in _STATUS:
            answer.append(f"{_STATUS[st][0].upper()}{_STATUS[st][1:]}.")
        from schema.conversion_catalog import BEHAVIOUR_DIFFERS
        if e["id"] in BEHAVIOUR_DIFFERS:
            answer.append(f"Watch the behaviour difference: {BEHAVIOUR_DIFFERS[e['id']]}.")
        answer.append(f"(From the knowledge base: {title}.)")
        out.append(Example([{"role": "system", "content": grounded_system(passages)},
                            {"role": "user", "content": q},
                            {"role": "assistant", "content": " ".join(answer)}],
                           "catalog_grounded", f"catalog:{e['id']}"))
    # Declines: passages present but not about the question.
    for j, q in enumerate(_OFF_TOPIC):
        e = entries[(j * 37) % len(entries)]
        out.append(Example(
            [{"role": "system", "content": grounded_system([_catalog_passage(e, status)])},
             {"role": "user", "content": q},
             {"role": "assistant", "content":
                 "That is outside what I can help with here: I answer Oracle-to-PostgreSQL "
                 "migration questions, and the knowledge base has nothing on this. Ask me "
                 "about converting schema, code or data, or about CDC."}],
            "decline", f"decline:{j}"))
    return out


# ── CDC explanations ─────────────────────────────────────────────────────────

_LOG_SAMPLES = {
    "REDO_LOG_MISSING": "ORA-01291: missing logfile",
    "CAPTURE_PRIVILEGES": "ORA-01031: insufficient privileges",
    "CONNECTION_LOST": "ORA-03113: end-of-file on communication channel",
    "APPLY_DUPLICATE_KEY": ('Failed to apply INSERT on orders (scn=8812): duplicate key value violates '
                            'unique constraint "orders_pkey" DETAIL: Key (id)=(1042) already exists.'),
    "APPLY_FK_VIOLATION": ('Failed to apply INSERT on order_lines (scn=8813): insert violates foreign '
                           'key constraint "fk_order"'),
    "TARGET_SCHEMA_DRIFT": 'Failed to apply UPDATE: column "discount_pct" of relation "orders" does not exist',
    "APPLY_TYPE_MISMATCH": "Failed to apply INSERT on customers: value too long for type character varying(40)",
    "APPLY_ROW_NOT_FOUND": "UPDATE on employees: no rows matched",
    "APPLY_DEADLOCK": "deadlock detected",
    "UNDO_TOO_SHORT": "ORA-01555: snapshot too old",
    "CONTINUOUS_MINE_DESUPPORTED": "ORA-44609: CONTINOUS_MINE is desupported for use with DBMS_LOGMNR.START_LOGMNR",
}


def _snapshot(rng: random.Random, now) -> dict:
    from datetime import timedelta
    status = rng.choice(["RUNNING"] * 5 + ["ERROR", "STALE", "PAUSED", "STOPPED"])
    captured = rng.randrange(1_000, 500_000)
    pattern = rng.choice(["healthy", "stalled", "behind", "quiet"])
    if pattern == "healthy":
        applied, tput = captured, [{"src": captured, "tgt": captured, "src_ps": 4.0, "tgt_ps": 4.0}] * 6
    elif pattern == "stalled":
        applied = captured - rng.randrange(100, 20_000)
        tput = [{"src": captured - 10 * (5 - i), "tgt": applied, "src_ps": 5.0, "tgt_ps": 0.0}
                for i in range(6)]
    elif pattern == "behind":
        applied = captured - rng.randrange(1_000, 50_000)
        tput = [{"src": captured - 100 * (5 - i), "tgt": applied - 20 * (5 - i),
                 "src_ps": 50.0, "tgt_ps": 10.0} for i in range(6)]
    else:
        applied, tput = captured, [{"src": captured, "tgt": captured, "src_ps": 0.0, "tgt_ps": 0.0}] * 6
    codes = rng.sample(sorted(_LOG_SAMPLES), k=rng.choice([0, 0, 1, 1, 2]))
    if status == "ERROR" and not codes:
        # A run does not stop in ERROR without logging why.
        codes = [rng.choice(sorted(_LOG_SAMPLES))]
    log = [{"time": now.isoformat(), "level": "ERROR", "message": _LOG_SAMPLES[c]} for c in codes]
    ret = None
    r = rng.random()
    if r < 0.15:
        ret = {"level": "lost", "retention_seconds": 3600, "message":
               "Lag (70m) has passed the retention window (60m). The redo this stream needs may "
               "already be deleted; a restart will not recover it."}
    elif r < 0.3:
        ret = {"level": "critical", "retention_seconds": 3600, "message":
               "Lag (48m) has consumed 80% of the retention window; about 12m of headroom remains."}
    elif r < 0.4:
        ret = {"level": "watch", "retention_seconds": None, "message":
               "Lag is 5m, but archive retention could not be determined."}
    snap = {"generated_at": now.isoformat(), "status": status,
            "source": {"type": "oracle"}, "target": {"type": "postgresql"},
            "runtime_seconds": rng.randrange(60, 86_400), "snapshot_age_seconds": 1.0,
            "captured_total": captured, "applied_total": applied,
            "lag_seconds": 0 if applied >= captured else rng.randrange(5, 3_000),
            "retention": ret, "throughput": tput, "log": log,
            "tables_tracked": ["SALES.ORDERS", "SALES.ORDER_LINES", "SALES.CUSTOMERS"],
            "per_table": {"orders": {"insert": 10, "update": 2, "delete": 0}},
            "summary": {"captured_scn": 900_000 + captured, "applied_scn": 900_000 + applied,
                        "txns_applied": applied // 3, "failed_txns": rng.choice([0, 0, 0, 2]),
                        "error_count": len(log),
                        "checkpoint_time": (now - timedelta(seconds=rng.choice([5, 30, 900])))
                        .isoformat()}}
    if status == "STALE":
        snap["stale_status"] = "RUNNING"
        snap["stale_reason"] = "no snapshot for 640s — the CDC process that was writing this is gone."
    return snap


#: Findings that say "something may be wrong" without the evidence to say
#: what: the honest answer is a request for the missing information.
_AMBIGUOUS = {
    "NO_CHANGES_CAPTURED": "whether the source is taking writes: insert a heartbeat row on the "
                           "source and check that the captured SCN advances",
    "UNCLASSIFIED_ERRORS": "the full CDC log around the first error; the recent log lines do "
                           "not say what failed",
    "RETENTION_UNKNOWN": "the source's archive retention (SELECT on V$ARCHIVED_LOG for the CDC "
                         "user, or the RMAN deletion policy)",
}


def cdc_target(diag) -> dict:
    """The structured explanation for a rules diagnosis: what the agent must output."""
    serious = [f for f in diag.findings if f.severity in ("critical", "error")]
    warns = [f for f in diag.findings if f.severity == "warn"]
    actionable = [f for f in serious + warns if f.code not in _AMBIGUOUS]
    ambiguous = [f for f in diag.findings if f.code in _AMBIGUOUS]
    status_fact = next((f.id for f in diag.facts if f.id == "M1"), None)
    if not actionable and ambiguous:
        return {"summary": f"Verdict: {diag.verdict}. {ambiguous[0].title}, but the evidence "
                           f"does not show the cause.",
                "likely_cause": "", "confidence": "low", "steps": [],
                "evidence": sorted({e for f in ambiguous for e in f.facts}),
                "needs": "; ".join(_AMBIGUOUS[f.code] for f in ambiguous)}
    if not actionable:
        return {"summary": f"Verdict: {diag.verdict}. No errors, stalls or retention risk in "
                           f"the evidence.",
                "likely_cause": "", "confidence": "high", "steps": [],
                "evidence": [status_fact] if status_fact else [], "needs": ""}
    lead = actionable[0]
    steps = [{"action": f.remedy, "why": f.title, "evidence": list(f.facts)}
             for f in actionable[:5] if f.remedy]
    cited = sorted({e for f in actionable for e in f.facts})
    return {"summary": f"Verdict: {diag.verdict}. {lead.title}. {lead.detail}",
            "likely_cause": lead.title,
            "confidence": "high" if any(f.severity in ("critical", "error") for f in actionable)
            else "medium",
            "steps": steps, "evidence": cited, "needs": ""}


def cdc_examples(n: int = 300, seed: int = 11) -> List[Example]:
    from datetime import datetime, timezone
    from ai.cdc_diagnostics import SYSTEM_PROMPT as CDC_SYSTEM, build_prompt, diagnose_rules, \
        validate_answer
    rng = random.Random(seed)
    now = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
    out, seen = [], set()
    for i in range(n * 3):
        if len(out) >= n:
            break
        diag = diagnose_rules(_snapshot(rng, now), now=now)
        prompt = build_prompt(diag, [])
        if prompt in seen:
            continue
        seen.add(prompt)
        target = cdc_target(diag)
        why = validate_answer(target, {f.id for f in diag.facts})
        if why:
            raise AssertionError(f"generated CDC target fails the agent's own validator: {why}")
        key = "+".join(sorted(f.code for f in diag.findings)) or "healthy"
        out.append(Example([{"role": "system", "content": CDC_SYSTEM},
                            {"role": "user", "content": prompt},
                            {"role": "assistant", "content": json.dumps(target, ensure_ascii=False)}],
                           "cdc_explain", f"cdc:{i}", {"pattern": key}))
    return out


# ── our own code: review, verified pairs, repair tasks ───────────────────────

def owned_runs(projects_dir: Optional[Path] = None) -> Dict[str, Path]:
    """The newest Oracle→PostgreSQL run folder of each schema we own, by
    source schema. ERAS (and any excluded schema) is skipped."""
    root = projects_dir or (_REPO / "projects")
    newest: Dict[str, Path] = {}
    for pj in sorted(root.glob("*/project.json")):
        try:
            d = json.loads(pj.read_text(encoding="utf-8"))
        except Exception:
            continue
        schema = str(d.get("source_schema") or "").lower()
        if (d.get("source_db_type"), d.get("target_db_type")) != ("oracle", "postgres"):
            continue
        if schema in EXCLUDED_SCHEMAS:
            continue
        newest[schema] = pj.parent          # sorted by folder name, which ends in the run time
    return newest


def run_target_schema(run: Path) -> str:
    """The PostgreSQL schema a run's converted code was written for."""
    try:
        d = json.loads((run / "project.json").read_text(encoding="utf-8"))
    except Exception:
        d = {}
    return str(d.get("target_schema") or d.get("source_schema") or "public").lower()


def owned_code_pairs(projects_dir: Optional[Path] = None) -> List[dict]:
    """(oracle, converted) routine pairs from the newest Oracle→PostgreSQL run
    of each schema we own. ERAS (and any excluded schema) is skipped."""
    pairs = []
    for schema, run in sorted(owned_runs(projects_dir).items()):
        orig = run / "03_code_objects" / "original"
        conv = run / "03_code_objects" / "converted"
        for src in sorted(orig.rglob("*.sql")):
            dst = conv / src.parent.name / (src.stem + ".pg.sql")
            if not dst.is_file():
                continue
            pairs.append({"schema": schema, "kind": src.parent.name, "name": src.stem,
                          "oracle": src.read_text(encoding="utf-8", errors="replace"),
                          "postgres": dst.read_text(encoding="utf-8", errors="replace")})
    return pairs


_BENCH_KINDS = {"TYPE": "types", "FUNCTION": "functions", "PROCEDURE": "procedures",
                "TRIGGER": "triggers"}


def bench_code_pairs(bench_path: Path) -> List[dict]:
    """(oracle, converted) pairs from a ``scripts/code_bench.py`` result: the
    current converter's output, already compiled against the full schema
    (tables, types, compat helpers). Each pair carries PostgreSQL's verdict,
    so it needs no second compile. Objects Oracle itself marks invalid, ones
    the converter declined, and ones with no standalone source are skipped."""
    data = json.loads(Path(bench_path).read_text(encoding="utf-8"))
    schema = str(data.get("summary", {}).get("schema") or "").lower()
    if not schema or schema in EXCLUDED_SCHEMAS:
        return []
    pairs = []
    for r in data.get("objects", []):
        kind = _BENCH_KINDS.get(r.get("type", ""))
        if kind is None or r.get("status") not in ("applied", "failed"):
            continue
        if not (r.get("source") or "").strip() or not r.get("stmts"):
            continue
        pairs.append({"schema": schema, "kind": kind, "name": r["name"],
                      "oracle": r["source"],
                      "postgres": ";\n\n".join(s.rstrip().rstrip(";") for s in r["stmts"]) + ";",
                      "verdict": r["status"],
                      "error": None if r["status"] == "applied" else (r.get("error") or "failed")})
    return pairs


REVIEW_PROMPT = ("Review this Oracle → PostgreSQL conversion. List each problem that could break it "
                 "in production, with its severity and the fix. Say so if there are none.")


#: Reviews mostly restate the verifier, which runs at inference anyway; they
#: are kept to teach the vocabulary of failure modes repair needs, but capped
#: so they cannot dominate the set.
REVIEW_CAP = 150


def review_examples(pairs: Iterable[dict], limit_chars: int = 6000,
                    cap: int = REVIEW_CAP) -> List[Example]:
    """Conversion reviews, chosen for variety: each new example must add a
    verifier rule or outcome not yet covered, before repeats fill the cap."""
    from schema.conversion_verifier import ConversionVerifier
    v = ConversionVerifier()
    out: List[Example] = []
    candidates = []
    for p in pairs:
        if len(p["oracle"]) > limit_chars or len(p["postgres"]) > limit_chars:
            continue                      # keep within the training context length
        rep = v.verify(p["oracle"], p["postgres"], p["name"], p["kind"])
        if rep.findings:
            lines = [f"- {f.severity.value.upper()} {f.rule_id}: {f.message} Fix: {f.remediation}"
                     for f in rep.findings[:12]]
            answer = f"Verdict: {rep.outcome.value}.\n" + "\n".join(lines)
        else:
            answer = "Verdict: clean. I found nothing in this conversion that would break in production."
        user = (f"{REVIEW_PROMPT}\n\n--- ORACLE ---\n{p['oracle'].strip()}\n\n"
                f"--- POSTGRESQL ---\n{p['postgres'].strip()}")
        ex = Example([{"role": "system", "content": SYSTEM_PROMPT},
                      {"role": "user", "content": user},
                      {"role": "assistant", "content": answer}],
                     "conversion_review", f"obj:{p['schema']}.{p['name']}")
        candidates.append((ex, {f.rule_id for f in rep.findings} | {rep.outcome.value}))
    covered: set = set()
    rest = []
    for ex, keys in candidates:              # first pass: only examples adding coverage
        if keys - covered and len(out) < cap:
            out.append(ex)
            covered |= keys
        else:
            rest.append(ex)
    out += rest[: max(0, cap - len(out))]
    return out


Sandbox = Callable[[str], Optional[str]]     # sql -> PostgreSQL error, or None

#: A routine that fails only because something it uses is absent (a table
#: that did not load, an Oracle TYPE the migration never created) cannot be
#: fixed by editing the routine, so it must not become a repair task: its
#: "fix" would teach the model to invent or delete dependencies.
_DEPENDENCY_GAP = re.compile(r'^(?:schema|relation|type) "[^"]*" does not exist')


def is_dependency_gap(error: str) -> bool:
    return bool(_DEPENDENCY_GAP.match(error.strip()))


def sandbox_examples(pairs: Iterable[dict], sandbox: Optional[Sandbox], limit_chars: int = 6000,
                     gaps: Optional[List[dict]] = None):
    """Verified conversion pairs, plus repair tasks for the ones that fail.

    Returns (examples, repair_tasks). A repair task is the exact prompt the
    repair agent sends; its answer is filled in later by sandbox-filtered
    sampling, never written here. Failures that are dependency gaps are not
    tasks; they are appended to ``gaps`` when a list is given. A pair that
    already carries a compile ``verdict`` (from code_bench) is not compiled
    again; ``sandbox`` may be None when every pair has one."""
    from ai.repair_agent import SYSTEM_PROMPT as REPAIR_SYSTEM, build_prompt
    examples, tasks = [], []
    for p in pairs:
        if len(p["oracle"]) > limit_chars or len(p["postgres"]) > limit_chars:
            continue
        if "verdict" in p:
            err = p["error"]
        elif sandbox is None:
            continue
        else:
            err = sandbox(p["postgres"])
        group = f"obj:{p['schema']}.{p['name']}"
        if err is not None and is_dependency_gap(err):
            if gaps is not None:
                gaps.append({"group": group, "name": p["name"], "error": err})
            continue
        if err is None:
            examples.append(Example(
                [{"role": "system", "content": SYSTEM_PROMPT},
                 {"role": "user", "content": "Convert this Oracle PL/SQL to PostgreSQL PL/pgSQL:\n\n"
                                             + p["oracle"].strip()},
                 {"role": "assistant", "content": p["postgres"].strip()}],
                "verified_conversion", group))
        else:
            tasks.append({"group": group, "name": p["name"], "error": err,
                          "system": REPAIR_SYSTEM,
                          "prompt": build_prompt(p["name"], p["oracle"], p["postgres"], err, [])})
    return examples, tasks


# ── v1 sources, rebalanced ───────────────────────────────────────────────────

def legacy_examples() -> List[Example]:
    from .dataset_builder import build_all_examples
    out, blog = [], 0
    for i, ex in enumerate(build_all_examples()):
        if "blog" in ex.tags:
            blog += 1
            if blog > BLOG_CAP:
                continue
        out.append(Example(ex.to_chat()["messages"], "v1:" + (ex.tags[0] if ex.tags else "misc"),
                           f"v1:{i}"))
    return out


# ── assembly ─────────────────────────────────────────────────────────────────

def _fixture_texts() -> List[str]:
    d = _REPO / "tests" / "fixtures" / "conversion_corpus"
    return [p.read_text(encoding="utf-8", errors="replace") for p in sorted(d.glob("*.sql"))]


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def assemble(examples: Sequence[Example]) -> dict:
    """Split by group, drop exact duplicates and anything containing a
    never-train fixture, and report counts. Raises on leakage."""
    from .finetune import leakage, to_prompt_completion
    fixtures = [_norm(t) for t in _fixture_texts() if len(t.strip()) > 40]
    train, held, seen, dropped = [], [], set(), {"duplicate": 0, "fixture": 0}
    for ex in examples:
        to_prompt_completion({"messages": ex.messages})        # validates the record
        body = _norm(" ".join(m["content"] for m in ex.messages if m["role"] != "system"))
        if body in seen:
            dropped["duplicate"] += 1
            continue
        if any(f in body for f in fixtures):
            dropped["fixture"] += 1
            continue
        seen.add(body)
        (held if is_heldout(ex.group) else train).append(ex)
    leaked = leakage([e.to_record() for e in train], [e.to_record() for e in held])
    if leaked:
        raise AssertionError(f"{leaked} held-out example(s) also in train")
    by = lambda rows: dict(sorted(  # noqa: E731
        {s: sum(1 for e in rows if e.source == s) for s in {e.source for e in rows}}.items()))
    return {"train": train, "heldout": held, "dropped": dropped,
            "counts": {"train": by(train), "heldout": by(held),
                       "train_total": len(train), "heldout_total": len(held)}}


def build(out_dir: Path, *, sandbox: Optional[Sandbox] = None,
          projects_dir: Optional[Path] = None,
          bench_files: Sequence[Path] = (), repair_max_chars: int = 6500) -> dict:
    """Write train/heldout/repair_tasks and a manifest.

    ``bench_files`` (code_bench results) take precedence over a schema's
    project folder: a project folder holds whatever converter ran on the day
    of that migration, while a bench is today's converter, compiled in full
    context."""
    bench_pairs = [p for f in bench_files for p in bench_code_pairs(f)]
    bench_schemas = {p["schema"] for p in bench_pairs}
    folder_pairs = [p for p in owned_code_pairs(projects_dir) if p["schema"] not in bench_schemas]
    pairs = folder_pairs + bench_pairs
    examples: List[Example] = []
    examples += catalog_examples()
    examples += cdc_examples()
    examples += review_examples(pairs)
    examples += legacy_examples()
    tasks: List[dict] = []
    gaps: List[dict] = []
    verified, tasks = sandbox_examples(bench_pairs, None, gaps=gaps)
    examples += verified
    synth: dict = {}
    if sandbox is not None:
        v2, t2 = sandbox_examples(folder_pairs, sandbox, gaps=gaps)
        examples += v2
        from .repair_synth import repair_examples
        examples += repair_examples(pairs, sandbox, stats=synth, max_chars=repair_max_chars)
        tasks += t2
    elif folder_pairs:
        logger.warning("[data_v2] no PostgreSQL sandbox (set DBMIGRATE_PG_TEST_DSN): verified "
                       "conversions and repair tasks are not built for project-folder pairs")
    result = assemble(examples)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in ("train", "heldout"):
        with open(out_dir / f"{name}.jsonl", "w", encoding="utf-8") as fh:
            for ex in result[name]:
                fh.write(json.dumps(ex.to_record(), ensure_ascii=False) + "\n")
    with open(out_dir / "repair_tasks.jsonl", "w", encoding="utf-8") as fh:
        for t in tasks:
            fh.write(json.dumps(t, ensure_ascii=False) + "\n")
    manifest = {"counts": result["counts"], "dropped": result["dropped"],
                "repair_tasks": len(tasks), "sandbox": sandbox is not None,
                "dependency_gaps": len(gaps),
                "synthetic_repair": synth,
                "dependency_gap_examples": sorted({g["error"] for g in gaps})[:10],
                "owned_code_pairs": len(pairs),
                "pair_sources": {**{p["schema"]: "project folder" for p in folder_pairs},
                                 **{p["schema"]: "code_bench" for p in bench_pairs}},
                "schemas": sorted({p["schema"] for p in pairs}),
                "excluded_schemas": sorted(EXCLUDED_SCHEMAS),
                "heldout_fraction": HELDOUT_FRACTION}
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def load_run_tables(cursor, run: Path, schema: str) -> dict:
    """Create a run's converted tables in ``schema`` (inside the caller's
    transaction), retrying in passes because a table's foreign keys can name
    tables later in the file order. Returns {"created": n, "failed": {file: error}}."""
    cursor.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    pending = {f.name: f.read_text(encoding="utf-8", errors="replace")
               for f in sorted((run / "02_schema_ddl" / "tables").glob("*.sql"))}
    total, errors = len(pending), {}
    while pending:
        done = []
        for name, sql in pending.items():
            cursor.execute("SAVEPOINT load_table")
            try:
                cursor.execute(sql)
                cursor.execute("RELEASE SAVEPOINT load_table")
                done.append(name)
            except Exception as exc:
                cursor.execute("ROLLBACK TO SAVEPOINT load_table")
                errors[name] = str(exc).splitlines()[0]
        for name in done:
            pending.pop(name)
            errors.pop(name, None)
        if not done:
            break
    return {"created": total - len(pending), "failed": errors}


def load_bench_types(cursor, bench_file: Path) -> dict:
    """Create the converted Oracle TYPEs a code_bench run applied (inside the
    caller's transaction), in retry passes since types can nest."""
    data = json.loads(Path(bench_file).read_text(encoding="utf-8"))
    pending = {r["name"]: r["stmts"] for r in data.get("objects", [])
               if r.get("type") == "TYPE" and r.get("status") == "applied" and r.get("stmts")}
    total = len(pending)
    while pending:
        done = []
        for name, stmts in pending.items():
            cursor.execute("SAVEPOINT load_type")
            try:
                for s in stmts:
                    cursor.execute(s)
                cursor.execute("RELEASE SAVEPOINT load_type")
                done.append(name)
            except Exception:
                cursor.execute("ROLLBACK TO SAVEPOINT load_type")
        for name in done:
            pending.pop(name)
        if not done:
            break
    return {"created": total - len(pending), "failed": sorted(pending)}


def pg_sandbox_from_env(projects_dir: Optional[Path] = None,
                        bench_files: Sequence[Path] = ()) -> Optional[Sandbox]:
    """A rolled-back PostgreSQL sandbox from ``DBMIGRATE_PG_TEST_DSN``, or None.

    Each owned run's converted tables are loaded first, into the schema its
    code was written for, so a routine is judged on its own code and not on
    the absence of the tables it reads."""
    import os
    dsn = os.environ.get("DBMIGRATE_PG_TEST_DSN", "").strip()
    if not dsn:
        return None
    import psycopg
    from ai.repair_agent import pg_sandbox
    from schema.compat_pack import COMPAT_SCHEMA, install
    conn = psycopg.connect(dsn, autocommit=False)
    cur = conn.cursor()
    cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_train_sandbox")
    install(cur)                            # the oracle_compat helpers converted code calls
    schemas = ["dbm_train_sandbox"]
    for source, run in sorted(owned_runs(projects_dir).items()):
        target = run_target_schema(run)
        loaded = load_run_tables(cur, run, target)
        logger.info(f"[data_v2] {source}: {loaded['created']} table(s) loaded into {target}, "
                    f"{len(loaded['failed'])} failed")
        if target not in schemas:
            schemas.append(target)
    path = ", ".join(f'"{s}"' for s in schemas) + f", {COMPAT_SCHEMA}, public"
    # Collection types name their element type unqualified, so they are
    # created on the same search_path the routines compile with.
    cur.execute(f"SET search_path TO {path}")
    for bf in bench_files:
        loaded = load_bench_types(cur, bf)
        logger.info(f"[data_v2] {Path(bf).name}: {loaded['created']} type(s) created, "
                    f"{len(loaded['failed'])} failed")
    # One transaction, never committed: the schemas, tables and compat helpers
    # live inside it, and pg_sandbox rolls each object back to its own
    # savepoint. Rolling the whole transaction back after every object (as
    # this used to) also removed the helpers, so every object after the first
    # was compiled without them and failed for the wrong reason.
    check = pg_sandbox(cur, path, smoke=False)
    # The open transaction holds locks on the schemas it created, so a second
    # sandbox in the same database waits until this one is closed. close()
    # releases it early; atexit is the backstop.
    def close() -> None:
        if not conn.closed:
            conn.rollback()
            conn.close()
    import atexit
    atexit.register(close)
    check.close = close
    return check


def main(argv: Optional[List[str]] = None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Build the v2 training data")
    ap.add_argument("--out", default=str(_REPO / "data" / "training"))
    ap.add_argument("--projects", default=None)
    ap.add_argument("--bench", action="append", default=[],
                    help="a scripts/code_bench.py result (repeatable); replaces that "
                         "schema's project-folder pairs with today's converter output")
    ap.add_argument("--repair-max-chars", type=int, default=6500,
                    help="longest synthetic repair example kept (characters); 6500 fits the "
                         "default 2048-token training context")
    args = ap.parse_args(argv)
    projects = Path(args.projects) if args.projects else None
    benches = [Path(b) for b in args.bench]
    m = build(Path(args.out), sandbox=pg_sandbox_from_env(projects, benches), projects_dir=projects,
              bench_files=benches, repair_max_chars=args.repair_max_chars)
    print(json.dumps(m, indent=2))


if __name__ == "__main__":
    main()
