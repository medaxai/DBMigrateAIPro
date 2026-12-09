"""
Oracle global temporary tables  (catalog DDL-04).

The table is migrated as an empty UNLOGGED template, registered with
``ora_gtt_register`` (compatibility pack), which also guards it so no row
is ever written to the shared template. Each converted routine that names a
global temporary table starts with ``PERFORM ora_gtt_ensure('t1', 't2');``,
which gives the session its own temporary copy the first time; PostgreSQL
searches the session's temporary schema first, so the routine's code is
unchanged and each session sees only its own rows, as in Oracle.
ON COMMIT DELETE ROWS (Oracle's default, DURATION SYS$TRANSACTION) and
PRESERVE ROWS (SYS$SESSION) are kept.

Limit: two global temporary tables with the same name in different schemas
share one name in the session's temporary schema.
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List

from schema.savepoints import _mask


def oracle_gtt_tables(oracle_conn, schema: str) -> Dict[str, bool]:
    """{TABLE_NAME: on_commit_delete} for the schema's global temporary tables."""
    try:
        rows = oracle_conn.fetchall(
            "SELECT table_name, duration FROM all_tables WHERE owner = UPPER(:s) AND temporary = 'Y' "
            "AND table_name NOT LIKE 'SYS\\_%' ESCAPE '\\'", {"s": schema})
    except Exception:
        return {}
    return {r[0].upper(): (r[1] or "SYS$TRANSACTION").upper() != "SYS$SESSION" for r in rows}


def register_sql(schema: str, table: str, delete_rows: bool, compat_schema: str = "oracle_compat") -> str:
    """The statement that registers a migrated table as a global temporary table template."""
    return (f"SELECT {compat_schema}.ora_gtt_register('\"{schema}\".\"{table}\"'::regclass, "
            f"{'true' if delete_rows else 'false'})")


def referenced(sql: str, gtt_names: Iterable[str]) -> List[str]:
    """The global temporary tables ``sql`` names (also inside dynamic SQL
    strings), lower case, in first-use order."""
    names = {n.lower().split(".")[-1] for n in gtt_names}
    if not names:
        return []
    found: List[str] = []
    no_comments = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S)
    for m in re.finditer(r"(?<![\w$#.])(?:\"?\w+\"?\.)?\"?([A-Za-z_][\w$#]*)\"?(?![\w$#])", no_comments):
        n = m.group(1).lower()
        if n in names and n not in found:
            found.append(n)
    return found


def add_gtt_ensure(sql: str, gtt_names: Iterable[str]) -> str:
    """Give a converted CREATE FUNCTION / PROCEDURE a first statement that
    creates the session's copies of the global temporary tables it uses.
    Idempotent; unchanged when it uses none."""
    if "ora_gtt_ensure(" in sql:
        return sql
    head = re.search(r"(?is)CREATE\s+OR\s+REPLACE\s+(?:FUNCTION|PROCEDURE)\b.*?\bAS\s+(\$\w*\$)", sql)
    if not head:
        return sql
    end = sql.find(head.group(1), head.end())
    end = len(sql) if end == -1 else end
    body = sql[head.end():end]
    used = referenced(body, gtt_names)
    if not used:
        return sql
    begin = re.search(r"(?i)\bBEGIN\b", _mask(body))
    if not begin:
        return sql
    call = "PERFORM ora_gtt_ensure(" + ", ".join(f"'{n}'" for n in used) + ");"
    at = begin.end()
    # A procedure that commits sets its search_path as its first statement
    # (compat_pack.with_search_path): the call must come after it.
    setter = re.match(r"\s*PERFORM set_config\('search_path'[^;]*;", body[at:])
    if setter:
        at += setter.end()
    body = body[:at] + f"\n  {call}  -- global temporary tables\n" + body[at:]
    # A ROLLBACK also undoes the creation of a copy made in that transaction:
    # make it again so the rest of the procedure finds it (Oracle's ROLLBACK
    # only removes rows).
    body = re.sub(r"(?i)(\bROLLBACK\s*;(?:\s*PERFORM set_config\('search_path'[^;]*;)?)",
                  lambda m: f"{m.group(1)} {call}", body)
    return sql[:head.end()] + body + sql[end:]
