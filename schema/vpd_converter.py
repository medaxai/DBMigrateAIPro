"""Oracle Virtual Private Database (DBMS_RLS) → PostgreSQL row-level security.

An Oracle VPD policy names a *policy function* that returns a WHERE-clause
predicate as text; Oracle appends it to every statement on the table.
PostgreSQL row-level security takes the predicate as an *expression* in
CREATE POLICY. The usual policy function builds its predicate from string
literals and session context:

    RETURN 'dept_id = ' || SYS_CONTEXT('APP_CTX', 'DEPT_ID');
    RETURN 'owner = ''' || USER || '''';
    IF SYS_CONTEXT('APP_CTX', 'ROLE') = 'ADMIN' THEN RETURN NULL; END IF;

This module evaluates that string at conversion time: literal text stays SQL,
each context call becomes the PostgreSQL expression that reads the same
value at query time (current_setting('app_ctx.dept_id', true), current_user,
...), a value spliced in quotes is compared as text and one spliced bare as a
number. IF/ELSIF/ELSE chains of RETURNs become a CASE; RETURN NULL or ''
means "no restriction". Anything else (queries, loops, calls to other
functions) cannot be evaluated safely, and that policy is created
*fail-closed* (USING (false)) with the function's source attached, so no
row becomes visible that Oracle would have hidden.

Semantics kept:
* several policies on one table are ANDed in Oracle → each becomes a
  RESTRICTIVE policy, beside one PERMISSIVE ``USING (true)`` base policy;
* SELECT/UPDATE/DELETE → USING; INSERT and the new row of UPDATE are
  checked only when Oracle's update_check (CHK_OPTION) is on → WITH CHECK;
* VPD also applies to the table's owner → FORCE ROW LEVEL SECURITY; Oracle's
  EXEMPT ACCESS POLICY is BYPASSRLS (the load / CDC role needs it);
* a disabled policy is written commented out.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

from schema.identifiers import pg_ident


@dataclass
class VpdPolicy:
    owner: str
    table: str
    name: str
    function_owner: str
    package: Optional[str]
    function: str
    select: bool = True
    insert: bool = True
    update: bool = True
    delete: bool = True
    update_check: bool = False
    enabled: bool = True
    relevant_columns: list = field(default_factory=list)
    source: str = ""                  # policy function / package body source


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# ── Extraction ──────────────────────────────────────────────────────────────

def extract_policies(conn, schemas: Iterable[str]) -> list:
    """VPD policies on the migrated schemas' tables, with their functions'
    source (DBA_POLICIES, DBA_SEC_RELEVANT_COLS, DBA_SOURCE)."""
    owners = [s.upper() for s in schemas]
    binds = {f"o{i}": o for i, o in enumerate(owners)}
    inl = ", ".join(f":{k}" for k in binds)
    cur = conn.cursor()
    cur.execute(
        f"SELECT object_owner, object_name, policy_name, pf_owner, package, function, sel, ins, upd, del, "
        f"chk_option, enable FROM dba_policies WHERE object_owner IN ({inl}) "
        f"ORDER BY object_owner, object_name, policy_name", binds)
    policies = [VpdPolicy(o, t, n, fo, pk, fn, s == "YES", i == "YES", u == "YES", d == "YES",
                          chk == "YES", en == "YES")
                for o, t, n, fo, pk, fn, s, i, u, d, chk, en in cur.fetchall()]
    try:
        cur.execute(f"SELECT object_owner, object_name, policy_name, sec_rel_column FROM dba_sec_relevant_cols "
                    f"WHERE object_owner IN ({inl})", binds)
        cols = {}
        for o, t, n, c in cur.fetchall():
            cols.setdefault((o, t, n), []).append(c)
        for p in policies:
            p.relevant_columns = cols.get((p.owner, p.table, p.name), [])
    except Exception:
        pass
    for p in policies:
        obj = p.package or p.function
        typ = "PACKAGE BODY" if p.package else "FUNCTION"
        cur.execute("SELECT text FROM dba_source WHERE owner = :o AND name = :n AND type = :t ORDER BY line",
                    {"o": p.function_owner, "n": obj, "t": typ})
        p.source = "".join(r[0] for r in cur.fetchall())
    cur.close()
    return policies


# ── Predicate evaluation ───────────────────────────────────────────────────

class Unsupported(Exception):
    pass


def _strip_comments(src: str) -> str:
    out, i, n = [], 0, len(src)
    while i < n:
        if src.startswith("--", i):
            j = src.find("\n", i)
            i = n if j == -1 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            i = n if j == -1 else j + 2
        elif src[i] == "'":
            j = i + 1
            while j < n:
                if src[j] == "'" and src[j + 1:j + 2] == "'":
                    j += 2
                elif src[j] == "'":
                    break
                else:
                    j += 1
            out.append(src[i:j + 1])
            i = j + 1
        else:
            out.append(src[i])
            i += 1
    return "".join(out)


def function_body(source: str, function: str):
    """(parameter names, statements between BEGIN and END) of the policy
    function — standalone, or inside a package body."""
    src = _strip_comments(source)
    m = re.search(rf"(?is)\bFUNCTION\s+\"?{re.escape(function)}\"?\s*(\((.*?)\))?\s*RETURN\b.*?\b(?:IS|AS)\b", src)
    if not m:
        raise Unsupported(f"function {function} not found in its source")
    params = [re.match(r"\s*\"?(\w+)", p).group(1).upper() for p in (m.group(2) or "").split(",") if p.strip()]
    rest = src[m.end():]
    begin = re.search(r"(?i)\bBEGIN\b", rest)
    if not begin:
        raise Unsupported("no BEGIN")
    decls = rest[:begin.start()]
    if re.search(r"(?i)\b(CURSOR|FUNCTION|PROCEDURE)\b", decls):
        raise Unsupported("declarations with cursors or nested routines")
    body, depth = rest[begin.end():], 1
    for t in re.finditer(r"(?i)'(?:[^']|'')*'|\b(BEGIN|CASE|END(?:\s+(?:IF|LOOP|CASE))?)\b", body):
        word = re.sub(r"\s+", " ", (t.group(1) or "").upper())
        if word in ("BEGIN", "CASE"):
            depth += 1
        elif word in ("END", "END CASE"):
            depth -= 1
            if depth == 0:
                return params, body[:t.start()]
    raise Unsupported("unbalanced BEGIN/END")


def _split_concat(expr: str) -> list:
    parts, cur, depth, i, n = [], [], 0, 0, len(expr)
    while i < n:
        ch = expr[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if expr[j] == "'" and expr[j + 1:j + 2] == "'":
                    j += 2
                elif expr[j] == "'":
                    break
                else:
                    j += 1
            cur.append(expr[i:j + 1])
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if depth == 0 and expr.startswith("||", i):
            parts.append("".join(cur).strip())
            cur = []
            i += 2
            continue
        cur.append(ch)
        i += 1
    parts.append("".join(cur).strip())
    return parts


def _value_sql(part: str, env: dict) -> str:
    """A non-literal piece of the predicate string → PostgreSQL text expression."""
    from schema.transpiler import sys_context_sql
    p = part.strip()
    while p.startswith("(") and p.endswith(")"):
        p = p[1:-1].strip()
    m = re.fullmatch(r"(?is)SYS_CONTEXT\s*\(\s*('(?:[^']|'')*'|[\w.]+)\s*,\s*('(?:[^']|'')*'|[\w.]+)\s*(?:,\s*\d+\s*)?\)", p)
    if m:
        return sys_context_sql(m.group(1), m.group(2))
    if re.fullmatch(r"(?i)USER", p):
        return "current_user::text"
    m = re.fullmatch(r"(?is)(UPPER|LOWER|TRIM)\s*\((.*)\)", p)
    if m:
        return f"{m.group(1).lower()}({_value_sql(m.group(2), env)})"
    m = re.fullmatch(r"(?is)NVL\s*\((.*),\s*('(?:[^']|'')*')\s*\)", p)
    if m:
        return f"COALESCE({_value_sql(m.group(1), env)}, {m.group(2)})"
    key = p.upper()
    if key in env:
        return env[key]
    raise Unsupported(f"value {p!r} is not a session context")


def predicate_sql(expr: str, env: dict) -> Optional[str]:
    """Evaluate a PL/SQL string expression returning a predicate into a
    PostgreSQL boolean expression. None = no restriction (NULL / '')."""
    e = expr.strip()
    while e.startswith("(") and e.endswith(")") and _balanced(e[1:-1]):
        e = e[1:-1].strip()
    if re.fullmatch(r"(?i)NULL|''", e):
        return None
    if re.fullmatch(r"[A-Za-z_][\w$#]*", e) and e.upper() in env.get("__preds__", {}):
        return env["__preds__"][e.upper()]
    pieces = _split_concat(e)
    sql, values = [], []
    for piece in pieces:
        if re.fullmatch(r"'(?:[^']|'')*'", piece):
            sql.append(piece[1:-1].replace("''", "'"))
        else:
            sql.append(f"\x00{len(values)}\x00")
            values.append(_value_sql(piece, env))
    text = "".join(sql).strip()
    if not text:
        return None

    def splice(m):
        return f"({values[int(m.group(1))]})"
    # 'x' || v || ''  → a quoted value → compared as text
    text = re.sub(r"'\x00(\d+)\x00'", splice, text)
    # bare value → it was a number in the SQL text
    text = re.sub(r"\x00(\d+)\x00", lambda m: f"({values[int(m.group(1))]})::numeric", text)
    from schema.transpiler import PLSQLTranspiler
    conv = PLSQLTranspiler().convert_query(f"SELECT 1 FROM dbm_vpd_t WHERE {text}").converted
    w = re.search(r"(?is)\bWHERE\b(.*)$", conv)
    return (w.group(1) if w else text).strip().rstrip(";").strip()


def _balanced(text: str) -> bool:
    depth, in_str = 0, False
    for ch in text:
        if ch == "'":
            in_str = not in_str
        elif not in_str:
            depth += ch == "("
            depth -= ch == ")"
            if depth < 0:
                return False
    return depth == 0


def _condition_sql(cond: str, env: dict) -> str:
    """A PL/SQL boolean condition on session context → PostgreSQL."""
    from schema.transpiler import sys_context_sql
    out = re.sub(r"(?is)SYS_CONTEXT\s*\(\s*('(?:[^']|'')*')\s*,\s*('(?:[^']|'')*')\s*(?:,\s*\d+\s*)?\)",
                 lambda m: sys_context_sql(m.group(1), m.group(2)), cond)
    out = re.sub(r"(?i)\bUSER\b", "current_user", out)
    for k, v in env.items():
        if not k.startswith("__"):
            out = re.sub(rf"(?i)\b{re.escape(k)}\b", f"({v})", out)
    if re.search(r"(?i)\b(SELECT|SYS_CONTEXT)\b", out) or re.search(r"\b[a-zA-Z_]\w*\s*\(", re.sub(
            r"(?i)\b(current_setting|upper|lower|trim|coalesce|nvl|host|inet_client_addr|current_schema|"
            r"current_database|pg_backend_pid|nullif|in|and|or|not)\s*\(", "", out)):
        raise Unsupported(f"condition {cond.strip()!r}")
    return out.replace("NVL(", "COALESCE(").strip()


def evaluate_function(source: str, function: str, schema: str = "", table: str = "") -> Optional[str]:
    """The policy function as one PostgreSQL boolean expression (None = no
    restriction). Raises Unsupported for anything that cannot be evaluated.
    Oracle calls it with (object schema, object name): those parameters are
    the protected table's own names."""
    params, body = function_body(source, function)
    env: dict = {"__preds__": {}}
    for name, value in zip(params, (schema, table)):
        env[name] = "'" + value.replace("'", "''") + "'"
    return _block(_statements(body), env)


def _statements(body: str) -> list:
    out, cur, i, n = [], [], 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if body[j] == "'" and body[j + 1:j + 2] == "'":
                    j += 2
                elif body[j] == "'":
                    break
                else:
                    j += 1
            cur.append(body[i:j + 1])
            i = j + 1
            continue
        if ch == ";":
            st = "".join(cur).strip()
            if st:
                out.append(st)
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


_MISSING = object()


def _block(stmts: list, env: dict):
    """Evaluate a statement list that must end in RETURN (or an IF whose
    every branch returns). Returns the predicate expression."""
    i = 0
    while i < len(stmts):
        st = stmts[i]
        if re.match(r"(?i)^EXCEPTION\b", st):
            break                                   # handler: not on the normal path
        if re.match(r"(?i)^RETURN\b", st):
            return predicate_sql(st[6:].strip(), env)
        if re.fullmatch(r"(?i)NULL", st):
            i += 1
            continue
        m = re.fullmatch(r"(?is)([A-Za-z_][\w$#]*)\s*:=\s*(.*)", st)
        if m:
            name, value = m.group(1).upper(), m.group(2)
            try:
                env["__preds__"][name] = predicate_sql(value, env)
            except Unsupported:
                env.pop(name, None)
            try:
                env[name] = _value_sql(value, env)
            except Unsupported:
                pass
            i += 1
            continue
        if re.match(r"(?i)^IF\b", st):
            # Re-join the IF ... END IF statements, then split into branches.
            depth, j, parts = 0, i, []
            while j < len(stmts):
                s = stmts[j]
                parts.append(s)
                depth += len(re.findall(r"(?i)^\s*IF\b|\bTHEN\s+IF\b", s))
                depth -= len(re.findall(r"(?i)\bEND\s+IF\s*$", s))
                if depth <= 0:
                    break
                j += 1
            return _if_chain(parts, env, stmts[j + 1:])
        raise Unsupported(f"statement {st[:60]!r}")
    raise Unsupported("no RETURN")


def _if_chain(parts: list, env: dict, rest: list):
    """IF c1 THEN ... [ELSIF c2 THEN ...] [ELSE ...] END IF → CASE. Without an
    ELSE, the statements after END IF are the ELSE. Nested IFs are not
    evaluated (their ELSE would be ambiguous here)."""
    text = ";\n".join(parts)
    text = re.sub(r"(?is)\bEND\s+IF\s*$", "", text).strip()
    if len(re.findall(r"(?i)(?<!END\s)\bIF\b", re.sub(r"(?i)\bEND\s+IF\b", "", text))) > 1:
        raise Unsupported("nested IF")
    branches = re.split(r"(?i)\bELSIF\b|\bELSE\b", text)
    heads = [m.group(0).upper() for m in re.finditer(r"(?i)\bELSIF\b|\bELSE\b", text)]
    whens, otherwise = [], _MISSING
    first = re.match(r"(?is)^IF\s+(.*?)\s+THEN\s+(.*)$", branches[0])
    if not first:
        raise Unsupported("IF form")
    items = [("IF", first.group(1), first.group(2))]
    for head, br in zip(heads, branches[1:]):
        if head == "ELSIF":
            m = re.match(r"(?is)^\s*(.*?)\s+THEN\s+(.*)$", br)
            if not m:
                raise Unsupported("ELSIF form")
            items.append(("ELSIF", m.group(1), m.group(2)))
        else:
            items.append(("ELSE", None, br))
    for kind, cond, body in items:
        sub = _statements(body)
        val = _block(sub, dict(env, __preds__=dict(env["__preds__"])))
        pred = "true" if val is None else f"({val})"
        if kind == "ELSE":
            otherwise = pred
        else:
            whens.append((_condition_sql(cond, env), pred))
    if otherwise is _MISSING:
        val = _block(rest, env)
        otherwise = "true" if val is None else f"({val})"
    return "CASE " + " ".join(f"WHEN {c} THEN {p}" for c, p in whens) + f" ELSE {otherwise} END"


# ── DDL ────────────────────────────────────────────────────────────────────

@dataclass
class VpdResult:
    statements: list = field(default_factory=list)
    manual: list = field(default_factory=list)
    converted: int = 0
    fail_closed: int = 0


def convert_policies(policies: list, schema_map: Optional[dict] = None) -> VpdResult:
    smap = {k.upper(): v for k, v in (schema_map or {}).items()}
    res = VpdResult()
    tables_done: set = set()
    for p in policies:
        s = smap.get(p.owner.upper(), p.owner.lower())
        tbl = f"{_q(s)}.{_q(pg_ident(p.table.lower()))}"
        pol = pg_ident(p.name.lower())
        if not p.enabled:
            res.statements.append(f"-- Oracle policy {p.name} on {p.owner}.{p.table} is disabled: not created")
            continue
        if tbl not in tables_done:
            tables_done.add(tbl)
            res.statements += [
                f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY",
                f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY",
                f"DROP POLICY IF EXISTS dbm_vpd_base ON {tbl}",
                f"CREATE POLICY dbm_vpd_base ON {tbl} AS PERMISSIVE FOR ALL USING (true) WITH CHECK (true)",
            ]
        fn = p.function
        try:
            expr = evaluate_function(p.source, fn, p.owner, p.table)
            res.converted += 1
        except Unsupported as exc:
            expr = "false"
            res.fail_closed += 1
            res.manual.append(
                f"policy {p.name} on {p.owner}.{p.table}: predicate function "
                f"{p.function_owner}.{(p.package + '.') if p.package else ''}{fn} could not be evaluated "
                f"({exc}); created fail-closed (USING (false)) - write its USING expression by hand")
        if p.relevant_columns:
            res.manual.append(f"policy {p.name} on {p.owner}.{p.table} is column-relevant "
                              f"({', '.join(p.relevant_columns)}): PostgreSQL applies it to every query; "
                              f"use a view or column privileges for masking")
        using = "true" if expr is None else expr
        for cmd, on, check in (("SELECT", p.select, False), ("UPDATE", p.update, p.update_check),
                               ("DELETE", p.delete, False), ("INSERT", p.insert and p.update_check, True)):
            if not on:
                continue
            name = _q(pg_ident(f"{pol}_{cmd.lower()}"))
            res.statements.append(f"DROP POLICY IF EXISTS {name} ON {tbl}")
            if cmd == "INSERT":
                clause = f"WITH CHECK ({using})"
            elif check:
                clause = f"USING ({using}) WITH CHECK ({using})"
            else:
                clause = f"USING ({using})"
            res.statements.append(f"CREATE POLICY {name} ON {tbl} AS RESTRICTIVE FOR {cmd} {clause}")
    if tables_done:
        res.manual.append("VPD applies to the table owner too, so tables use FORCE ROW LEVEL SECURITY: the role "
                          "that loads data and applies CDC needs BYPASSRLS (Oracle: EXEMPT ACCESS POLICY)")
    return res
