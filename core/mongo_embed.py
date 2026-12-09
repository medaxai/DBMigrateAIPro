"""
Document-target embedding: fold child collections into their parent documents
as nested arrays, driven by the relational source's foreign keys.

This is the fast-follow beyond the flat 1:1 (table→collection) MVP. Instead of
leaving every table as its own collection, a child table is nested inside its
parent as an array field — the idiomatic MongoDB shape for a 1:N relationship.

Auto-detect 1:N rule
--------------------
A table ``child`` is embedded into a table ``parent`` iff ALL of:
  * ``child`` has exactly ONE outgoing foreign key, and it references ``parent``
    (a single, unambiguous owner — a junction/M:N table with 2+ FKs is left
    standalone because "which parent owns it" is undefined and embedding into
    one would double-count),
  * no other migrated table has a foreign key REFERENCING ``child`` (``child`` is
    a leaf — a hub/lookup table referenced by others stays a collection so the
    references remain resolvable),
  * ``parent`` is not ``child`` (self-referential tables stay standalone).

Everything else stays a standalone collection. One level deep only.

The plan is pure and fully unit-testable; ``apply_embeddings`` drives a
connector (mongomock in tests, real MongoDB in production) and is best-effort:
a failure on one embedding is logged and skipped, never fatal. Field names are
lower-cased to match the documents produced by ``arrow_batch_to_documents``.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Embedding:
    """One planned nesting: child collection → array field on parent."""
    child: str            # child collection name (lower-cased)
    parent: str           # parent collection name (lower-cased)
    array_field: str      # field on the parent holding the array of child docs
    parent_key: list      # parent match field(s), lower-cased (FK ref_columns)
    child_key: list       # child field(s) holding the FK, lower-cased (FK columns)
    drop_child: bool = True


@dataclass
class EmbeddingPlan:
    embeddings: list = field(default_factory=list)   # list[Embedding]
    standalone: list = field(default_factory=list)   # list[str] collection names
    skipped: list = field(default_factory=list)      # list[(table, reason)]


def _norm(name: str) -> str:
    """Collection/field naming convention: lower-cased, matching the loaded docs."""
    return str(name).lower()


def plan_embeddings(tables: dict) -> EmbeddingPlan:
    """Decide which child tables nest into which parents (auto-detect 1:N).

    ``tables`` maps a table name to its ``FullTableMeta`` (the same objects the
    engine already fetches). Table names are compared case-insensitively so an
    Oracle FK ``ref_table`` in UPPERCASE resolves against a lower-cased key.

    Returns an :class:`EmbeddingPlan`.
    """
    # Case-insensitive lookup from any table name to its canonical key.
    canon = {_norm(name): name for name in tables}

    def _resolve(ref_table: str):
        return canon.get(_norm(ref_table))

    # Count, for each migrated table, how many OTHER migrated tables reference it.
    incoming: dict[str, int] = {name: 0 for name in tables}
    for name, meta in tables.items():
        for fk in getattr(meta, "foreign_keys", None) or []:
            target = _resolve(getattr(fk, "ref_table", ""))
            if target is not None and target != name:
                incoming[target] += 1

    plan = EmbeddingPlan()

    for name, meta in tables.items():
        fks = [
            fk for fk in (getattr(meta, "foreign_keys", None) or [])
            if _resolve(getattr(fk, "ref_table", "")) is not None
        ]

        # No FK to any migrated table → a root/lookup collection, standalone.
        if not fks:
            plan.standalone.append(_norm(name))
            continue

        # Distinct parents referenced by this table's FKs.
        parents = {_resolve(fk.ref_table) for fk in fks}

        if incoming[name] > 0:
            plan.standalone.append(_norm(name))
            plan.skipped.append(
                (_norm(name), f"referenced by {incoming[name]} other table(s) — kept as a collection")
            )
            continue

        if len(parents) > 1:
            plan.standalone.append(_norm(name))
            plan.skipped.append(
                (_norm(name), f"has FKs to {len(parents)} parents (junction/M:N) — kept standalone")
            )
            continue

        fk = fks[0]
        parent = _resolve(fk.ref_table)
        if parent == name:
            plan.standalone.append(_norm(name))
            plan.skipped.append((_norm(name), "self-referential FK — kept standalone"))
            continue

        plan.embeddings.append(Embedding(
            child=_norm(name),
            parent=_norm(parent),
            array_field=_norm(name),
            parent_key=[_norm(c) for c in (fk.ref_columns or [])],
            child_key=[_norm(c) for c in (fk.columns or [])],
        ))

    return plan


def apply_embeddings(connector, plan: EmbeddingPlan, logger=None) -> dict:
    """Execute an :class:`EmbeddingPlan` against a document target.

    For each embedding: read the child collection, group its documents by the
    foreign-key value, and ``$set`` the matching array onto the parent document(s)
    keyed on the referenced column(s). The child collection is dropped ONLY when
    every one of its rows found a parent — orphaned rows (a dangling FK / missing
    parent) leave the child collection in place so no data is silently lost.

    Best-effort: a failure on one embedding is logged and skipped, not fatal.
    Returns a per-child report dict.
    """
    report: dict[str, dict] = {}

    for emb in plan.embeddings:
        try:
            report[emb.child] = _apply_one(connector, emb, logger)
        except Exception as e:  # noqa: BLE001 — one embedding must not abort the rest
            if logger is not None:
                logger.warning(f"Embedding {emb.child} → {emb.parent} skipped: {e}")
            report[emb.child] = {"error": str(e), "embedded": 0}

    return report


def _apply_one(connector, emb: Embedding, logger=None) -> dict:
    child_docs = connector.find_raw(emb.child)

    # Group child documents by their FK value tuple.
    groups: dict[tuple, list] = {}
    missing_key = 0
    for doc in child_docs:
        try:
            key = tuple(doc[k] for k in emb.child_key)
        except KeyError:
            missing_key += 1  # child row lacks the FK field — cannot place it
            continue
        groups.setdefault(key, []).append(doc)

    embedded = 0
    orphaned = 0
    parents_matched = 0
    embedded_ids: list = []
    for key, docs in groups.items():
        parent_filter = {pk: kv for pk, kv in zip(emb.parent_key, key)}
        matched = connector.update_many_set(
            emb.parent, parent_filter, {emb.array_field: docs}
        )
        if matched > 0:
            parents_matched += matched
            embedded += len(docs)
            embedded_ids.extend(d["_id"] for d in docs if "_id" in d)
        else:
            orphaned += len(docs)  # no parent doc with this key

    orphaned += missing_key
    all_placed = orphaned == 0

    # Clean up the child collection. When every row was placed, drop the whole
    # collection. When orphans remain, delete only the rows we embedded so the
    # kept collection holds EXACTLY the orphans — no row is both nested in the
    # parent and still standalone (no duplication), and nothing is lost.
    dropped = False
    if emb.drop_child and all_placed:
        connector.drop_collection(emb.child)
        dropped = True
    elif embedded_ids:
        connector.delete_documents_by_ids(emb.child, embedded_ids)

    if logger is not None:
        msg = (
            f"Embedded {emb.child} → {emb.parent}.{emb.array_field}: "
            f"{embedded} doc(s) into {parents_matched} parent(s)"
        )
        if orphaned:
            msg += f"; {orphaned} orphan(s) left in '{emb.child}' (no matching parent)"
        logger.info(msg)

    return {
        "parent": emb.parent,
        "array_field": emb.array_field,
        "embedded": embedded,
        "parents_matched": parents_matched,
        "orphaned": orphaned,
        "child_dropped": dropped,
    }


def embed_migrated_collections(
    source_connector, target_connector, tables, schema: str = "", logger=None
) -> dict:
    """End-to-end embedding pass over a set of already-migrated tables.

    ``tables`` is the list of source table names moved in this run (each already
    loaded as its own MongoDB collection). Fetches each table's FK metadata from
    the source, plans the auto-detect 1:N embeddings, and folds the child
    collections into their parents on the document target.

    Returns ``{"plan": EmbeddingPlan, "report": {...}}``. Fetching metadata for
    one table is best-effort — a failure is logged and that table is simply not
    considered for embedding, never aborting the pass.
    """
    metas: dict = {}
    for t in tables:
        try:
            metas[t] = source_connector.get_full_table_meta(schema, t)
        except Exception as e:  # noqa: BLE001 — a metadata miss must not abort
            if logger is not None:
                logger.warning(f"Embed planning: skipping '{t}' (metadata read failed: {e})")

    plan = plan_embeddings(metas)

    if logger is not None:
        logger.info(
            f"Embedding plan: {len(plan.embeddings)} nesting(s), "
            f"{len(plan.standalone)} standalone collection(s)"
        )

    report = apply_embeddings(target_connector, plan, logger=logger)
    return {"plan": plan, "report": report}
