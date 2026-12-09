"""
Retrieval for the path that cannot call tools.

The knowledge base in :mod:`ai.copilot.kb` is a full RAG stack — chunking,
embeddings, a persistent vector store, hybrid BM25 + cosine ranking, MMR
diversification — and the only way into it was ``search_kb``, a *tool*. A
provider reaches a tool by deciding to call it, so retrieval was available
exactly to models that can tool-call.

The default free configuration is not one of those. With no GGUF model
installed, :class:`ai.local.dbmigrateai.DBMigrateAIProvider` falls through to
its rules floor, which keyword-matches a curated list and otherwise returns a
generic "ask me something else". It never consulted the corpus, so the free
assistant could not answer from the quirk notes, the shipped documentation or
any published article — all of which were sitting indexed on disk.

This module closes that gap by retrieving *before* generating rather than
asking the model to go and fetch. Without a model there is nothing to generate
with, so it does the honest thing: it quotes the passages it found and names
where each came from. That is a real answer to most questions this assistant
is asked, and it is never a fabricated one.

The evidence gate is the point. ``Retrieved.score`` cannot be thresholded —
it is max-normalised per query, so the best chunk always scores near 1.0 and
"what is the capital of France" measured 0.926 against a migration corpus.
:attr:`Retrieved.coverage` is absolute, so a floor on it is meaningful, and
below that floor this module declines instead of quoting something irrelevant
with a citation that makes it look researched.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence

from loguru import logger

from ai.copilot.kb import MIN_COVERAGE, KnowledgeBase, Retrieved


@dataclass(frozen=True)
class GroundedAnswer:
    """An answer assembled from retrieved passages, with its sources."""

    body: str
    citations: List[str]
    #: Absolute evidence behind the answer — see :attr:`Retrieved.coverage`.
    coverage: float


def _citation(r: Retrieved) -> str:
    """A human-readable source label for one passage."""
    source = (r.source or "").strip()
    title = (r.title or "").strip() or "untitled"
    if not source:
        return title
    # Quirk sources are namespaced ("quirk:sequences"); the namespace alone
    # reads better than repeating the title it was derived from.
    family, _, leaf = source.partition(":")
    if leaf:
        return f"{title} ({family} / {leaf})"
    return f"{title} ({family})"


def _trim(text: str, limit: int) -> str:
    """Cut *text* to *limit* chars on a sentence or word boundary."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in (". ", "\n", " "):
        idx = cut.rfind(sep)
        if idx > limit * 0.5:
            return cut[: idx + (1 if sep == ". " else 0)].strip() + " …"
    return cut.strip() + " …"


class GroundedAnswerer:
    """Answers from the knowledge base, or declines for want of evidence.

    The knowledge base is built lazily and cached: indexing the default corpus
    costs real time, and a chat turn must not pay it unless retrieval is
    actually reached. Every failure path degrades to ``None`` rather than
    raising — this sits in the middle of a conversation, and a broken index is
    a reason to fall back to the curated answer, not to break the chat.
    """

    def __init__(
        self,
        kb: Optional[KnowledgeBase] = None,
        *,
        min_coverage: float = MIN_COVERAGE,
        max_passages: int = 3,
        passage_chars: int = 700,
    ) -> None:
        self._kb = kb
        self._kb_failed = False
        self.min_coverage = float(min_coverage)
        self.max_passages = max(1, int(max_passages))
        self.passage_chars = max(120, int(passage_chars))

    # ── knowledge base ───────────────────────────────────────────────────

    def knowledge_base(self) -> Optional[KnowledgeBase]:
        """The cached knowledge base, or None if it cannot be built.

        A failure is remembered so a broken or unbuildable corpus is not
        retried on every turn of a conversation.
        """
        if self._kb is not None or self._kb_failed:
            return self._kb
        try:
            from ai.copilot.kb import build_default_kb

            self._kb = build_default_kb()
        except Exception as exc:
            self._kb_failed = True
            logger.warning(
                f"[grounded] knowledge base unavailable, retrieval disabled: {exc}"
            )
            return None
        return self._kb

    # ── answering ────────────────────────────────────────────────────────

    def retrieve(self, question: str) -> List[Retrieved]:
        """Passages for *question* that clear the evidence floor.

        Returns [] when the corpus has nothing relevant, which the caller must
        treat as "I do not know" rather than as an empty success.
        """
        question = (question or "").strip()
        if not question:
            return []
        kb = self.knowledge_base()
        if kb is None:
            return []
        try:
            hits = kb.query(question, k=self.max_passages * 2)
        except Exception as exc:
            logger.warning(f"[grounded] retrieval failed: {exc}")
            return []

        # Gate on absolute coverage, not on the fused ranking score. Chunks
        # are ranked by relevance to each other; coverage says whether any of
        # them is evidence at all.
        strong = [h for h in hits if h.coverage >= self.min_coverage]
        if not strong:
            return []

        # One passage per source family, so three citations are three
        # independent places rather than three chunks of the same article.
        seen: set[str] = set()
        picked: List[Retrieved] = []
        for h in strong:
            family = (h.source or "").partition(":")[0] + "|" + (h.title or "")
            if family in seen:
                continue
            seen.add(family)
            picked.append(h)
            if len(picked) >= self.max_passages:
                break
        return picked

    def answer(self, question: str) -> Optional[GroundedAnswer]:
        """A cited answer for *question*, or None when evidence is thin.

        There is no model on this path, so nothing here paraphrases: the
        passages are quoted and attributed. Saying where a claim came from is
        the whole value, and inventing connective prose between quotations
        would be the one thing this cannot honestly do.
        """
        picked = self.retrieve(question)
        if not picked:
            return None

        lines = [
            "Here is what the migration knowledge base says, quoted with its "
            "sources — I have not paraphrased it:",
            "",
        ]
        citations: List[str] = []
        for i, r in enumerate(picked, start=1):
            cite = _citation(r)
            citations.append(cite)
            lines.append(f"**{i}. {cite}**")
            lines.append("")
            lines.append(_trim(r.text, self.passage_chars))
            lines.append("")

        lines.append(
            "That is retrieved documentation rather than an answer written for "
            "your database. Point me at a connection and I can check your own "
            "schema instead."
        )
        return GroundedAnswer(
            body="\n".join(lines).strip(),
            citations=citations,
            coverage=max(r.coverage for r in picked),
        )

    # ── prompt grounding for a model that is present ─────────────────────

    def context_block(self, question: str) -> str:
        """Retrieved context for *question*, for injection into a system prompt.

        Used when a local model *is* installed: retrieving up front means the
        model is grounded on its first token instead of needing a tool
        round-trip it may not be capable of. Empty string when evidence is
        thin, so a weak match never displaces the real system prompt with
        irrelevant quotations.
        """
        picked = self.retrieve(question)
        if not picked:
            return ""
        try:
            return KnowledgeBase.format_context(picked)
        except Exception as exc:
            logger.warning(f"[grounded] context formatting failed: {exc}")
            return ""


def last_user_question(messages: Sequence[object]) -> str:
    """The most recent user turn's text, or "" when there is none."""
    for m in reversed(list(messages)):
        if getattr(m, "role", None) == "user" and getattr(m, "text", ""):
            return str(m.text)
    return ""
