"""
Oracle multi-table INSERT (``INSERT ALL`` / ``INSERT FIRST``) -> one PostgreSQL
statement built from data-modifying CTEs  (catalog SQL-14).

Oracle::

    INSERT ALL | FIRST
      [WHEN cond THEN] INTO t1 [(cols)] [VALUES (exprs)] [INTO t2 ...]
      [WHEN cond2 THEN INTO ...]
      [ELSE INTO ...]
    <subquery>;

PostgreSQL::

    WITH __src AS (<subquery>),
         __ins1 AS (INSERT INTO t1 (cols) SELECT exprs FROM __src WHERE cond),
         ...
    INSERT INTO tN (cols) SELECT exprs FROM __src WHERE ...;

Why this shape is faithful:

* the subquery runs once (``__src``), as in Oracle, and every branch reads
  the same rows — PostgreSQL runs each data-modifying CTE exactly once and
  all of them see the same snapshot;
* ``VALUES`` expressions and ``WHEN`` conditions name the subquery's columns
  and aliases, which are ``__src``'s columns;
* an ``INTO`` with no ``VALUES`` inserts the subquery's columns in order
  (``SELECT *``);
* ``INSERT FIRST`` stops at the first true ``WHEN``: branch *k* adds
  ``(cond_j) IS NOT TRUE`` for every earlier ``j`` — an unknown (NULL)
  condition is not true in Oracle either, so it falls through the same way;
* ``ELSE`` runs when no ``WHEN`` is true.

Not converted (left as is, with a warning): a statement this parser does not
recognise. ``SQL%ROWCOUNT`` after it counts only the last INSERT in
PostgreSQL, so a warning says so when the routine reads it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

_KW = re.compile(r"(?i)\b(WHEN|THEN|ELSE|INTO|VALUES)\b")


@dataclass
class _Into:
    table: str
    cols: str = ""          # "(a, b)" or ""
    values: str = ""        # "x, y" or "" (= the subquery's columns)


@dataclass
class _Branch:
    cond: Optional[str]     # None: unconditional; "" + is_else: ELSE
    is_else: bool = False
    intos: List[_Into] = field(default_factory=list)


def _scan_end(src: str, start: int) -> int:
    """Index of the ';' ending the statement that starts at ``start``
    (quotes and parentheses respected), or -1."""
    depth, i = 0, start
    while i < len(src):
        ch = src[i]
        if ch == "'":
            j = src.find("'", i + 1)
            while j != -1 and src[j + 1:j + 2] == "'":
                j = src.find("'", j + 2)
            if j == -1:
                return -1
            i = j + 1
            continue
        if src.startswith("--", i):
            j = src.find("\n", i)
            i = len(src) if j == -1 else j
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == ";" and depth == 0:
            return i
        i += 1
    return -1


def _top_level(text: str) -> List[Tuple[int, str]]:
    """(position, char) of characters at parenthesis depth 0, outside quotes."""
    out, depth, i = [], 0, 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            j = text.find("'", i + 1)
            while j != -1 and text[j + 1:j + 2] == "'":
                j = text.find("'", j + 2)
            i = (j if j != -1 else len(text) - 1) + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            out.append((i, ch))
        i += 1
    return out


def _depth0_mask(text: str) -> str:
    """``text`` with everything inside parentheses or quotes blanked, so
    keyword searches only see the top level (positions are preserved)."""
    mask = [" "] * len(text)
    for i, ch in _top_level(text):
        mask[i] = ch
    return "".join(mask)


def _parse(body: str):
    """Split ``body`` (what follows INSERT ALL/FIRST, without the ';') into
    (branches, subquery), or None when it is not a form we convert."""
    mask = _depth0_mask(body)
    sm = re.search(r"(?i)\b(SELECT|WITH)\b", mask)
    if not sm:
        return None
    head, query = body[:sm.start()], body[sm.start():].strip()
    hmask = mask[:sm.start()]
    if re.search(r"(?i)\bCASE\b", hmask):
        return None          # CASE ... WHEN at the top level would be misread as a branch
    kws = [(m.start(), m.group(1).upper()) for m in _KW.finditer(hmask)]
    if not kws:
        return None
    branches: List[_Branch] = []
    cur: Optional[_Branch] = None
    k = 0
    while k < len(kws):
        pos, kw = kws[k]
        nxt = kws[k + 1][0] if k + 1 < len(kws) else len(head)
        chunk = head[pos + len(kw):nxt].strip()
        if kw == "WHEN":
            if k + 1 >= len(kws) or kws[k + 1][1] != "THEN":
                return None
            cur = _Branch(cond=chunk)
            branches.append(cur)
        elif kw == "THEN":
            if chunk:
                return None
        elif kw == "ELSE":
            if chunk:
                return None
            cur = _Branch(cond=None, is_else=True)
            branches.append(cur)
        elif kw == "INTO":
            tm = re.match(r"(?is)([\w$#.\"]+)(?:\s+(?!VALUES\b)[A-Za-z_][\w$#]*)?\s*(\(.*\))?\s*$", chunk)
            if not tm:
                return None
            if cur is None:
                cur = _Branch(cond=None)
                branches.append(cur)
            cur.intos.append(_Into(tm.group(1), (tm.group(2) or "").strip()))
        elif kw == "VALUES":
            vm = re.match(r"(?s)\((.*)\)$", chunk)
            if not vm or cur is None or not cur.intos or cur.intos[-1].values:
                return None
            cur.intos[-1].values = vm.group(1).strip()
        k += 1
    if not branches or any(not b.intos for b in branches):
        return None
    return branches, query


def convert_multi_insert(src: str, warnings: List[str]) -> str:
    """Rewrite every ``INSERT ALL`` / ``INSERT FIRST`` statement in ``src``."""
    out, pos = [], 0
    for m in re.finditer(r"(?i)\bINSERT\s+(ALL|FIRST)\b", src):
        if m.start() < pos:
            continue
        end = _scan_end(src, m.end())
        if end == -1:
            continue
        parsed = _parse(src[m.end():end])
        if parsed is None:
            warnings.append(f"INSERT {m.group(1).upper()} not recognised — rewrite it as a WITH "
                            f"statement of several INSERT ... SELECT by hand")
            continue
        branches, query = parsed
        first = m.group(1).upper() == "FIRST"
        if re.fullmatch(r"(?is)SELECT\s+\*\s+FROM\s+DUAL", query):
            query = "SELECT 1 AS __dual"       # one row; the INTOs use only VALUES
        conds = [b.cond for b in branches if b.cond is not None and not b.is_else]
        stmts: List[str] = []
        seen: List[str] = []
        for b in branches:
            if b.is_else:
                where = [f"({c}) IS NOT TRUE" for c in conds]
            elif b.cond is None:
                where = []
            else:
                where = ([f"({c}) IS NOT TRUE" for c in seen] if first else []) + [f"({b.cond})"]
                seen.append(b.cond)
            w = f" WHERE {' AND '.join(where)}" if where else ""
            for into in b.intos:
                sel = into.values or "*"
                cols = f" {into.cols}" if into.cols else ""
                stmts.append(f"INSERT INTO {into.table}{cols} SELECT {sel} FROM __src{w}")
        ctes = [f"__src AS ({query})"] + [f"__ins{i + 1} AS ({s})" for i, s in enumerate(stmts[:-1])]
        rewritten = "WITH " + ",\n       ".join(ctes) + "\n  " + stmts[-1]
        out.append(src[pos:m.start()] + rewritten)
        pos = end
        warnings.append(f"INSERT {m.group(1).upper()} rewritten as one statement of data-modifying CTEs "
                        f"(the source query runs once, as in Oracle)")
        # (an earlier pass may already have turned SQL%ROWCOUNT into __row_count)
        if re.search(r"(?i)\bSQL%ROWCOUNT\b|\b__row_count\b", src[end:]):
            warnings.append("SQL%ROWCOUNT after a converted INSERT ALL/FIRST counts only its last "
                            "INSERT in PostgreSQL — sum the branches if the code relies on it")
    out.append(src[pos:])
    return "".join(out)
