"""Types declared in an Oracle package specification.

``TYPE t IS TABLE OF ... / VARRAY / RECORD / REF CURSOR / INDEX BY ...``
inside a package spec exist only in PL/SQL. They were left as they were, so
every routine using one failed with ``type "t_..." does not exist``.

Each becomes a schema-level type named ``<package>__<type>`` (created before
the package's routines), and the routines' references are renamed to it —
so the transpiler's collection handling (BULK COLLECT, constructors,
methods, SETOF returns, jsonb associative arrays) applies unchanged. A REF
CURSOR type is simply ``refcursor``.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from schema.identifiers import pg_ident
from schema.package_calls import strip_comments

_DECL = re.compile(
    r"(?is)\bTYPE\s+(?P<name>[A-Za-z_][\w$#]*)\s+IS\s+(?P<body>"
    r"REF\s+CURSOR(?:\s+RETURN\s+[^;]+)?"
    r"|RECORD\s*\((?:[^()]|\([^()]*\))*\)"
    r"|(?:TABLE|VARRAY\s*\(\s*\d+\s*\)|VARYING\s+ARRAY\s*\(\s*\d+\s*\))\s+OF\s+[^;]+)\s*;")


def spec_types(package: str, spec_source: str) -> Tuple[Dict[str, Dict[str, str]], Dict[str, str]]:
    """Return (type sources, rename map) for the TYPE declarations in a spec.

    * type sources: ``{PG_NAME_UPPER: {"TYPE": "TYPE <pg> AS ..."}}`` ready for
      schema.type_converter (references between the package's own types use
      the new names too);
    * rename map: ``{ORACLE_TYPE_NAME: replacement}`` — the new type name, or
      ``REFCURSOR`` for a REF CURSOR type."""
    spec = strip_comments(spec_source or "")
    decls = [(m.group("name"), m.group("body")) for m in _DECL.finditer(spec)]
    rename: Dict[str, str] = {}
    for name, body in decls:
        if re.match(r"(?i)REF\s+CURSOR", body):
            rename[name.upper()] = "REFCURSOR"
        else:
            rename[name.upper()] = pg_ident(f"{package}__{name}".lower()).upper()
    sources: Dict[str, Dict[str, str]] = {}
    for name, body in decls:
        new = rename[name.upper()]
        if new == "REFCURSOR":
            continue
        sources[new] = {"TYPE": f"TYPE {new} AS {rename_types(body, rename)}"}
    return sources, rename


def rename_types(text: str, rename: Dict[str, str]) -> str:
    """Replace whole-word references to the package's types (outside string
    literals); ``pkg.t_name`` becomes the new name as well."""
    if not rename:
        return text
    names = "|".join(sorted((re.escape(n) for n in rename), key=len, reverse=True))
    pattern = re.compile(rf"(?i)(?<![\w$#])(?:[A-Za-z_][\w$#]*\.)?({names})(?![\w$#])")
    out, i = [], 0
    for seg in re.split(r"('(?:[^']|'')*')", text):
        if seg.startswith("'") and seg.endswith("'") and len(seg) >= 2:
            out.append(seg)
        else:
            out.append(pattern.sub(lambda m: rename[m.group(1).upper()], seg))
    return "".join(out)


def make_column_resolver(oracle_conn, schema: str):
    """``(TABLE, COLUMN) -> PostgreSQL type`` from the source data dictionary,
    for ``table.column%TYPE`` fields of package RECORD types."""
    cache: Dict[Tuple[str, str], Optional[str]] = {}
    try:
        rows = oracle_conn.fetchall(
            "SELECT table_name, column_name, data_type, data_length, data_precision, data_scale, "
            "char_length FROM all_tab_columns WHERE owner = UPPER(:s)", {"s": schema})
    except Exception:
        rows = []
    from schema.transpiler import PLSQLTranspiler
    for t, c, dt, dl, dp, ds, cl in rows:
        dt = str(dt or "")
        if dt in ("VARCHAR2", "NVARCHAR2", "CHAR", "NCHAR") and (cl or dl):
            ora = f"{dt}({cl or dl})"
        elif dt == "NUMBER" and dp is not None:
            ora = f"NUMBER({dp},{ds or 0})"
        else:
            ora = re.sub(r"\(\d+\)", "", dt)
        cache[(str(t).upper(), str(c).upper())] = PLSQLTranspiler._map_type(ora)
    resolve = lambda table, column: cache.get((table.upper(), column.upper()))
    # single-column primary keys: ROWID used on one table is rewritten to its key
    pks: Dict[str, str] = {}
    try:
        for t, c in oracle_conn.fetchall(
                "SELECT c.table_name, MIN(cc.column_name) FROM all_constraints c "
                "JOIN all_cons_columns cc ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name "
                "WHERE c.owner = UPPER(:s) AND c.constraint_type = 'P' "
                "GROUP BY c.table_name HAVING COUNT(*) = 1", {"s": schema}):
            pks[str(t).upper()] = str(c).lower()
    except Exception:
        pass
    resolve.primary_key = lambda table: (lambda c: (c, cache.get((table.upper(), c.upper())))
                                         if c else None)(pks.get(table.upper()))
    return resolve


def pg_column_resolver(cursor, schema: str):
    """``(TABLE, COLUMN) -> PostgreSQL type`` read from a migrated PostgreSQL
    schema: the same answer :func:`make_column_resolver` gives from Oracle's
    dictionary, for conversions that have the target but not the source
    (ai-convert compiling against a migration's target schema)."""
    try:
        cursor.execute(
            "SELECT c.relname, a.attname, format_type(a.atttypid, a.atttypmod) "
            "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
            "AND a.attnum > 0 AND NOT a.attisdropped", (schema,))
        cache = {(str(t).upper(), str(c).upper()): ty for t, c, ty in cursor.fetchall()}
    except Exception:
        cache = {}
    resolve = lambda table, column: cache.get((table.upper(), column.upper()))
    pks: Dict[str, str] = {}
    try:
        cursor.execute(
            "SELECT c.relname, a.attname FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.conkey[1] "
            "WHERE n.nspname = %s AND k.contype = 'p' AND cardinality(k.conkey) = 1", (schema,))
        pks = {str(t).upper(): str(c) for t, c in cursor.fetchall()}
    except Exception:
        pass
    resolve.primary_key = lambda table: (lambda c: (c, cache.get((table.upper(), c.upper())))
                                         if c else None)(pks.get(table.upper()))
    return resolve
