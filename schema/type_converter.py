"""Oracle user-defined types → PostgreSQL.

Oracle schemas built for reporting are full of one pattern: an OBJECT type
describing a row, a TABLE OF that type, and a function that BULK COLLECTs a
query into the collection and returns it, called as
``SELECT * FROM TABLE(fn(...))``. No type was migrated, so every such
function failed with ``type "..." does not exist`` — 86 of SCOTT's 180 code
failures, from its 80 object + 80 collection types.

Mapping:

* ``OBJECT (a T, ...)``           → ``CREATE TYPE name AS (a T', ...)`` (composite)
* ``TABLE OF X`` / ``VARRAY(n) OF X`` → ``CREATE DOMAIN name AS X'[]``

A domain over an array keeps the Oracle type name usable in declarations and
parameters, so ``v type_x_table;`` compiles unchanged; the transpiler uses
the catalog returned here to rewrite constructors, BULK COLLECT, collection
methods and functions that return a collection (``RETURNS SETOF`` element).

Each statement is wrapped so a re-run is harmless (an existing type is kept,
never dropped — dropping a type cascades to every function using it).
Methods (TYPE BODY) have no composite-type equivalent: the attributes are
still created and the type is reported for review.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, List, Optional, Tuple


@dataclass
class TypeInfo:
    name: str                          # Oracle name, upper case
    kind: str                          # "object" | "collection"
    attrs: List[Tuple[str, str]] = field(default_factory=list)   # (name, Oracle type)
    elem: str = ""                     # collection element (Oracle type text)
    has_methods: bool = False
    #: Method specs: (kind, FUNCTION|PROCEDURE, NAME) — kind MEMBER, STATIC,
    #: CONSTRUCTOR, MAP or ORDER (schema/type_methods.py).
    methods: List[Tuple[str, str, str]] = field(default_factory=list)
    #: INDEX BY key type of a PL/SQL associative array ("" for nested tables
    #: and VARRAYs). A string key makes it a jsonb object on PostgreSQL.
    index_by: str = ""
    #: ``TYPE t UNDER s``: the supertype (its attributes come first).
    supertype: str = ""

    @property
    def string_keyed(self) -> bool:
        return bool(self.index_by) and not re.match(
            r"(?i)\s*(PLS_INTEGER|BINARY_INTEGER|SIMPLE_INTEGER|INTEGER|NATURAL|POSITIVE)", self.index_by)

    @property
    def pg_name(self) -> str:
        return self.name.lower()


_COMMENTS = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_HEAD = re.compile(
    r'^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?TYPE\s+(?:"?\w+"?\s*\.\s*)?"?(?P<name>[\w$#]+)"?'
    r"(?:\s+FORCE)?(?:\s+AUTHID\s+\w+)?\s+(?:AS|IS)\s+(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL)


def _split_top(text: str) -> List[str]:
    parts, buf, depth = [], [], 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf).strip())
    return parts


def parse_type(source: str) -> Optional[TypeInfo]:
    """Parse one Oracle TYPE spec (ALL_SOURCE text). None if unrecognised."""
    src = _COMMENTS.sub(" ", source).strip().rstrip("/").strip()
    # TYPE t UNDER s (...): a subtype — written as an OBJECT here; its
    # supertype's attributes and methods are added by build_catalog.
    um = re.match(r'(?is)^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?TYPE\s+(?:"?\w+"?\s*\.\s*)?"?(?P<name>[\w$#]+)"?'
                  r'(?:\s+FORCE)?\s+UNDER\s+(?:"?\w+"?\s*\.\s*)?"?(?P<sup>[\w$#]+)"?\s*(?P<rest>\(.*)$', src)
    if um:
        info = parse_type(f"TYPE {um.group('name')} AS OBJECT {um.group('rest')}")
        if info:
            info.supertype = um.group("sup").upper()
        return info
    m = _HEAD.match(src)
    if not m:
        return None
    name, rest = m.group("name").upper(), m.group("rest").strip().rstrip(";").strip()
    coll = re.match(r"(?:TABLE|VARRAY\s*\(\s*\d+\s*\)|VARYING\s+ARRAY\s*\(\s*\d+\s*\))\s+OF\s+(?P<elem>.+?)"
                    r"(?:\s+NOT\s+NULL)?(?:\s+INDEX\s+BY\s+(?P<idx>.+))?$", rest, re.IGNORECASE | re.DOTALL)
    if coll:
        return TypeInfo(name, "collection", elem=re.sub(r"\s+", " ", coll.group("elem")).strip(),
                        index_by=(coll.group("idx") or "").strip())
    rec = re.match(r"RECORD\s*\((?P<body>.*)\)\s*$", rest, re.IGNORECASE | re.DOTALL)
    if rec:                                          # a package-level RECORD: a composite like OBJECT
        rest = f"OBJECT ({rec.group('body')})"
    obj = re.match(r"OBJECT\s*\((?P<body>.*)\)(?P<tail>[^)]*)$", rest, re.IGNORECASE | re.DOTALL)
    if not obj:
        return None
    attrs, methods, specs = [], False, []
    for item in _split_top(obj.group("body")):
        if re.match(r"(?:(?:NOT\s+)?(?:OVERRIDING|FINAL|INSTANTIABLE)\s+)*"
                    r"(?:MEMBER|STATIC|CONSTRUCTOR|MAP|ORDER)\b", item, re.IGNORECASE):
            methods = True
            mm = re.match(r"(?:(?:NOT\s+)?(?:OVERRIDING|FINAL|INSTANTIABLE)\s+)*"
                          r"(MAP\s+MEMBER|ORDER\s+MEMBER|MEMBER|STATIC|CONSTRUCTOR)\s+"
                          r"(FUNCTION|PROCEDURE)\s+\"?([\w$#]+)", item, re.IGNORECASE)
            if mm:
                specs.append((mm.group(1).upper().split()[0], mm.group(2).upper(), mm.group(3).upper()))
            continue
        am = re.match(r'"?(?P<n>[\w$#]+)"?\s+(?P<t>.+)$', item, re.DOTALL)
        if am:
            attrs.append((am.group("n"), re.sub(r"\s+", " ", am.group("t")).strip()))
    return TypeInfo(name, "object", attrs=attrs, has_methods=methods, methods=specs)


ColumnResolver = Callable[[str, str], Optional[str]]


def _pg_type(oracle_type: str, catalog: Dict[str, TypeInfo],
             column_resolver: Optional[ColumnResolver] = None) -> str:
    """Map an attribute/element type; a user-defined type keeps its name.
    ``table.col%TYPE`` is resolved through ``column_resolver`` (the source
    column's type) and ``table%ROWTYPE`` is the table's row type."""
    from schema.transpiler import PLSQLTranspiler
    raw = re.sub(r"\s+(?:NOT\s+)?NULL\s*$|\s+DEFAULT\s+.*$", "", oracle_type.strip(),
                 flags=re.IGNORECASE | re.DOTALL)
    anchored = re.match(r'(?i)^(?:"?[\w$#]+"?\.)?"?([\w$#]+)"?\."?([\w$#]+)"?\s*%TYPE$', raw)
    if anchored:
        resolved = column_resolver(anchored.group(1), anchored.group(2)) if column_resolver else None
        return resolved or "text"
    rowtype = re.match(r'(?i)^(?:"?[\w$#]+"?\.)?"?([\w$#]+)"?\s*%ROWTYPE$', raw)
    if rowtype:
        return rowtype.group(1).lower()
    t = re.sub(r'^(?:"?\w+"?\s*\.\s*)', "", oracle_type.strip()) if "." in oracle_type else oracle_type.strip()
    t = t.strip('"')
    base = re.match(r"[\w$#]+", t)
    if base and base.group(0).upper() in catalog:
        return base.group(0).lower()
    # Inline NULL / NOT NULL / DEFAULT are not part of a composite attribute's
    # type, and "VARCHAR2(130 byte)" carries a length unit PostgreSQL lacks.
    t = re.sub(r"\s+(?:NOT\s+)?NULL\s*$|\s+DEFAULT\s+.*$", "", t, flags=re.IGNORECASE | re.DOTALL)
    t = re.sub(r"\s+(?:BYTE|CHAR)\s*\)", ")", t, flags=re.IGNORECASE)
    return PLSQLTranspiler._map_type(t)


def _guarded(stmt: str) -> str:
    """Run DDL so an already-existing type is kept (re-runs are harmless)."""
    return ("DO $type$ BEGIN\n  " + stmt + ";\n"
            "EXCEPTION WHEN duplicate_object THEN NULL;\nEND $type$")


def build_catalog(sources: Dict[str, Dict[str, str]]) -> Dict[str, TypeInfo]:
    """{NAME: {"TYPE": spec, "TYPE BODY": body}} → {NAME: TypeInfo} (parseable only)."""
    cat: Dict[str, TypeInfo] = {}
    for name, parts in sources.items():
        info = parse_type(parts.get("TYPE", ""))
        if info:
            info.has_methods = info.has_methods or bool(parts.get("TYPE BODY"))
            cat[info.name] = info
    # Subtypes: the supertype's attributes first, then the subtype's own; its
    # methods are inherited unless overridden. (Resolved repeatedly so a
    # chain of subtypes works whatever order the sources came in.)
    for _ in range(len(cat)):
        changed = False
        for t in cat.values():
            sup = cat.get(t.supertype) if t.supertype else None
            if sup is None or getattr(t, "_inherited", False) or (sup.supertype and not getattr(sup, "_inherited", False)):
                continue
            own = {a[0].upper() for a in t.attrs}
            t.attrs = [a for a in sup.attrs if a[0].upper() not in own] + t.attrs
            mine = {m[2] for m in t.methods}
            t.methods = [m for m in sup.methods if m[2] not in mine] + t.methods
            t.has_methods = t.has_methods or sup.has_methods
            t._inherited = changed = True
        if not changed:
            break
    return cat


def _order(cat: Dict[str, TypeInfo]) -> List[TypeInfo]:
    """Dependencies first: a type is created after every UDT it refers to."""
    deps = {}
    for n, t in cat.items():
        refs = [a[1] for a in t.attrs] + ([t.elem] if t.elem else []) + ([t.supertype] if t.supertype else [])
        deps[n] = {r for ref in refs for r in re.findall(r"[\w$#]+", ref.upper()) if r in cat and r != n}
    done, out = set(), []

    def visit(n, stack=()):
        if n in done or n in stack:
            return
        for d in sorted(deps[n]):
            visit(d, stack + (n,))
        done.add(n)
        out.append(cat[n])
    for n in sorted(cat):
        visit(n)
    return out


def convert_oracle_types(sources: Dict[str, Dict[str, str]], schema: str,
                         column_resolver: Optional[ColumnResolver] = None,
                         ) -> Iterable[Tuple[str, List[str], Optional[str]]]:
    """Yield (NAME, [ddl], note-or-None) per type, dependencies first.
    Apply every type that has DDL (a note is reported alongside); a type
    with no DDL could not be converted and the note says why."""
    cat = build_catalog(sources)
    for name in sorted(set(sources) - set(cat)):
        yield name, [], "type definition not recognised — convert by hand"
    for t in _order(cat):
        qn = f'"{schema}".{t.pg_name}'
        if t.kind == "object":
            if not t.attrs:
                yield t.name, [], "object type without attributes — nothing to create"
                continue
            cols = ", ".join(f"{a.lower()} {_pg_type(ty, cat, column_resolver)}" for a, ty in t.attrs)
            ddl = [_guarded(f"CREATE TYPE {qn} AS ({cols})")]
            note = ("methods become <type>__<method> functions (see the METHODS entry)"
                    if t.has_methods else None)
            yield t.name, ddl, note
        elif t.string_keyed:
            # INDEX BY VARCHAR2: an associative array keyed by strings is a
            # jsonb object (the transpiler converts its element access and
            # FIRST/NEXT/EXISTS/COUNT/DELETE).
            yield t.name, [_guarded(f"CREATE DOMAIN {qn} AS jsonb")], None
        else:
            ddl = [_guarded(f"CREATE DOMAIN {qn} AS {_pg_type(t.elem, cat, column_resolver)}[]")]
            yield t.name, ddl, None
    # Methods (TYPE BODY) after every type: a method may use any of them.
    from schema.compat_pack import with_search_path
    from schema.transpiler import PLSQLTranspiler
    from schema.type_methods import convert_type_methods
    tp = None
    for t in _order(cat):
        body = sources.get(t.name, {}).get("TYPE BODY") or next(
            (p.get("TYPE BODY") for n, p in sources.items() if n.upper() == t.name), "")
        if t.kind != "object" or not body:
            continue
        tp = tp or PLSQLTranspiler(type_catalog=cat)
        stmts, notes = convert_type_methods(t.name, t.attrs, body, tp)
        yield (f"{t.name} (METHODS)", [with_search_path(s, schema) for s in stmts],
               "; ".join(notes) or None)

