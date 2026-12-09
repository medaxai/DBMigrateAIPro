"""PostgreSQL identifier length.

PostgreSQL keeps the first 63 BYTES of an identifier and silently drops the
rest (NAMEDATALEN - 1). Oracle 12.2+ allows 128-byte names, and generated
names ("idx_<table>_<index>") get long quickly, so two different names that
share their first 63 bytes became the same name: the second CREATE INDEX or
ADD CONSTRAINT failed with "already exists", and only that object was lost.
Slicing with [:63] did not help — it counts characters, not bytes, and it
produces exactly that collision.
"""
from __future__ import annotations

import hashlib

PG_MAX_IDENT_BYTES = 63
_HASH_LEN = 8


def pg_ident(name: str, limit: int = PG_MAX_IDENT_BYTES) -> str:
    """Return ``name`` if it fits in ``limit`` bytes; otherwise a readable
    prefix plus "_" and a short hash of the full name. Deterministic (same
    input → same output on every run) and distinct for distinct inputs."""
    raw = name.encode("utf-8")
    if len(raw) <= limit:
        return name
    digest = hashlib.sha1(raw).hexdigest()[:_HASH_LEN]
    head = raw[: limit - _HASH_LEN - 1].decode("utf-8", "ignore")   # never split a character
    return f"{head}_{digest}"


def too_long_for_pg(name: str) -> bool:
    return len(name.encode("utf-8")) > PG_MAX_IDENT_BYTES
