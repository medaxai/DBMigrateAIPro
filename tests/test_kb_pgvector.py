"""
Pluggable knowledge store: the pgvector backend and the server-side search
path in KnowledgeBase.

Three layers:

  * pure helpers (tsquery building, vector literals) — no database;
  * the server-side *path* in KnowledgeBase, driven by an in-memory store that
    behaves like pgvector (proposes candidates, hands vectors over on demand),
    checked for parity with the SQLite path on the shipped golden set;
  * the real PgVectorStore against a live server, skipped unless
    ``DBMIGRATE_KB_TEST_DSN`` points at PostgreSQL with pgvector available.
"""

from __future__ import annotations

import os
import uuid

import pytest

from ai.copilot import kb as kbmod
from ai.copilot.kb import (Document, KnowledgeBase, StoredRow, VectorStore, _tokenize,
                           cosine, default_store)
from ai.copilot.kb_pg import PgVectorStore, PgVectorUnavailable, tsquery_any, vector_literal


DOCS = [
    Document("quirk:dates", "quirk:dates", "Dates",
             "Oracle DATE includes a time component. Map Oracle DATE to "
             "PostgreSQL TIMESTAMP or hours minutes and seconds are dropped."),
    Document("quirk:sequences", "quirk:sequences", "Sequences",
             "Reconcile every sequence past the maximum key after the load, "
             "or the first insert after cutover collides on a duplicate key."),
    Document("doc:errors", "doc:errors", "Errors",
             "ORA-12899 value too large for column: widen the target VARCHAR "
             "or check the character set; byte versus char semantics differ."),
    Document("blog:autovacuum", "blog", "Autovacuum",
             "Autovacuum tuning: lower the scale factor on large tables so "
             "dead tuples are reclaimed before bloat builds up."),
]


# ── pure helpers ────────────────────────────────────────────────────────────

class TestTsquery:
    def test_ors_distinct_terms(self):
        assert tsquery_any(["ora", "12899", "ora"]) == "ora | 12899"

    @pytest.mark.parametrize("bad", ["a&b", "!x", "x:*", "a|b", "(x)", "'x'", "x y", ""])
    def test_drops_anything_that_could_carry_an_operator(self, bad):
        assert tsquery_any([bad]) is None

    def test_tokenizer_output_is_always_accepted(self):
        terms = _tokenize("ORA-01031: insufficient privileges on pg_hint_plan")
        assert tsquery_any(terms).split(" | ") == terms


class TestVectorLiteral:
    def test_round_trips_through_pgvector_text_form(self):
        import json
        v = [0.1, -2.5, 0.0, 1e-7]
        assert json.loads(vector_literal(v)) == v


class TestSchemaName:
    @pytest.mark.parametrize("bad", ['x"; drop table t; --', "Upper", "1abc", "a-b", ""])
    def test_rejected_before_any_connection(self, bad):
        with pytest.raises(ValueError):
            PgVectorStore("postgresql://unused", schema=bad,
                          connect=lambda _dsn: pytest.fail("must not connect"))


# ── a store that behaves like pgvector, in memory ───────────────────────────

class FakeServerStore(VectorStore):
    """SQLite persistence, but search the way PgVectorStore does: propose a
    candidate pool (top-``limit`` by cosine ∪ top-``limit`` literal matches)
    and hand vectors over only when asked."""

    server_side = True

    def __init__(self, db_path):
        super().__init__(db_path)
        self.vector_requests: list = []
        self._rows = None

    def replace_all(self, **kw):
        super().replace_all(**kw)
        self._rows = None

    def upsert_docs(self, **kw):
        super().upsert_docs(**kw)
        self._rows = None

    def _all(self):
        if self._rows is None:
            self._rows = super().load_rows(with_vectors=True)
        return self._rows

    def candidates(self, qvec, terms, *, limit, sources=None, scope=None):
        scope = scope or kbmod.GLOBAL_SCOPE
        rows = [r for r in self._all()
                if scope.admits(r.project, r.acl, r.db_version)
                and (sources is None or r.source.lower() in sources
                     or r.source.lower().split(":")[0] in sources)]
        near = sorted(rows, key=lambda r: cosine(qvec, r.vec), reverse=True)[:limit]
        # Like ts_rank_cd: more distinct query terms present ranks higher.
        want = set(terms)
        hits = [(len(want & set(_tokenize(r.text))), r) for r in rows]
        lit = [r for n, r in sorted(hits, key=lambda x: -x[0]) if n][:limit]
        return list(dict.fromkeys(r.row_id for r in near + lit))

    def vectors(self, row_ids):
        self.vector_requests.append(list(row_ids))
        want = set(row_ids)
        return {r.row_id: r.vec for r in self._all() if r.row_id in want}


@pytest.fixture()
def pair(tmp_path):
    local = KnowledgeBase(db_path=tmp_path / "local.sqlite")
    local.index(DOCS, force=True)
    server = KnowledgeBase(store=FakeServerStore(tmp_path / "server.sqlite"))
    server.index(DOCS, force=True)
    return local, server


class TestServerSidePath:
    def test_embeddings_stay_in_the_store_until_needed(self, pair):
        _local, server = pair
        assert all(v is None for v in server._vecs)
        server.query("Oracle DATE time component", k=2)
        assert server.store.vector_requests, "candidates' vectors are fetched on demand"

    @pytest.mark.parametrize("q", [
        "Oracle DATE time component",
        "duplicate key after cutover",
        "ORA-12899",
        "autovacuum scale factor",
    ])
    def test_same_answers_as_the_in_memory_path(self, pair, q):
        local, server = pair
        assert ([(h.doc_id, round(h.coverage, 6)) for h in local.query(q, k=3)]
                == [(h.doc_id, round(h.coverage, 6)) for h in server.query(q, k=3)])

    def test_source_filter_applies(self, pair):
        _local, server = pair
        hits = server.query("Oracle DATE autovacuum", k=4, sources=["blog"])
        assert hits and {h.doc_id for h in hits} == {"blog:autovacuum"}

    def test_coverage_gate_still_sees_the_whole_corpus(self, pair):
        _local, server = pair
        assert server.best_coverage("ORA-12899 value too large") >= kbmod.MIN_COVERAGE
        assert server.best_coverage("what is the capital of France") < kbmod.MIN_COVERAGE

    def test_parity_on_the_shipped_golden_set(self, tmp_path):
        """The real corpus and all 57 questions: the server-side path must score
        exactly what the in-memory path scores, or kb-eval could not compare
        backends against one baseline."""
        from ai.copilot.kb import gather_default_corpus
        from ai.copilot.kb_eval import evaluate, load_golden

        docs, golden = gather_default_corpus(), load_golden()
        ids = [d.doc_id for d in docs]
        local = KnowledgeBase(db_path=tmp_path / "a.sqlite")
        local.index(docs, force=True)
        server = KnowledgeBase(store=FakeServerStore(tmp_path / "b.sqlite"))
        server.index(docs, force=True)
        a = evaluate(local, golden, corpus_ids=ids)
        b = evaluate(server, golden, corpus_ids=ids)
        assert b.metrics() == a.metrics()
        assert [(r.id, r.rank) for r in b.results] == [(r.id, r.rank) for r in a.results]


# ── store selection ─────────────────────────────────────────────────────────

class TestDefaultStore:
    def test_sqlite_without_a_dsn(self, monkeypatch, tmp_path):
        monkeypatch.delenv(kbmod.KB_DSN_ENV, raising=False)
        assert isinstance(default_store(tmp_path / "kb.sqlite"), VectorStore)

    def test_an_unusable_pg_store_degrades_to_sqlite(self, monkeypatch, tmp_path):
        monkeypatch.setenv(kbmod.KB_DSN_ENV, "postgresql://nowhere/kb")

        def boom(*_a, **_k):
            raise PgVectorUnavailable("not installed")
        monkeypatch.setattr("ai.copilot.kb_pg.PgVectorStore", boom)
        assert isinstance(default_store(tmp_path / "kb.sqlite"), VectorStore)


# ── every adapter gates its evidence ────────────────────────────────────────

class TestLiveAdapterGate:
    def test_off_topic_question_gets_no_context(self, tmp_path):
        """LiveEngineAdapter.query_kb — the desktop app's path — used to return
        any best-effort hit as <context>, skipping the coverage gate."""
        from ai.copilot.live_adapter import LiveEngineAdapter

        kb = KnowledgeBase(db_path=tmp_path / "kb.sqlite")
        kb.index(DOCS, force=True)
        adapter = LiveEngineAdapter.__new__(LiveEngineAdapter)
        adapter._kb = kb
        out = adapter.query_kb("what is the capital of France")
        assert "<context>" not in out and "silent" in out
        assert "<context>" in adapter.query_kb("Oracle DATE time component TIMESTAMP")


# ── the real thing ──────────────────────────────────────────────────────────

LIVE_DSN = os.environ.get("DBMIGRATE_KB_TEST_DSN", "")


@pytest.fixture()
def live_store():
    if not LIVE_DSN:
        pytest.skip("DBMIGRATE_KB_TEST_DSN not set")
    schema = f"kb_test_{uuid.uuid4().hex[:8]}"
    try:
        store = PgVectorStore(LIVE_DSN, schema=schema)
    except PgVectorUnavailable as exc:
        pytest.skip(f"pgvector unavailable: {exc}")
    yield store
    import psycopg
    with psycopg.connect(LIVE_DSN) as cx:
        cx.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


class TestLivePgVector:
    def test_index_search_and_warm_restart(self, live_store, tmp_path):
        kb = KnowledgeBase(store=live_store)
        assert kb.index(DOCS, force=True) == len(DOCS)
        assert kb.query("Oracle DATE time component", k=1)[0].doc_id == "quirk:dates"

        warm = KnowledgeBase(store=live_store)
        warm.index(DOCS)                             # fingerprint hit
        assert warm.query("autovacuum scale factor", k=1)[0].doc_id == "blog:autovacuum"

    def test_error_code_matches_literally(self, live_store):
        kb = KnowledgeBase(store=live_store)
        kb.index(DOCS, force=True)
        ids = live_store.candidates([0.0] * kb.embedder.dim, _tokenize("ORA-12899"), limit=1)
        texts = {r.row_id: r.text for r in live_store.load_rows(with_vectors=False)}
        assert any("ORA-12899" in texts[i] for i in ids)

    def test_matches_the_in_memory_path(self, live_store, tmp_path):
        kb = KnowledgeBase(store=live_store)
        kb.index(DOCS, force=True)
        local = KnowledgeBase(db_path=tmp_path / "kb.sqlite")
        local.index(DOCS, force=True)
        for q in ("Oracle DATE time", "duplicate key cutover", "ORA-12899"):
            assert [h.doc_id for h in kb.query(q, k=3)] == [h.doc_id for h in local.query(q, k=3)]

    def test_changed_document_replaces_its_chunks_in_place(self, live_store):
        kb = KnowledgeBase(store=live_store)
        kb.index(DOCS)
        before = {r.doc_id: r.row_id for r in live_store.load_rows(with_vectors=False)}
        edited = [d if d.doc_id != "quirk:dates" else
                  Document(d.doc_id, d.source, d.title, d.text + " Use TIMESTAMP(0).")
                  for d in DOCS]
        KnowledgeBase(store=live_store).index(edited)
        after = {r.doc_id: r.row_id for r in live_store.load_rows(with_vectors=False)}
        assert set(after) == set(before)
        assert after["quirk:dates"] != before["quirk:dates"]          # re-written
        assert all(after[d] == before[d] for d in before if d != "quirk:dates")  # untouched

    def test_scope_is_applied_in_sql(self, live_store):
        from ai.copilot.kb import Scope
        docs = [*DOCS, Document("p:a", "project", "A", "ORA-12899 on ALPHA_ORDERS.NOTE",
                                project="alpha")]
        kb = KnowledgeBase(store=live_store)
        kb.index(docs)
        assert "p:a" not in {h.doc_id for h in kb.query("ORA-12899 ALPHA_ORDERS", k=5)}
        assert "p:a" in {h.doc_id for h in kb.query("ORA-12899 ALPHA_ORDERS", k=5,
                                                    scope=Scope(project="alpha"))}

    def test_non_ascii_text_round_trips(self, live_store):
        """The shipped corpus has arrows, dashes and quotes; the ASCII-only
        fixture above never exercised them."""
        text = "Oracle → PostgreSQL — “NUMBER” maps to numeric; café ✓"
        kb = KnowledgeBase(store=live_store)
        kb.index([*DOCS, Document("blog:unicode", "blog", "Unicode → test", text)], force=True)
        stored = {r.doc_id: r.text for r in live_store.load_rows(with_vectors=False)}
        assert stored["blog:unicode"] == text


class _EncodingOnlyConn:
    """Answers SHOW server_encoding; records every other statement."""
    def __init__(self, encoding):
        self.encoding, self.statements = encoding, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, *_a):
        self.statements.append(sql)
        enc = self.encoding

        class _R:
            def fetchone(self):
                return (enc,)
        return _R()


@pytest.mark.parametrize("encoding", ["WIN1252", "SQL_ASCII", "LATIN1"])
def test_non_utf8_database_is_refused_before_anything_is_created(encoding):
    conn = _EncodingOnlyConn(encoding)
    with pytest.raises(PgVectorUnavailable, match="must be UTF8"):
        PgVectorStore("postgresql://x/kb", connect=lambda _dsn: conn)
    assert conn.statements == ["SHOW server_encoding"]


def test_unavailable_extension_is_reported_clearly():
    """Against a server without pgvector binaries, the store refuses with an
    actionable message instead of a SQL error later. The DSN must point at a
    different server from DBMIGRATE_KB_TEST_DSN — on a server that has the
    binaries, the store enables the extension, which is the intended path."""
    dsn = os.environ.get("DBMIGRATE_KB_NOVECTOR_DSN", "")
    if not dsn:
        pytest.skip("DBMIGRATE_KB_NOVECTOR_DSN not set")
    with pytest.raises(PgVectorUnavailable, match="not installed"):
        PgVectorStore(dsn, schema="kb_should_not_exist")


def test_stored_row_shape_is_shared():
    assert StoredRow._fields == ("row_id", "doc_id", "source", "title", "text", "vec",
                                 "project", "db_version", "acl")
