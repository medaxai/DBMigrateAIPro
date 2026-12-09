"""
Oracle synonyms  (catalog SQL-10).

PostgreSQL has no synonym object. Each synonym that points into the migrated
schema (a private synonym of the schema, or a PUBLIC synonym for one of its
objects; chains of synonyms are followed) becomes:

* for a table, view or materialized view (also one over a database link):
  a view with the synonym's name — ``SELECT * FROM`` the object — in the
  target schema (private) or in ``public`` (PUBLIC synonyms: found after the
  schema's own objects on the search_path, as Oracle resolves a public
  synonym after the user's own names). A simple view can be written through,
  so INSERT / UPDATE / DELETE work and the table's triggers fire. It is
  created WITH (security_invoker): the user still needs rights on the table,
  as through an Oracle synonym;
* for a sequence, function, procedure or package: references in converted
  code are rewritten to the object itself (``syn.NEXTVAL``, ``syn(...)``,
  ``syn.member``). SQL sent by applications must use the object's own name.

Limit: a view lists the table's columns as they were when it was created; a
column added later needs the view re-created (CREATE OR REPLACE VIEW).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

_RELATION = {"TABLE", "VIEW", "MATERIALIZED VIEW"}
_CODE = {"SEQUENCE", "FUNCTION", "PROCEDURE", "PACKAGE"}


@dataclass
class Synonym:
    owner: str                  # synonym owner (schema or PUBLIC)
    name: str
    target_owner: str
    target: str
    db_link: str = ""
    kind: str = ""              # target object type (TABLE, SEQUENCE, ...) or "" when unknown
    problem: str = ""


def read_synonyms(oracle_conn, schema: str) -> List[Synonym]:
    """The schema's private synonyms and the PUBLIC synonyms for its objects,
    each resolved through chains of synonyms to the object it names."""
    s = schema.upper()
    rows = oracle_conn.fetchall(
        "SELECT owner, synonym_name, table_owner, table_name, db_link FROM all_synonyms "
        "WHERE owner = :s OR (owner = 'PUBLIC' AND table_owner = :s)", {"s": s})
    out = []
    for owner, name, towner, tname, link in rows:
        syn = Synonym(owner, name, towner or s, tname, link or "")
        seen = set()
        while not syn.db_link and (syn.target_owner, syn.target) not in seen:
            seen.add((syn.target_owner, syn.target))
            nxt = oracle_conn.fetchone(
                "SELECT table_owner, table_name, db_link FROM all_synonyms WHERE owner = :o AND synonym_name = :n",
                {"o": syn.target_owner, "n": syn.target})
            if not nxt:
                break
            syn.target_owner, syn.target, syn.db_link = nxt[0] or syn.target_owner, nxt[1], nxt[2] or ""
        if syn.db_link:
            syn.kind = "TABLE"                 # a remote object is read through oracle_fdw
        else:
            row = oracle_conn.fetchone(
                "SELECT object_type FROM all_objects WHERE owner = :o AND object_name = :n "
                "AND object_type NOT IN ('PACKAGE BODY', 'TYPE BODY', 'INDEX', 'TABLE PARTITION') "
                "ORDER BY DECODE(object_type, 'TABLE', 1, 'VIEW', 2, 3)",
                {"o": syn.target_owner, "n": syn.target})
            syn.kind = row[0] if row else ""
            if not row:
                syn.problem = f"{syn.target_owner}.{syn.target} does not exist (or is not visible)"
        out.append(syn)
    return out


def _target_schema(syn: Synonym, schema: str, target_schema: str) -> str:
    if syn.db_link:
        return re.sub(r"\W", "_", syn.db_link.split(".")[0]).lower()     # as the db-link conversion names it
    return target_schema if syn.target_owner.upper() == schema.upper() else syn.target_owner.lower()


def view_sql(syn: Synonym, schema: str, target_schema: str) -> Optional[str]:
    """CREATE VIEW for a table/view synonym, or None."""
    if syn.problem or syn.kind not in _RELATION:
        return None
    where = "public" if syn.owner.upper() == "PUBLIC" else target_schema
    src = f'"{_target_schema(syn, schema, target_schema)}"."{syn.target.lower()}"'
    return (f'CREATE OR REPLACE VIEW "{where}"."{syn.name.lower()}" WITH (security_invoker = true) AS '
            f'SELECT * FROM {src}')


def code_map(synonyms: List[Synonym]) -> Dict[str, Tuple[str, str]]:
    """{SYNONYM: (target kind, target name as the converted code names it)}
    for sequence / routine / package synonyms. A private synonym wins over a
    PUBLIC one of the same name, as in Oracle."""
    out: Dict[str, Tuple[str, str]] = {}
    for syn in sorted(synonyms, key=lambda x: x.owner.upper() != "PUBLIC"):
        if syn.kind in _CODE and not syn.problem and not syn.db_link:
            out[syn.name.upper()] = (syn.kind, syn.target.upper())
    return out


def rewrite_code(src: str, synonyms: Dict[str, Tuple[str, str]], warnings: List[str]) -> str:
    """Replace sequence / routine / package synonyms in Oracle source with the
    object they name (outside strings and comments)."""
    if not synonyms:
        return src
    from schema.savepoints import _mask
    mask = _mask(src)
    decl_end = re.search(r"(?i)\bBEGIN\b", mask)
    declared = mask[:decl_end.start()] if decl_end else ""
    edits = []
    for name, (kind, target) in synonyms.items():
        if not re.search(rf"(?i)\b{re.escape(name)}\b", mask):
            continue
        if re.search(rf"(?im)^\s*{re.escape(name)}\s+(?:CONSTANT\s+)?[A-Za-z_]", declared):
            continue                                          # a local variable of that name
        if kind == "SEQUENCE":
            pat = rf"(?i)(?<![\w$#.]){re.escape(name)}(?=\s*\.\s*(?:NEXTVAL|CURRVAL)\b)"
        elif kind == "PACKAGE":
            pat = rf"(?i)(?<![\w$#.]){re.escape(name)}(?=\s*\.\s*[A-Za-z_])"
        else:                                                 # FUNCTION / PROCEDURE: a call
            pat = rf"(?i)(?<![\w$#.]){re.escape(name)}(?=\s*(?:\(|;))"
        hits = [m for m in re.finditer(pat, mask)]
        for m in hits:
            edits.append((m.start(), m.end(), target))
        if hits:
            warnings.append(f"synonym {name} replaced by the {kind.lower()} it names, {target}")
    for s, e, t in sorted(edits, reverse=True):
        src = src[:s] + t + src[e:]
    return src


def apply(cursor, synonyms: List[Synonym], schema: str, target_schema: str) -> List[Tuple[str, str, str]]:
    """Create the views; returns (synonym, status, detail) — status is
    'applied' (view), 'in code' (rewritten in converted code) or 'not converted'."""
    results = []
    for syn in synonyms:
        label = f"{'PUBLIC.' if syn.owner.upper() == 'PUBLIC' else ''}{syn.name}"
        if syn.problem:
            results.append((label, "not converted", syn.problem))
            continue
        if syn.kind in _CODE:
            results.append((label, "in code", f"{syn.kind.lower()} {syn.target}: converted code uses "
                                              f"{syn.target} directly; application SQL must too"))
            continue
        sql = view_sql(syn, schema, target_schema)
        if not sql:
            results.append((label, "not converted", f"a synonym for a {syn.kind.lower() or 'object'} has no "
                                                    f"PostgreSQL counterpart"))
            continue
        cursor.execute("SAVEPOINT dbm_syn")
        try:
            cursor.execute(sql)
            if syn.owner.upper() == "PUBLIC":
                cursor.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON "public"."{syn.name.lower()}" TO PUBLIC')
            cursor.execute("RELEASE SAVEPOINT dbm_syn")
            results.append((label, "applied", f"view over {syn.target_owner}.{syn.target}"
                                              f"{'@' + syn.db_link if syn.db_link else ''}"))
        except Exception as exc:
            cursor.execute("ROLLBACK TO SAVEPOINT dbm_syn")
            results.append((label, "not converted", str(exc).splitlines()[0]))
    return results
