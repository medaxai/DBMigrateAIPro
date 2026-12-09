"""Spec §1 ingestion: structure-aware chunking, per-chunk tags, per-document
reindex, and scope filtering applied before ranking."""

from __future__ import annotations

import pytest

from ai.copilot import kb as kbmod
from ai.copilot.kb import (CODE_CHARS, Document, HashingEmbedder, KnowledgeBase, Scope,
                           chunk_document, doc_hash)


class CountingEmbedder(HashingEmbedder):
    """Records every text it embeds, to prove what was (not) re-embedded."""

    def __init__(self):
        super().__init__()
        self.seen: list = []

    def embed(self, texts):
        self.seen.extend(texts)
        return super().embed(texts)


def _kb(tmp_path, emb=None):
    return KnowledgeBase(embedder=emb or CountingEmbedder(), db_path=tmp_path / "kb.sqlite")


def _d(doc_id, text, **kw):
    return Document(doc_id, kw.pop("source", doc_id), kw.pop("title", doc_id), text, **kw)


# ── markdown chunking ───────────────────────────────────────────────────────

class TestMarkdownChunking:
    def test_a_fenced_block_is_never_split_and_its_hash_lines_are_not_headings(self):
        fence = "```sql\n-- # not a heading\nSELECT 1;\n\n\nSELECT 2;\n```"
        text = "# Guide\n\n" + ("Intro sentence. " * 30) + "\n\n" + fence + "\n\n" + ("Outro. " * 40)
        chunks = [c.text for c in chunk_document(_d("m", text, kind="markdown"), target_chars=300)]
        holding = [c for c in chunks if "SELECT 1;" in c]
        assert len(holding) == 1 and "SELECT 2;" in holding[0] and "```" in holding[0]

    def test_small_sections_pack_and_big_ones_carry_their_heading(self):
        big = "\n\n".join(f"Paragraph {i} about sequence resync after load." for i in range(30))
        text = f"# Doc\n\n## Short A\n\nalpha\n\n## Short B\n\nbeta\n\n## Sequences\n\n{big}"
        chunks = [c.text for c in chunk_document(_d("m", text, kind="markdown"), target_chars=400)]
        assert any("alpha" in c and "beta" in c for c in chunks), "small sections share a chunk"
        cont = [c for c in chunks if "Paragraph 2" in c and "## Sequences" not in c]
        assert cont and all(c.startswith("Doc › Sequences") for c in cont)

    def test_oversized_fence_is_cut_but_every_piece_stays_fenced(self):
        body = "\n".join(f"line {i} of a very long shell transcript" for i in range(200))
        text = f"## Log\n\n```text\n{body}\n```"
        chunks = [c.text for c in chunk_document(_d("m", text, kind="markdown"))]
        pieces = [c for c in chunks if "line 1" in c or "transcript" in c]
        assert len(pieces) > 1
        assert all(p.count("```") >= 2 for p in pieces)


# ── SQL / PL/SQL chunking ───────────────────────────────────────────────────

PKG_BODY = "CREATE OR REPLACE PACKAGE BODY billing AS\n" + "\n".join(
    f"  PROCEDURE p{i}(x NUMBER) IS\n  BEGIN\n" + "    x := x + 1;\n" * 25 + f"  END p{i};"
    for i in range(8)) + "\nEND billing;\n/"


class TestSqlChunking:
    def test_each_real_object_gets_its_own_chunk_with_its_comment(self):
        cols = ",\n".join(f"  col_{i} VARCHAR2(100)" for i in range(20))
        text = (f"-- customers master\nCREATE TABLE customers (\n{cols}\n);\n\n"
                f"CREATE TABLE orders (\n{cols}\n);\n")
        chunks = [c.text for c in chunk_document(_d("s", text, kind="sql"))]
        assert len(chunks) == 2
        assert chunks[0].startswith("-- customers master") and "orders" not in chunks[0]

    def test_small_objects_are_packed(self):
        text = "\n".join(f"CREATE SEQUENCE s{i} START WITH 1;" for i in range(10))
        assert len(chunk_document(_d("s", text, kind="sql"))) == 1

    def test_big_package_is_cut_at_members_and_continuations_name_it(self):
        chunks = [c.text for c in chunk_document(_d("s", PKG_BODY, kind="sql"))]
        assert len(chunks) > 1
        assert all(len(c) <= CODE_CHARS + 200 for c in chunks)
        for c in chunks[1:]:
            assert c.startswith("-- CREATE OR REPLACE PACKAGE BODY billing AS (continued)")
        # no procedure is split between chunks
        for i in range(8):
            assert sum(f"PROCEDURE p{i}(" in c for c in chunks) == 1
            assert sum(f"END p{i};" in c for c in chunks) == 1

    def test_prose_kind_is_unchanged(self):
        text = "First paragraph.\n\nSecond paragraph."
        assert [c.text for c in chunk_document(_d("p", text))] == ["First paragraph.\nSecond paragraph."]


# ── tags + per-document reindex ─────────────────────────────────────────────

class TestPerDocumentReindex:
    def test_only_changed_documents_are_re_embedded(self, tmp_path):
        emb = CountingEmbedder()
        docs = [_d("a", "Oracle NVL becomes COALESCE."), _d("b", "Sequences need setval.")]
        _kb(tmp_path, emb).index(docs)
        emb.seen.clear()
        kb = _kb(tmp_path, emb)
        kb.index([docs[0], _d("b", "Sequences need setval after the load.")])
        assert emb.seen == ["Sequences need setval after the load."]
        assert [h.text for h in kb.query("setval", k=5)] == ["Sequences need setval after the load."]

    def test_unchanged_corpus_embeds_nothing(self, tmp_path):
        emb = CountingEmbedder()
        docs = [_d("a", "Oracle DATE has a time part.")]
        _kb(tmp_path, emb).index(docs)
        emb.seen.clear()
        _kb(tmp_path, emb).index(docs)
        assert emb.seen == []

    def test_a_tag_change_counts_as_a_change(self):
        assert doc_hash(_d("a", "x")) != doc_hash(_d("a", "x", acl="dba"))

    def test_removed_document_leaves_no_chunks(self, tmp_path):
        kb = _kb(tmp_path)
        kb.index([_d("a", "alpha text"), _d("b", "beta text")])
        kb.index([_d("a", "alpha text")])
        assert {r.doc_id for r in kb.store.load_rows(with_vectors=False)} == {"a"}

    def test_opening_another_project_keeps_the_first_projects_index(self, tmp_path):
        emb = CountingEmbedder()
        base = [_d("g", "global guidance on cutover")]
        kb = _kb(tmp_path, emb)
        kb.index(base + [_d("pa", "project A gap report", project="A")])
        kb.index(base + [_d("pb", "project B gap report", project="B")])
        assert {r.doc_id for r in kb.store.load_rows(with_vectors=False)} == {"g", "pa", "pb"}
        emb.seen.clear()
        kb.index(base + [_d("pa", "project A gap report", project="A")])
        assert emb.seen == [], "switching back to A re-embeds nothing"

    def test_duplicate_doc_ids_are_rejected(self, tmp_path):
        with pytest.raises(ValueError, match="duplicate"):
            _kb(tmp_path).index([_d("a", "x"), _d("a", "y")])

    def test_old_layout_is_rebuilt(self, tmp_path):
        import sqlite3
        path = tmp_path / "kb.sqlite"
        cx = sqlite3.connect(path)
        cx.execute("CREATE TABLE chunks (id INTEGER PRIMARY KEY, source TEXT, title TEXT, "
                   "text TEXT, vec TEXT, doc_id TEXT)")
        cx.execute("INSERT INTO chunks VALUES (1, 's', 't', 'stale', '[]', 'old')")
        cx.commit()
        cx.close()
        kb = KnowledgeBase(embedder=HashingEmbedder(), db_path=path)
        kb.index([_d("a", "fresh text")])
        assert [r.text for r in kb.store.load_rows(with_vectors=False)] == ["fresh text"]


# ── scope ───────────────────────────────────────────────────────────────────

SCOPED = [
    _d("g", "Resync sequences with setval after the load."),
    _d("pa", "Project Alpha: ORDERS sequence lags by 4000 after the load.", project="alpha"),
    _d("pb", "Project Beta: INVOICES sequence lags by 900 after the load.", project="beta"),
    _d("dba", "Internal runbook: sequence fixes need the DBA role.", acl="dba"),
    _d("v12", "Oracle 12c: an identity column is backed by a sequence; check it after the load.",
       db_version="oracle-12c"),
]


def _scoped_kbs(tmp_path):
    from tests.test_kb_pgvector import FakeServerStore
    local = KnowledgeBase(embedder=HashingEmbedder(), db_path=tmp_path / "l.sqlite")
    server = KnowledgeBase(embedder=HashingEmbedder(),
                           store=FakeServerStore(tmp_path / "s.sqlite"))
    for kb in (local, server):
        kb.index(SCOPED)
    return local, server


def _ids(kb, scope=None):
    return {h.doc_id for h in kb.query("sequence lags after the load", k=10, scope=scope)}


class TestScope:
    @pytest.mark.parametrize("which", [0, 1], ids=["sqlite", "server-side"])
    def test_no_project_sees_only_the_global_corpus(self, tmp_path, which):
        kb = _scoped_kbs(tmp_path)[which]
        assert _ids(kb) == {"g", "v12"}

    @pytest.mark.parametrize("which", [0, 1], ids=["sqlite", "server-side"])
    def test_a_project_never_sees_another_projects_chunks(self, tmp_path, which):
        kb = _scoped_kbs(tmp_path)[which]
        assert _ids(kb, Scope(project="alpha")) == {"g", "pa", "v12"}
        assert "pa" not in _ids(kb, Scope(project="beta"))

    @pytest.mark.parametrize("which", [0, 1], ids=["sqlite", "server-side"])
    def test_acl_and_db_version(self, tmp_path, which):
        kb = _scoped_kbs(tmp_path)[which]
        assert "dba" in _ids(kb, Scope(acl=frozenset({"public", "dba"})))
        assert _ids(kb, Scope(db_version="oracle-19c")) == {"g"}
        assert "v12" in _ids(kb, Scope(db_version="oracle-12c"))

    def test_desktop_adapter_indexes_and_isolates_each_project(self, tmp_path, monkeypatch):
        from ai.copilot.live_adapter import LiveEngineAdapter

        def project(name, table):
            root = tmp_path / name
            (root / "01_assessment").mkdir(parents=True)
            (root / "01_assessment" / "gap_report.md").write_text(
                f"# Gap report\n\n{table} uses CONNECT BY; rewrite as WITH RECURSIVE.",
                encoding="utf-8")
            orig = root / "03_code_objects" / "original" / "procedures"
            orig.mkdir(parents=True)
            (orig / "p.sql").write_text(
                f"CREATE OR REPLACE PROCEDURE load_{table} IS\nBEGIN\n  NULL;\nEND;\n/",
                encoding="utf-8")
            return str(root)

        monkeypatch.setattr(kbmod, "default_store",
                            lambda *a, **k: kbmod.VectorStore(tmp_path / "shared.sqlite"))
        a = LiveEngineAdapter(project_dir=project("alpha", "ALPHA_ORDERS"))
        b = LiveEngineAdapter(project_dir=project("beta", "BETA_INVOICES"))
        assert "ALPHA_ORDERS" in a.query_kb("ALPHA_ORDERS CONNECT BY gap report")
        assert "load_ALPHA_ORDERS" in a.query_kb("procedure load_ALPHA_ORDERS")
        out_b = b.query_kb("ALPHA_ORDERS CONNECT BY gap report")
        assert "ALPHA_ORDERS" not in out_b
        rows = kbmod.VectorStore(tmp_path / "shared.sqlite").load_rows(with_vectors=False)
        sql = [r for r in rows if r.doc_id.endswith("p.sql")]
        assert {r.db_version for r in sql} == {"oracle"} and {r.project for r in sql} == {
            a._project_key(), b._project_key()}

    def test_the_gate_only_weighs_visible_evidence(self, tmp_path):
        local, _ = _scoped_kbs(tmp_path)
        q = "INVOICES sequence lags by 900"
        assert local.best_coverage(q, scope=Scope(project="beta")) > \
            local.best_coverage(q, scope=Scope(project="alpha"))
        assert "INVOICES" not in local.evidence_context(q, scope=Scope(project="alpha"))
