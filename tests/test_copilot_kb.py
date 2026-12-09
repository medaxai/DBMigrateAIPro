"""
Tests for ai/copilot/kb.py — the Copilot knowledge base / RAG (design §8).

Covers chunking, the deterministic hashing embedder, indexing + persistence,
the cache-hit fingerprint skip, retrieval ranking, MMR diversification, the
default corpus, context formatting, and the query_kb tool wiring.

Everything runs offline with the hashing embedder (no model download), so these
tests assert the always-available floor — exactly what ships when
sentence-transformers isn't installed.
"""

from __future__ import annotations

from ai.copilot.kb import (
    Document,
    HashingEmbedder,
    KnowledgeBase,
    Retrieved,
    VectorStore,
    chunk_document,
    cosine,
    gather_default_corpus,
    get_embedder,
)
from ai.copilot.tools import TOOL_SCHEMAS, ToolRouter
from ai.providers.base import ToolCall


def _doc(doc_id: str, text: str, title: str = "T") -> Document:
    return Document(doc_id=doc_id, source=doc_id, title=title, text=text)


# ── Chunking ──────────────────────────────────────────────────────────────────

class TestChunking:
    def test_empty_doc_yields_no_chunks(self):
        assert chunk_document(_doc("d", "   \n\n  ")) == []

    def test_short_doc_is_one_chunk(self):
        chunks = chunk_document(_doc("d", "A single short paragraph."))
        assert len(chunks) == 1
        assert chunks[0].text == "A single short paragraph."
        assert chunks[0].chunk_id == "d#0"

    def test_long_doc_splits_on_paragraphs(self):
        paras = "\n\n".join(f"Paragraph number {i} " + "x" * 200 for i in range(6))
        chunks = chunk_document(_doc("d", paras), target_chars=300, overlap_chars=40)
        assert len(chunks) > 1
        # every chunk carries provenance
        assert all(c.source == "d" and c.title == "T" for c in chunks)

    def test_chunks_have_sequential_ids(self):
        paras = "\n\n".join("y" * 200 for _ in range(4))
        chunks = chunk_document(_doc("d", paras), target_chars=250)
        assert [c.chunk_id for c in chunks] == [f"d#{i}" for i in range(len(chunks))]


# ── Hashing embedder ──────────────────────────────────────────────────────────

class TestHashingEmbedder:
    def test_deterministic_across_instances(self):
        a = HashingEmbedder(dim=128).embed(["oracle number to postgres numeric"])[0]
        b = HashingEmbedder(dim=128).embed(["oracle number to postgres numeric"])[0]
        assert a == b  # MD5-based: identical across instances/processes

    def test_vectors_are_l2_normalised(self):
        v = HashingEmbedder().embed(["sequences resync setval after load"])[0]
        norm = sum(x * x for x in v) ** 0.5
        assert abs(norm - 1.0) < 1e-9

    def test_dim_is_respected(self):
        emb = HashingEmbedder(dim=64)
        assert emb.dim == 64
        assert len(emb.embed(["anything"])[0]) == 64

    def test_similar_text_more_similar_than_unrelated(self):
        emb = HashingEmbedder()
        q = emb.embed(["how do I convert an oracle package to postgres"])[0]
        near = emb.embed(["converting oracle packages into a postgres schema"])[0]
        far = emb.embed(["the weather today is sunny and warm"])[0]
        assert cosine(q, near) > cosine(q, far)

    def test_get_embedder_honours_the_hashing_override(self):
        # conftest pins DBMIGRATE_KB_EMBEDDER=hashing for the suite.
        assert isinstance(get_embedder(), HashingEmbedder)

    def test_auto_selection_never_downloads(self, monkeypatch):
        from ai.copilot import kb as kbmod
        calls = []

        class Spy:
            def __init__(self, *, allow_download=False):
                calls.append(allow_download)
                raise ImportError("not cached")

        monkeypatch.delenv(kbmod.KB_EMBEDDER_ENV, raising=False)
        monkeypatch.setattr(kbmod, "MiniLMEmbedder", Spy)
        assert isinstance(get_embedder(), HashingEmbedder)     # falls back
        assert calls == [False]                                # local files only
        get_embedder(prefer_minilm=True)
        assert calls == [False, True]                          # explicit opt-in may fetch
        assert isinstance(get_embedder(prefer_minilm=False), HashingEmbedder)
        assert calls == [False, True]                          # False never tries

    def test_auto_selection_uses_a_cached_model(self, monkeypatch):
        from ai.copilot import kb as kbmod

        class Cached:
            name, dim = "fake-st", 3

            def __init__(self, *, allow_download=False):
                pass

        monkeypatch.delenv(kbmod.KB_EMBEDDER_ENV, raising=False)
        monkeypatch.setattr(kbmod, "MiniLMEmbedder", Cached)
        assert isinstance(get_embedder(), Cached)

    def test_each_embedder_has_its_own_baseline(self):
        from ai.copilot.kb_eval import DEFAULT_BASELINE, baseline_path
        assert baseline_path("hashing-v1-512") == DEFAULT_BASELINE
        assert baseline_path("all-MiniLM-L6-v2").name == "baseline.all-MiniLM-L6-v2.json"


# ── Indexing + persistence + cache hit ────────────────────────────────────────

class TestIndexing:
    def _kb(self, tmp_path):
        return KnowledgeBase(embedder=HashingEmbedder(), db_path=tmp_path / "kb.sqlite")

    def test_index_persists_chunks(self, tmp_path):
        kb = self._kb(tmp_path)
        n = kb.index([_doc("a", "Oracle NVL maps to COALESCE in PostgreSQL.")])
        assert n == 1
        assert kb.store.count() == 1

    def test_index_is_cache_hit_when_unchanged(self, tmp_path):
        docs = [_doc("a", "Sequences must be resynced with setval after a load.")]
        path = tmp_path / "kb.sqlite"
        first = KnowledgeBase(embedder=HashingEmbedder(), db_path=path)
        first.index(docs)
        # A fresh KB over the same store + same corpus should detect the cache.
        store = VectorStore(path)
        assert set(store.doc_records()) == {"a"}  # per-document hash was written
        second = KnowledgeBase(embedder=HashingEmbedder(), db_path=path)
        # Re-indexing the identical corpus loads from store rather than rebuilding.
        second.index(docs)
        assert second.store.count() == 1

    def test_changed_corpus_reindexes(self, tmp_path):
        path = tmp_path / "kb.sqlite"
        kb = KnowledgeBase(embedder=HashingEmbedder(), db_path=path)
        kb.index([_doc("a", "first body text")])
        kb2 = KnowledgeBase(embedder=HashingEmbedder(), db_path=path)
        kb2.index([_doc("a", "different body"), _doc("b", "second doc body")])
        assert kb2.store.count() == 2

    def test_persisted_index_is_queryable_in_new_instance(self, tmp_path):
        path = tmp_path / "kb.sqlite"
        KnowledgeBase(embedder=HashingEmbedder(), db_path=path).index(
            [_doc("seq", "Resync every sequence with setval after the data load "
                          "to avoid duplicate key violations at cutover.")]
        )
        # New instance, no explicit index() call → loads from the store lazily.
        fresh = KnowledgeBase(embedder=HashingEmbedder(), db_path=path)
        hits = fresh.query("duplicate key sequence resync")
        assert hits and "setval" in hits[0].text


# ── Retrieval ─────────────────────────────────────────────────────────────────

class TestRetrieval:
    def _build(self, tmp_path):
        kb = KnowledgeBase(embedder=HashingEmbedder(), db_path=tmp_path / "kb.sqlite")
        kb.index([
            _doc("types", "Oracle NUMBER maps to NUMERIC; keep keys as INTEGER or BIGINT.", "Types"),
            _doc("plsql", "NVL becomes COALESCE and DECODE becomes CASE WHEN in PL/pgSQL.", "PLSQL"),
            _doc("cdc", "Near-zero-downtime cutover uses LogMiner change data capture.", "CDC"),
            _doc("seq", "Resync sequences with setval after load.", "Sequences"),
        ])
        return kb

    def test_query_returns_relevant_chunk_first(self, tmp_path):
        kb = self._build(tmp_path)
        hits = kb.query("how do I convert NVL and DECODE", k=2)
        assert hits
        assert hits[0].source == "plsql"

    def test_query_respects_k(self, tmp_path):
        kb = self._build(tmp_path)
        assert len(kb.query("oracle postgres migration", k=2)) <= 2

    def test_query_on_empty_kb_returns_empty(self, tmp_path):
        kb = KnowledgeBase(embedder=HashingEmbedder(), db_path=tmp_path / "kb.sqlite")
        kb.index([])
        assert kb.query("anything") == []

    def test_results_are_retrieved_dataclasses(self, tmp_path):
        kb = self._build(tmp_path)
        hits = kb.query("cutover", k=1)
        assert hits and isinstance(hits[0], Retrieved)
        assert 0.0 <= hits[0].score <= 1.0001

    def test_mmr_diversifies_near_duplicates(self, tmp_path):
        # Three near-identical docs + one distinct. With heavy diversification,
        # the distinct doc should surface in the top-2 rather than three clones.
        kb = KnowledgeBase(embedder=HashingEmbedder(), db_path=tmp_path / "kb.sqlite")
        kb.index([
            _doc("a", "Resync sequences with setval after load to avoid duplicate keys."),
            _doc("b", "Resync sequences with setval after load to avoid duplicate keys."),
            _doc("c", "Resync sequences with setval after load to avoid duplicate keys."),
            _doc("d", "Oracle DATE carries a time component; map it to TIMESTAMP."),
        ])
        sources = {h.source for h in kb.query("sequences setval date timestamp",
                                              k=2, mmr_lambda=0.2)}
        assert "d" in sources


# ── Context formatting ────────────────────────────────────────────────────────

class TestFormatContext:
    def test_empty_returns_empty_string(self):
        assert KnowledgeBase.format_context([]) == ""

    def test_wraps_in_context_tags(self):
        out = KnowledgeBase.format_context(
            [Retrieved(source="s", title="Sequences", text="resync with setval", score=0.9)]
        )
        assert out.startswith("<context>") and out.endswith("</context>")
        assert "[Sequences]" in out and "setval" in out

    def test_respects_char_budget(self):
        many = [Retrieved(source="s", title=f"T{i}", text="x" * 500, score=0.5) for i in range(20)]
        out = KnowledgeBase.format_context(many, max_chars=1000)
        # Should stop well before dumping all 20 * 500 chars.
        assert len(out) < 2000


# ── Default corpus ────────────────────────────────────────────────────────────

class TestDefaultCorpus:
    def test_gathers_quirk_documents(self):
        docs = gather_default_corpus()
        assert docs
        sources = {d.source for d in docs}
        # The quirk registry must be present; greeting/capabilities excluded.
        assert any(s.startswith("quirk:") for s in sources)
        assert "quirk:greeting" not in sources

    def test_corpus_is_indexable_and_queryable(self, tmp_path):
        kb = KnowledgeBase(embedder=HashingEmbedder(), db_path=tmp_path / "kb.sqlite")
        n = kb.index(gather_default_corpus())
        assert n > 0
        hits = kb.query("how do I map an oracle NUMBER type")
        assert hits  # retrieves something relevant from the real corpus


# ── query_kb tool wiring ──────────────────────────────────────────────────────

class TestQueryKbTool:
    def test_query_kb_is_registered_read_only(self):
        names = {t.name for t in TOOL_SCHEMAS}
        assert "query_kb" in names
        schema = next(t for t in TOOL_SCHEMAS if t.name == "query_kb")
        assert schema.requires_approval is False
        assert "query" in schema.input_schema["required"]

    def test_query_kb_dispatch_returns_context(self):
        # Fake adapter so we don't build/write the real KB during this unit test.
        class FakeKbAdapter:
            def query_kb(self, query: str) -> str:
                return f"<context>\n[Sequences]\nresync setval for {query}\n</context>"

        r = ToolRouter(adapter=FakeKbAdapter())
        res = r.dispatch(ToolCall("c", "query_kb", {"query": "sequences"}))
        assert res.success is True
        assert "<context>" in res.content and "setval" in res.content

    def test_query_kb_missing_query_arg_is_rejected(self):
        r = ToolRouter()
        res = r.dispatch(ToolCall("c", "query_kb", {}))
        assert res.success is False and "query" in (res.error or "")

    def test_demo_adapter_query_kb_uses_real_default_kb(self, tmp_path, monkeypatch):
        # Point the default KB store at tmp so the test doesn't touch ~/.dbmigratepro.
        import ai.copilot.kb as kbmod
        monkeypatch.setattr(kbmod, "default_kb_dir", lambda: tmp_path)
        from ai.copilot.tools import DemoEngineAdapter

        out = DemoEngineAdapter().query_kb("convert NVL and DECODE to postgres")
        assert out.startswith("<context>")
