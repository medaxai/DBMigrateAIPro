"""Oracle sequences → PostgreSQL sequences.

A full migration created tables, keys and triggers but never the schema's
sequences: phase 3 only re-synced sequences already owned by a column, and an
Oracle sequence is standalone. Every converted trigger that does
``:NEW.id := seq.NEXTVAL`` then compiled fine and failed on the first INSERT
("relation ... does not exist") — on SCOTT, 0 of 242 sequences existed.

Each sequence starts at Oracle's LAST_NUMBER — the next value Oracle would
hand out (with a cache it can be ahead of the last value issued, which only
leaves a gap, never a duplicate). Oracle's default MAXVALUE is 10^28 and does
not fit PostgreSQL's bigint, so bounds are clamped to the bigint range.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Tuple

from schema.identifiers import pg_ident

PG_BIGINT_MAX = 9_223_372_036_854_775_807
PG_BIGINT_MIN = -PG_BIGINT_MAX - 1

_SEQ_SQL = """
    SELECT sequence_name, min_value, max_value, increment_by, cycle_flag,
           cache_size, last_number
      FROM all_sequences
     WHERE sequence_owner = UPPER(:s)
     ORDER BY sequence_name
"""


def _clamp(v: int) -> int:
    return max(PG_BIGINT_MIN, min(PG_BIGINT_MAX, int(v)))


def sequence_ddl(schema: str, name: str, min_value, max_value, increment_by,
                 cycle_flag, cache_size, last_number) -> str:
    """CREATE SEQUENCE for one Oracle sequence (``name`` as in Oracle)."""
    inc = int(increment_by or 1)
    lo = _clamp(min_value if min_value is not None else 1)
    hi = _clamp(max_value if max_value is not None else PG_BIGINT_MAX)
    start = _clamp(last_number if last_number is not None else (lo if inc > 0 else hi))
    start = min(max(start, lo), hi)            # PG rejects START outside the bounds
    cache = max(int(cache_size or 1), 1)
    cycle = "CYCLE" if str(cycle_flag or "N").upper() == "Y" else "NO CYCLE"
    return (f'CREATE SEQUENCE IF NOT EXISTS "{schema}"."{pg_ident(name.lower())}" '
            f'INCREMENT BY {inc} MINVALUE {lo} MAXVALUE {hi} START WITH {start} '
            f'CACHE {cache} {cycle}')


@dataclass
class SequenceMigration:
    created: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)   # (name, PG error)
    ddl: List[str] = field(default_factory=list)


def migrate_oracle_sequences(src, tgt, src_schema: str, tgt_schema: str) -> SequenceMigration:
    """Create every sequence of ``src_schema`` in ``tgt_schema``.

    ``src``/``tgt`` are connectors (``fetchall`` / ``execute``). Each
    statement runs on its own, so one failure is reported and the rest are
    still created."""
    out = SequenceMigration()
    for row in src.fetchall(_SEQ_SQL, {"s": src_schema}):
        name = str(row[0])
        ddl = sequence_ddl(tgt_schema, name, *row[1:])
        out.ddl.append(ddl + ";")
        try:
            tgt.execute(ddl)
            out.created.append(name)
        except Exception as exc:          # execute() has already rolled back
            out.failed.append((name, str(exc).splitlines()[0]))
    return out
