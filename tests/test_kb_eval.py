"""
Retrieval evaluation harness (ai/copilot/kb_eval.py) and the doc identity it
depends on.

The harness is only as trustworthy as two things underneath it: every result
must say which document it came from — and keep saying so after a warm
restart from the SQLite store — and blog documents must keep the same id when
a new post is published. Both are tested here, on a small deterministic
corpus, alongside the metrics and the baseline gate.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from ai.copilot.kb import Document, KnowledgeBase
from ai.copilot.kb_eval import (
    DEFAULT_GOLDEN, EvalReport, GoldenQuery, QueryResult, check_baseline,
    evaluate, load_golden, write_baseline,
)
from ai.training.corpus_sources import blog_posts


DOCS = [
    Document("quirk:dates", "quirk:dates", "Dates",
             "Oracle DATE includes a time component. Map Oracle DATE to "
             "PostgreSQL TIMESTAMP or hours minutes and seconds are dropped."),
    Document("quirk:sequences", "quirk:sequences", "Sequences",
             "Reconcile every sequence past the maximum key after the load, "
             "or the first insert after cutover collides on a duplicate key."),
    Document("blog:autovacuum", "blog", "Autovacuum",
             "Autovacuum tuning: lower the scale factor on large tables so "
             "dead tuples are reclaimed before bloat builds up."),
]

GOLDEN = [
    GoldenQuery("dates", "lexical", "Oracle DATE time component TIMESTAMP", ("quirk:dates",)),
    GoldenQuery("seq", "lexical", "duplicate key after cutover sequence", ("quirk:sequences",)),
    GoldenQuery("vac", "identifier", "autovacuum scale factor", ("blog:autovacuum",)),
    GoldenQuery("off", "off_topic", "what is the capital of France", ()),
]


@pytest.fixture()
def kb(tmp_path):
    k = KnowledgeBase(db_path=tmp_path / "kb.sqlite")
    k.index(DOCS, force=True)
    return k


# ── document identity ───────────────────────────────────────────────────────

class TestResultsKnowTheirDocument:
    def test_query_results_carry_doc_id(self, kb):
        hits = kb.query("Oracle DATE time component", k=1)
        assert hits[0].doc_id == "quirk:dates"

    def test_doc_id_survives_a_warm_restart(self, tmp_path, kb):
        """A second process loads from SQLite instead of re-chunking; the
        document identity has to come back with it."""
        warm = KnowledgeBase(db_path=tmp_path / "kb.sqlite")
        warm.index(DOCS)                      # fingerprint hit → load from store
        hits = warm.query("autovacuum scale factor", k=1)
        assert hits[0].doc_id == "blog:autovacuum"

    def test_the_store_releases_its_file(self, tmp_path, kb):
        """Every store call used to leave its connection open; on Windows the
        index file then cannot be deleted, so a throwaway eval index failed
        to clean up."""
        kb.store.count()
        kb.store.get_meta("embedder")
        (tmp_path / "kb.sqlite").unlink()

    def test_a_pre_doc_id_store_is_migrated_and_rebuilt(self, tmp_path):
        """An index written by an older build has no doc_id column. It must not
        be served as a cache hit with every doc_id blank."""
        path = tmp_path / "old.sqlite"
        cx = sqlite3.connect(path)
        with cx:
            cx.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            cx.execute("CREATE TABLE chunks (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                       " source TEXT, title TEXT, text TEXT, vec TEXT)")
            cx.execute("INSERT INTO chunks (source, title, text, vec) VALUES"
                       " ('blog', 't', 'stale text', '[0.0]')")
            cx.execute("INSERT INTO meta VALUES ('fingerprint', 'whatever')")
        cx.close()
        k = KnowledgeBase(db_path=path)
        k.index(DOCS)
        assert {h.doc_id for h in k.query("Oracle DATE", k=3)} >= {"quirk:dates"}
        assert all(h.text != "stale text" for h in k.query("stale text", k=3))


class TestBlogIdsAreStable:
    POSTS = """
export const posts = [
  { slug: 'newest-post', title: 'Newest', excerpt: 'Fresh.' },
  { slug: "older-post", title: "Older", excerpt: "Was here first." },
]
"""

    def test_slug_is_the_identity(self, tmp_path):
        p = tmp_path / "posts.ts"
        p.write_text(self.POSTS, encoding="utf-8")
        assert [b.slug for b in blog_posts(p)] == ["newest-post", "older-post"]

    def test_publishing_a_post_does_not_renumber_the_others(self, tmp_path):
        p = tmp_path / "posts.ts"
        p.write_text(self.POSTS, encoding="utf-8")
        before = {b.title: b.slug for b in blog_posts(p)}
        p.write_text(self.POSTS.replace(
            "[\n", "[\n  { slug: 'brand-new', title: 'Brand New', excerpt: 'Hi.' },\n", 1),
            encoding="utf-8")
        after = {b.title: b.slug for b in blog_posts(p)}
        assert {t: after[t] for t in before} == before


# ── metrics ─────────────────────────────────────────────────────────────────

def _report(*results: QueryResult, min_coverage: float = 0.35) -> EvalReport:
    return EvalReport(embedder="test", min_coverage=min_coverage,
                      corpus_docs=3, results=list(results))


def _r(qid, kind, rank, cov, admitted=None, min_coverage=0.35):
    return QueryResult(qid, kind, rank, [], cov,
                       cov >= min_coverage if admitted is None else admitted)


class TestMetrics:
    def test_ranking_metrics_count_answerable_queries_only(self):
        rep = _report(_r("a", "lexical", 1, 0.9), _r("b", "lexical", 2, 0.9),
                      _r("c", "paraphrase", None, 0.2), _r("x", "off_topic", None, 0.1))
        m = rep.metrics()
        assert m["hit@1"] == pytest.approx(1 / 3)
        assert m["recall@5"] == pytest.approx(2 / 3)
        assert m["mrr@10"] == pytest.approx((1 + 0.5) / 3)
        assert m["gate_admit_answerable"] == pytest.approx(2 / 3)
        assert m["gate_reject_decline"] == 1.0

    def test_breakdown_exposes_a_weak_kind_the_average_hides(self):
        rep = _report(*[_r(f"l{i}", "lexical", 1, 0.9) for i in range(9)],
                      _r("p", "paraphrase", None, 0.2))
        assert rep.metrics()["hit@1"] == pytest.approx(0.9)
        assert rep.by_kind()["paraphrase"]["hit@1"] == 0.0

    def test_threshold_sweep_finds_the_separating_band(self):
        rep = _report(_r("a", "lexical", 1, 0.6), _r("b", "lexical", 1, 0.5),
                      _r("x", "off_topic", None, 0.2), _r("y", "uncovered", None, 0.3))
        s = rep.threshold_sweep()
        assert s["best_balanced_accuracy"] == 1.0
        assert 0.3 < s["band_low"] <= s["band_high"] <= 0.5

    def test_sweep_reports_overlap_when_classes_do_not_separate(self):
        rep = _report(_r("a", "lexical", 1, 0.2), _r("x", "off_topic", None, 0.5))
        s = rep.threshold_sweep()
        assert s["lowest_answerable"] < s["highest_decline"]
        assert s["best_balanced_accuracy"] < 1.0 or s["band_low"] > 0.5


# ── end to end on the small corpus ──────────────────────────────────────────

class TestEvaluate:
    def test_scores_a_real_knowledge_base(self, kb):
        rep = evaluate(kb, GOLDEN, corpus_ids=[d.doc_id for d in DOCS])
        assert rep.metrics()["hit@1"] == 1.0
        off = next(r for r in rep.results if r.id == "off")
        assert off.rank is None and not off.admitted

    def test_a_label_for_a_missing_document_is_reported_not_scored_silently(self, kb):
        golden = [GoldenQuery("gone", "lexical", "Oracle DATE", ("blog:deleted-post",))]
        rep = evaluate(kb, golden, corpus_ids=[d.doc_id for d in DOCS])
        assert rep.unknown_labels == {"gone": ["blog:deleted-post"]}
        assert "STALE LABELS" in rep.summary()


# ── baseline gate ───────────────────────────────────────────────────────────

class TestBaseline:
    def test_unchanged_run_passes(self, kb, tmp_path):
        rep = evaluate(kb, GOLDEN, corpus_ids=[d.doc_id for d in DOCS])
        path = write_baseline(rep, tmp_path / "b.json")
        assert check_baseline(rep, path).ok

    def test_a_query_dropping_from_first_fails(self, tmp_path):
        good = _report(_r("a", "lexical", 1, 0.9), _r("b", "lexical", 1, 0.9))
        path = write_baseline(good, tmp_path / "b.json")
        worse = _report(_r("a", "lexical", 3, 0.9), _r("b", "lexical", 1, 0.9))
        check = check_baseline(worse, path)
        assert not check.ok
        assert any("a: was ranked first" in r for r in check.regressions)
        assert any(r.startswith("hit@1") for r in check.regressions)

    def test_gate_admitting_an_off_topic_query_fails(self, tmp_path):
        path = write_baseline(_report(_r("x", "off_topic", None, 0.1)), tmp_path / "b.json")
        check = check_baseline(_report(_r("x", "off_topic", None, 0.5)), path)
        assert not check.ok
        assert any("gate now admits" in r for r in check.regressions)

    def test_improvement_passes_and_is_reported(self, tmp_path):
        path = write_baseline(_report(_r("a", "lexical", 2, 0.9)), tmp_path / "b.json")
        check = check_baseline(_report(_r("a", "lexical", 1, 0.9)), path)
        assert check.ok and check.improvements

    def test_embedder_change_demands_a_deliberate_rebaseline(self, tmp_path):
        rep = _report(_r("a", "lexical", 1, 0.9))
        path = write_baseline(rep, tmp_path / "b.json")
        data = json.loads(path.read_text())
        data["embedder"] = "something-else"
        path.write_text(json.dumps(data))
        assert not check_baseline(rep, path).ok


# ── the shipped golden set ──────────────────────────────────────────────────

class TestShippedGoldenSet:
    def test_it_loads_and_is_well_formed(self):
        golden = load_golden(DEFAULT_GOLDEN)
        kinds = {q.kind for q in golden}
        assert {"lexical", "paraphrase", "identifier", "uncovered", "off_topic"} <= kinds
        assert len(golden) >= 50

    def test_validation_rejects_an_answerable_query_without_labels(self, tmp_path):
        p = tmp_path / "g.json"
        p.write_text(json.dumps({"queries": [
            {"id": "q", "kind": "lexical", "query": "x", "relevant": []}]}))
        with pytest.raises(ValueError):
            load_golden(p)
