"""
What already exists on the migration target.

The object picker shows, before anything runs, which selected tables are
already on the target and roughly how full they are, so the user decides
there — keep, or drop and re-create — instead of discovering it when the
engine refuses to append onto a table that holds rows.

Counts come from catalogue statistics (``pg_stat_user_tables``,
``ALL_TABLES.NUM_ROWS``, ``information_schema``), never ``COUNT(*)``: the
picker must open in seconds on a large target. They are estimates, shown as
such; ``None`` means the catalogue had no figure.
"""

from __future__ import annotations

from typing import Dict, Optional

from loguru import logger


def target_name(source_table: str, target_db_type: str) -> str:
    """The name a source table gets on the target. PostgreSQL folds unquoted
    identifiers to lower case, and the migration creates them that way."""
    return source_table.lower() if (target_db_type or "").lower() == "postgres" else source_table


def existing_tables(conn, db_type: str, schema: str) -> Dict[str, Optional[int]]:
    """``{table name: estimated rows or None}`` for every table in *schema* on
    the target. Keys are as the target stores them. An unreadable catalogue
    yields ``{}`` — the picker then simply shows nothing as existing, and the
    engine's own refuse-to-duplicate check still guards the load."""
    db = (db_type or "").lower()
    try:
        if db == "postgres":
            rows = conn.fetchall(
                "SELECT c.relname, COALESCE(s.n_live_tup, GREATEST(c.reltuples, 0))::bigint "
                "FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid "
                "WHERE n.nspname = %s AND c.relkind IN ('r', 'p')",
                (schema,))
        elif db == "oracle":
            rows = conn.fetchall(
                "SELECT table_name, num_rows FROM all_tables WHERE owner = :1",
                (schema.upper(),))
        elif db == "mysql":
            rows = conn.fetchall(
                "SELECT table_name, table_rows FROM information_schema.tables "
                "WHERE table_schema = %s AND table_type = 'BASE TABLE'", (schema,))
        else:
            rows = [(r[0], None) for r in conn.fetchall(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = %s AND table_type = 'BASE TABLE'", (schema,))]
    except Exception as exc:
        logger.warning(f"[target] could not list existing tables in {schema}: {exc}")
        return {}
    return {str(name): (int(n) if n is not None else None) for name, n in rows}


def match_existing(source_tables, existing: Dict[str, Optional[int]],
                   target_db_type: str) -> Dict[str, Optional[int]]:
    """``{source table: estimated target rows}`` for the source tables that
    already exist on the target (case-insensitive, as identifiers are)."""
    by_lower = {k.lower(): v for k, v in existing.items()}
    out: Dict[str, Optional[int]] = {}
    for t in source_tables:
        key = target_name(t, target_db_type).lower()
        if key in by_lower:
            out[t] = by_lower[key]
    return out
