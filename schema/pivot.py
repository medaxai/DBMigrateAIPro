"""
Oracle PIVOT / UNPIVOT -> standard PostgreSQL SQL  (catalog SQL-11).

PIVOT::

    FROM (SELECT dept, job, sal FROM emp) PIVOT (SUM(sal) AS s FOR job IN ('CLERK' AS c, 'MANAGER' m))
 -> FROM (SELECT dept, SUM(sal) FILTER (WHERE job = 'CLERK') AS c_s, ...
            FROM (SELECT dept, job, sal FROM emp) __pv GROUP BY dept) __pivot

Oracle groups by every source column the pivot clause does not name, so the
source's columns must be known: a subquery whose select list names each
column. A bare table (``FROM emp PIVOT ...``) is left as it is with a warning
listing what to do — guessing its columns would silently change the grouping.
Output column names follow Oracle: the value alias (else the value as
written: ``10`` -> "10", ``'A'`` -> "'A'"), plus ``_<aggregate alias>`` when
the aggregate has one. ``COUNT`` of no rows is 0 and ``SUM`` is NULL, in both.

UNPIVOT::

    FROM t UNPIVOT [EXCLUDE|INCLUDE NULLS] (val FOR name IN (q1 AS 'Q1', q2))
 -> FROM (SELECT __s.*, __u.name, __u.val FROM t __s
          CROSS JOIN LATERAL (VALUES ('Q1', __s.q1), ('Q2', __s.q2)) AS __u(name, val)
          WHERE __u.val IS NOT NULL) __unpivot

``__s.*`` keeps the unpivoted columns too, so the outer query must name its
columns (``SELECT *`` over UNPIVOT is converted only when the source is a
subquery with a known select list, whose other columns are then listed).
EXCLUDE NULLS (Oracle's default) drops rows whose value is NULL.
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

_IDENT = r"[A-Za-z_][\w$#]*"


def _match_paren(s: str, open_at: int) -> int:
    """Index of the ')' matching the '(' at ``open_at`` (quotes respected), or -1."""
    depth, i = 0, open_at
    while i < len(s):
        ch = s[i]
        if ch == "'":
            j = s.find("'", i + 1)
            while j != -1 and s[j + 1:j + 2] == "'":
                j = s.find("'", j + 2)
            if j == -1:
                return -1
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _match_paren_back(s: str, close_at: int) -> int:
    """Index of the '(' matching the ')' at ``close_at`` (no quotes inside
    parentheses contain parentheses in practice; quotes are skipped)."""
    depth, i, quote = 0, close_at, False
    while i >= 0:
        ch = s[i]
        if ch == "'":
            quote = not quote
        elif not quote:
            if ch == ")":
                depth += 1
            elif ch == "(":
                depth -= 1
                if depth == 0:
                    return i
        i -= 1
    return -1


def split_top(s: str, sep: str = ",") -> List[str]:
    """Split on ``sep`` at parenthesis depth 0, outside quotes."""
    parts, depth, cur, i = [], 0, [], 0
    while i < len(s):
        ch = s[i]
        if ch == "'":
            j = s.find("'", i + 1)
            while j != -1 and s[j + 1:j + 2] == "'":
                j = s.find("'", j + 2)
            j = len(s) - 1 if j == -1 else j
            cur.append(s[i:j + 1])
            i = j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        parts.append("".join(cur).strip())
    return parts


def _strip_alias(item: str) -> Tuple[str, Optional[str]]:
    """'expr AS a' / 'expr a' -> (expr, a); otherwise (item, None)."""
    item = item.strip()
    alias = rf"(\"[^\"]+\"|{_IDENT})"
    m = re.match(rf"(?is)^(.*\S)\s+AS\s+{alias}$", item)
    if m:
        return m.group(1).strip(), m.group(2)
    m = re.match(rf"(?is)^(.*\S)\s+{alias}$", item)
    if m and not re.fullmatch(r"(?i)(?:AND|OR|NOT|NULL|END|DESC|ASC)", m.group(2)) \
            and not re.search(r"(?i)(?:[.(,]|\|\||\bAS)\s*$", m.group(1)):
        return m.group(1).strip(), m.group(2)
    return item, None


def select_list_names(query: str) -> Optional[List[str]]:
    """Output column names of ``SELECT <list> FROM ...``, or None when any
    item has no derivable name (``*``, ``t.*``, an unaliased expression)."""
    m = re.match(r"(?is)^\s*SELECT\s+(?:DISTINCT\s+)?(.*)$", query)
    if not m:
        return None
    body = m.group(1)
    # cut at the top-level FROM
    depth, i, cut = 0, 0, -1
    while i < len(body):
        ch = body[i]
        if ch == "'":
            j = body.find("'", i + 1)
            i = (j if j != -1 else len(body) - 1) + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and re.match(r"(?i)\bFROM\b", body[i:]) and (i == 0 or not body[i - 1].isalnum()):
            cut = i
            break
        i += 1
    if cut == -1:
        return None
    names = []
    for item in split_top(body[:cut]):
        expr, alias = _strip_alias(item)
        if alias:
            names.append(alias)
        elif re.fullmatch(rf"(?:{_IDENT}\.)?({_IDENT})", expr):
            names.append(expr.split(".")[-1])
        else:
            return None
    return names


def _idents(expr: str) -> set:
    """Lower-cased bare identifiers in ``expr`` (strings removed)."""
    expr = re.sub(r"'(?:[^']|'')*'", " ", expr)
    return {t.split(".")[-1].lower() for t in re.findall(rf"(?:{_IDENT}\.)?{_IDENT}", expr)}


def _value_name(value: str) -> str:
    v = value.strip()
    if re.fullmatch(_IDENT, v):
        return v
    return '"' + v.replace('"', '""') + '"'


def _source_before(src: str, kw_at: int):
    """The FROM source just before the PIVOT/UNPIVOT keyword at ``kw_at``:
    (start of source, source text, is_subquery) or None."""
    head = src[:kw_at].rstrip()
    alias = re.search(rf"(?i)\s(?!(?:FROM|JOIN|WHERE)\b)({_IDENT})$", head)
    core = head
    if alias and not head[:alias.start()].rstrip().upper().endswith("FROM"):
        core = head[:alias.start()].rstrip()
    if core.endswith(")"):
        op = _match_paren_back(core, len(core) - 1)
        if op == -1 or not re.search(r"(?i)\bFROM\s*$", core[:op]):
            return None
        return op, core[op:], True
    tm = re.search(rf"(?i)\bFROM\s+((?:{_IDENT}\.)?{_IDENT})$", core)
    if not tm:
        return None
    return tm.start(1), tm.group(1), False


def _trailing_alias(src: str, at: int) -> Tuple[str, int]:
    m = re.match(rf"(?i)\s+(?:AS\s+)?(?!(?:WHERE|GROUP|ORDER|HAVING|UNION|MINUS|INTERSECT|EXCEPT|"
                 rf"CONNECT|START|FETCH|FOR|LIMIT|OFFSET|JOIN|LEFT|RIGHT|INNER|FULL|CROSS|ON|INTO)\b)"
                 rf"({_IDENT})\b", src[at:])
    return (m.group(1), at + m.end()) if m else ("", at)


def _pivot(src: str, kw: re.Match, warnings: List[str]) -> Optional[Tuple[int, int, str]]:
    open_at = src.index("(", kw.end() - 1)
    close = _match_paren(src, open_at)
    found = _source_before(src, kw.start())
    if close == -1 or not found:
        return None
    start, source, is_sub = found
    clause = src[open_at + 1:close]
    if re.search(r"(?i)^\s*XML\b", src[kw.end():open_at]) or re.search(r"(?i)\bANY\b", clause):
        warnings.append("PIVOT XML / IN (ANY ...) has no static PostgreSQL form — build the "
                        "columns dynamically or use crosstab()")
        return None
    fm = re.search(r"(?is)^(.*)\bFOR\s+(\(.*?\)|" + _IDENT + r")\s+IN\s*\((.*)\)\s*$", clause)
    if not fm:
        return None
    aggs = split_top(fm.group(1))
    for_cols = fm.group(2).strip()
    values = split_top(fm.group(3))
    if not is_sub:
        warnings.append(f"PIVOT over table {source} not converted: Oracle groups by every column the "
                        f"pivot does not name — select the grouping columns in a subquery "
                        f"(FROM (SELECT g1, g2, {', '.join(sorted(_idents(for_cols)))}, ...) PIVOT ...) "
                        f"and it converts automatically")
        return None
    inner = source[1:-1].strip()
    names = select_list_names(inner)
    if names is None:
        warnings.append("PIVOT source select list has * or an unnamed expression — name every column "
                        "(Oracle groups by the ones the pivot does not use) and it converts")
        return None
    used = set().union(*(_idents(_strip_alias(a)[0]) for a in aggs)) | _idents(for_cols)
    group = [n for n in names if n.strip('"').lower() not in used]
    cols = []
    for v in values:
        vexpr, valias = _strip_alias(v)
        vname = valias or _value_name(vexpr)
        cond = f"{for_cols} = {vexpr}"
        for a in aggs:
            aexpr, aalias = _strip_alias(a)
            if len(aggs) > 1 and not aalias:
                return None                      # Oracle requires aliases then
            name = vname if not aalias else (
                # Oracle upper-cases the unquoted alias inside the quoted name
                f'"{vname.strip(chr(34))}_{aalias.strip(chr(34)) if aalias.startswith(chr(34)) else aalias.upper()}"'
                if vname.startswith('"') else f"{vname}_{aalias}")
            fm2 = re.match(r"(?is)^(\w+)\s*\((.*)\)$", aexpr)
            if not fm2:
                return None
            cols.append(f"{fm2.group(1)}({fm2.group(2)}) FILTER (WHERE {cond}) AS {name}")
    alias, end = _trailing_alias(src, close + 1)
    sel = ", ".join(group + cols)
    gb = f" GROUP BY {', '.join(group)}" if group else ""
    new = f"(SELECT {sel} FROM {source} __pv{gb}) {alias or '__pivot'}"
    warnings.append("PIVOT rewritten as aggregates with FILTER (WHERE ...) grouped by the source's "
                    "other columns")
    return start, end, new


def _unpivot(src: str, kw: re.Match, warnings: List[str]) -> Optional[Tuple[int, int, str]]:
    open_at = src.index("(", kw.end() - 1)
    close = _match_paren(src, open_at)
    found = _source_before(src, kw.start())
    if close == -1 or not found:
        return None
    start, source, is_sub = found
    include = bool(re.search(r"(?i)\bINCLUDE\s+NULLS\b", src[kw.start():open_at]))
    um = re.match(rf"(?is)^\s*({_IDENT})\s+FOR\s+({_IDENT})\s+IN\s*\((.*)\)\s*$", src[open_at + 1:close])
    if not um:
        warnings.append("UNPIVOT of several value columns not converted — rewrite with "
                        "CROSS JOIN LATERAL (VALUES ...) by hand")
        return None
    val, name, items = um.group(1), um.group(2), split_top(um.group(3))
    rows, unpivoted = [], set()
    for it in items:
        cexpr, _ = _strip_alias(it)
        lm = re.match(rf"(?is)^({_IDENT})(?:\s+AS\s+(.+))?$", it.strip())
        if not lm:
            return None
        col = lm.group(1)
        label = lm.group(2).strip() if lm.group(2) else f"'{col.upper()}'"
        rows.append(f"({label}, __s.{col})")
        unpivoted.add(col.lower())
    # what the outer query sees: the other columns, then name, then value
    head = src[:start]
    outer_star = bool(re.search(r"(?is)\bSELECT\s+\*\s+FROM\s*$", head))
    if is_sub and (names := select_list_names(source[1:-1].strip())) is not None:
        keep = ", ".join(f"__s.{n}" for n in names if n.strip('"').lower() not in unpivoted)
    elif outer_star:
        warnings.append(f"UNPIVOT over {source} under SELECT * not converted: name the output columns "
                        f"(or select from a subquery with a named column list) and it converts")
        return None
    else:
        keep = "__s.*"
    keep = f"{keep}, " if keep else ""
    where = "" if include else f" WHERE __u.{val} IS NOT NULL"
    alias, end = _trailing_alias(src, close + 1)
    new = (f"(SELECT {keep}__u.{name}, __u.{val} FROM {source} __s CROSS JOIN LATERAL "
           f"(VALUES {', '.join(rows)}) AS __u({name}, {val}){where}) {alias or '__unpivot'}")
    warnings.append("UNPIVOT rewritten as CROSS JOIN LATERAL (VALUES ...)"
                    + ("" if include else "; rows with a NULL value dropped (EXCLUDE NULLS)"))
    return start, end, new


def convert_pivots(src: str, warnings: List[str]) -> str:
    """Rewrite each PIVOT / UNPIVOT whose shape is recognised; leave the rest."""
    for _ in range(20):                          # innermost / leftmost first, one at a time
        changed = False
        for kw in re.finditer(r"(?i)\b(UNPIVOT|PIVOT)(?:\s+(?:XML|INCLUDE\s+NULLS|EXCLUDE\s+NULLS))?\s*\(", src):
            fn = _unpivot if kw.group(1).upper() == "UNPIVOT" else _pivot
            before = len(warnings)
            res = fn(src, kw, warnings)
            if res:
                s, e, new = res
                src = src[:s] + new + src[e:]
                changed = True
                break
            if len(warnings) == before:          # no specific reason given
                warnings.append(f"{kw.group(1).upper()} could not be rewritten automatically — use "
                                f"aggregates with FILTER (PIVOT) or CROSS JOIN LATERAL (VALUES ...) "
                                f"(UNPIVOT)")
            return src
        if not changed:
            break
    return src
