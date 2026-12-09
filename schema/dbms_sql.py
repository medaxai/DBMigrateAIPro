"""
DBMS_SQL cursors -> PL/pgSQL dynamic SQL  (catalog DBMS-06).

The usual sequence::

    c := DBMS_SQL.OPEN_CURSOR;                 c := 1;
    DBMS_SQL.PARSE(c, stmt, DBMS_SQL.NATIVE);  __dsql_c := stmt;  (DDL runs here, as in Oracle)
    DBMS_SQL.BIND_VARIABLE(c, ':id', v);       -- (bound at EXECUTE)
    n := DBMS_SQL.EXECUTE(c);           ->     EXECUTE ora_sql_binds(__dsql_c, ARRAY['id']) USING v;
                                               GET DIAGNOSTICS n = ROW_COUNT;
    DBMS_SQL.CLOSE_CURSOR(c);                  c := NULL;

and for a query (DEFINE_COLUMN present) EXECUTE opens a refcursor, and
FETCH_ROWS / COLUMN_VALUE become FETCH ... INTO the defined variables::

    LOOP                                       LOOP
      EXIT WHEN DBMS_SQL.FETCH_ROWS(c) = 0;      FETCH __dcur_c INTO v1, v2; EXIT WHEN NOT FOUND;
      DBMS_SQL.COLUMN_VALUE(c, 1, v1);           (v1 already holds column 1)

ora_sql_binds (compatibility pack) turns the named placeholders into $1, $2
... at run time, outside string literals, so the statement text can be built
at run time as in Oracle.

Converted only when exact: the cursor is opened in the routine, every
DBMS_SQL call is one of the forms above, each bind dominates its EXECUTE
(same or enclosing block) and nothing it reads is assigned between the bind
and the EXECUTE (Oracle binds the value at BIND_VARIABLE time). Otherwise
the routine's DBMS_SQL calls are left as written with a warning.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from schema.savepoints import _mask

_UNSUPPORTED = re.compile(
    r"(?i)\bDBMS_SQL\s*\.\s*(DESCRIBE_COLUMNS\w*|DEFINE_ARRAY|BIND_ARRAY|VARIABLE_VALUE\w*|COLUMN_VALUE_LONG|"
    r"DEFINE_COLUMN_LONG|LAST_\w+|TO_REFCURSOR|TO_CURSOR_NUMBER|RETURN_RESULT|GET_NEXT_RESULT|"
    r"DEFINE_COLUMN_RAW|DEFINE_COLUMN_CHAR|DEFINE_COLUMN_ROWID|COLUMN_VALUE_CHAR|COLUMN_VALUE_RAW|"
    r"COLUMN_VALUE_ROWID|BIND_VARIABLE_CHAR|BIND_VARIABLE_RAW|BIND_VARIABLE_ROWID)\b")
_CALL = re.compile(r"(?i)\bDBMS_SQL\s*\.\s*(\w+)\s*\(")
_DDL = re.compile(r"(?i)^\s*(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|COMMENT|RENAME)\b")


class _Skip(Exception):
    pass


def _args(src: str, open_paren: int) -> Tuple[List[str], int]:
    """The comma-separated arguments of the call whose '(' is at
    ``open_paren`` (strings and nested parentheses respected), and the index
    just past its ')'."""
    depth, i, start, out = 0, open_paren, open_paren + 1, []
    while i < len(src):
        ch = src[i]
        if ch == "'":
            j = i + 1
            while j < len(src):
                if src[j] == "'" and src[j + 1:j + 2] == "'":
                    j += 2
                    continue
                if src[j] == "'":
                    break
                j += 1
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                out.append(src[start:i].strip())
                return out, i + 1
        elif ch == "," and depth == 1:
            out.append(src[start:i].strip())
            start = i + 1
        i += 1
    raise _Skip("unbalanced call")


_BLK = re.compile(r"(?i)\b(END\s+(?:IF|LOOP|CASE)\b|END\b|BEGIN\b|IF\b|LOOP\b|CASE\b)")


def _stacks(mask: str) -> List[Tuple[int, Tuple[int, ...]]]:
    """(position, stack of open block starts) at each block keyword."""
    out, stack = [(0, ())], []
    for m in _BLK.finditer(mask):
        w = m.group(1).upper()
        if w.startswith("END"):
            if stack:
                stack.pop()
        else:
            stack.append(m.start())
        out.append((m.end(), tuple(stack)))
    return out


def _stack_at(stacks, pos: int) -> Tuple[int, ...]:
    cur = ()
    for p, s in stacks:
        if p > pos:
            break
        cur = s
    return cur


def _dominates(a: Tuple[int, ...], b: Tuple[int, ...]) -> bool:
    return b[:len(a)] == a


def _idents(expr: str) -> List[str]:
    return [m.group(0).lower() for m in re.finditer(r"(?<![\w$#'.])[A-Za-z_][\w$#]*", _mask(expr))
            if m.group(0).upper() not in ("NULL", "TRUE", "FALSE", "AND", "OR", "NOT")]


def _assigned_between(mask: str, names: List[str], a: int, b: int) -> bool:
    seg = mask[a:b]
    for n in names:
        if re.search(rf"(?i)(?<![\w$#.]){re.escape(n)}\s*(?:\([^;]*?\))?\s*:=", seg):
            return True
        if re.search(rf"(?i)\bINTO\b[^;]*(?<![\w$#.]){re.escape(n)}\b", seg):
            return True
        if re.search(rf"(?i)\bCOLUMN_VALUE\s*\([^;]*,\s*{re.escape(n)}\s*\)", seg):
            return True
        if re.search(rf"(?i)\bFOR\s+{re.escape(n)}\s+IN\b", seg):
            return True
    return False


def convert_dbms_sql(src: str, warnings: List[str]) -> str:
    if not re.search(r"(?i)\bDBMS_SQL\s*\.", src):
        return src
    bad = _UNSUPPORTED.search(src)
    if bad:
        warnings.append(f"DBMS_SQL not converted: {bad.group(1).upper()} has no exact PL/pgSQL form — "
                        f"rewrite this routine with EXECUTE ... USING / OPEN ... FOR EXECUTE by hand")
        return src
    try:
        out = _convert(src)
    except _Skip as why:
        warnings.append(f"DBMS_SQL not converted: {why} — rewrite with EXECUTE ... USING / "
                        f"OPEN ... FOR EXECUTE by hand")
        return src
    if re.search(r"(?i)\bDBMS_SQL\s*\.\s*(?!NATIVE\b|V6\b|V7\b)\w+", _mask(out)):
        warnings.append("DBMS_SQL not converted: a call outside the OPEN/PARSE/BIND/EXECUTE/FETCH/CLOSE "
                        "pattern — rewrite with EXECUTE ... USING by hand")
        return src
    warnings.append("DBMS_SQL cursor calls rewritten as EXECUTE ... USING / OPEN ... FOR EXECUTE "
                    "(placeholders bound by name at run time with ora_sql_binds)")
    return out


def _convert(src: str) -> str:
    mask = _mask(src)
    cursors: Dict[str, int] = {}
    for m in re.finditer(r"(?i)(?<![\w$#.])([A-Za-z_][\w$#]*)\s*(?:INTEGER|NUMERIC|NUMBER|BIGINT|INT)?"
                         r"\s*:=\s*DBMS_SQL\s*\.\s*OPEN_CURSOR\b(\s*\(\s*\))?", mask):
        cursors.setdefault(m.group(1).lower(), len(cursors) + 1)
    if not cursors:
        raise _Skip("the cursor is not opened in this routine")
    stacks = _stacks(mask)
    calls = []                                     # (start, end_of_stmt, member, args, stmt_start)
    for m in _CALL.finditer(mask):
        member = m.group(1).upper()
        if member == "OPEN_CURSOR":
            continue
        args, end = _args(src, m.end() - 1)
        if not args or args[0].lower() not in cursors:
            raise _Skip(f"DBMS_SQL.{member} on a cursor not opened here")
        calls.append((m.start(), end, member, args))

    defines: Dict[str, Dict[int, str]] = {c: {} for c in cursors}
    for s, e, member, args in calls:
        if member == "DEFINE_COLUMN":
            if len(args) < 3 or not re.fullmatch(r"\d+", args[1]):
                raise _Skip("DEFINE_COLUMN with a computed position")
            defines[args[0].lower()][int(args[1])] = args[2]
    query = {c: bool(d) for c, d in defines.items()}

    edits: List[Tuple[int, int, str]] = []         # (start, end, replacement)

    def stmt_end(pos: int) -> int:
        m = re.compile(r"\s*;").match(src, pos)
        if not m:
            raise _Skip("DBMS_SQL call used inside an expression")
        return m.end()

    def target_of(start: int) -> Tuple[Optional[str], int]:
        """``n :=`` before a function call at ``start`` → (n, start of statement)."""
        m = re.search(r"(?i)(?<![\w$#.])([A-Za-z_][\w$#.]*)\s*:=\s*$", mask[:start])
        return (m.group(1), m.start()) if m else (None, start)

    def fetch(c: str) -> str:
        d = defines[c]
        if sorted(d) != list(range(1, len(d) + 1)):
            raise _Skip("DEFINE_COLUMN positions are not 1..n")
        return f"FETCH __dcur_{c} INTO {', '.join(d[i] for i in sorted(d))};"

    def close(c: str) -> str:
        return (f"IF EXISTS (SELECT 1 FROM pg_cursors WHERE name = __dcur_{c}::text) THEN "
                f"CLOSE __dcur_{c}; END IF;")

    for idx, (s, e, member, args) in enumerate(calls):
        c = args[0].lower()
        if member == "OPEN_CURSOR":
            continue
        if member == "PARSE":
            if len(args) < 2:
                raise _Skip("PARSE without a statement")
            text = args[1]
            if re.match(r"(?is)\s*'\s*(BEGIN|DECLARE)\b", text):
                raise _Skip("PARSE of a PL/SQL block")
            rep = f"__dsql_{c} := {text};"
            if not query[c]:
                rep += f" IF ora_sql_is_ddl(__dsql_{c}) THEN EXECUTE __dsql_{c}; END IF;"
            edits.append((s, stmt_end(e), rep))
        elif member in ("BIND_VARIABLE", "DEFINE_COLUMN"):
            if member == "BIND_VARIABLE" and (len(args) < 3 or not re.fullmatch(r"'[^']+'", args[1])):
                raise _Skip("BIND_VARIABLE with a computed placeholder name")
            edits.append((s, stmt_end(e), ""))
        elif member in ("EXECUTE", "EXECUTE_AND_FETCH"):
            tgt, st = target_of(s)
            end = stmt_end(e)
            if tgt is None:
                raise _Skip(f"DBMS_SQL.{member} result not assigned")
            here = _stack_at(stacks, s)
            parses = [x for x in calls[:idx] if x[2] == "PARSE" and x[3][0].lower() == c]
            if not parses or not _dominates(_stack_at(stacks, parses[-1][0]), here):
                raise _Skip("PARSE does not always run before EXECUTE")
            names: List[str] = []
            values: Dict[str, Tuple[str, int]] = {}
            for x in calls[:idx]:
                if x[2] == "BIND_VARIABLE" and x[3][0].lower() == c:
                    name = x[3][1].strip("'").lstrip(":").lower()
                    if not _dominates(_stack_at(stacks, x[0]), here):
                        if name in values or any(n == name for n in names):
                            raise _Skip("a bind inside a branch the EXECUTE does not share")
                        raise _Skip("a bind inside a branch the EXECUTE does not share")
                    if name not in names:
                        names.append(name)
                    values[name] = (x[3][2], x[1])
            for name in names:
                expr, at = values[name]
                if _assigned_between(mask, _idents(expr), at, s):
                    raise _Skip(f"the value bound to :{name} changes before EXECUTE")
            stmt = f"ora_sql_binds(__dsql_{c}, ARRAY[{', '.join(repr(n) for n in names)}]::text[])" \
                if names else f"__dsql_{c}"
            using = f" USING {', '.join(values[n][0] for n in names)}" if names else ""
            if query[c]:
                rep = f"{close(c)} OPEN __dcur_{c} FOR EXECUTE {stmt}{using};"
                if member == "EXECUTE_AND_FETCH":
                    rep += f" {fetch(c)} {tgt} := CASE WHEN FOUND THEN 1 ELSE 0 END;"
                else:
                    rep += f" {tgt} := 0;"
            else:
                if member == "EXECUTE_AND_FETCH":
                    raise _Skip("EXECUTE_AND_FETCH without DEFINE_COLUMN")
                rep = (f"IF ora_sql_is_ddl(__dsql_{c}) THEN {tgt} := 0; ELSE EXECUTE {stmt}{using}; "
                       f"GET DIAGNOSTICS {tgt} = ROW_COUNT; END IF;")
            edits.append((st, end, rep))
        elif member == "FETCH_ROWS":
            if not query[c]:
                raise _Skip("FETCH_ROWS without DEFINE_COLUMN")
            f = fetch(c)
            before = mask[:s]
            after_m = re.compile(r"\s*(=|<>|!=|>=|<=|>|<)\s*(\d+)").match(mask, e)
            op, num = (after_m.group(1), int(after_m.group(2))) if after_m else (None, None)
            found = None
            if op is not None:
                if (op, num) in (("=", 0), ("<=", 0), ("<", 1)):
                    found = "NOT FOUND"
                elif (op, num) in ((">", 0), ("<>", 0), ("!=", 0), (">=", 1), ("=", 1)):
                    found = "FOUND"
            ex = re.search(r"(?i)\bEXIT\s+WHEN\s*$", before)
            wh = re.search(r"(?i)\bWHILE\s*$", before)
            iff = re.search(r"(?i)(?<!END\s)\bIF\s*$", before)
            tgt, st = target_of(s)
            if ex and found and re.compile(r"\s*;").match(mask, after_m.end()):
                cond = "NOT FOUND" if found == "NOT FOUND" else "FOUND"
                edits.append((ex.start(), stmt_end(after_m.end()), f"{f} EXIT WHEN {cond};"))
            elif wh and found == "FOUND":
                lm = re.compile(r"(?i)\s*LOOP\b").match(mask, after_m.end())
                if not lm:
                    raise _Skip("WHILE FETCH_ROWS form")
                edits.append((wh.start(), lm.end(), f"LOOP {f} EXIT WHEN NOT FOUND;"))
            elif iff and found:
                th = re.compile(r"(?i)\s*THEN\b").match(mask, after_m.end())
                if not th:
                    raise _Skip("IF FETCH_ROWS form")
                edits.append((iff.start(), th.end(), f"{f} IF {found} THEN"))
            elif tgt and op is None:
                edits.append((st, stmt_end(e), f"{f} {tgt} := CASE WHEN FOUND THEN 1 ELSE 0 END;"))
            else:
                raise _Skip("FETCH_ROWS used in an unrecognised form")
        elif member == "COLUMN_VALUE":
            if len(args) != 3 or not re.fullmatch(r"\d+", args[1]):
                raise _Skip("COLUMN_VALUE with error/length arguments or a computed position")
            src_var = defines[c].get(int(args[1]))
            if src_var is None:
                raise _Skip("COLUMN_VALUE of a column never defined")
            same = src_var.lower() == args[2].lower()
            edits.append((s, stmt_end(e), "" if same else f"{args[2]} := {src_var};"))
        elif member == "CLOSE_CURSOR":
            rep = (close(c) + " " if query[c] else "") + f"{args[0]} := NULL;"
            edits.append((s, stmt_end(e), rep))
        elif member == "IS_OPEN":
            edits.append((s, e, f"({args[0]} IS NOT NULL)"))
        else:
            raise _Skip(f"DBMS_SQL.{member}")

    # OPEN_CURSOR: any non-NULL cursor number (IS_OPEN tests NOT NULL).
    for m in re.finditer(r"(?i)\bDBMS_SQL\s*\.\s*OPEN_CURSOR\b(\s*\(\s*\))?", mask):
        name = re.search(r"(?i)([A-Za-z_][\w$#]*)\s*(?:INTEGER|NUMERIC|NUMBER|BIGINT|INT)?\s*:=\s*$",
                         mask[:m.start()])
        edits.append((m.start(), m.end(), str(cursors[name.group(1).lower()]) if name else "1"))

    edits.sort()
    for a, b in zip(edits, edits[1:]):
        if a[1] > b[0]:
            raise _Skip("overlapping DBMS_SQL calls")
    out = src
    for s, e, rep in reversed(edits):
        if not rep:                                # a dropped call: drop its now-empty line too
            ls = out.rfind("\n", 0, s) + 1
            le = re.compile(r"[ \t]*(?:\r?\n|$)").match(out, e)
            if not out[ls:s].strip() and le:
                s, e = ls, le.end()
        out = out[:s] + rep + out[e:]
    return out
