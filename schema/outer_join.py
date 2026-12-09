"""Oracle ``(+)`` outer joins → ANSI LEFT JOINs, for any number of tables.

``(+)`` is a syntax error in PostgreSQL. The previous rewrite handled only
two tables with a single marked predicate in the first query of an object;
real code joins 3–8 tables per query (9 SCOTT routines failed on it).

Per query block (``SELECT ... FROM a x, b y, ... WHERE ...``):

1. the WHERE is split into top-level AND conjuncts (a top-level OR makes the
   block ambiguous — it is left alone and reported);
2. a conjunct whose column references carry ``(+)`` belongs to the ON clause
   of the table those columns come from — the optional (nullable) table;
3. tables never marked optional are the preserved core, joined with
   CROSS JOIN (a plain comma before an explicit JOIN would hide the earlier
   tables from the ON clause in PostgreSQL); each optional table follows as
   ``LEFT JOIN t ON <its conjuncts>`` once every table its ON clause uses is
   already placed;
4. conjuncts without ``(+)`` stay in WHERE, which is exactly how Oracle
   evaluates them (a filter on the optional table without ``(+)`` still
   removes its NULL rows).

A block is rewritten only when every ``(+)`` resolves to exactly one table in
its FROM list; otherwise it is left as is, with a warning.
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple

_PLUS = re.compile(r"\(\s*\+\s*\)")
_CLAUSE_END = re.compile(r"\b(?:GROUP\s+BY|ORDER\s+BY|HAVING|CONNECT\s+BY|START\s+WITH|UNION|MINUS|"
                         r"INTERSECT|FOR\s+UPDATE|LOOP)\b", re.IGNORECASE)


def _skip_string(s: str, i: int) -> int:
    j = i + 1
    while j < len(s):
        if s[j] == "'":
            if j + 1 < len(s) and s[j + 1] == "'":
                j += 2
                continue
            return j + 1
        j += 1
    return len(s)


def _depths(s: str) -> List[int]:
    """Paren depth at every position (string literals count as their opener's depth)."""
    out, d, i = [0] * len(s), 0, 0
    while i < len(s):
        ch = s[i]
        if ch == "'":
            e = _skip_string(s, i)
            for k in range(i, e):
                out[k] = d
            i = e
            continue
        if ch == "(":
            out[i] = d
            d += 1
        elif ch == ")":
            d -= 1
            out[i] = d
        else:
            out[i] = d
        i += 1
    return out


def _split_top(s: str, sep_re: str) -> List[str]:
    """Split ``s`` on ``sep_re`` occurring at paren depth 0, outside literals."""
    dep = _depths(s)
    parts, last = [], 0
    for m in re.finditer(sep_re, s, re.IGNORECASE):
        if dep[m.start()] == 0 and not _in_literal(s, m.start()):
            parts.append(s[last:m.start()])
            last = m.end()
    parts.append(s[last:])
    return [p.strip() for p in parts]


def _in_literal(s: str, pos: int) -> bool:
    i = 0
    while i < pos:
        if s[i] == "'":
            e = _skip_string(s, i)
            if e > pos:
                return True
            i = e
        else:
            i += 1
    return False


def _alias(entry: str) -> Optional[str]:
    """Alias (or bare table name) of one FROM entry; None for joins/odd shapes."""
    e = entry.strip()
    if e.startswith("("):                   # a subquery: JOINs inside it are its own
        m = re.search(r"\)\s*(?:AS\s+)?([A-Za-z_][\w$#]*)\s*$", e)
        return m.group(1) if m else None
    if re.search(r"\bJOIN\b", e, re.IGNORECASE):
        return None
    m = re.match(r'^([\w$#".]+)(?:\s+(?:AS\s+)?([A-Za-z_][\w$#]*))?\s*$', e, re.IGNORECASE)
    if not m:
        return None
    return m.group(2) or m.group(1).split(".")[-1].strip('"')


def _rewrite_block(from_list: str, where: str) -> Tuple[Optional[str], str]:
    """Return (new 'FROM ... [WHERE ...]' text, reason-if-None)."""
    entries = _split_top(from_list, r",")
    aliases = [_alias(e) for e in entries]
    if any(a is None for a in aliases):
        return None, "FROM list has a join or an entry without a usable alias"
    if len(_split_top(where, r"\bOR\b")) > 1:
        return None, "WHERE has a top-level OR"
    conj = _split_top(where, r"\bAND\b")
    # BETWEEN x AND y was split at its AND: glue it back.
    fixed: List[str] = []
    for c in conj:
        if fixed and re.search(r"\bBETWEEN\b(?:(?!\bAND\b).)*$", fixed[-1], re.IGNORECASE | re.DOTALL):
            fixed[-1] = f"{fixed[-1]} AND {c}"
        else:
            fixed.append(c)
    lower = {a.lower(): i for i, a in enumerate(aliases)}
    on: dict = {}           # nullable index -> [conjunct]
    needs: dict = {}        # nullable index -> {indices referenced}
    keep: List[str] = []
    for c in fixed:
        if not _PLUS.search(c):
            keep.append(c)
            continue
        marked = {m.group(1).lower() for m in re.finditer(r"\b([A-Za-z_][\w$#]*)\s*\.\s*[\w$#\"]+\s*\(\s*\+\s*\)", c)}
        if len(marked) != 1 or next(iter(marked)) not in lower:
            return None, f"cannot tell which table '{c.strip()[:60]}' makes optional"
        n = lower[next(iter(marked))]
        refs = {lower[m.group(1).lower()] for m in re.finditer(r"\b([A-Za-z_][\w$#]*)\s*\.", _PLUS.sub("", c))
                if m.group(1).lower() in lower}
        on.setdefault(n, []).append(_PLUS.sub("", c).strip())
        needs.setdefault(n, set()).update(refs - {n})
    if not on:
        return None, "no (+) at this level"
    core = [i for i in range(len(entries)) if i not in on]
    if not core:
        return None, "every table is marked optional"
    placed, parts = set(core), [entries[core[0]]]
    parts += [f"CROSS JOIN {entries[i]}" for i in core[1:]]
    pending = [i for i in range(len(entries)) if i in on]
    while pending:
        ready = [i for i in pending if needs[i] <= placed]
        if not ready:
            return None, "optional tables depend on each other in a cycle"
        for i in ready:
            parts.append(f"LEFT JOIN {entries[i]} ON {' AND '.join(on[i])}")
            placed.add(i)
            pending.remove(i)
    text = "FROM " + "\n     ".join(parts)
    if keep:
        text += "\n   WHERE " + "\n     AND ".join(keep)
    return text, ""


def rewrite_outer_joins(sql: str) -> Tuple[str, List[str]]:
    """Rewrite every query block that uses (+). Returns (sql, warnings)."""
    warnings: List[str] = []
    if not _PLUS.search(sql):
        return sql, warnings
    skipped: set = set()                      # WHERE texts that could not be rewritten
    for _ in range(200):                      # one block per pass
        dep = _depths(sql)
        changed = False
        for wm in re.finditer(r"\bWHERE\b", sql, re.IGNORECASE):
            if _in_literal(sql, wm.start()):
                continue
            d = dep[wm.start()]
            end = len(sql)
            for i in range(wm.end(), len(sql)):
                if dep[i] < d or (sql[i] == ";" and dep[i] == d):
                    end = i
                    break
                if dep[i] == d and _CLAUSE_END.match(sql, i) and not _in_literal(sql, i):
                    end = i
                    break
            where = sql[wm.end():end]
            if where in skipped:
                continue
            if not any(dep[wm.end() + p.start()] == d for p in _PLUS.finditer(where)):
                continue
            # The block's FROM: the last FROM at this depth with no SELECT or
            # WHERE of the same depth between it and this WHERE.
            fm = None
            for f in re.finditer(r"\b(?:FROM|SELECT|WHERE)\b", sql[:wm.start()], re.IGNORECASE):
                if dep[f.start()] != d or _in_literal(sql, f.start()):
                    continue
                fm = f if f.group(0).upper() == "FROM" else None
            if fm is None:
                skipped.add(where)
                continue
            new, why = _rewrite_block(sql[fm.end():wm.start()], where)
            if new is None:
                warnings.append(f"Oracle (+) outer join left as is ({why}) — convert to LEFT JOIN by hand; "
                                f"(+) is a syntax error in PostgreSQL")
                skipped.add(where)
                continue
            tail = "" if end == len(sql) or sql[end] in ");" else " "
            sql = sql[:fm.start()] + new + tail + sql[end:]
            changed = True
            break
        if not changed:
            break
    if not _PLUS.search(sql):
        warnings.append("Oracle (+) outer joins rewritten as LEFT JOINs (optional table on the (+) side)")
    return sql, warnings
