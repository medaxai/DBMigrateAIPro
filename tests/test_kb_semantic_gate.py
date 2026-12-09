"""The evidence gate needs meaning as well as words.

Regression: once the PostgreSQL 18 manual joined the corpus, word coverage
alone admitted off-topic questions — "what is the capital of France" matched
the manual's table-inheritance example (cities and their capitals) at 0.538,
over the 0.35 floor. kb-eval's off-topic decline rate fell 0.909 -> 0.636.

With a meaning-aware embedder, a question is now evidence only when some
passage is also semantically near it (MIN_SEMANTIC_SUPPORT). These tests use
a two-topic fake embedder so the behaviour is deterministic and needs no
model download.
"""

from __future__ import annotations

import math

import pytest

from ai.copilot.kb import (
    MIN_COVERAGE, MIN_SEMANTIC_SUPPORT, Document, HashingEmbedder,
    KnowledgeBase, reads_meaning,
)
from ai.local.grounded import GroundedAnswerer

DB_WORDS = {"oracle", "postgresql", "table", "tables", "inheritance", "row",
            "rows", "date", "timestamp", "sequence", "migrated"}


class TopicEmbedder:
    """Database text points one way, everything else the other."""

    name = "fake-topic-v1"
    dim = 2

    def __init__(self, semantic: bool = True) -> None:
        self.semantic = semantic

    def embed(self, texts):
        out = []
        for t in texts:
            words = set(t.lower().replace(".", " ").replace(",", " ").split())
            db = len(words & DB_WORDS)
            v = [float(db), 0.0 if db else 1.0]
            n = math.sqrt(sum(x * x for x in v))
            out.append([x / n for x in v])
        return out


# The bait: a database passage that happens to contain the off-topic words.
DOCS = [
    Document(doc_id="inherit", source="pg18:5.11", title="Inheritance",
             text="PostgreSQL table inheritance example: the capitals table "
                  "inherits from cities, so each capital row, Paris for "
                  "France, is also a row of the cities table."),
    Document(doc_id="dates", source="quirk:dates", title="Dates",
             text="Oracle DATE includes a time component. Map Oracle DATE to "
                  "PostgreSQL TIMESTAMP or the time is dropped from every "
                  "migrated row."),
]

OFF_TOPIC = "what is the capital of France"
ON_TOPIC = "Oracle DATE time component in PostgreSQL"


def _kb(tmp_path, embedder):
    kb = KnowledgeBase(embedder=embedder, db_path=tmp_path / "kb.sqlite")
    kb.index(DOCS, force=True)
    return kb


def test_the_bait_really_clears_the_word_gate(tmp_path):
    """Precondition: on words alone, the off-topic question looks answered."""
    kb = _kb(tmp_path, TopicEmbedder(semantic=False))
    assert kb.best_coverage(OFF_TOPIC) >= MIN_COVERAGE
    assert max(h.coverage for h in kb.query(OFF_TOPIC, k=2)) >= MIN_COVERAGE


def test_semantic_embedder_declines_word_only_matches(tmp_path):
    kb = _kb(tmp_path, TopicEmbedder())
    assert kb.best_coverage(OFF_TOPIC) == 0.0
    assert all(h.coverage == 0.0 for h in kb.query(OFF_TOPIC, k=2))
    assert "<context>" not in kb.evidence_context(OFF_TOPIC)


def test_semantic_embedder_still_admits_real_questions(tmp_path):
    kb = _kb(tmp_path, TopicEmbedder())
    assert kb.best_coverage(ON_TOPIC) >= MIN_COVERAGE
    assert max(h.coverage for h in kb.query(ON_TOPIC, k=2)) >= MIN_COVERAGE


def test_grounded_answerer_declines_through_the_same_gate(tmp_path):
    kb = _kb(tmp_path, TopicEmbedder())
    g = GroundedAnswerer(kb)
    assert g.retrieve(OFF_TOPIC) == []
    assert g.retrieve(ON_TOPIC)


def test_ranking_is_untouched_by_the_gate(tmp_path):
    """Only the evidence verdict changes; the same passages come back."""
    sem = _kb(tmp_path / "a", TopicEmbedder())
    lex = _kb(tmp_path / "b", TopicEmbedder(semantic=False))
    assert ([h.doc_id for h in sem.query(OFF_TOPIC, k=2)]
            == [h.doc_id for h in lex.query(OFF_TOPIC, k=2)])


def test_lexical_embedders_keep_the_word_gate_only():
    assert not reads_meaning(HashingEmbedder())
    assert not reads_meaning(object())  # unknown embedders: unchanged behaviour
    assert reads_meaning(TopicEmbedder())


def test_floor_sits_between_measured_classes():
    # kb-eval, MiniLM, 57 questions: answerable >= 0.347, off-topic <= 0.217.
    assert 0.217 < MIN_SEMANTIC_SUPPORT < 0.347


@pytest.fixture(autouse=True)
def _dirs(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
