"""
Retrieval evaluation for the Copilot knowledge base (v2.0 spec §4).

"Evaluate against a fixed regression dataset so a change in retrieval or model
is measurable rather than felt." This is that dataset's runner.

Two questions are measured separately, because a retriever can be good at one
and bad at the other:

  1. **Ranking** — for a question the corpus *does* answer, does a correct
     document come back, and how high? Hit@1, Recall@5 and MRR@10, scored per
     *document* (several chunks of one document count once).
  2. **The evidence gate** — does :meth:`KnowledgeBase.best_coverage` clear
     :data:`MIN_COVERAGE` for answerable questions and stay under it for
     questions the corpus cannot answer? A gate that admits an off-topic
     question lets the assistant cite unrelated passages as evidence; one that
     rejects an answerable question throws away a good answer.

Every metric is also broken down by query *kind* (lexical, paraphrase,
identifier, …) — an average hides exactly the weakness worth knowing about,
e.g. a feature-hashing embedder that matches words but not meaning.

The labelled set lives in ``tests/fixtures/kb_eval/golden.json`` and the
accepted result in ``tests/fixtures/kb_eval/baseline.json``;
``python main.py kb-eval`` compares the two and exits non-zero on a regression.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .kb import MIN_COVERAGE, KnowledgeBase, gather_default_corpus, get_embedder

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GOLDEN = _REPO_ROOT / "tests" / "fixtures" / "kb_eval" / "golden.json"
DEFAULT_BASELINE = _REPO_ROOT / "tests" / "fixtures" / "kb_eval" / "baseline.json"

#: Kinds the corpus is expected to answer; ranked and expected to pass the gate.
ANSWERABLE = ("lexical", "paraphrase", "identifier")
#: Kinds the assistant must decline; expected to fail the gate.
DECLINE = ("uncovered", "off_topic")

#: How deep to look when ranking. MRR is computed over this many documents.
DEPTH = 10

#: Tolerance when comparing a metric with the baseline. The default embedder is
#: deterministic, so any real change moves a metric by at least 1/len(queries).
_EPS = 1e-9


@dataclass(frozen=True)
class GoldenQuery:
    id: str
    kind: str
    query: str
    relevant: tuple

    @property
    def answerable(self) -> bool:
        return self.kind in ANSWERABLE


def load_golden(path: Optional[Path] = None) -> List[GoldenQuery]:
    data = json.loads(Path(path or DEFAULT_GOLDEN).read_text(encoding="utf-8"))
    out: List[GoldenQuery] = []
    seen: set = set()
    for q in data["queries"]:
        if q["id"] in seen:
            raise ValueError(f"duplicate golden query id: {q['id']}")
        seen.add(q["id"])
        if q["kind"] not in ANSWERABLE + DECLINE:
            raise ValueError(f"{q['id']}: unknown kind {q['kind']!r}")
        relevant = tuple(q.get("relevant", ()))
        if (q["kind"] in ANSWERABLE) != bool(relevant):
            raise ValueError(f"{q['id']}: answerable queries need 'relevant' "
                             f"documents and declined ones must have none")
        out.append(GoldenQuery(q["id"], q["kind"], q["query"], relevant))
    return out


@dataclass
class QueryResult:
    id: str
    kind: str
    #: 1-based rank of the first correct document, or None if not in the top DEPTH.
    rank: Optional[int]
    #: Distinct documents returned, best first (truncated to DEPTH).
    returned: List[str]
    coverage: float
    admitted: bool


@dataclass
class EvalReport:
    embedder: str
    min_coverage: float
    corpus_docs: int
    results: List[QueryResult] = field(default_factory=list)
    #: Labels pointing at documents that are not in the corpus at all — a stale
    #: label scores as a miss forever, so it is reported rather than hidden.
    unknown_labels: Dict[str, List[str]] = field(default_factory=dict)

    # ── metrics ──────────────────────────────────────────────────────────
    def _answerable(self, kind: Optional[str] = None) -> List[QueryResult]:
        return [r for r in self.results
                if r.kind in ANSWERABLE and (kind is None or r.kind == kind)]

    def _declined(self, kind: Optional[str] = None) -> List[QueryResult]:
        return [r for r in self.results
                if r.kind in DECLINE and (kind is None or r.kind == kind)]

    @staticmethod
    def _ranking(rs: Sequence[QueryResult]) -> Dict[str, float]:
        if not rs:
            return {}
        n = len(rs)
        return {
            "hit@1": sum(1 for r in rs if r.rank == 1) / n,
            "recall@5": sum(1 for r in rs if r.rank and r.rank <= 5) / n,
            "mrr@10": sum(1.0 / r.rank for r in rs if r.rank) / n,
        }

    def metrics(self) -> Dict[str, float]:
        ans, dec = self._answerable(), self._declined()
        m = dict(self._ranking(ans))
        if ans:
            m["gate_admit_answerable"] = sum(r.admitted for r in ans) / len(ans)
        if dec:
            m["gate_reject_decline"] = sum(not r.admitted for r in dec) / len(dec)
        return m

    def by_kind(self) -> Dict[str, Dict[str, float]]:
        out: Dict[str, Dict[str, float]] = {}
        for kind in ANSWERABLE:
            rs = self._answerable(kind)
            if rs:
                out[kind] = {**self._ranking(rs),
                             "gate_admit": sum(r.admitted for r in rs) / len(rs),
                             "n": len(rs)}
        for kind in DECLINE:
            rs = self._declined(kind)
            if rs:
                out[kind] = {"gate_reject": sum(not r.admitted for r in rs) / len(rs),
                             "n": len(rs)}
        return out

    def threshold_sweep(self) -> Dict[str, object]:
        """Where should the gate sit? Balanced accuracy over every candidate
        threshold, so :data:`MIN_COVERAGE` is chosen from evidence, not feel.

        Returns the best threshold, its balanced accuracy, and the band of
        thresholds that tie it (a wide band means the classes separate cleanly;
        a single point means the floor is fragile)."""
        ans = [r.coverage for r in self._answerable()]
        dec = [r.coverage for r in self._declined()]
        if not ans or not dec:
            return {}
        cuts = sorted({0.0, *ans, *dec, 1.0 + _EPS})

        def bal(t: float) -> float:
            tpr = sum(c >= t for c in ans) / len(ans)
            tnr = sum(c < t for c in dec) / len(dec)
            return (tpr + tnr) / 2

        scored = [(bal(t), t) for t in cuts]
        best = max(s for s, _ in scored)
        band = [t for s, t in scored if abs(s - best) < _EPS]
        return {
            "best_balanced_accuracy": best,
            "band_low": min(band),
            "band_high": max(band),
            "current": self.min_coverage,
            "current_balanced_accuracy": bal(self.min_coverage),
            "lowest_answerable": min(ans),
            "highest_decline": max(dec),
        }

    # ── rendering ────────────────────────────────────────────────────────
    def to_dict(self) -> Dict[str, object]:
        return {
            "embedder": self.embedder,
            "min_coverage": self.min_coverage,
            "corpus_docs": self.corpus_docs,
            "metrics": self.metrics(),
            "by_kind": self.by_kind(),
            "threshold_sweep": self.threshold_sweep(),
            "unknown_labels": self.unknown_labels,
            "queries": [asdict(r) for r in self.results],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def summary(self) -> str:
        lines = [
            f"Retrieval eval — {len(self.results)} queries, {self.corpus_docs} docs, "
            f"embedder {self.embedder}, gate {self.min_coverage:.2f}",
            "",
        ]
        for k, v in self.metrics().items():
            lines.append(f"  {k:<24} {v:6.1%}" if k != "mrr@10" else f"  {k:<24} {v:6.3f}")
        lines += ["", "  by kind:"]
        for kind, m in self.by_kind().items():
            parts = [f"{k} {v:.0%}" if k not in ("n", "mrr@10") else
                     (f"mrr {v:.2f}" if k == "mrr@10" else f"n={int(v)}")
                     for k, v in m.items()]
            lines.append(f"    {kind:<11} " + "  ".join(parts))
        sweep = self.threshold_sweep()
        if sweep:
            lines += [
                "",
                f"  gate: current {sweep['current']:.2f} → balanced acc "
                f"{sweep['current_balanced_accuracy']:.1%}; best "
                f"{sweep['best_balanced_accuracy']:.1%} for thresholds in "
                f"[{sweep['band_low']:.3f}, {sweep['band_high']:.3f}]",
                f"        lowest answerable coverage {sweep['lowest_answerable']:.3f}, "
                f"highest decline coverage {sweep['highest_decline']:.3f}",
            ]
        misses = [r for r in self.results if r.kind in ANSWERABLE and r.rank != 1]
        if misses:
            lines += ["", "  not ranked first:"]
            for r in misses:
                where = f"rank {r.rank}" if r.rank else f"not in top {DEPTH}"
                top = r.returned[0] if r.returned else "-"
                lines.append(f"    {r.id:<22} {where:<15} top={top}")
        wrong_gate = [r for r in self.results
                      if r.admitted != (r.kind in ANSWERABLE)]
        if wrong_gate:
            lines += ["", "  gate wrong:"]
            for r in wrong_gate:
                verdict = "admitted" if r.admitted else "rejected"
                lines.append(f"    {r.id:<22} {r.kind:<11} {verdict} at coverage {r.coverage:.3f}")
        if self.unknown_labels:
            lines += ["", "  STALE LABELS (document not in corpus):"]
            for qid, docs in self.unknown_labels.items():
                lines.append(f"    {qid}: {', '.join(docs)}")
        return "\n".join(lines)


def _distinct_docs(kb: KnowledgeBase, text: str) -> List[str]:
    """Distinct document ids for *text*, best first, through the same
    hybrid + MMR path the assistant uses. Asks for chunks generously because
    several chunks of one long document can crowd the top-k."""
    seen: List[str] = []
    for hit in kb.query(text, k=DEPTH * 3, pool=DEPTH * 4):
        if hit.doc_id and hit.doc_id not in seen:
            seen.append(hit.doc_id)
        if len(seen) >= DEPTH:
            break
    return seen


def evaluate(kb: KnowledgeBase, golden: Sequence[GoldenQuery], *,
             corpus_ids: Optional[Sequence[str]] = None,
             min_coverage: float = MIN_COVERAGE) -> EvalReport:
    """Run every golden query against *kb* and score it."""
    known = set(corpus_ids) if corpus_ids is not None else None
    report = EvalReport(embedder=kb.embedder.name, min_coverage=min_coverage,
                        corpus_docs=len(known) if known is not None else 0)
    for q in golden:
        if known is not None:
            stale = [d for d in q.relevant if d not in known]
            if stale:
                report.unknown_labels[q.id] = stale
        returned = _distinct_docs(kb, q.query)
        rank = next((i + 1 for i, d in enumerate(returned) if d in q.relevant), None)
        cov = kb.best_coverage(q.query)
        report.results.append(QueryResult(
            id=q.id, kind=q.kind, rank=rank, returned=returned,
            coverage=round(cov, 6), admitted=cov >= min_coverage))
    return report


#: Schema the pgvector backend is evaluated in — never the live ``dbm_kb``.
EVAL_PG_SCHEMA = "dbm_kb_eval"


def run_default(golden_path: Optional[Path] = None, *,
                prefer_minilm: bool = False,
                kb_dsn: Optional[str] = None) -> EvalReport:
    """Index the shipped corpus into a throwaway store and evaluate it. Never
    touches the user's ``~/.dbmigratepro`` index or a live pgvector schema.

    With *kb_dsn*, the pgvector backend is evaluated instead of SQLite, in
    schema :data:`EVAL_PG_SCHEMA` — same golden set, same baseline."""
    golden = load_golden(golden_path)
    docs = gather_default_corpus()
    embedder = get_embedder(prefer_minilm=prefer_minilm)
    if kb_dsn:
        from .kb_pg import PgVectorStore
        kb = KnowledgeBase(embedder=embedder,
                           store=PgVectorStore(kb_dsn, schema=EVAL_PG_SCHEMA))
        kb.index(docs, force=True)
        return evaluate(kb, golden, corpus_ids=[d.doc_id for d in docs])
    with tempfile.TemporaryDirectory(prefix="kb_eval_") as tmp:
        kb = KnowledgeBase(embedder=embedder, db_path=Path(tmp) / "kb.sqlite")
        kb.index(docs, force=True)
        return evaluate(kb, golden, corpus_ids=[d.doc_id for d in docs])


# ── baseline ─────────────────────────────────────────────────────────────────

@dataclass
class BaselineCheck:
    ok: bool
    regressions: List[str]
    improvements: List[str]
    report: EvalReport

    def summary(self) -> str:
        lines = [self.report.summary(), ""]
        if self.regressions:
            lines.append("REGRESSIONS vs baseline:")
            lines += [f"  - {r}" for r in self.regressions]
        if self.improvements:
            lines.append("Improvements vs baseline (run --update-baseline to accept):")
            lines += [f"  + {r}" for r in self.improvements]
        lines.append("RESULT: " + ("PASS" if self.ok else "FAIL"))
        return "\n".join(lines)


def baseline_path(embedder: str) -> Path:
    """One baseline per embedder: ``baseline.json`` for the hashing floor
    (the embedder every machine has), ``baseline.<name>.json`` otherwise —
    so a box with MiniLM installed and one without each compare against
    numbers they can actually reproduce."""
    if embedder.startswith("hashing"):
        return DEFAULT_BASELINE
    return DEFAULT_BASELINE.with_name(f"baseline.{embedder}.json")


def write_baseline(report: EvalReport, path: Optional[Path] = None) -> Path:
    path = Path(path or baseline_path(report.embedder))
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "embedder": report.embedder,
        "min_coverage": report.min_coverage,
        "metrics": report.metrics(),
        "queries": {r.id: {"rank": r.rank, "admitted": r.admitted}
                    for r in report.results},
    }
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def check_baseline(report: EvalReport, path: Optional[Path] = None) -> BaselineCheck:
    """Compare *report* with the recorded baseline.

    Fails when an aggregate metric drops, when a query that used to rank its
    answer first no longer does, or when a gate verdict flips the wrong way.
    A stale label fails too — it would otherwise read as a permanent miss.
    """
    base = json.loads(Path(path or baseline_path(report.embedder)).read_text(encoding="utf-8"))
    regressions: List[str] = []
    improvements: List[str] = []

    if base.get("embedder") != report.embedder:
        regressions.append(f"embedder changed: baseline {base.get('embedder')}, "
                           f"now {report.embedder} — re-baseline deliberately")

    now = report.metrics()
    for k, old in base.get("metrics", {}).items():
        new = now.get(k)
        if new is None:
            regressions.append(f"{k}: missing (baseline {old:.3f})")
        elif new < old - _EPS:
            regressions.append(f"{k}: {old:.3f} → {new:.3f}")
        elif new > old + _EPS:
            improvements.append(f"{k}: {old:.3f} → {new:.3f}")

    old_q = base.get("queries", {})
    for r in report.results:
        prev = old_q.get(r.id)
        if prev is None:
            continue
        if prev["rank"] == 1 and r.rank != 1:
            regressions.append(f"{r.id}: was ranked first, now "
                               f"{'rank ' + str(r.rank) if r.rank else 'missing'}")
        should_admit = r.kind in ANSWERABLE
        if prev["admitted"] == should_admit and r.admitted != should_admit:
            regressions.append(f"{r.id}: gate now {'admits' if r.admitted else 'rejects'} it")

    for qid, docs in report.unknown_labels.items():
        regressions.append(f"{qid}: stale label(s) {', '.join(docs)}")

    return BaselineCheck(ok=not regressions, regressions=regressions,
                         improvements=improvements, report=report)
