"""
Phase-2 RAG upgrades to the Copilot knowledge base:
  - hybrid retrieval (vector cosine fused with BM25 lexical)
  - metadata filtering (restrict retrieval by source / namespace)

These run on the deterministic HashingEmbedder floor — no model download.
"""
from ai.copilot.kb import Document, KnowledgeBase, Retrieved


def _kb(tmp_path):
    kb = KnowledgeBase(db_path=tmp_path / "kb.sqlite")
    kb.index([
        Document("a", "quirk:sequences", "Sequences",
                 "Resync sequences with setval after the data load to avoid a "
                 "duplicate key violation at cutover."),
        Document("b", "quirk:dates", "Dates",
                 "Oracle DATE carries a time component; map it to PostgreSQL "
                 "TIMESTAMP, never DATE."),
        Document("c", "doc:guide", "Guide",
                 "The flash engine partitions each table and loads chunks in "
                 "parallel through COPY FROM STDIN."),
    ])
    return kb


def test_metadata_filter_restricts_to_namespace(tmp_path):
    kb = _kb(tmp_path)
    # "oracle postgresql" matches the dates quirk; the doc:guide chunk is excluded.
    hits = kb.query("oracle postgresql", k=5, sources={"quirk"})
    assert hits
    assert all(h.source.startswith("quirk:") for h in hits)


def test_metadata_filter_single_source(tmp_path):
    kb = _kb(tmp_path)
    hits = kb.query("parallel copy engine", k=5, sources={"doc"})
    assert hits and all(h.source == "doc:guide" for h in hits)


def test_metadata_filter_no_match_returns_empty(tmp_path):
    kb = _kb(tmp_path)
    assert kb.query("anything", sources={"nonexistent"}) == []


def test_lexical_exact_term_wins_in_lexical_mode(tmp_path):
    # "setval" appears only in the sequences doc; pure-lexical must surface it.
    kb = _kb(tmp_path)
    hits = kb.query("setval", k=1, alpha=0.0)
    assert hits and hits[0].source == "quirk:sequences"


def test_hybrid_default_returns_scored_results(tmp_path):
    kb = _kb(tmp_path)
    hits = kb.query("duplicate key sequence resync", k=2)
    assert hits and isinstance(hits[0], Retrieved)
    assert hits[0].source == "quirk:sequences"
    assert all(0.0 <= h.score <= 1.0001 for h in hits)


def test_vector_only_mode_still_works(tmp_path):
    # alpha=1.0 skips the lexical pass entirely (back-compat path).
    kb = _kb(tmp_path)
    hits = kb.query("oracle date timestamp mapping", k=1, alpha=1.0)
    assert hits and hits[0].source == "quirk:dates"
