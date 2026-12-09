"""
Retrieval reached only the providers that could call a tool.

`ai/copilot/kb.py` is a complete RAG stack — chunking, embeddings, a
persistent vector store, hybrid BM25 + cosine ranking, MMR diversification —
and the only entry point was `search_kb`, a *tool*. A provider reaches a tool
by choosing to call it, so the indexed corpus was available exactly to models
capable of tool-calling.

The free default is not one of those. With no GGUF model installed,
DBMigrateAIProvider falls through to its rules floor, which keyword-matches a
curated list and otherwise returns a generic reply. It never consulted the
corpus, so the quirk notes, shipped docs and every published article sat
indexed on disk and unread.

The other half of the problem is the number that looked like it could gate an
answer and could not. `Retrieved.score` fuses vector and lexical scores after
dividing each by its own maximum over the candidate pool, so the best chunk
always lands near 1.0 however weakly it matches. Measured against the default
corpus:

    Oracle DATE loses its time component      score 0.909   coverage 0.874
    what is the capital of France             score 0.926   coverage 0.208

An off-topic question outranked a relevant one. Thresholding that score would
have cited French geography as migration evidence.
"""

from __future__ import annotations

import pytest

from ai.copilot.kb import MIN_COVERAGE, Document, KnowledgeBase, Retrieved
from ai.local.grounded import GroundedAnswerer, last_user_question


# ── a small, deterministic corpus ────────────────────────────────────────────

DOCS = [
    Document(
        doc_id="dates",
        source="quirk:dates",
        title="Dates",
        text=(
            "Oracle DATE includes a time component. Map Oracle DATE to "
            "PostgreSQL TIMESTAMP, never to date, or hours minutes and "
            "seconds are silently dropped from every migrated row."
        ),
    ),
    Document(
        doc_id="sequences",
        source="quirk:sequences",
        title="Sequences",
        text=(
            "Reconcile every sequence past the maximum value present in the "
            "migrated table. A sequence left behind its data collides on the "
            "first insert after cutover while row counts still match."
        ),
    ),
    Document(
        doc_id="capacity",
        source="blog",
        title="Capacity Planning",
        text=(
            "Indexes frequently outgrow the tables they serve, write ahead "
            "log volume scales with write rate rather than data size, and "
            "autovacuum throughput is itself a capacity requirement."
        ),
    ),
]


@pytest.fixture()
def kb(tmp_path):
    k = KnowledgeBase(db_path=tmp_path / "kb.sqlite")
    k.index(DOCS, force=True)
    return k


# ── the score that cannot be a threshold ────────────────────────────────────

class TestTheRankingScoreIsNotEvidence:
    def test_score_is_near_one_even_for_an_off_topic_query(self, kb):
        """Max-normalisation promotes the best chunk whatever it is, which is
        why gating on this would quote anything for any question."""
        hits = kb.query("what is the capital of France", k=3)
        assert hits, "retrieval returns its best effort regardless of topic"
        assert max(h.score for h in hits) > 0.9

    def test_coverage_stays_low_for_the_same_query(self, kb):
        hits = kb.query("what is the capital of France", k=3)
        assert max(h.coverage for h in hits) < MIN_COVERAGE

    def test_coverage_is_high_for_a_relevant_query(self, kb):
        hits = kb.query("Oracle DATE drops its time component", k=3)
        assert max(h.coverage for h in hits) >= MIN_COVERAGE

    def test_coverage_separates_where_score_does_not(self, kb):
        """The ordering that matters: by score the off-topic query can win; by
        coverage it cannot."""
        on = kb.query("Oracle DATE drops its time component", k=3)
        off = kb.query("best pizza recipe for a wood fired oven", k=3)
        assert max(h.coverage for h in on) > max(h.coverage for h in off)

    def test_coverage_defaults_to_zero_for_older_callers(self):
        """Retrieved gained a field; constructing one positionally still works
        and must not read as strong evidence."""
        r = Retrieved(source="s", title="t", text="x", score=1.0)
        assert r.coverage == 0.0


class TestBestCoverage:
    def test_scores_the_whole_corpus_not_a_retrieved_subset(self, kb):
        assert kb.best_coverage("Oracle DATE time component") >= MIN_COVERAGE
        assert kb.best_coverage("who won the 2018 world cup") < MIN_COVERAGE

    def test_empty_question_is_not_evidence(self, kb):
        assert kb.best_coverage("") == 0.0

    def test_empty_corpus_is_not_evidence(self, tmp_path):
        empty = KnowledgeBase(db_path=tmp_path / "empty.sqlite")
        assert empty.best_coverage("Oracle DATE") == 0.0


# ── the answerer ────────────────────────────────────────────────────────────

class TestGroundedAnswerer:
    def test_answers_a_question_the_corpus_covers(self, kb):
        a = GroundedAnswerer(kb).answer("Oracle DATE drops its time component")
        assert a is not None
        assert "TIMESTAMP" in a.body
        assert a.coverage >= MIN_COVERAGE

    def test_declines_when_the_corpus_has_nothing(self, kb):
        """Declining is the feature. The alternative is a citation that makes
        an irrelevant passage look researched."""
        assert GroundedAnswerer(kb).answer("what is the capital of France") is None

    def test_declines_an_empty_question(self, kb):
        assert GroundedAnswerer(kb).answer("   ") is None

    def test_cites_its_sources(self, kb):
        a = GroundedAnswerer(kb).answer("sequence collides on insert after cutover")
        assert a is not None and a.citations
        assert all(c.strip() for c in a.citations)

    def test_citations_are_distinct_sources(self, kb):
        """Three citations should be three places, not three chunks of one."""
        a = GroundedAnswerer(kb).answer(
            "Oracle DATE time component and sequence reconcile after cutover"
        )
        assert a is not None
        assert len(set(a.citations)) == len(a.citations)

    def test_says_it_has_not_paraphrased(self, kb):
        """There is no model on this path, so the text must not imply one
        wrote the answer."""
        a = GroundedAnswerer(kb).answer("Oracle DATE drops its time component")
        assert a is not None and "not paraphrased" in a.body

    def test_respects_max_passages(self, kb):
        a = GroundedAnswerer(kb, max_passages=1).answer(
            "Oracle DATE time component and sequence reconcile after cutover"
        )
        assert a is not None and len(a.citations) == 1

    def test_coverage_of_one_means_the_corpus_holds_every_distinctive_term(self, kb):
        """"Oracle DATE" is wholly contained in the dates note, so maximal
        evidence is the right reading — the floor is about partial cover."""
        a = GroundedAnswerer(kb, min_coverage=0.99).answer("Oracle DATE")
        assert a is not None and a.coverage == pytest.approx(1.0)

    def test_the_floor_is_monotonic(self, kb):
        """Whatever the corpus, raising the floor above an answer's own
        measured coverage must refuse it. Asserted against the measurement
        rather than a hard-coded number, so it holds on any corpus."""
        q = "reconcile the sequence past the migrated maximum"
        accepted = GroundedAnswerer(kb).answer(q)
        assert accepted is not None
        stricter = GroundedAnswerer(kb, min_coverage=accepted.coverage + 0.01)
        assert stricter.answer(q) is None


class TestItNeverBreaksTheChat:
    """This runs mid-conversation. A broken index is a reason to fall back,
    never a reason to raise."""

    def test_an_unbuildable_knowledge_base_degrades_to_none(self, monkeypatch):
        import ai.copilot.kb as kbmod

        def boom(*a, **k):
            raise RuntimeError("corpus missing")

        monkeypatch.setattr(kbmod, "build_default_kb", boom)
        g = GroundedAnswerer()
        assert g.knowledge_base() is None
        assert g.answer("Oracle DATE") is None
        assert g.context_block("Oracle DATE") == ""

    def test_the_failure_is_remembered_not_retried_each_turn(self, monkeypatch):
        import ai.copilot.kb as kbmod

        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise RuntimeError("corpus missing")

        monkeypatch.setattr(kbmod, "build_default_kb", boom)
        g = GroundedAnswerer()
        for _ in range(4):
            g.answer("Oracle DATE")
        assert len(calls) == 1

    def test_a_failing_query_degrades_to_none(self, kb):
        def boom(*a, **k):
            raise RuntimeError("index corrupt")

        kb.query = boom  # type: ignore[assignment]
        assert GroundedAnswerer(kb).answer("Oracle DATE") is None


class TestContextBlockForAModelThatIsPresent:
    def test_returns_context_when_evidence_is_strong(self, kb):
        block = GroundedAnswerer(kb).context_block("Oracle DATE time component")
        assert "<context>" in block and "TIMESTAMP" in block

    def test_returns_empty_when_evidence_is_thin(self, kb):
        """A weak match must not displace the real system prompt with
        irrelevant quotations."""
        assert GroundedAnswerer(kb).context_block("capital of France") == ""


class TestLastUserQuestion:
    def test_takes_the_most_recent_user_turn(self):
        class M:
            def __init__(self, role, text):
                self.role, self.text = role, text

        msgs = [M("user", "first"), M("assistant", "reply"), M("user", "second")]
        assert last_user_question(msgs) == "second"

    def test_no_user_turn_is_empty(self):
        class M:
            def __init__(self, role, text):
                self.role, self.text = role, text

        assert last_user_question([M("assistant", "hello")]) == ""

    def test_no_messages_is_empty(self):
        assert last_user_question([]) == ""


# ── the provider wiring ─────────────────────────────────────────────────────

class TestTheFreeProviderPathRetrieves:
    """The rules floor is what serves the free default, and it dropped both
    `tools` and `system` — so retrieval could not be reached by any route."""

    @pytest.fixture()
    def provider(self, kb, monkeypatch):
        from ai.local.dbmigrateai import DBMigrateAIProvider

        p = DBMigrateAIProvider()
        # No GGUF model present is the default configuration.
        monkeypatch.setattr(p, "has_model", lambda: False)
        p._grounded_answerer = GroundedAnswerer(kb)
        return p

    @staticmethod
    def _ask(p, question):
        from ai.providers.base import ProviderMessage, StreamEventKind

        msgs = [ProviderMessage(role="user", text=question)]
        return "".join(
            ev.text or ""
            for ev in p.stream_completion("sys", msgs, [])
            if ev.kind == StreamEventKind.TEXT_DELTA
        )

    def test_a_curated_entry_still_wins(self, provider):
        """The hand-written house answer beats anything assembled on the fly,
        so tier one must not regress."""
        from ai.local.rules_fallback import RulesKnowledge

        q = "help"
        assert RulesKnowledge().best_entry(q) is not None
        out = self._ask(provider, q)
        assert "not paraphrased" not in out

    def test_an_uncurated_question_is_answered_from_the_corpus(self, provider):
        from ai.local.rules_fallback import RulesKnowledge

        q = "indexes outgrow the tables they serve"
        assert RulesKnowledge().best_entry(q) is None, "must be uncurated to be a test"
        out = self._ask(provider, q)
        assert "not paraphrased" in out
        assert "autovacuum" in out or "write ahead log" in out

    def test_an_off_topic_question_gets_the_generic_reply(self, provider):
        out = self._ask(provider, "what is the capital of France")
        assert "not paraphrased" not in out
        assert "DBMigrateAIPro" in out

    def test_a_raising_answerer_still_produces_a_reply(self, provider, monkeypatch):
        """Never a traceback in the middle of a conversation. This is the last
        tier before the user sees text, so the call site guards itself even
        though the answerer already guards its own retrieval."""
        def boom(_q):
            raise RuntimeError("index corrupt")

        monkeypatch.setattr(provider._grounded_answerer, "answer", boom)
        out = self._ask(provider, "indexes outgrow the tables they serve")
        assert "DBMigrateAIPro" in out
        assert "not paraphrased" not in out

    def test_no_evidence_falls_back_to_the_generic_reply(self, provider, monkeypatch):
        monkeypatch.setattr(provider._grounded_answerer, "answer", lambda _q: None)
        out = self._ask(provider, "indexes outgrow the tables they serve")
        assert "DBMigrateAIPro" in out


class TestPromptGroundingForALocalModel:
    """A small local GGUF is the least likely provider to tool-call reliably
    and the one serving the free tier, so it is grounded up front instead."""

    @pytest.fixture()
    def provider(self, kb):
        from ai.local.dbmigrateai import DBMigrateAIProvider

        p = DBMigrateAIProvider()
        p._grounded_answerer = GroundedAnswerer(kb)
        return p

    @staticmethod
    def _msgs(text):
        from ai.providers.base import ProviderMessage

        return [ProviderMessage(role="user", text=text)]

    def test_context_is_appended_when_evidence_is_strong(self, provider):
        out = provider._ground_system("BASE", self._msgs("Oracle DATE time component"))
        assert out.startswith("BASE")
        assert "<context>" in out and "TIMESTAMP" in out

    def test_system_is_untouched_when_evidence_is_thin(self, provider):
        out = provider._ground_system("BASE", self._msgs("capital of France"))
        assert out == "BASE"

    def test_system_is_untouched_with_no_user_turn(self, provider):
        assert provider._ground_system("BASE", []) == "BASE"

    def test_grounding_failure_returns_the_original_system(self, provider, monkeypatch):
        def boom(_q):
            raise RuntimeError("retrieval down")

        monkeypatch.setattr(provider._grounded_answerer, "context_block", boom)
        assert provider._ground_system("BASE", self._msgs("Oracle DATE")) == "BASE"


class TestTheToolPathIsGatedToo:
    """`query_kb` returned format_context(hits) whenever hits was non-empty,
    and retrieval always returns its best effort — so an off-topic question
    handed the model migration passages as <context>, i.e. as evidence."""

    @pytest.fixture()
    def tools(self, kb):
        from ai.copilot.tools import DemoEngineAdapter

        t = DemoEngineAdapter()
        t._kb = kb          # pre-seeded so the test does not index the real corpus
        return t

    def test_a_covered_question_returns_context(self, tools):
        out = tools.query_kb("Oracle DATE time component")
        assert "<context>" in out and "TIMESTAMP" in out

    def test_an_off_topic_question_returns_no_context(self, tools):
        out = tools.query_kb("what is the capital of France")
        assert "<context>" not in out
        assert "No knowledge-base match" in out

    def test_the_miss_is_not_framed_as_a_finding(self, tools):
        """A silent corpus is not evidence that the database is fine."""
        out = tools.query_kb("what is the capital of France")
        assert "negative finding" in out
