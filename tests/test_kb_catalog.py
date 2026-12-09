"""The conversion issue catalog is part of the copilot's knowledge base."""
from ai.copilot.kb import KnowledgeBase, HashingEmbedder, _catalog_documents
from schema.conversion_catalog import CATALOG


def test_every_catalog_entry_is_a_kb_document():
    docs = _catalog_documents()
    assert len(docs) == len(CATALOG)
    d = next(x for x in docs if x.doc_id == "catalog:FN-12")
    assert "LISTAGG" in d.text and "string_agg" in d.text and "Sources:" in d.text


def test_catalog_answers_how_is_x_converted(tmp_path):
    kb = KnowledgeBase(embedder=HashingEmbedder())
    kb.index(_catalog_documents())
    for q, want in [("how do you convert LISTAGG", "LISTAGG"),
                    ("BULK COLLECT INTO", "BULK COLLECT"),
                    ("COMMIT inside a stored procedure", "COMMIT")]:
        assert any(want in r.title for r in kb.query(q, k=3)), q


def test_postgresql_manual_is_in_the_knowledge_base():
    from ai.copilot.kb import _postgres_doc_documents
    docs = _postgres_doc_documents()
    assert len(docs) > 1500
    ids = {d.doc_id for d in docs}
    assert len(ids) == len(docs)                      # unique section ids
    porting = next(d for d in docs if d.doc_id.endswith(":41.13"))
    assert "Porting from Oracle PL/SQL" in porting.title and "p. 1485" in porting.source
