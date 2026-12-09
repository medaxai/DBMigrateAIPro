"""Oracle DATE has whole seconds; the PostgreSQL TIMESTAMP it maps to keeps
microseconds, and a cast to timestamp(0) ROUNDS where Oracle TRUNCATES.

Measured on Oracle 19c and PostgreSQL 17:

* ``CAST(TIMESTAMP '2026-01-01 23:59:59.7' AS DATE)`` is 23:59:59 in Oracle;
  ``'...23:59:59.7'::timestamp(0)`` is 2026-01-02 00:00:00 in PostgreSQL
  (the next day).
* ``SYSDATE`` has no fractional seconds; ``CURRENT_TIMESTAMP`` stored in a
  TIMESTAMP column keeps them, so ``WHERE d = TO_DATE('... 10:00:00')`` misses
  a row written at 10:00:00.4.

``date_trunc('second', ...)`` gives Oracle's value. LOCALTIMESTAMP is the
statement-stable local time (SYSDATE inside one SQL statement is constant);
clock_timestamp() is the moving clock used for PL/SQL assignments (see
PLSQLTranspiler._oracle_clock_and_like)."""

from __future__ import annotations

import re

# SYSDATE in SQL, column defaults and trigger bodies
SYSDATE_SQL = "date_trunc('second', LOCALTIMESTAMP)"
# SYSDATE read in a PL/SQL assignment: the clock at that moment
SYSDATE_CLOCK = "date_trunc('second', clock_timestamp()::timestamp)"


def sysdate(text: str, repl: str = SYSDATE_SQL) -> str:
    """Every SYSDATE keyword in ``text`` → ``repl``. Inside a string literal
    (dynamic SQL: EXECUTE IMMEDIATE '... SYSDATE ...') the replacement's own
    quotes are doubled so the literal stays one literal."""
    parts = re.split(r"('(?:[^']|'')*')", text)
    inner = repl.replace("'", "''")
    return "".join(re.sub(r"(?i)\bSYSDATE\b", inner if i % 2 else repl, p) for i, p in enumerate(parts))


def cast_as_date(src: str) -> str:
    """``CAST(x AS DATE)`` → ``date_trunc('second', CAST(x AS TIMESTAMP))``:
    Oracle's DATE drops fractional seconds (it truncates, never rounds)."""
    out, i = [], 0
    pat = re.compile(r"(?i)\bCAST\s*\(")
    while True:
        m = pat.search(src, i)
        if not m:
            out.append(src[i:])
            return "".join(out)
        open_idx = m.end() - 1
        close = _close_paren(src, open_idx)
        if close < 0:
            out.append(src[i:])
            return "".join(out)
        inner = src[open_idx + 1:close]
        tail = re.search(r"(?is)\s+AS\s+DATE\s*$", inner)
        if tail and _depth_zero_at(inner, tail.start()):
            expr = cast_as_date(inner[:tail.start()])
            out.append(src[i:m.start()])
            out.append(f"date_trunc('second', CAST({expr} AS TIMESTAMP))")
            i = close + 1
        else:
            out.append(src[i:open_idx + 1])
            i = open_idx + 1


def _close_paren(s: str, open_idx: int) -> int:
    depth, in_str = 0, False
    for k in range(open_idx, len(s)):
        c = s[k]
        if c == "'":
            in_str = not in_str
        elif not in_str:
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return k
    return -1


def _depth_zero_at(s: str, pos: int) -> bool:
    depth, in_str = 0, False
    for c in s[:pos]:
        if c == "'":
            in_str = not in_str
        elif not in_str:
            depth += (c == "(") - (c == ")")
    return depth == 0 and not in_str
