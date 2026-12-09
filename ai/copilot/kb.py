"""
Knowledge base / RAG for the Migration Copilot (design §8).

Every user turn re-queries a local corpus and folds the most relevant chunks
into the prompt as ``<context>`` blocks, so the assistant answers from
DBMigrateAIPro's own migration knowledge — not just the model's training.

Two design rules carried over from the rest of the AI stack:

  1. **No external service, no surprise network call.** Retrieval runs fully
     locally. Embeddings default to a deterministic, pure-Python hashing
     vectoriser (:class:`HashingEmbedder`) that needs no model download and no
     GPU — the always-available floor, mirroring
     :mod:`ai.local.rules_fallback`. A higher-quality MiniLM embedder
     (:class:`MiniLMEmbedder`) is used *only* if ``sentence-transformers`` is
     installed; otherwise we silently fall back to hashing.
  2. **Cheap to keep warm.** The index is persisted to a local SQLite store
     under ``~/.dbmigratepro/kb/`` and is only rebuilt when the corpus or the
     embedder changes (fingerprint check), so startup is a cache hit.

Stdlib only (``sqlite3`` ships with Python); ``sentence-transformers`` is an
optional accelerant, never a hard dependency.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import (Dict, Iterable, Iterator, List, NamedTuple, Optional, Protocol,
                    Sequence)

from loguru import logger


# ── Documents and chunks ─────────────────────────────────────────────────────

#: How a document's text is cut. ``prose`` packs paragraphs; ``markdown``
#: follows headings and never splits a fenced code block; ``sql`` keeps each
#: CREATE … object whole (spec §1: "splitting a package mid-body produces
#: retrievable nonsense").
DOC_KINDS = ("prose", "markdown", "sql")

#: The ACL label a document gets when nobody says otherwise, and the grant set
#: a query gets when the caller passes none.
PUBLIC_ACL = "public"


@dataclass(frozen=True)
class Document:
    """A source document before chunking.

    The tags (spec §1: "tag every chunk with project, DB version, ACL and
    source") are copied onto every chunk and filtered on *before* ranking, so
    one project's evidence can never be retrieved into another's answer.
    """

    doc_id: str
    source: str          # human label for provenance, e.g. "quirk:sequences"
    title: str
    text: str
    kind: str = "prose"
    #: "" = the global corpus, visible to every project.
    project: str = ""
    #: Database the text is about — a version ("oracle-19c") where known, else
    #: the dialect ("oracle", "postgresql"). "" = applies to any.
    db_version: str = ""
    acl: str = PUBLIC_ACL


@dataclass(frozen=True)
class Chunk:
    """A retrievable unit: a slice of a document, carrying its tags."""

    chunk_id: str
    source: str
    title: str
    text: str
    project: str = ""
    db_version: str = ""
    acl: str = PUBLIC_ACL


@dataclass(frozen=True)
class Scope:
    """What a query may see. Applied before ranking, in every store.

    * ``project`` — that project's chunks plus the global corpus. ``None``
      sees the global corpus only: a caller that does not say which project
      it is answering for gets nobody's project data.
    * ``acl`` — the caller's grants; a chunk is visible if its label is in
      the set. ``None`` means ``{"public"}``.
    * ``db_version`` — chunks tagged with that version or with none.
      ``None`` applies no version filter.
    """

    project: Optional[str] = None
    acl: Optional[frozenset] = None
    db_version: Optional[str] = None

    @property
    def projects(self) -> List[str]:
        return ["", self.project] if self.project else [""]

    @property
    def grants(self) -> List[str]:
        return sorted(self.acl) if self.acl is not None else [PUBLIC_ACL]

    def admits(self, project: str, acl: str, db_version: str) -> bool:
        return (project in self.projects
                and acl in self.grants
                and (self.db_version is None or db_version in ("", self.db_version)))


GLOBAL_SCOPE = Scope()


@dataclass(frozen=True)
class Retrieved:
    """A chunk returned from a query.

    Two numbers, and they answer different questions — mixing them up is the
    difference between citing evidence and citing whatever ranked first.
    """

    source: str
    title: str
    text: str

    #: Fused vector+lexical weight used to RANK within this one query. Both
    #: component scores are divided by their own maximum over the candidate
    #: pool, so the best chunk always lands near 1.0 however weakly it
    #: matches: "what is the capital of France" scored 0.926 against a
    #: migration corpus, beating a genuinely relevant question at 0.909.
    #: Comparable between chunks of the same query, meaningless between
    #: queries, and never a relevance threshold.
    score: float

    #: Absolute evidence: the share of the query's IDF mass — its distinctive
    #: terms, weighted so common words count for little — that this chunk
    #: actually contains. Comparable across queries, which is what makes it
    #: thresholdable. On the default corpus, on-topic questions measured
    #: 0.41-0.87 and off-topic ones 0.15-0.31, so a floor around
    #: :data:`MIN_COVERAGE` separates them where neither the fused score nor
    #: raw cosine could. Defaults to 0.0 so older callers still construct.
    #: With a meaning-aware embedder it is 0.0 for every hit when nothing in
    #: the corpus is semantically near the query (:data:`MIN_SEMANTIC_SUPPORT`).
    coverage: float = 0.0

    #: The :class:`Document` this chunk was cut from — what a citation, or an
    #: evaluation label, points at. Empty for callers that predate it.
    doc_id: str = ""


#: Evidence floor for "do I have documentation for this question at all".
#: Calibrated on eight hand-labelled queries against the default corpus — a
#: defensible starting point, not a proven constant. Widen the sample before
#: treating it as one.
MIN_COVERAGE = 0.35

#: Semantic floor for the same gate, applied only when the embedder reads
#: meaning (see :func:`reads_meaning`). Word coverage alone stopped
#: separating on-topic from off-topic once the PostgreSQL manual joined the
#: corpus: with ~3k chunks, some chunk shares the rare words of almost any
#: question ("what is the capital of France" matched the inheritance example's
#: capital cities at 0.538). Measured with MiniLM on the 57 kb-eval questions,
#: the best cosine anywhere in the corpus was 0.347-0.818 for every answerable
#: question and 0.115-0.217 for every off-topic one; 0.30 sits in that gap.
#: A question needs both: words the corpus contains, and a passage that is
#: actually about it.
MIN_SEMANTIC_SUPPORT = 0.30


_PARA = re.compile(r"\n\s*\n")

#: Bumped whenever a chunker's output changes, so every stored document is
#: re-cut on the next index() instead of mixing old and new boundaries.
CHUNKER_VERSION = "2"

#: Code is denser than prose and loses its meaning when cut, so it gets a
#: larger budget: objects up to this size stay whole, and small ones are
#: packed together up to it.
CODE_CHARS = 2000


def chunk_document(doc: Document, target_chars: int = 700, overlap_chars: int = 120) -> List[Chunk]:
    """Cut *doc* according to its ``kind`` and tag every chunk with the
    document's project, DB version and ACL."""
    if doc.kind == "markdown":
        texts = _chunk_markdown(doc.text, target_chars)
    elif doc.kind == "sql":
        texts = _chunk_sql(doc.text)
    else:
        texts = _chunk_prose(doc.text, target_chars, overlap_chars)
    return [
        Chunk(chunk_id=f"{doc.doc_id}#{i}", source=doc.source, title=doc.title, text=text,
              project=doc.project, db_version=doc.db_version, acl=doc.acl)
        for i, text in enumerate(texts)
    ]


def _chunk_prose(text: str, target_chars: int, overlap_chars: int) -> List[str]:
    """~``target_chars`` chunks on paragraph boundaries.

    Paragraphs are accumulated until the running chunk would exceed the target;
    a small tail of the previous chunk is carried into the next as overlap so a
    fact split across a boundary stays retrievable. A paragraph longer than the
    target on its own becomes its own chunk (we never split mid-paragraph).
    """
    paras = [p.strip() for p in _PARA.split(text) if p.strip()]
    if not paras:
        return []

    chunks: List[str] = []
    buf = ""
    for para in paras:
        if buf and len(buf) + 1 + len(para) > target_chars:
            chunks.append(buf)
            tail = buf[-overlap_chars:] if overlap_chars else ""
            # Start the overlap at a word boundary so it reads cleanly.
            if tail and " " in tail:
                tail = tail[tail.index(" ") + 1:]
            buf = (tail + "\n" + para).strip() if tail else para
        else:
            buf = f"{buf}\n{para}".strip() if buf else para
    if buf:
        chunks.append(buf)
    return chunks


# ── Markdown: sections, and fenced code kept whole ──────────────────────────

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")

#: The last piece of a split section shorter than this joins the piece
#: before it instead of becoming a chunk of its own.
MD_MIN_TAIL = 160
_MD_FENCE = re.compile(r"^\s*(```+|~~~+)\s*([\w+-]*)")


class _Section(NamedTuple):
    path: List[str]          # heading titles, outermost first
    blocks: List[str]        # heading line, paragraphs and fences, in order


def _md_sections(text: str) -> List[_Section]:
    """Split markdown into sections at headings. A fenced block is one block
    however many blank lines it contains, and a ``#`` inside it is code, not
    a heading."""
    sections: List[_Section] = [_Section([], [])]
    stack: List[tuple] = []          # (level, title)
    para: List[str] = []

    def flush() -> None:
        body = "\n".join(para).strip()
        if body:
            sections[-1].blocks.append(body)
        para.clear()

    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        fence = _MD_FENCE.match(line)
        if fence:
            flush()
            marker, buf = fence.group(1), [line]
            i += 1
            while i < len(lines):
                buf.append(lines[i])
                i += 1
                if lines[i - 1].strip().startswith(marker):
                    break
            sections[-1].blocks.append("\n".join(buf))
            continue
        heading = _MD_HEADING.match(line)
        if heading:
            flush()
            level = len(heading.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, heading.group(2)))
            sections.append(_Section([t for _, t in stack], [line.strip()]))
        elif line.strip():
            para.append(line)
        else:
            flush()
        i += 1
    flush()
    return [s for s in sections if s.blocks]


def _split_fence(block: str, cap: int) -> List[str]:
    """An oversized fenced block, cut at line boundaries; every piece is
    re-fenced so it still reads as code. SQL goes through the object chunker."""
    lines = block.splitlines()
    opener = lines[0]
    closer = lines[-1] if len(lines) > 1 and _MD_FENCE.match(lines[-1]) else ""
    body = lines[1:-1] if closer else lines[1:]
    lang = (_MD_FENCE.match(opener).group(2) or "").lower()
    if lang in ("sql", "plsql", "pgsql", "plpgsql", "postgresql"):
        pieces = _chunk_sql("\n".join(body), cap=cap)
    else:
        pieces = _pack_lines(body, cap)
    end = closer or opener.strip()[:3]
    return [f"{opener}\n{p}\n{end}" for p in pieces]


def _chunk_markdown(text: str, target_chars: int) -> List[str]:
    """Whole sections where they fit, packed up to the target. A section too
    big for one chunk is cut between its blocks, and each continuation starts
    with the section's heading path so it still says what it is about. A
    fenced block is never cut unless it alone exceeds :data:`CODE_CHARS`."""
    out: List[str] = []
    buf: List[str] = []

    def emit(parts: List[str]) -> None:
        body = "\n\n".join(p for p in parts if p).strip()
        if body:
            out.append(body)

    for sec in _md_sections(text):
        whole = "\n\n".join(sec.blocks)
        if len(whole) <= target_chars:
            if buf and len("\n\n".join(buf)) + 2 + len(whole) > target_chars:
                emit(buf)
                buf = []
            buf.append(whole)
            continue
        emit(buf)
        buf = []
        crumb = " › ".join(sec.path)
        cur: List[str] = []
        # A heading or crumb alone is never a chunk: it always travels with
        # the block after it. A bare "# Title" chunk is short, so BM25 length
        # normalisation lifted it over real answers.
        only_label = lambda parts: all(p == crumb or _MD_HEADING.match(p) for p in parts)
        for block in sec.blocks:
            pieces = ([block] if len(block) <= CODE_CHARS or not _MD_FENCE.match(block)
                      else _split_fence(block, CODE_CHARS))
            for piece in pieces:
                if (cur and not only_label(cur)
                        and len("\n\n".join(cur)) + 2 + len(piece) > target_chars):
                    emit(cur)
                    cur = [crumb] if crumb else []
                cur.append(piece)
        if cur and not only_label(cur):
            tail = "\n\n".join(p for p in cur if p != crumb)
            if out and len(tail) < MD_MIN_TAIL:
                # A crumb plus a sentence is a stub; give it to its neighbour.
                out[-1] = f"{out[-1]}\n\n{tail}"
            else:
                emit(cur)
    emit(buf)
    return out


# ── SQL / PL/SQL: one object per chunk ──────────────────────────────────────

_SQL_OBJECT = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:NON)?EDITIONABLE\s+)?"
    r"(?:(?:GLOBAL\s+TEMPORARY|UNIQUE|BITMAP|MATERIALIZED|FORCE|NO\s+FORCE|"
    r"CONSTRAINT|UNLOGGED)\s+)*"
    r"(?:PACKAGE\s+BODY|PACKAGE|PROCEDURE|FUNCTION|TRIGGER|TYPE\s+BODY|TYPE|VIEW|"
    r"TABLE|SEQUENCE|INDEX|SYNONYM|SCHEMA|EXTENSION|DOMAIN)\b", re.I)
_SQL_MEMBER = re.compile(r"^\s*(?:PROCEDURE|FUNCTION)\s+[\w$#\"]", re.I)


def _pack_lines(lines: List[str], cap: int) -> List[str]:
    """Lines packed up to *cap*, cut preferably after a statement end or a
    blank line, never mid-line."""
    out: List[str] = []
    cur: List[str] = []
    size = 0
    last_break = -1
    for line in lines:
        if cur and size + len(line) + 1 > cap:
            cut = last_break + 1 if last_break >= 0 else len(cur)
            out.append("\n".join(cur[:cut]).strip("\n"))
            cur = cur[cut:]
            size = sum(len(x) + 1 for x in cur)
            last_break = -1
        cur.append(line)
        size += len(line) + 1
        if not line.strip() or line.rstrip().endswith(";"):
            last_break = len(cur) - 1
    if any(x.strip() for x in cur):
        out.append("\n".join(cur).strip("\n"))
    return [p for p in out if p.strip()]


def _sql_objects(text: str) -> List[List[str]]:
    """Lines grouped into CREATE … objects. Comment lines directly above a
    CREATE belong to that object; anything before the first CREATE is its
    own group."""
    groups: List[List[str]] = [[]]
    for line in text.splitlines():
        if _SQL_OBJECT.match(line):
            lead: List[str] = []
            prev = groups[-1]
            while prev and prev[-1].lstrip().startswith("--"):
                lead.insert(0, prev.pop())
            groups.append(lead + [line])
        else:
            groups[-1].append(line)
    return [g for g in groups if any(x.strip() for x in g)]


def _split_object(lines: List[str], cap: int) -> List[str]:
    """An object over *cap*: cut at its PROCEDURE/FUNCTION members, packing
    small members together. Every continuation names the object it belongs
    to. Members still over *cap* fall back to statement boundaries."""
    head = next((x.strip() for x in lines if _SQL_OBJECT.match(x)), lines[0].strip())
    label = f"-- {head[:120]} (continued)"
    starts = [i for i, x in enumerate(lines) if i and _SQL_MEMBER.match(x)]
    parts = ([lines[a:b] for a, b in zip([0] + starts, starts + [len(lines)])]
             if starts else [lines])
    out: List[str] = []
    cur: List[str] = []
    for part in parts:
        text = "\n".join(part).strip("\n")
        if len(text) > cap:
            if cur:
                out.append("\n".join(cur))
                cur = []
            out.extend(_pack_lines(part, cap))
            continue
        if cur and len("\n".join(cur)) + 1 + len(text) > cap:
            out.append("\n".join(cur))
            cur = []
        cur.append(text)
    if cur:
        out.append("\n".join(cur))
    return [p if i == 0 else f"{label}\n{p}" for i, p in enumerate(out)]


#: Objects under this size (a sequence, an index, a synonym) are packed
#: together; anything bigger gets a chunk of its own, so a citation names one
#: table or one procedure rather than a neighbourhood.
SQL_SMALL_OBJECT = 400


def _chunk_sql(text: str, cap: int = CODE_CHARS) -> List[str]:
    """One chunk per object; consecutive small objects share a chunk up to
    *cap*; an object over *cap* is cut at its members, never mid-statement."""
    out: List[str] = []
    buf: List[str] = []
    for obj in _sql_objects(text):
        body = "\n".join(obj).strip("\n")
        if len(body) >= SQL_SMALL_OBJECT:
            if buf:
                out.append("\n\n".join(buf))
                buf = []
            out.extend(_split_object(obj, cap) if len(body) > cap else [body])
            continue
        if buf and len("\n\n".join(buf)) + 2 + len(body) > cap:
            out.append("\n\n".join(buf))
            buf = []
        buf.append(body)
    if buf:
        out.append("\n\n".join(buf))
    return out


# ── Embedders ────────────────────────────────────────────────────────────────

_TOKEN = re.compile(r"[a-z0-9_]+")


def _tokenize(text: str) -> List[str]:
    return _TOKEN.findall(text.lower())


class Embedder(Protocol):
    """Maps text to a fixed-length, L2-normalised vector."""

    name: str
    dim: int

    def embed(self, texts: Sequence[str]) -> List[List[float]]: ...


def _l2_normalise(vec: List[float]) -> List[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [v / norm for v in vec]


class HashingEmbedder:
    """Deterministic, dependency-free embedder (the always-available floor).

    Feature-hashing bag of word + bigram tokens into a fixed number of buckets,
    with a signed hash to reduce collisions, then L2-normalised. Uses an MD5
    digest (not Python's per-process-salted ``hash()``) so the same text embeds
    identically across processes and runs — required for a persisted index.

    It is no MiniLM, but for a tight, jargon-heavy domain corpus (Oracle→PG
    quirks, our own docs) lexical overlap retrieves the right chunk the vast
    majority of the time, and it never phones home.
    """

    #: Cosine here is word overlap again, so it adds nothing to the gate.
    semantic = False

    def __init__(self, dim: int = 512) -> None:
        self.name = f"hashing-v1-{dim}"
        self.dim = dim

    def _features(self, text: str) -> List[str]:
        toks = _tokenize(text)
        bigrams = [f"{a}_{b}" for a, b in zip(toks, toks[1:])]
        return toks + bigrams

    def _embed_one(self, text: str) -> List[float]:
        vec = [0.0] * self.dim
        for feat in self._features(text):
            digest = hashlib.md5(feat.encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[bucket] += sign
        return _l2_normalise(vec)

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        return [self._embed_one(t) for t in texts]


class MiniLMEmbedder:
    """Local semantic embedder: ``sentence-transformers/all-MiniLM-L6-v2``
    (384-d, CPU, ~90 MB).

    Chosen on kb-eval over the hashing floor (hit@1 73.9→76.1%, recall@5
    89.1→93.5%, MRR 0.805→0.829; paraphrase hit@1 38→50%, recall@5 69→88%)
    and over bge-small-en-v1.5, which only won after tuning the fusion
    weight on the same 57 questions and indexes at half the speed.

    Raises ``ImportError`` when it cannot be used — the package is missing,
    or the model is not on disk and ``allow_download`` is False — which is
    the caller's signal to fall back to :class:`HashingEmbedder`. Nothing is
    fetched from the network unless ``allow_download`` is set.
    """

    MODEL = "sentence-transformers/all-MiniLM-L6-v2"

    #: Cosine reflects meaning, so the evidence gate can use it.
    semantic = True

    def __init__(self, *, allow_download: bool = False) -> None:
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
        except Exception as exc:  # pragma: no cover - optional dep
            raise ImportError(f"sentence-transformers unavailable: {exc}") from exc
        try:
            self._model = SentenceTransformer(self.MODEL, device="cpu",
                                              local_files_only=not allow_download)
        except Exception as exc:
            raise ImportError(f"{self.MODEL} not available locally "
                              f"(python main.py kb-model --download): {exc}") from exc
        self.name = "all-MiniLM-L6-v2"
        # get_embedding_dimension in sentence-transformers >= 6; the old name
        # still exists there but warns.
        dim_of = (getattr(self._model, "get_embedding_dimension", None)
                  or self._model.get_sentence_embedding_dimension)
        self.dim = int(dim_of())

    def embed(self, texts: Sequence[str]) -> List[List[float]]:  # pragma: no cover - optional dep
        vecs = self._model.encode(list(texts), normalize_embeddings=True, batch_size=32)
        return [list(map(float, v)) for v in vecs]


#: ``hashing`` forces the dependency-free floor whatever is installed.
KB_EMBEDDER_ENV = "DBMIGRATE_KB_EMBEDDER"


def get_embedder(prefer_minilm: Optional[bool] = None) -> Embedder:
    """The embedder to use.

    * ``None`` (default): MiniLM when the package is installed *and* the
      model is already on disk; otherwise the hashing floor. Never touches
      the network, so the desktop app behaves the same offline.
    * ``True``: MiniLM, downloading the model if needed (an explicit choice:
      ``kb-model --download``, ``kb-eval --minilm``).
    * ``False``: the hashing floor.
    """
    import os

    if prefer_minilm is not False and os.environ.get(KB_EMBEDDER_ENV, "").lower() != "hashing":
        try:
            return MiniLMEmbedder(allow_download=bool(prefer_minilm))
        except ImportError as exc:
            logger.debug(f"[kb] MiniLM unavailable, using hashing embedder: {exc}")
    return HashingEmbedder()


def reads_meaning(embedder: object) -> bool:
    """True when *embedder*'s cosine measures meaning rather than word
    overlap, so :data:`MIN_SEMANTIC_SUPPORT` applies. Unknown embedders are
    treated as lexical: the gate then behaves exactly as it did before."""
    return bool(getattr(embedder, "semantic", False))


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity of two equal-length vectors (already L2-normalised in
    our pipeline, so this is just the dot product, but we stay general)."""
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


# ── Persistent vector store ──────────────────────────────────────────────────

class StoredRow(NamedTuple):
    """One persisted chunk. ``vec`` is None when the store searches server-side
    and the embedding has not been fetched."""

    row_id: int
    doc_id: str
    source: str
    title: str
    text: str
    vec: Optional[List[float]]
    project: str = ""
    db_version: str = ""
    acl: str = PUBLIC_ACL


class ChunkRow(NamedTuple):
    """One chunk to write."""

    doc_id: str
    source: str
    title: str
    text: str
    vec: List[float]
    project: str = ""
    db_version: str = ""
    acl: str = PUBLIC_ACL


class DocRecord(NamedTuple):
    """What the store remembers per document: enough to tell, without
    re-reading or re-embedding anything, whether it changed."""

    doc_id: str
    doc_hash: str
    project: str = ""


#: Store layout version. A store written under another one is rebuilt.
KB_SCHEMA = "2"


class KBStore(Protocol):
    """What :class:`KnowledgeBase` needs from a store.

    A store with ``server_side = True`` also implements ``candidates()`` and
    ``vectors()``: it generates the candidate pool itself (nearest neighbours
    plus full-text matches, both already restricted to the query's
    :class:`Scope`) so the embeddings never have to be held in memory.
    Scoring, MMR and the coverage gate stay in Python either way, so
    ``kb-eval`` measures every backend on the same terms.
    """

    server_side: bool

    def get_meta(self, key: str) -> Optional[str]: ...
    def doc_records(self) -> Dict[str, DocRecord]: ...
    def replace_all(self, *, embedder: str, rows: Iterable[ChunkRow],
                    docs: Iterable[DocRecord]) -> None: ...
    def upsert_docs(self, *, rows: Iterable[ChunkRow], docs: Iterable[DocRecord],
                    remove: Iterable[str]) -> None: ...
    def load_rows(self, *, with_vectors: bool = True) -> List[StoredRow]: ...
    def count(self) -> int: ...


class VectorStore:
    """SQLite-backed chunk + embedding store under ``~/.dbmigratepro/kb/``.

    The zero-setup default for the desktop app. Small by design (thousands of
    chunks at most): we persist for warm startup and rank in memory. ``meta``
    holds the embedder name and layout version; ``docs`` holds one content
    hash per document, so a changed document is re-cut and re-embedded alone.
    :class:`ai.copilot.kb_pg.PgVectorStore` is the server-side alternative.
    """

    server_side = False

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Open, commit on success, and *close*. ``with sqlite3.connect()``
        alone only commits — every call leaked an open handle, which on
        Windows keeps the index file locked until garbage collection."""
        cx = sqlite3.connect(str(self.db_path))
        try:
            with cx:
                yield cx
        finally:
            cx.close()

    _CHUNK_COLS = {"id", "doc_id", "source", "title", "text", "vec",
                   "project", "db_version", "acl"}

    def _init_schema(self) -> None:
        with self._connect() as cx:
            cx.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            cols = {row[1] for row in cx.execute("PRAGMA table_info(chunks)")}
            if cols and not self._CHUNK_COLS <= cols:
                # Written by an older layout (no tags, no per-document
                # hashes). It is a cache of the corpus, so drop it and let
                # the next index() rebuild rather than migrate it.
                cx.execute("DROP TABLE chunks")
                cx.execute("DROP TABLE IF EXISTS docs")
                cx.execute("DELETE FROM meta")
            cx.execute(
                "CREATE TABLE IF NOT EXISTS chunks ("
                "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "  doc_id TEXT NOT NULL, source TEXT, title TEXT, text TEXT, vec TEXT,"
                "  project TEXT NOT NULL DEFAULT '', db_version TEXT NOT NULL DEFAULT '',"
                f"  acl TEXT NOT NULL DEFAULT '{PUBLIC_ACL}')")
            cx.execute("CREATE INDEX IF NOT EXISTS chunks_doc ON chunks (doc_id)")
            cx.execute(
                "CREATE TABLE IF NOT EXISTS docs ("
                "  doc_id TEXT PRIMARY KEY, doc_hash TEXT NOT NULL,"
                "  project TEXT NOT NULL DEFAULT '')")

    def get_meta(self, key: str) -> Optional[str]:
        with self._connect() as cx:
            row = cx.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def doc_records(self) -> Dict[str, DocRecord]:
        with self._connect() as cx:
            rows = cx.execute("SELECT doc_id, doc_hash, project FROM docs").fetchall()
        return {d: DocRecord(d, h, p) for (d, h, p) in rows}

    @staticmethod
    def _insert(cx: sqlite3.Connection, rows: Iterable[ChunkRow],
                docs: Iterable[DocRecord]) -> None:
        cx.executemany(
            "INSERT INTO chunks (doc_id, source, title, text, vec, project, db_version, acl) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ((r.doc_id, r.source, r.title, r.text, json.dumps(r.vec),
              r.project, r.db_version, r.acl) for r in rows))
        cx.executemany("INSERT OR REPLACE INTO docs (doc_id, doc_hash, project) VALUES (?, ?, ?)",
                       (tuple(d) for d in docs))

    def replace_all(self, *, embedder: str, rows: Iterable[ChunkRow],
                    docs: Iterable[DocRecord]) -> None:
        """Atomically swap the whole index (new store, new embedder, new
        layout, or ``force``)."""
        with self._connect() as cx:
            cx.execute("DELETE FROM chunks")
            cx.execute("DELETE FROM docs")
            self._insert(cx, rows, docs)
            cx.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('embedder', ?)", (embedder,))
            cx.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema', ?)", (KB_SCHEMA,))

    def upsert_docs(self, *, rows: Iterable[ChunkRow], docs: Iterable[DocRecord],
                    remove: Iterable[str]) -> None:
        """In one transaction: drop every chunk of the documents in *remove*
        (changed or gone), then write the new chunks. A changed document is
        replaced, never duplicated — two versions of one answer in the store
        is what the spec's "invalidate stale chunks" rules out."""
        gone = [(d,) for d in dict.fromkeys(remove)]
        with self._connect() as cx:
            cx.executemany("DELETE FROM chunks WHERE doc_id = ?", gone)
            cx.executemany("DELETE FROM docs WHERE doc_id = ?", gone)
            self._insert(cx, rows, docs)

    def load_rows(self, *, with_vectors: bool = True) -> List[StoredRow]:
        """Every chunk, in index order."""
        vec_col = "vec" if with_vectors else "NULL"
        with self._connect() as cx:
            rows = cx.execute(
                f"SELECT id, doc_id, source, title, text, {vec_col}, project, db_version, acl "
                "FROM chunks ORDER BY id").fetchall()
        return [StoredRow(i, d or "", s, t, txt, json.loads(v) if v else None, p, dbv, a)
                for (i, d, s, t, txt, v, p, dbv, a) in rows]

    def count(self) -> int:
        with self._connect() as cx:
            return int(cx.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])


# ── Maximal Marginal Relevance ───────────────────────────────────────────────

def _mmr(query_vec: List[float], candidates: List[tuple], k: int,
         lambda_mult: float) -> List[int]:
    """Select up to *k* candidate indices balancing query-relevance against
    redundancy. ``candidates`` are (index, vec, query_sim). Returns indices in
    selection order. Standard MMR (Carbonell & Goldstein, 1998)."""
    selected: List[int] = []
    remaining = list(range(len(candidates)))
    sims_to_query = {i: candidates[i][2] for i in remaining}
    # Max similarity of each remaining candidate to anything selected so far,
    # updated with only the newest pick each round. Recomputing it against
    # every selected item every round made MMR O(k^2 * pool) cosines: 72s for
    # one kb-eval run at k=30. None = nothing selected yet (redundancy 0).
    redundancy: Dict[int, Optional[float]] = {i: None for i in remaining}

    while remaining and len(selected) < k:
        best_i, best_score = remaining[0], -2.0
        for i in remaining:
            red = redundancy[i]
            score = lambda_mult * sims_to_query[i] - (1.0 - lambda_mult) * (red or 0.0)
            if score > best_score:
                best_i, best_score = i, score
        selected.append(best_i)
        remaining.remove(best_i)
        if len(selected) < k:
            newest = candidates[best_i][1]
            for i in remaining:
                c = cosine(candidates[i][1], newest)
                red = redundancy[i]
                redundancy[i] = c if red is None else max(red, c)
    return selected


# ── Knowledge base ───────────────────────────────────────────────────────────

def default_kb_dir() -> Path:
    return Path.home() / ".dbmigratepro" / "kb"


def _doc_id_of(chunk_id: str) -> str:
    """``"blog:some-slug#3"`` → ``"blog:some-slug"``; ``""`` for a row
    persisted before chunks remembered their document."""
    doc_id = chunk_id.rsplit("#", 1)[0]
    return "" if doc_id == "row" else doc_id


def doc_hash(doc: Document) -> str:
    """Content hash of everything that decides a document's chunks: its text,
    its tags and the chunker version. The embedder is checked separately — a
    new one invalidates every document at once."""
    h = hashlib.sha256()
    for part in (CHUNKER_VERSION, doc.kind, doc.source, doc.title, doc.project,
                 doc.db_version, doc.acl, doc.text):
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()


#: How many candidates a server-side store proposes per branch (nearest and
#: literal), as a multiple of the final fused pool. 4 was exact for the
#: original corpus; with the PostgreSQL manual added (~1,800 sections) the
#: pgvector path ranked differently from the in-memory one (MRR 0.742 vs
#: 0.747) until 12 — the smallest factor that restores exact parity.
SERVER_POOL_FACTOR = 12

#: A term in more than this share of chunks is too common to propose
#: full-text candidates on its own (it still counts in BM25 and coverage).
COMMON_TERM_SHARE = 0.5


class KnowledgeBase:
    """Index a corpus once, then answer ``query()`` with the top-k chunks."""

    def __init__(self, embedder: Optional[Embedder] = None,
                 store: Optional[KBStore] = None,
                 db_path: Optional[Path] = None) -> None:
        self.embedder: Embedder = embedder or get_embedder()
        self.store: KBStore = store or VectorStore(db_path or (default_kb_dir() / "kb.sqlite"))
        self._chunks: List[Chunk] = []
        #: Per chunk; None until fetched when the store searches server-side.
        self._vecs: List[Optional[List[float]]] = []
        self._row_ids: List[int] = []
        self._pos: Dict[int, int] = {}
        self._loaded = False
        self._lex_built = False   # lazy BM25 lexical index (hybrid search)

    @property
    def _server_side(self) -> bool:
        return bool(getattr(self.store, "server_side", False))

    # ── indexing ──────────────────────────────────────────────────────────
    def _embed_rows(self, documents: Sequence[Document], hashes: Dict[str, str]):
        chunks: List[Chunk] = []
        for doc in documents:
            chunks.extend(chunk_document(doc))
        vecs = self.embedder.embed([c.text for c in chunks]) if chunks else []
        rows = [ChunkRow(_doc_id_of(c.chunk_id), c.source, c.title, c.text, v,
                         c.project, c.db_version, c.acl)
                for c, v in zip(chunks, vecs)]
        docs = [DocRecord(d.doc_id, hashes[d.doc_id], d.project) for d in documents]
        return rows, docs

    def index(self, documents: Sequence[Document], *, force: bool = False) -> int:
        """Bring the store in line with *documents*, re-cutting and
        re-embedding only what changed. Returns how many chunks those
        documents occupy.

        * a document whose content hash is unchanged is left alone;
        * a new or changed document is cut and embedded, and its old chunks
          are deleted in the same transaction;
        * a stored document missing from *documents* is deleted — but only
          within the projects this call covers (always the global corpus,
          plus each project that has a document here). Opening project B
          does not throw away project A's index; asking about A never sees
          B's chunks, because queries are scoped.

        A different embedder or store layout, or ``force``, rebuilds
        everything.
        """
        seen: Dict[str, Document] = {}
        for d in documents:
            if d.doc_id in seen:
                raise ValueError(f"duplicate doc_id in corpus: {d.doc_id!r}")
            seen[d.doc_id] = d
        hashes = {d.doc_id: doc_hash(d) for d in documents}
        rebuild = (force
                   or self.store.get_meta("embedder") != self.embedder.name
                   or self.store.get_meta("schema") != KB_SCHEMA)
        if rebuild:
            rows, docs = self._embed_rows(documents, hashes)
            self.store.replace_all(embedder=self.embedder.name, rows=rows, docs=docs)
            logger.info(f"[kb] indexed {len(rows)} chunks from {len(documents)} docs "
                        f"({self.embedder.name})")
        else:
            stored = self.store.doc_records()
            changed = [d for d in documents
                       if d.doc_id not in stored or stored[d.doc_id].doc_hash != hashes[d.doc_id]]
            covered = {""} | {d.project for d in documents}
            gone = [r.doc_id for r in stored.values()
                    if r.doc_id not in hashes and r.project in covered]
            if changed or gone:
                rows, docs = self._embed_rows(changed, hashes)
                self.store.upsert_docs(rows=rows, docs=docs,
                                       remove=gone + [d.doc_id for d in changed])
                logger.info(f"[kb] re-indexed {len(changed)} changed doc(s) "
                            f"({len(rows)} chunks), removed {len(gone)}")
            else:
                logger.debug("[kb] index up to date (cache hit); skipping rebuild")
        # Read back rather than keep what we wrote: the store assigns the row
        # ids a server-side search returns, and a fresh index then behaves
        # exactly like a warm restart.
        self._load_from_store()
        return sum(1 for c in self._chunks if _doc_id_of(c.chunk_id) in hashes)

    def _load_from_store(self) -> None:
        rows = self.store.load_rows(with_vectors=not self._server_side)
        self._chunks = [Chunk(chunk_id=f"{r.doc_id or 'row'}#{i}", source=r.source,
                              title=r.title, text=r.text, project=r.project,
                              db_version=r.db_version, acl=r.acl)
                        for i, r in enumerate(rows)]
        self._vecs = [r.vec for r in rows]
        self._row_ids = [r.row_id for r in rows]
        self._pos = {rid: i for i, rid in enumerate(self._row_ids)}
        self._loaded = True
        self._lex_built = False

    def _fill_vectors(self, positions: Sequence[int]) -> None:
        """Fetch embeddings a server-side store has not handed over yet."""
        missing = [self._row_ids[i] for i in positions if self._vecs[i] is None]
        if not missing:
            return
        for rid, vec in self.store.vectors(missing).items():  # type: ignore[attr-defined]
            pos = self._pos.get(rid)
            if pos is not None:
                self._vecs[pos] = vec

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self._load_from_store()

    # ── lexical (BM25) index for hybrid search ────────────────────────────
    def _ensure_lexical(self) -> None:
        """Build a small in-memory BM25 index over the loaded chunks (lazy)."""
        if self._lex_built:
            return
        self._lex_tf: List[Dict[str, int]] = []
        self._lex_len: List[int] = []
        df: Dict[str, int] = {}
        total = 0
        for c in self._chunks:
            toks = _tokenize(c.text)
            tf: Dict[str, int] = {}
            for t in toks:
                tf[t] = tf.get(t, 0) + 1
            self._lex_tf.append(tf)
            self._lex_len.append(len(toks))
            total += len(toks)
            for t in tf:
                df[t] = df.get(t, 0) + 1
        self._lex_df = df
        self._lex_N = max(1, len(self._chunks))
        self._lex_avgdl = (total / self._lex_N) if self._lex_N else 1.0
        self._lex_built = True

    def _distinctive_terms(self, text: str) -> List[str]:
        """Query terms worth a full-text candidate search: those in at most
        :data:`COMMON_TERM_SHARE` of chunks. The search ORs its terms, so one
        "the" or "we" matched nearly every chunk — 230 of 289 for one kb-eval
        question — and the LIMIT then cut by ts_rank_cd, which is not the
        BM25 the final ranking uses, so answers fell out of the pool
        depending on tie order. Falls back to every term when all are common."""
        self._ensure_lexical()
        toks = list(dict.fromkeys(_tokenize(text)))
        rare = [t for t in toks
                if self._lex_df.get(t, 0) <= COMMON_TERM_SHARE * self._lex_N]
        return rare or toks

    def _idf(self, token: str) -> float:
        n = self._lex_df.get(token, 0)
        return math.log(1.0 + (self._lex_N - n + 0.5) / (n + 0.5))

    def _coverage_scores(self, text: str, cand_idx: Sequence[int]) -> Dict[int, float]:
        """Share of the query's IDF mass each candidate actually contains.

        Unlike the fused ranking score — which is max-normalised per query and
        so always promotes something to ~1.0 — this is absolute and comparable
        between queries, because the denominator is the query's own total IDF
        rather than the best chunk in the pool. That is what lets a caller ask
        "do I have evidence for this at all" and get a usable answer.

        Weighting by IDF is what makes it work: an off-topic question matches
        only on common words, which carry almost no IDF mass, so its coverage
        stays low even when BM25 or cosine happen to look respectable.
        """
        self._ensure_lexical()
        qtoks = set(_tokenize(text))
        if not qtoks:
            return {i: 0.0 for i in cand_idx}
        idf = {t: self._idf(t) for t in qtoks}
        total = sum(idf.values())
        if total <= 0.0:
            return {i: 0.0 for i in cand_idx}
        out: Dict[int, float] = {}
        for i in cand_idx:
            tf = self._lex_tf[i]
            got = sum(w for t, w in idf.items() if tf.get(t, 0))
            out[i] = got / total
        return out

    def _lexical_scores(self, text: str, cand_idx: Sequence[int]) -> Dict[int, float]:
        """Okapi BM25 score of *text* against each candidate chunk."""
        self._ensure_lexical()
        qtoks = set(_tokenize(text))
        k1, b = 1.5, 0.75
        avgdl = self._lex_avgdl or 1.0
        scores: Dict[int, float] = {}
        for i in cand_idx:
            tf = self._lex_tf[i]
            dl = self._lex_len[i] or 1
            s = 0.0
            for t in qtoks:
                f = tf.get(t, 0)
                if not f:
                    continue
                n = self._lex_df.get(t, 0)
                idf = math.log(1.0 + (self._lex_N - n + 0.5) / (n + 0.5))
                s += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / avgdl))
            scores[i] = s
        return scores

    # ── retrieval ─────────────────────────────────────────────────────────
    def query(self, text: str, k: int = 8, *, mmr_lambda: float = 0.5,
              pool: int = 24, alpha: float = 0.5,
              sources: Optional[Iterable[str]] = None,
              scope: Optional[Scope] = None) -> List[Retrieved]:
        """Return up to *k* chunks most relevant to *text*, MMR-diversified.

        **Hybrid retrieval:** fuse vector cosine with a BM25 lexical score.
        ``alpha`` weights vector vs lexical (1.0 → vector-only, 0.0 →
        lexical-only, 0.5 → balanced hybrid). Both score sets are max-normalised
        so the fused score stays in [0, 1]. We keep the top ``pool`` by fused
        score, then run MMR so the final set isn't k near-duplicates.

        **Metadata filtering:** ``sources`` restricts retrieval to chunks whose
        source — or its ``prefix:`` namespace (e.g. ``quirk`` matches
        ``quirk:sequences``) — is in the set.

        **Scope:** ``scope`` (default: global corpus, public ACL) is applied
        before ranking. See :class:`Scope`.
        """
        self._ensure_loaded()
        if not self._chunks:
            return []
        scope = scope or GLOBAL_SCOPE
        srcset = {str(s).lower() for s in sources} if sources is not None else None

        def _in_sources(i: int) -> bool:
            c = self._chunks[i]
            if not scope.admits(c.project, c.acl, c.db_version):
                return False
            src = c.source.lower()
            return srcset is None or src in srcset or src.split(":")[0] in srcset

        qvec = self.embedder.embed([text])[0]
        if self._server_side:
            # The store proposes the pool: nearest neighbours plus literal
            # full-text matches. Everything after this line is the same code
            # the in-memory path runs. Asked for SERVER_POOL_FACTOR x the
            # final pool, because the fused rank is decided here, not there:
            # a chunk with a strong BM25 score can sit outside both the top
            # `pool` by cosine and the top `pool` by ts_rank, and a pool that
            # narrow measurably lost answers (MRR 0.809 → 0.792 on kb-eval).
            ids = self.store.candidates(  # type: ignore[attr-defined]
                qvec, self._distinctive_terms(text), limit=pool * SERVER_POOL_FACTOR,
                sources=sorted(srcset) if srcset is not None else None, scope=scope)
            cand = [self._pos[r] for r in ids if r in self._pos]
            cand = [i for i in cand if _in_sources(i)]
            self._fill_vectors(cand)
            cand = [i for i in cand if self._vecs[i] is not None]
        else:
            cand = [i for i in range(len(self._chunks)) if _in_sources(i)]
        if not cand:
            return []
        vec = {i: max(0.0, cosine(qvec, self._vecs[i])) for i in cand}
        lex = self._lexical_scores(text, cand) if alpha < 1.0 else {}
        vmax = max(vec.values(), default=0.0) or 1.0
        lmax = max(lex.values(), default=0.0) or 1.0
        fused = {
            i: alpha * (vec[i] / vmax) + (1.0 - alpha) * (lex.get(i, 0.0) / lmax)
            for i in cand
        }
        ranked = sorted((i for i in cand if fused[i] > 0.0),
                        key=lambda i: fused[i], reverse=True)[:pool]
        if not ranked:
            return []
        candidates = [(i, self._vecs[i], fused[i]) for i in ranked]
        order = _mmr(qvec, candidates, k=k, lambda_mult=mmr_lambda)
        if self._lacks_semantic_support(max(vec.values(), default=0.0)):
            # Words match somewhere, but nothing in the pool is about this
            # question: report no evidence so every gate declines it.
            cov: Dict[int, float] = {}
        else:
            cov = self._coverage_scores(text, [c[0] for c in candidates])
        out: List[Retrieved] = []
        for sel in order:
            idx, _vec, sc = candidates[sel]
            c = self._chunks[idx]
            out.append(Retrieved(source=c.source, title=c.title, text=c.text,
                                 score=float(min(sc, 1.0)),
                                 coverage=float(cov.get(idx, 0.0)),
                                 doc_id=_doc_id_of(c.chunk_id)))
        return out

    def best_coverage(self, text: str, *, scope: Optional[Scope] = None) -> float:
        """The strongest absolute evidence the visible corpus holds for *text*.

        Answers "is this question in scope" without committing to an answer,
        and over everything *scope* may see rather than a retrieved subset, so
        a caller can decline before it starts quoting.
        """
        self._ensure_loaded()
        scope = scope or GLOBAL_SCOPE
        visible = [i for i, c in enumerate(self._chunks)
                   if scope.admits(c.project, c.acl, c.db_version)]
        if not visible:
            return 0.0
        if reads_meaning(self.embedder) and self._lacks_semantic_support(
                self._semantic_support(text, visible, scope)):
            return 0.0
        cov = self._coverage_scores(text, visible)
        return max(cov.values(), default=0.0)

    def _lacks_semantic_support(self, best_cosine: float) -> bool:
        return reads_meaning(self.embedder) and best_cosine < MIN_SEMANTIC_SUPPORT

    def _semantic_support(self, text: str, visible: Sequence[int],
                          scope: Scope) -> float:
        """Best cosine between *text* and any chunk *scope* can see. A
        server-side store proposes its nearest neighbours instead of every
        vector being pulled across."""
        qvec = self.embedder.embed([text])[0]
        if self._server_side:
            ids = self.store.candidates(  # type: ignore[attr-defined]
                qvec, self._distinctive_terms(text), limit=24 * SERVER_POOL_FACTOR,
                sources=None, scope=scope)
            pool = [self._pos[r] for r in ids if r in self._pos]
            self._fill_vectors(pool)
        else:
            pool = list(visible)
        return max((cosine(qvec, self._vecs[i]) for i in pool
                    if self._vecs[i] is not None), default=0.0)

    def evidence_context(self, query: str, k: int = 5, *,
                         scope: Optional[Scope] = None) -> str:
        """The ``query_kb`` tool result: a ``<context>`` block of the hits that
        clear :data:`MIN_COVERAGE`, or an explicit "the corpus is silent".

        Retrieval always returns its best effort, so hits exist for any query
        at all — including one the corpus knows nothing about. Handing those
        back as ``<context>`` presents them to the model as evidence, and the
        ranking score cannot filter them because it is max-normalised per
        query ("what is the capital of France" scored 0.926). Every adapter
        goes through here so none can skip the gate.
        """
        strong = [h for h in self.query(query, k=k, scope=scope) if h.coverage >= MIN_COVERAGE]
        if not strong:
            return (
                f"No knowledge-base match for: {query!r} — the corpus has "
                f"nothing covering it. Do not treat this as a negative "
                f"finding about the database; it only means the knowledge "
                f"base is silent."
            )
        return self.format_context(strong)

    @staticmethod
    def format_context(retrieved: Sequence[Retrieved], max_chars: int = 2000) -> str:
        """Render retrieved chunks as a single ``<context>`` block for the prompt
        (or the tool result), trimmed to a rough token budget (~2k chars)."""
        if not retrieved:
            return ""
        parts: List[str] = ["<context>"]
        used = 0
        for r in retrieved:
            block = f"[{r.title}]\n{r.text}"
            if used + len(block) > max_chars and used > 0:
                break
            parts.append(block)
            used += len(block)
        parts.append("</context>")
        return "\n\n".join(parts)


# ── Default corpus assembly ──────────────────────────────────────────────────

def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _quirk_documents() -> List[Document]:
    """One document per curated Oracle→PG quirk (the deterministic registry)."""
    try:
        from ai.local.rules_fallback import KNOWLEDGE
    except Exception as exc:  # pragma: no cover - import-env dependent
        logger.debug(f"[kb] rules_fallback unavailable: {exc}")
        return []
    docs: List[Document] = []
    for entry in KNOWLEDGE:
        if "meta" in entry.tags:        # skip greeting/capabilities — not knowledge
            continue
        title = entry.name.replace("_", " ").title()
        docs.append(Document(
            doc_id=f"quirk:{entry.name}",
            source=f"quirk:{entry.name}",
            title=f"Oracle→PostgreSQL: {title}",
            text=entry.answer,
        ))
    return docs


def _markdown_documents() -> List[Document]:
    """Index local migration docs we ship (architecture guide, etc.)."""
    root = _repo_root() / "docs"
    wanted = ["ARCHITECTURE_GUIDE.md", "ARCHITECTURE_SELF_DRIVING.md"]
    docs: List[Document] = []
    for name in wanted:
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception as exc:  # pragma: no cover
            logger.debug(f"[kb] could not read {path}: {exc}")
            continue
        docs.append(Document(
            doc_id=f"doc:{name}",
            source=f"doc:{name}",
            title=name.replace(".md", "").replace("_", " ").title(),
            text=text,
            kind="markdown",
        ))
    return docs


def _blog_documents() -> List[Document]:
    """Our own published articles: title, excerpt and the full body.

    Bodies come from the website's JSX (:mod:`ai.copilot.blog_text`); until
    that existed only the title and excerpt were indexed, and the prose
    chunker could cut the title into a chunk of its own — a stub that won
    near-ties on BM25 length normalisation. A post whose body cannot be read
    still contributes its excerpt."""
    try:
        from ai.training.corpus_sources import blog_posts
        from .blog_text import article_bodies
    except Exception as exc:  # pragma: no cover
        logger.debug(f"[kb] blog corpus unavailable: {exc}")
        return []
    bodies = article_bodies()
    # Keyed by slug, not position: posts.ts is newest-first, so a positional
    # id shifted every time a post was published — and silently broke any
    # label, citation or eval that pointed at one.
    return [
        Document(
            doc_id=f"blog:{p.slug}",
            source="blog",
            title=p.title,
            text=f"# {p.title}\n\n{p.excerpt}\n\n{bodies.get(p.slug, '')}".strip(),
            kind="markdown",
        )
        for p in blog_posts()
    ]


def _catalog_documents() -> List[Document]:
    """One document per entry of the conversion issue catalog
    (schema/conversion_catalog.py): the Oracle construct, its PostgreSQL
    mapping, the status measured by scripts/catalog_check.py and the sources.
    The copilot answers "how is X converted?" from these verified entries."""
    try:
        from schema.conversion_catalog import BEHAVIOUR_DIFFERS, CATALOG, SOURCES, entry_docs
    except Exception as exc:  # pragma: no cover
        logger.debug(f"[kb] conversion catalog unavailable: {exc}")
        return []
    import json
    measured = {}
    results = _repo_root() / "docs" / "conversion" / "catalog_results.json"
    try:
        measured = {r["id"]: r for r in json.loads(results.read_text(encoding="utf-8"))}
    except Exception:
        pass
    labels = {"auto": "converted automatically", "partial": "converted with limits",
              "open": "known gap, being fixed", "manual": "needs a design decision",
              "fails": "fails today", "unchecked": "converted, not compiled"}
    docs: List[Document] = []
    for e in CATALOG:
        m = measured.get(e["id"], {})
        # Phrased the way the question is asked ("how do you convert X").
        lines = [f"# How Oracle {e['title']} is converted to PostgreSQL ({e['id']}, {e['area']})", "",
                 f"Oracle {e['title']} converts to PostgreSQL as: {e['postgres']}."]
        if m.get("status"):
            lines.append(f"DBMigrateAIPro status: {labels.get(m['status'], m['status'])}"
                         + (f" — {m['note']}" if m.get("note") else "") + ".")
        if e["id"] in BEHAVIOUR_DIFFERS:
            lines.append(f"Behaviour difference: {BEHAVIOUR_DIFFERS[e['id']]}.")
        if not e["oracle"].upper().startswith("BEGIN NULL;"):
            lines += ["", "Oracle example:", "```sql", e["oracle"], "```"]
        lines += ["", "Sources: " + "; ".join(SOURCES[s].split(" (")[0] for s in e["sources"]) + "."]
        refs = entry_docs(e)
        if refs:
            lines.append("Official reference: " + "; ".join(f"{t} <{u}>" for t, u in refs))
        docs.append(Document(
            doc_id=f"catalog:{e['id']}",
            source=f"catalog:{e['id']}",
            title=f"Oracle→PostgreSQL: {e['title']}",
            text="\n".join(lines),
            kind="markdown",
        ))
    return docs


def _postgres_doc_documents() -> List[Document]:
    """The PostgreSQL manual, one document per section, extracted from the
    official PDF by scripts/ingest_pg_docs.py (PostgreSQL License). Each cites
    its section and page so an answer can point at the exact place."""
    import gzip
    import json
    path = Path(__file__).resolve().parent / "corpus" / "postgresql.jsonl.gz"
    if not path.is_file():
        return []
    docs: List[Document] = []
    try:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                docs.append(Document(
                    doc_id=r["id"],
                    source=f"PostgreSQL {r['version']} documentation §{r['section']} (p. {r['page']})",
                    title=r["title"],
                    text=r["text"],
                    db_version=f"postgresql-{r['version'].split('.')[0]}",
                ))
    except Exception as exc:  # pragma: no cover
        logger.debug(f"[kb] PostgreSQL docs corpus unreadable: {exc}")
    return docs


#: A frozen copy of the default corpus, written by the pip package build
#: (packages/dbmigrateai). An installed package has no docs/, website or
#: catalog results beside it, so it reads the corpus as it was at build time.
#: Absent in the repository, where the live sources are read instead.
CORPUS_SNAPSHOT = Path(__file__).resolve().parent / "corpus" / "snapshot.jsonl.gz"

_DOC_FIELDS = ("doc_id", "source", "title", "text", "kind", "project", "db_version", "acl")


def write_corpus_snapshot(path: Path, docs: Optional[List[Document]] = None) -> int:
    """Freeze the default corpus to *path* (gzip JSONL). Returns the count."""
    import gzip
    docs = gather_default_corpus() if docs is None else docs
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for d in docs:
            fh.write(json.dumps({f: getattr(d, f) for f in _DOC_FIELDS}, ensure_ascii=False) + "\n")
    return len(docs)


def read_corpus_snapshot(path: Path) -> List[Document]:
    import gzip
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        return [Document(**{k: v for k, v in json.loads(line).items() if k in _DOC_FIELDS})
                for line in fh if line.strip()]


def gather_default_corpus() -> List[Document]:
    """The static corpus DBMigrateAIPro indexes at startup (design §8).

    Quirk registry + shipped architecture docs + our published blog. Whitepapers
    (.docx) and the project-dynamic assessment/gap reports are folded in by the
    live adapter when a project is open; this is the always-present base."""
    if CORPUS_SNAPSHOT.is_file():
        try:
            return read_corpus_snapshot(CORPUS_SNAPSHOT)
        except Exception as exc:  # pragma: no cover - a damaged install
            logger.warning(f"[kb] corpus snapshot unreadable ({exc}); reading live sources")
    docs = (_quirk_documents() + _markdown_documents() + _blog_documents() + _catalog_documents()
            + _postgres_doc_documents())
    logger.debug(f"[kb] gathered {len(docs)} corpus documents")
    return docs


#: Environment variable naming the PostgreSQL + pgvector knowledge store. Read
#: from the environment, never a config file: the DSN can carry a password,
#: and the spec keeps the knowledge store on its own credentials, apart from
#: any database being migrated.
KB_DSN_ENV = "DBMIGRATE_KB_DSN"


def default_store(db_path: Optional[Path] = None) -> KBStore:
    """pgvector when ``DBMIGRATE_KB_DSN`` is set and reachable, else SQLite.

    A misconfigured or unreachable knowledge store must not take the
    assistant down mid-conversation, so failure degrades to the local store
    with a warning that says why.
    """
    import os

    dsn = os.environ.get(KB_DSN_ENV, "").strip()
    if dsn:
        try:
            from .kb_pg import PgVectorStore
            return PgVectorStore(dsn)
        except Exception as exc:
            logger.warning(f"[kb] {KB_DSN_ENV} is set but the pgvector store is "
                           f"unusable ({exc}); using the local SQLite store")
    return VectorStore(db_path or (default_kb_dir() / "kb.sqlite"))


def build_default_kb(*, prefer_minilm: Optional[bool] = None, db_path: Optional[Path] = None,
                     force: bool = False, store: Optional[KBStore] = None) -> KnowledgeBase:
    """Construct + index the default knowledge base. Cheap on warm cache."""
    kb = KnowledgeBase(embedder=get_embedder(prefer_minilm=prefer_minilm),
                       store=store or default_store(db_path))
    kb.index(gather_default_corpus(), force=force)
    return kb
