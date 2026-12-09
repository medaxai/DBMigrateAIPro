"""
Object type methods (TYPE BODY)  (catalog COL-10).

A PostgreSQL composite type has no methods; each one becomes a function
named ``<type>__<method>``:

* MEMBER FUNCTION m(args) RETURN r  ->  <type>__m(self <type>, args) RETURNS r
  (inside, an attribute named alone means SELF's, as in Oracle: it becomes
  ``self.attr``);
* MEMBER PROCEDURE p(args)  ->  <type>__p(self <type>, args) RETURNS <type>:
  SELF is IN OUT for an Oracle member procedure, so the changed object is
  returned and ``v.p(x);`` becomes ``v := <type>__p(v, x);``;
* STATIC FUNCTION / PROCEDURE m(args)  ->  <type>__m(args); ``T.m(x)`` calls it;
* MAP / ORDER MEMBER FUNCTION: converted as a member function (callable),
  but PostgreSQL does not use it to compare or sort the type — reported.

Calls in converted code (``v.m(...)`` on a variable or parameter declared
with the type, ``SELF.m(...)``, ``T.m(...)``) are rewritten. Not converted,
and reported: user-defined constructors, member procedures with OUT
parameters, methods called on collection elements or inside SQL.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from schema.savepoints import _mask

_HEAD = re.compile(r"(?i)(?:(?:NOT\s+)?(?:OVERRIDING|FINAL|INSTANTIABLE)\s+)*"
                   r"(MAP\s+MEMBER|ORDER\s+MEMBER|MEMBER|STATIC|CONSTRUCTOR)\s+(FUNCTION|PROCEDURE)\s+\"?([\w$#]+)\"?")


def fn_name(type_name: str, method: str) -> str:
    return f"{type_name.lower()}__{method.lower()}"


def split_members(body: str) -> List[Tuple[str, str, str, str]]:
    """(kind, FUNCTION|PROCEDURE, NAME, source from FUNCTION/PROCEDURE to its END name;)."""
    mask = _mask(body)
    heads = list(_HEAD.finditer(mask))
    out = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(body)
        chunk = body[m.start(2):end].rstrip()
        if i + 1 == len(heads):                               # drop the type body's own END [name];
            chunk = re.sub(r"(?is)\s*END\s*(?:\"?[\w$#]+\"?)?\s*;\s*$", "", chunk) \
                if len(re.findall(r"(?i)\bEND\b", _mask(chunk))) > 1 else chunk
        out.append((m.group(1).upper().split()[0], m.group(2).upper(), m.group(3).upper(), chunk.strip()))
    return out


def _with_self_attrs(src: str, attrs: List[str], locals_: List[str]) -> Tuple[str, bool]:
    """Bare attribute names in PL/SQL statements -> self.attr. Inside SQL
    statements they are left (a column of the same name wins in Oracle too);
    returns whether such a SQL use exists."""
    mask = _mask(src)
    names = [a.lower() for a in attrs if a.lower() not in {x.lower() for x in locals_}]
    if not names:
        return src, False
    sql_spans = [(m.start(), mask.find(";", m.start()) + 1) for m in
                 re.finditer(r"(?i)\b(SELECT|INSERT|UPDATE|DELETE|MERGE)\b", mask)]
    in_sql = lambda p: any(a <= p < b for a, b in sql_spans)
    begin = re.search(r"(?i)\b(?:IS|AS)\b", mask)
    edits, sql_use = [], False
    pat = re.compile(rf"(?i)(?<![\w$#.]){'|'.join(f'(?:{re.escape(n)})' for n in names)}(?![\w$#])(?!\s*\()")
    for m in pat.finditer(mask, begin.end() if begin else 0):
        if in_sql(m.start()):
            sql_use = True
            continue
        edits.append(m)
    for m in reversed(edits):
        src = src[:m.start()] + "SELF." + src[m.start():m.end()] + src[m.end():]
    return src, sql_use


def _params(chunk: str) -> Tuple[str, List[str]]:
    m = re.match(r"(?is)(?:FUNCTION|PROCEDURE)\s+\"?[\w$#]+\"?\s*(\((.*?)\))?\s*(?=RETURN\b|IS\b|AS\b)", chunk)
    text = (m.group(2) or "").strip() if m else ""
    names = [re.match(r"\s*\"?([\w$#]+)", p).group(1) for p in text.split(",") if p.strip()] if text else []
    return text, names


def convert_type_methods(type_name: str, spec_attrs: List[Tuple[str, str]], body: str,
                         transpiler) -> Tuple[List[str], List[str]]:
    """(CREATE FUNCTION statements, notes) for one type's methods."""
    T = type_name.upper()
    stmts, notes = [], []
    attrs = [a for a, _ in spec_attrs]
    members = split_members(body)
    if not members:
        return [], [f"{T}: no methods recognised in the TYPE BODY — convert them by hand"]
    if any(n == "ODCIAGGREGATEITERATE" for _k, _w, n, _c in members):
        return _odci_aggregate_methods(type_name, attrs, members, transpiler)
    for kind, what, name, chunk in members:
        ptext, pnames = _params(chunk)
        decl_end = re.search(r"(?i)\bBEGIN\b", _mask(chunk))
        locals_ = pnames + re.findall(r"(?im)^\s*\"?([\w$#]+)\"?\s+(?:CONSTANT\s+)?[\w$#]",
                                      _mask(chunk)[:decl_end.start()] if decl_end else "")
        rest = chunk[re.match(r"(?is)(?:FUNCTION|PROCEDURE)\s+\"?[\w$#]+\"?\s*(\(.*?\))?", chunk).end():]
        rest = re.sub(r"(?is)\bRETURN\s+SELF\s+AS\s+RESULT\b", "RETURN " + T, rest, count=1)
        rest = re.sub(r"(?is)\bEND\s+\"?[\w$#]+\"?\s*;\s*$", "END;", rest.strip())   # END <method>;
        if kind == "CONSTRUCTOR":
            notes.append(f"{T}.{name}: a user-defined constructor is not converted — the type's attribute "
                         f"constructor ROW(...)::{type_name.lower()} remains; convert it by hand")
            continue
        if kind in ("MEMBER", "MAP", "ORDER"):
            if what == "PROCEDURE" and re.search(r"(?i)\b(OUT)\b", ptext):
                notes.append(f"{T}.{name}: member procedure with OUT parameters — convert by hand")
                continue
            if re.search(r"(?i)\bSELF\s+IN\s+OUT\b|\bSELF\s+IN\b", ptext):
                ptext = re.sub(r"(?i)\bSELF\s+IN\s+(?:OUT\s+(?:NOCOPY\s+)?)?[\w$#.]+\s*,?\s*", "", ptext)
            params = f"SELF IN {T}" + (f", {ptext}" if ptext else "")
            rest, sql_use = _with_self_attrs(rest, attrs, locals_)
            if sql_use:
                notes.append(f"{T}.{name}: an attribute name is used inside a SQL statement — PostgreSQL "
                             f"reads it as a column; qualify it as self.<attr> if it means the attribute")
            if what == "FUNCTION":
                src = f"CREATE OR REPLACE FUNCTION {fn_name(T, name)} ({params}) {rest}"
            else:
                # IN OUT SELF: return the object; the whole original body runs
                # as a nested block, then RETURN SELF.
                body_m = re.match(r"(?is)\s*(?:IS|AS)\b(.*)$", rest)
                inner = body_m.group(1) if body_m else rest
                inner = re.sub(r"(?is)\bEND\s*(?:\"?[\w$#]+\"?)?\s*;\s*$", "END;", inner.strip())
                inner = re.sub(r"(?i)\bRETURN\s*;", "RETURN SELF;", inner)
                src = (f"CREATE OR REPLACE FUNCTION {fn_name(T, name)} ({params}) RETURN {T} IS BEGIN "
                       f"DECLARE {inner} RETURN SELF; END;")
        else:                                                  # STATIC
            src = f"CREATE OR REPLACE {what} {fn_name(T, name)} {('(' + ptext + ')') if ptext else ''} {rest}"
        r = transpiler.transpile(src)
        if r.blockers or not r.converted.strip():
            notes.append(f"{T}.{name}: does not convert ({'; '.join(r.blockers) or 'no output'})")
            continue
        stmts.append(r.converted)
        if kind in ("MAP", "ORDER"):
            notes.append(f"{T}.{name}: {kind} method converted as a function, but PostgreSQL does not use it "
                         f"to compare or sort {type_name.lower()} values")
    return stmts, notes


def _odci_aggregate_methods(type_name: str, attrs: List[str], members, transpiler):
    """An ODCIAggregate implementation type (a user-defined aggregate). Its
    methods keep their state in an IN OUT context and return a status;
    as PostgreSQL aggregate support functions each returns the new state:

    * ODCIAggregateInitialize(ctx IN OUT t)         → t__odciaggregateinitialize() RETURNS t
    * ODCIAggregateIterate(self IN OUT t, v IN x)   → t__odciaggregateiterate(self t, v x) RETURNS t
    * ODCIAggregateMerge(self IN OUT t, c2 IN t)    → t__odciaggregatemerge(self t, c2 t) RETURNS t
    * ODCIAggregateTerminate(self IN t, r OUT y, f) → t__odciaggregateterminate(self t, f numeric) RETURNS y

    ``FUNCTION f(...) AGGREGATE USING t`` then becomes CREATE AGGREGATE
    (PLSQLTranspiler._odci_aggregate)."""
    T, stmts, notes = type_name.upper(), [], []
    for _kind, _what, name, chunk in members:
        ptext, _pn = _params(chunk)
        params = [p.strip() for p in ptext.split(",") if p.strip()]
        body_m = re.search(r"(?is)\bRETURN\s+[\w$#.]+\s+(?:IS|AS)\b(.*)$", chunk)
        if not body_m:
            notes.append(f"{T}.{name}: not recognised — convert by hand")
            continue
        body = re.sub(r"(?is)\bEND\s*(?:\"?[\w$#]+\"?)?\s*;\s*$", "END;", body_m.group(1).strip())
        fn = fn_name(T, name)
        if name == "ODCIAGGREGATEINITIALIZE":
            ctx = re.match(r"\s*\"?([\w$#]+)", params[0]).group(1) if params else "ctx"
            body = re.sub(r"(?i)\bRETURN\s+[^;]+;", f"RETURN {ctx};", body)
            src = f"FUNCTION {fn} RETURN {T} IS {ctx} {T}; BEGIN DECLARE {body} RETURN {ctx}; END;"
        elif name == "ODCIAGGREGATETERMINATE":
            out = next((p for p in params if re.search(r"(?i)\bOUT\b", p)), None)
            if not out:
                notes.append(f"{T}.{name}: no OUT result parameter — convert by hand")
                continue
            om = re.match(r"(?is)\s*\"?([\w$#]+)\"?\s+OUT\s+(?:NOCOPY\s+)?(.+)$", out)
            rname, rtype = om.group(1), om.group(2).strip()
            ins = [p for p in params if p is not out and not re.match(r"(?i)\s*SELF\b", p)]
            body = re.sub(r"(?i)\bRETURN\s+[^;]+;", f"RETURN {rname};", body)
            plist = ", ".join([f"SELF IN {T}"] + ins)
            src = f"FUNCTION {fn} ({plist}) RETURN {rtype} IS {rname} {rtype}; BEGIN DECLARE {body} RETURN {rname}; END;"
        else:                                    # ITERATE / MERGE / DELETE: return the new self
            ins = [re.sub(r"(?i)\bIN\s+OUT\s+(?:NOCOPY\s+)?", "IN ", p) for p in params]
            ins = [p for p in ins if not re.match(r"(?i)\s*SELF\b", p)]
            plist = ", ".join([f"SELF IN {T}"] + ins)
            body = re.sub(r"(?i)\bRETURN\s+[^;]+;", "RETURN SELF;", body)
            src = f"FUNCTION {fn} ({plist}) RETURN {T} IS BEGIN DECLARE {body} RETURN SELF; END;"
        src, _sql = _with_self_attrs(src, attrs, [])
        r = transpiler.transpile(src)
        if r.blockers or not r.converted.strip():
            notes.append(f"{T}.{name}: does not convert ({'; '.join(r.blockers) or 'no output'})")
            continue
        stmts.append(r.converted)
    notes.append(f"{T}: ODCIAggregate type — its methods are the support functions of a PostgreSQL aggregate")
    return stmts, notes


def method_map(catalog: dict) -> Dict[str, Dict[str, Tuple[str, str]]]:
    """{TYPE: {METHOD: (kind, FUNCTION|PROCEDURE)}} for types with methods."""
    out: Dict[str, Dict[str, Tuple[str, str]]] = {}
    for n, t in (catalog or {}).items():
        for kind, what, name in getattr(t, "methods", []) or []:
            if kind != "CONSTRUCTOR":
                out.setdefault(n.upper(), {})[name] = (kind, what)
    return out


def rewrite_method_calls(src: str, catalog: dict, warnings: List[str], self_type: Optional[str] = None) -> str:
    """``v.m(args)`` / ``SELF.m(args)`` / ``T.m(args)`` -> ``t__m(v, args)``;
    a member procedure call statement ``v.p(args);`` -> ``v := t__p(v, args);``."""
    methods = method_map(catalog)
    if not methods:
        return src
    mask = _mask(src)
    names = {m for d in methods.values() for m in d}
    if not re.search(rf"(?i)\.\s*(?:{'|'.join(map(re.escape, names))})\b", mask):
        return src
    # variable / parameter -> type (declarations and parameter lists)
    vtypes: Dict[str, str] = {}
    for m in re.finditer(r"(?i)(?<![\w$#.])\"?([\w$#]+)\"?\s+(?:IN\s+(?:OUT\s+)?|OUT\s+)?(?:NOCOPY\s+)?"
                         r"(?:\"?[\w$#]+\"?\.)?\"?([\w$#]+)\"?\s*(?=[;,):=]|DEFAULT\b)", mask):
        if m.group(2).upper() in methods:
            vtypes[m.group(1).lower()] = m.group(2).upper()
    if self_type:
        vtypes["self"] = self_type.upper()
    edits = []
    from schema.dbms_sql import _args
    for m in re.finditer(r"(?i)(?<![\w$#.])\"?([\w$#]+)\"?\s*\.\s*([\w$#]+)\b", mask):
        obj, meth = m.group(1), m.group(2).upper()
        T = vtypes.get(obj.lower()) or (obj.upper() if obj.upper() in methods else None)
        if not T or meth not in methods.get(T, {}):
            continue
        kind, what = methods[T][meth]
        static = obj.upper() == T and obj.lower() not in vtypes
        after = m.end()
        args: List[str] = []
        po = re.compile(r"\s*\(").match(mask, after)
        if po:
            args, after = _args(src, po.end() - 1)
            args = [a for a in args if a]
        fn = fn_name(T, meth)
        if static:
            edits.append((m.start(), after, f"{fn}({', '.join(args)})"))
            continue
        call = f"{fn}({', '.join([obj] + args)})"
        if what == "PROCEDURE":
            stmt_start = re.search(r"(?:^|[;\s])$", mask[:m.start()]) is not None and \
                re.search(r"(?i)(?:;|\bBEGIN|\bTHEN|\bELSE|\bLOOP|\bIS|\bAS)\s*$", mask[:m.start()])
            if not stmt_start or not re.compile(r"\s*;").match(mask, after):
                warnings.append(f"member procedure {T}.{meth} used in an unexpected place — convert by hand")
                continue
            edits.append((m.start(), after, f"{obj} := {call}"))
        else:
            edits.append((m.start(), after, call))
    # coll(i).m(args): a method of a collection's element -> t__m(coll(i), args)
    ctypes: Dict[str, str] = {}
    for m in re.finditer(r"(?i)(?<![\w$#.])\"?([\w$#]+)\"?\s+(?:IN\s+(?:OUT\s+)?|OUT\s+)?(?:NOCOPY\s+)?"
                         r"(?:\"?[\w$#]+\"?\.)?\"?([\w$#]+)\"?\s*(?=[;,):=]|DEFAULT\b)", mask):
        info = catalog.get(m.group(2).upper())
        elem = re.match(r"\s*([\w$#]+)", getattr(info, "elem", "") or "") if info is not None else None
        if info is not None and getattr(info, "kind", "") == "collection" and elem and \
                elem.group(1).upper() in methods:
            ctypes[m.group(1).lower()] = elem.group(1).upper()
    for m in re.finditer(r"(?i)(?<![\w$#.])([\w$#]+)\s*\(", mask):
        T = ctypes.get(m.group(1).lower())
        if not T or any(s <= m.start() < e for s, e, _ in edits):
            continue
        idx_args, close = _args(src, m.end() - 1)
        mm = re.compile(r"\s*\.\s*([\w$#]+)\b").match(mask, close)
        if not mm or mm.group(1).upper() not in methods[T]:
            continue
        kind, what = methods[T][mm.group(1).upper()]
        if what == "PROCEDURE":
            continue
        after, args = mm.end(), []
        po = re.compile(r"\s*\(").match(mask, after)
        if po:
            args, after = _args(src, po.end() - 1)
            args = [a for a in args if a]
        edits.append((m.start(), after,
                      f"{fn_name(T, mm.group(1).upper())}({', '.join([src[m.start():close]] + args)})"))
    for s, e, t in sorted(edits, reverse=True):
        src = src[:s] + t + src[e:]
    if edits:
        warnings.append("object type method calls rewritten as <type>__<method>(object, ...) calls")
    return src
