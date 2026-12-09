"""
Document-target post-load: derive MongoDB indexes from the relational
source's keys, and validate the loaded document count.

MongoDB has no DDL, so primary keys / unique constraints / secondary indexes
from the source can't travel as ALTER TABLE statements — they become real
MongoDB indexes here. Field names are lower-cased to match the documents
produced by ``arrow_batch_to_documents`` (which lower-cases column names).
"""
from __future__ import annotations

import re

# Oracle backs function-based / virtual-column indexes with auto-generated hidden
# columns named SYS_NC00037$, SYS_NC00038$, … These are NOT real document fields
# (arrow_batch_to_documents never emits them), so an index on one would be a dead
# index on an absent key. Detect and skip them.
_HIDDEN_COL = re.compile(r"^sys_nc\d+\$$")


def plan_document_indexes(full_meta) -> list[dict]:
    """Derive MongoDB index specs from a source FullTableMeta.

    Returns a de-duplicated list of ``{"fields": [...], "unique": bool,
    "source": str}``. Sources, in priority order:
      * primary_key        → unique index
      * unique_constraints → unique index
      * indexes            → unique iff IndexMeta.is_unique (PK-backing
                             indexes are skipped; the PK already covers them)

    The same field set never produces two specs; if any source marks it
    unique the merged spec is unique.
    """
    specs: list[dict] = []
    seen: dict[tuple, int] = {}

    def _add(cols, unique: bool, source: str):
        fields = [str(c).lower() for c in (cols or []) if c]
        if not fields:
            return
        # Drop indexes backed by Oracle hidden system columns (function-based /
        # virtual): the document has no such field, so the index would be dead.
        if any(_HIDDEN_COL.match(f) for f in fields):
            return
        key = tuple(fields)
        if key in seen:
            if unique and not specs[seen[key]]["unique"]:
                specs[seen[key]]["unique"] = True
            return
        seen[key] = len(specs)
        specs.append({"fields": fields, "unique": unique, "source": source})

    _add(getattr(full_meta, "primary_key", None), True, "primary_key")

    for uc in getattr(full_meta, "unique_constraints", None) or []:
        _add(getattr(uc, "columns", None), True, "unique_constraint")

    for ix in getattr(full_meta, "indexes", None) or []:
        if getattr(ix, "is_primary", False):
            continue  # backing index for the PK — already added above
        _add(getattr(ix, "columns", None), getattr(ix, "is_unique", False), "index")

    return specs


def apply_document_indexes(connector, collection: str, full_meta, logger=None) -> list[dict]:
    """Create the planned indexes on ``collection``. Best-effort: a failure on
    one index (e.g. a unique violation from dirty source data) is logged and
    skipped, not fatal. Returns the specs that were created."""
    created: list[dict] = []
    for spec in plan_document_indexes(full_meta):
        try:
            connector.create_index(collection, spec["fields"], unique=spec["unique"])
            created.append(spec)
        except Exception as e:  # noqa: BLE001 — index failure must not abort the load
            if logger is not None:
                logger.warning(
                    f"Index on {collection}{spec['fields']} "
                    f"(unique={spec['unique']}, from {spec['source']}) skipped: {e}"
                )
    return created


def validate_document_count(connector, collection: str, expected: int) -> dict:
    """Compare the target collection's document count against ``expected``
    (the rows loaded / source row count). Returns a small report dict."""
    actual = connector.count_documents(collection)
    return {
        "expected": int(expected),
        "actual": int(actual),
        "difference": int(actual) - int(expected),
        "match": int(actual) == int(expected),
    }
