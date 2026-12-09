"""
PostgreSQL + pgvector knowledge store (v2.0 agent spec §1).

The spec's knowledge store: "PostgreSQL + pgvector for embeddings · a
full-text index for exact names and error codes, because ``ORA-01031`` must
match literally and a vector search will not do that reliably."

This store generates the *candidate pool* server-side from two indexes:

  * **HNSW over the embeddings** (cosine) — the nearest chunks by meaning, as
    far as the embedder can see meaning;
  * **GIN over a ``simple`` tsvector** — chunks containing the query's terms
    literally. ``simple`` rather than ``english``: stemming and stop-word
    removal suit prose, not identifiers. ``simple`` keeps every token as
    written, so ``ORA-12899`` is indexed as ``ora-12899``, ``ora`` and
    ``12899`` and the code a user pastes matches the code in the chunk.

Both are restricted to the query's :class:`~ai.copilot.kb.Scope` (project,
ACL, DB version) in the WHERE clause, so another project's chunks never enter
the pool. The union goes back to :class:`ai.copilot.kb.KnowledgeBase`, which
scores, diversifies and gates it with the same code the SQLite store uses — so
``kb-eval --kb-dsn`` measures this backend against the same baseline.

Kept apart from migrated business data, per the spec: its own schema, and in
practice its own database and credentials, supplied through
``DBMIGRATE_KB_DSN`` and never through a config file.

Requires psycopg 3 and a server with the ``vector`` extension available.
"""

from __future__ import annotations

import json
import re
from typing import Dict, Iterable, List, Optional, Sequence

from loguru import logger

from .kb import (GLOBAL_SCOPE, KB_SCHEMA, PUBLIC_ACL, ChunkRow, DocRecord, Scope,
                 StoredRow)

_IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_TERM = re.compile(r"^[a-z0-9_]+$")


class PgVectorUnavailable(RuntimeError):
    """The server cannot provide pgvector (not installed, or no privilege)."""


def vector_literal(vec: Sequence[float]) -> str:
    """pgvector's text form, ``[0.1,-0.2,...]``. Sent as a bound parameter and
    cast server-side, so no adapter package is needed."""
    return "[" + ",".join(repr(float(x)) for x in vec) + "]"


def tsquery_any(terms: Sequence[str]) -> Optional[str]:
    """An OR-query over the caller's terms, for ``to_tsquery('simple', …)``.

    OR, not AND: this generates candidates, and a chunk matching any
    distinctive term is worth scoring. Only ``[a-z0-9_]+`` terms are accepted
    — they are what :func:`ai.copilot.kb._tokenize` produces, and anything
    else could carry tsquery operators. Still passed as a bound parameter.
    """
    seen: List[str] = []
    for t in terms:
        if _TERM.match(t) and t not in seen:
            seen.append(t)
    return " | ".join(seen) if seen else None


class PgVectorStore:
    """Knowledge store in PostgreSQL. Implements the ``KBStore`` protocol with
    server-side candidate generation."""

    server_side = True

    def __init__(self, dsn: str, *, schema: str = "dbm_kb", connect=None) -> None:
        if not _IDENT.match(schema):
            raise ValueError(f"invalid schema name: {schema!r}")
        self.dsn = dsn
        self.schema = schema
        self._connect_fn = connect
        self._init_schema()

    # ── connection ────────────────────────────────────────────────────────
    def _connect(self):
        if self._connect_fn is not None:
            return self._connect_fn(self.dsn)
        import psycopg
        return psycopg.connect(self.dsn, connect_timeout=10)

    def _t(self, name: str) -> str:
        return f'"{self.schema}"."{name}"'

    def _init_schema(self) -> None:
        with self._connect() as cx:
            # Checked before anything is created: the corpus is UTF-8 prose
            # (arrows, dashes, quotes) that a WIN1252 or SQL_ASCII database
            # cannot hold, and the failure would otherwise surface mid-index
            # as a client-side encode error.
            enc = cx.execute("SHOW server_encoding").fetchone()[0]
            if str(enc).upper().replace("-", "") != "UTF8":
                raise PgVectorUnavailable(
                    f"the knowledge-store database uses {enc} encoding; it must be "
                    f"UTF8. Create a dedicated one with: CREATE DATABASE dbm_kb "
                    f"ENCODING 'UTF8' TEMPLATE template0")
            avail = cx.execute(
                "SELECT installed_version IS NOT NULL, default_version IS NOT NULL "
                "FROM pg_available_extensions WHERE name = 'vector'").fetchone()
            if not avail or not avail[1]:
                raise PgVectorUnavailable(
                    "the pgvector extension is not installed on this PostgreSQL "
                    "server (no 'vector' in pg_available_extensions)")
            if not avail[0]:
                try:
                    cx.execute("CREATE EXTENSION IF NOT EXISTS vector")
                except Exception as exc:
                    raise PgVectorUnavailable(
                        f"pgvector is available but could not be enabled: {exc}. "
                        f"A superuser can run CREATE EXTENSION vector once.") from exc
            cx.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            cx.execute(f"CREATE TABLE IF NOT EXISTS {self._t('meta')} "
                       "(key text PRIMARY KEY, value text)")
            cx.execute(f"CREATE TABLE IF NOT EXISTS {self._t('docs')} "
                       "(doc_id text PRIMARY KEY, doc_hash text NOT NULL, "
                       "project text NOT NULL DEFAULT '')")

    # ── KBStore protocol ──────────────────────────────────────────────────
    def get_meta(self, key: str) -> Optional[str]:
        with self._connect() as cx:
            row = cx.execute(f"SELECT value FROM {self._t('meta')} WHERE key = %s",
                             (key,)).fetchone()
        return row[0] if row else None

    def doc_records(self) -> Dict[str, DocRecord]:
        with self._connect() as cx:
            rows = cx.execute(
                f"SELECT doc_id, doc_hash, project FROM {self._t('docs')}").fetchall()
        return {d: DocRecord(d, h, p) for (d, h, p) in rows}

    def count(self) -> int:
        with self._connect() as cx:
            if not self._has_chunks(cx):
                return 0
            return int(cx.execute(f"SELECT count(*) FROM {self._t('chunks')}").fetchone()[0])

    def _has_chunks(self, cx) -> bool:
        return cx.execute("SELECT to_regclass(%s) IS NOT NULL",
                          (f"{self.schema}.chunks",)).fetchone()[0]

    def _insert(self, cx, rows: List[ChunkRow], docs: Iterable[DocRecord]) -> None:
        docs = [tuple(d) for d in docs]
        with cx.cursor() as cur:
            if rows:
                cur.executemany(
                    f"INSERT INTO {self._t('chunks')} "
                    "(doc_id, source, title, text, embedding, project, db_version, acl) "
                    "VALUES (%s, %s, %s, %s, %s::vector, %s, %s, %s)",
                    [(r.doc_id, r.source, r.title, r.text, vector_literal(r.vec),
                      r.project, r.db_version, r.acl) for r in rows])
            if docs:
                cur.executemany(
                    f"INSERT INTO {self._t('docs')} (doc_id, doc_hash, project) "
                    "VALUES (%s, %s, %s) ON CONFLICT (doc_id) DO UPDATE "
                    "SET doc_hash = EXCLUDED.doc_hash, project = EXCLUDED.project", docs)

    def replace_all(self, *, embedder: str, rows: Iterable[ChunkRow],
                    docs: Iterable[DocRecord]) -> None:
        """Rebuild the chunk table in one transaction. Readers keep seeing the
        old index until commit. The table is recreated rather than truncated
        because the vector column's dimension follows the embedder."""
        rows = list(rows)
        dim = len(rows[0].vec) if rows else 1
        chunks = self._t("chunks")
        with self._connect() as cx:
            with cx.transaction():
                cx.execute(f"DROP TABLE IF EXISTS {chunks}")
                cx.execute(f"DELETE FROM {self._t('docs')}")
                cx.execute(
                    f"CREATE TABLE {chunks} ("
                    "  id bigserial PRIMARY KEY,"
                    "  doc_id text NOT NULL,"
                    "  source text NOT NULL,"
                    "  title text NOT NULL,"
                    "  text text NOT NULL,"
                    f"  embedding vector({int(dim)}) NOT NULL,"
                    "  project text NOT NULL DEFAULT '',"
                    "  db_version text NOT NULL DEFAULT '',"
                    f"  acl text NOT NULL DEFAULT '{PUBLIC_ACL}',"
                    "  tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', text)) STORED)")
                self._insert(cx, rows, docs)
                cx.execute(f"CREATE INDEX ON {chunks} USING hnsw (embedding vector_cosine_ops)")
                cx.execute(f"CREATE INDEX ON {chunks} USING gin (tsv)")
                cx.execute(f"CREATE INDEX ON {chunks} (source)")
                cx.execute(f"CREATE INDEX ON {chunks} (doc_id)")
                cx.execute(f"CREATE INDEX ON {chunks} (project)")
                for k, v in (("embedder", embedder), ("dim", str(dim)), ("schema", KB_SCHEMA)):
                    cx.execute(
                        f"INSERT INTO {self._t('meta')} (key, value) VALUES (%s, %s) "
                        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, v))
        logger.info(f"[kb-pg] indexed {len(rows)} chunks into {self.schema}.chunks (dim {dim})")

    def upsert_docs(self, *, rows: Iterable[ChunkRow], docs: Iterable[DocRecord],
                    remove: Iterable[str]) -> None:
        """Replace the chunks of changed documents and drop those of removed
        ones, in one transaction. The HNSW and GIN indexes are maintained in
        place, so nothing else is rebuilt."""
        gone = list(dict.fromkeys(remove))
        with self._connect() as cx:
            with cx.transaction():
                if gone:
                    cx.execute(f"DELETE FROM {self._t('chunks')} WHERE doc_id = ANY(%s)", (gone,))
                    cx.execute(f"DELETE FROM {self._t('docs')} WHERE doc_id = ANY(%s)", (gone,))
                self._insert(cx, list(rows), docs)

    def load_rows(self, *, with_vectors: bool = True) -> List[StoredRow]:
        """Chunk text, identity and tags for the in-process lexical index.
        Embeddings stay in the database unless asked for."""
        with self._connect() as cx:
            if not self._has_chunks(cx):
                return []
            vec_col = "embedding::text" if with_vectors else "NULL"
            rows = cx.execute(
                f"SELECT id, doc_id, source, title, text, {vec_col}, project, db_version, acl "
                f"FROM {self._t('chunks')} ORDER BY id").fetchall()
        return [StoredRow(int(i), d, s, t, txt, json.loads(v) if v else None, p, dbv, a)
                for (i, d, s, t, txt, v, p, dbv, a) in rows]

    # ── server-side search ────────────────────────────────────────────────
    def candidates(self, qvec: Sequence[float], terms: Sequence[str], *, limit: int,
                   sources: Optional[Sequence[str]] = None,
                   scope: Optional[Scope] = None) -> List[int]:
        """Row ids of the ``limit`` nearest chunks by cosine, plus up to
        ``limit`` chunks matching any query term literally — both restricted
        to *scope* first, so another project's chunks never enter the pool."""
        scope = scope or GLOBAL_SCOPE
        conds = ["project = ANY(%s)", "acl = ANY(%s)"]
        cond_args: list = [scope.projects, scope.grants]
        if scope.db_version is not None:
            conds.append("db_version IN ('', %s)")
            cond_args.append(scope.db_version)
        if sources:
            conds.append("(lower(source) = ANY(%s) OR split_part(lower(source), ':', 1) = ANY(%s))")
            cond_args += [list(sources), list(sources)]
        where = "WHERE " + " AND ".join(conds)
        chunks = self._t("chunks")
        # ", id" breaks ties. Sparse embeddings put many chunks at exactly the
        # same distance, and without it which tied rows survive the LIMIT
        # depended on the plan: adding the scope filter changed the plan and
        # moved a kb-eval answer from rank 10 to unranked.
        sql = (f"(SELECT id FROM {chunks} {where} "
               f"ORDER BY embedding <=> %s::vector, id LIMIT %s)")
        args: list = [*cond_args, vector_literal(qvec), int(limit)]
        tsq = tsquery_any(terms)
        if tsq:
            sql += (f" UNION (SELECT id FROM {chunks} {where} AND tsv @@ to_tsquery('simple', %s) "
                    f"ORDER BY ts_rank_cd(tsv, to_tsquery('simple', %s)) DESC, id LIMIT %s)")
            args += [*cond_args, tsq, tsq, int(limit)]
        with self._connect() as cx:
            return [int(r[0]) for r in cx.execute(sql, args).fetchall()]

    def vectors(self, row_ids: Sequence[int]) -> Dict[int, List[float]]:
        if not row_ids:
            return {}
        with self._connect() as cx:
            rows = cx.execute(
                f"SELECT id, embedding::text FROM {self._t('chunks')} WHERE id = ANY(%s)",
                (list(row_ids),)).fetchall()
        return {int(i): json.loads(v) for (i, v) in rows}
