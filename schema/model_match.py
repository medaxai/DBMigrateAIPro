"""
Oracle row-pattern matching (MATCH_RECOGNIZE) and the MODEL clause →
recursive common table expressions. PostgreSQL has neither; the forms below
are converted exactly, anything else is left as written (and fails visibly,
naming the clause).

MATCH_RECOGNIZE — one pattern variable with a quantifier (``v{n,}``,
``v{n,m}``, ``v{n}``, ``v+``, ``v*``), greedy, AFTER MATCH SKIP PAST LAST ROW
(the default), ONE ROW PER MATCH (the default)::

    FROM (q) MATCH_RECOGNIZE (PARTITION BY p ORDER BY o
      MEASURES FIRST(c) AS a, LAST(c) AS b, COUNT(*) AS n, SUM(x) AS s ...
      PATTERN (v{3,}) DEFINE v AS <condition>) [alias]

* every row gets its position in its partition;
* for each possible start row, the run length: how many consecutive rows
  from it satisfy the DEFINE condition, evaluated with FIRST(col) as the
  start row's column and PREV(col) as the previous row's;
* a recursive walk takes the matches as Oracle does: at position i, a run of
  at least the minimum length is a match (capped at the maximum), and the
  walk continues after it; otherwise it moves to i + 1;
* MEASURES are computed over each match's rows (FIRST / LAST / COUNT / SUM /
  AVG / MIN / MAX).

MODEL — RULES ITERATE (n) whose rules all assign ``m[ITERATION_NUMBER + 1]``
from ``m[ITERATION_NUMBER]`` cells and constant cells such as ``m[0]``: the
partition's rows are the first generation, each iteration adds the next
dimension value computed from the previous one (a recursive CTE).
"""
from __future__ import annotations

import re
from typing import List, Optional, Tuple


def _match_paren(s: str, i: int) -> int:
    depth, q = 0, False
    for j in range(i, len(s)):
        ch = s[j]
        if ch == "'":
            q = not q
        elif not q:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return j
    return -1


def _split(text: str) -> List[str]:
    out, buf, depth, q = [], [], 0, False
    for ch in text:
        if ch == "'":
            q = not q
        elif not q:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                out.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    if "".join(buf).strip():
        out.append("".join(buf).strip())
    return out


def _source_before(src: str, kw_start: int) -> Optional[Tuple[int, str]]:
    """The ``(subquery)`` or table name just before a clause keyword."""
    before = src[:kw_start].rstrip()
    if before.endswith(")"):
        depth = 0
        for j in range(len(before) - 1, -1, -1):
            if before[j] == ")":
                depth += 1
            elif before[j] == "(":
                depth -= 1
                if depth == 0:
                    return j, before[j:]
        return None
    m = re.search(r"([\w$#.\"]+)(?:\s+[A-Za-z_][\w$#]*)?$", before)
    return (m.start(), m.group(1)) if m else None


# ── MATCH_RECOGNIZE ────────────────────────────────────────────────────────

def convert_match_recognize(src: str, warnings: List[str]) -> str:
    for _ in range(5):
        m = re.search(r"(?i)\bMATCH_RECOGNIZE\s*\(", src)
        if not m:
            return src
        close = _match_paren(src, m.end() - 1)
        srcpart = _source_before(src, m.start())
        if close == -1 or srcpart is None:
            return src
        body = src[m.end():close]
        new = _mr(srcpart[1], body)
        if new is None:
            warnings.append("MATCH_RECOGNIZE form not converted (only one pattern variable with a quantifier) "
                            "— rewrite it by hand")
            return src
        alias = re.match(r"\s+(?:AS\s+)?([A-Za-z_][\w$#]*)\b(?!\s*\()", src[close + 1:])
        kws = {"WHERE", "GROUP", "ORDER", "UNION", "JOIN", "LEFT", "INNER", "ON", "HAVING", "LIMIT"}
        a = alias.group(1) if alias and alias.group(1).upper() not in kws else "__mr"
        end = close + 1 + (alias.end() if alias and alias.group(1).upper() not in kws else 0)
        src = src[:srcpart[0]] + f"({new}) {a}" + src[end:]
        warnings.append("MATCH_RECOGNIZE → recursive CTE (single-variable pattern, greedy, SKIP PAST LAST ROW)")
    return src


def _mr(source: str, body: str) -> Optional[str]:
    def clause(name: str, nxt: str) -> Optional[str]:
        mm = re.search(rf"(?is)\b{name}\b(.*?)(?=\b(?:{nxt})\b|$)", body)
        return mm.group(1).strip() if mm else None
    keys = r"PARTITION\s+BY|ORDER\s+BY|MEASURES|ONE\s+ROW|ALL\s+ROWS|AFTER\s+MATCH|PATTERN|SUBSET|DEFINE"
    part = clause(r"PARTITION\s+BY", keys) or ""
    order = clause(r"ORDER\s+BY", keys)
    measures = clause("MEASURES", keys)
    pattern = re.search(r"(?is)\bPATTERN\s*\(\s*([A-Za-z_][\w$#]*)\s*(\{\s*(\d*)\s*(,)?\s*(\d*)\s*\}|\+|\*)?\s*\)", body)
    define = re.search(r"(?is)\bDEFINE\s+([A-Za-z_][\w$#]*)\s+AS\s+(.+)$", body)
    if re.search(r"(?i)\bALL\s+ROWS\s+PER\s+MATCH\b|\bSUBSET\b", body) or not (order and measures and pattern and define):
        return None
    if re.search(r"(?i)\bAFTER\s+MATCH\s+SKIP\s+(?!PAST\s+LAST\s+ROW)", body):
        return None
    var = pattern.group(1)
    if define.group(1).upper() != var.upper():
        return None
    q = pattern.group(2) or ""
    if q == "+":
        lo, hi = 1, None
    elif q == "*":
        lo, hi = 0, None
    elif q:
        lo = int(pattern.group(3) or 0)
        hi = (int(pattern.group(5)) if pattern.group(5) else None) if pattern.group(4) else lo
    else:
        lo, hi = 1, 1
    lo = max(lo, 1)                                   # an empty match is never a row
    cond = define.group(2).strip()
    cond = re.sub(rf"(?i)\b{re.escape(var)}\s*\.", "", cond)
    cond = re.sub(r"(?i)\bFIRST\s*\(\s*([A-Za-z_][\w$#]*)\s*\)", r"s.\1", cond)
    pcols = [c.strip() for c in _split(part)] if part else []
    pjoin = " AND ".join(f"p.{c} IS NOT DISTINCT FROM r.{c}" for c in pcols) or "TRUE"
    cond = re.sub(r"(?i)\bPREV\s*\(\s*([A-Za-z_][\w$#]*)\s*\)",
                  lambda mm: f"(SELECT p.{mm.group(1)} FROM __mr_src p WHERE {pjoin} AND p.__rn = r.__rn - 1)", cond)
    cond = re.sub(r"(?i)\bLAST\s*\(\s*([A-Za-z_][\w$#]*)\s*\)", r"r.\1", cond)
    # x - s.x (date/number): Oracle's result is a number (days for dates)
    cond = re.sub(r"(?i)\b(r\.)?([A-Za-z_][\w$#]*)\s*-\s*s\.([A-Za-z_][\w$#]*)\b",
                  lambda mm: f"ora_sub(r.{mm.group(2)}, s.{mm.group(3)})", cond)
    same = lambda a, b: " AND ".join(f"{a}.{c} IS NOT DISTINCT FROM {b}.{c}" for c in pcols) or "TRUE"
    part_by = f"PARTITION BY {', '.join(pcols)} " if pcols else ""
    pcol_list = "".join(f"{c}, " for c in pcols)
    # measures over the match's rows: m.__start .. m.__start + m.__len - 1
    rows = (f"FROM __mr_src x WHERE {same('x', 'm')} AND x.__rn BETWEEN m.__start AND m.__start + m.__len - 1")
    meas = []
    for item in _split(measures):
        mm = re.match(r"(?is)(.+?)\s+(?:AS\s+)?([A-Za-z_][\w$#]*)$", item)
        if not mm:
            return None
        expr, name = mm.group(1).strip(), mm.group(2)
        expr = re.sub(rf"(?i)\b{re.escape(var)}\s*\.", "", expr)
        f = re.match(r"(?is)(FIRST|LAST)\s*\(\s*([A-Za-z_][\w$#]*)\s*\)$", expr)
        a = re.match(r"(?is)(COUNT|SUM|AVG|MIN|MAX)\s*\((.*)\)$", expr)
        if f:
            pos = "m.__start" if f.group(1).upper() == "FIRST" else "m.__start + m.__len - 1"
            meas.append(f"(SELECT x.{f.group(2)} FROM __mr_src x WHERE {same('x', 'm')} AND x.__rn = {pos}) AS {name}")
        elif a:
            meas.append(f"(SELECT {a.group(1)}({a.group(2)}) {rows}) AS {name}")
        else:
            return None
    cap = f"least(c.__len, {hi})" if hi else "c.__len"
    return (
        "WITH RECURSIVE __mr_src AS (\n"
        f"  SELECT q.*, row_number() OVER ({part_by}ORDER BY {order}) AS __rn FROM {source} q),\n"
        "__mr_run AS (                -- each start row's greedy run length\n"
        f"  SELECT {''.join(f's.{c}, ' for c in pcols)}s.__rn AS __start,\n"
        f"         coalesce((SELECT min(r.__rn) FROM __mr_src r WHERE {same('r', 's')} AND r.__rn >= s.__rn\n"
        f"                     AND NOT coalesce(({cond}), false)),\n"
        f"                  (SELECT max(r.__rn) + 1 FROM __mr_src r WHERE {same('r', 's')})) - s.__rn AS __len\n"
        "    FROM __mr_src s),\n"
        "__mr_walk AS (               -- the matches Oracle takes, in order\n"
        f"  SELECT {''.join(f'c.{c}, ' for c in pcols)}c.__start, c.__len FROM __mr_run c WHERE c.__start = 1\n"
        "  UNION ALL\n"
        f"  SELECT {''.join(f'c.{c}, ' for c in pcols)}c.__start, c.__len FROM __mr_walk w JOIN __mr_run c\n"
        f"    ON {same('c', 'w')} AND c.__start = w.__start + CASE WHEN w.__len >= {lo} "
        f"THEN {cap.replace('c.', 'w.')} ELSE 1 END)\n"
        f"SELECT {pcol_list}{', '.join(meas)}\n"
        f"  FROM (SELECT {''.join(f'w.{c}, ' for c in pcols)}w.__start, {cap.replace('c.', 'w.')} AS __len "
        f"FROM __mr_walk w WHERE w.__len >= {lo}) m")


# ── MODEL ──────────────────────────────────────────────────────────────────

def convert_model(src: str, warnings: List[str]) -> str:
    m = re.search(r"(?is)\bMODEL\s+(?=PARTITION\s+BY|DIMENSION\s+BY)", src)
    if not m:
        return src
    srcpart = _source_before(src, m.start())
    if srcpart is None:
        return src
    tail = src[m.end():]
    pm = re.match(r"(?is)(?:PARTITION\s+BY\s*\((?P<p>[^()]*)\)\s*)?DIMENSION\s+BY\s*\((?P<d>[^()]*)\)\s*"
                  r"MEASURES\s*\((?P<m>[^()]*)\)\s*RULES\s+(?:UPDATE\s+|UPSERT\s+(?:ALL\s+)?)?"
                  r"ITERATE\s*\(\s*(?P<n>\d+)\s*\)\s*\(", tail)
    if not pm:
        warnings.append("MODEL clause not converted (only RULES ITERATE (n) over ITERATION_NUMBER cells) — "
                        "rewrite it by hand")
        return src
    rules_open = m.end() + pm.end() - 1
    rules_close = _match_paren(src, rules_open)
    if rules_close == -1:
        return src
    pcols = [c.strip() for c in _split(pm.group("p") or "")]
    dims = [c.strip() for c in _split(pm.group("d"))]
    meas = [c.strip() for c in _split(pm.group("m"))]
    if len(dims) != 1:
        return src
    d, n = dims[0], int(pm.group("n"))
    assigned = {}
    for rule in _split(src[rules_open + 1:rules_close]):
        rm = re.match(r"(?is)([A-Za-z_][\w$#]*)\s*\[\s*ITERATION_NUMBER\s*\+\s*1\s*\]\s*=\s*(.+)$", rule)
        if not rm:
            warnings.append(f"MODEL rule not converted: {rule[:60]} — rewrite it by hand")
            return src
        expr = rm.group(2)
        expr = re.sub(r"(?i)\b([A-Za-z_][\w$#]*)\s*\[\s*ITERATION_NUMBER\s*\]", r"r.\1", expr)
        expr = re.sub(r"(?i)\b([A-Za-z_][\w$#]*)\s*\[\s*(-?\d+)\s*\]",
                      lambda k: f"(SELECT b.{k.group(1)} FROM __model_src b WHERE "
                                + " AND ".join([f"b.{c} IS NOT DISTINCT FROM r.{c}" for c in pcols]
                                               + [f"b.{d} = {k.group(2)}"]) + ")", expr)
        if re.search(r"\[", expr):
            warnings.append(f"MODEL rule cell reference not converted: {rule[:60]} — rewrite it by hand")
            return src
        assigned[rm.group(1).lower()] = expr
    cols = pcols + [d] + meas
    # A measure's first generation without its type modifier (numeric(20,4) →
    # numeric): the recursive term's computed values have none, and the two
    # terms must agree. CASE WHEN false THEN NULL ELSE m END does exactly that.
    anchor = pcols + [d] + [f"CASE WHEN false THEN NULL ELSE {c} END AS {c}" for c in meas]
    step = [f"r.{c}" for c in pcols] + [f"r.{d} + 1"] + [assigned.get(c.lower(), "NULL") for c in meas]
    cte = (f"WITH RECURSIVE __model_src AS (SELECT * FROM {srcpart[1]} q),\n"
           f"__model AS (\n  SELECT {', '.join(anchor)} FROM __model_src\n  UNION ALL\n"
           f"  SELECT {', '.join(step)} FROM __model r\n"
           f"   WHERE r.{d} < (SELECT min(b.{d}) FROM __model_src b"
           + "".join(f" WHERE b.{c} IS NOT DISTINCT FROM r.{c}" if i == 0 else f" AND b.{c} IS NOT DISTINCT FROM r.{c}"
                     for i, c in enumerate(pcols)) + f") + {n}\n)\nSELECT * FROM __model")
    warnings.append("MODEL ... RULES ITERATE → recursive CTE (one generation per iteration)")
    return src[:srcpart[0]] + f"({cte}) __model_out" + src[rules_close + 1:]
