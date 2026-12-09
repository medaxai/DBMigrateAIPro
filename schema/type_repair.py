"""Type-aware repair of converted code, using the target's real column types.

Some Oracle code only works because of implicit conversions that depend on
what a column IS — which a text converter cannot know, but the migrated
target can tell:

* ``INSERT INTO t (d) SELECT TO_CHAR(SYSDATE, 'dd-mon-yy')`` — Oracle turns
  the text back into a DATE with NLS_DATE_FORMAT; PostgreSQL refuses
  ("column d is of type timestamp but expression is of type text"). A text
  value going into a date column is wrapped in ``ora_to_date(...)`` (the
  compatibility pack's NLS-aware reader); into a number column it is cast.
* ``WHERE date_col > '19-03-17'`` — Oracle reads the literal with
  NLS_DATE_FORMAT; PostgreSQL's own date parser rejects it ("date/time field
  value out of range"). A non-ISO literal compared with a date column is
  wrapped in ``ora_to_date('...')``.

Nothing is changed unless the column resolves to exactly one known table
column of a date/number type — the pass never guesses.

    repair(sql, column_types) -> (sql, notes)

``column_types``: ``{table: {column: data_type}}`` in lower case, from
``load_column_types(cursor, schema)``.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

ColumnTypes = Dict[str, Dict[str, str]]

_DATE_TYPES = ("timestamp", "date")
_NUM_TYPES = ("numeric", "integer", "bigint", "smallint", "double precision", "real")
_ISO = re.compile(r"^\s*\d{4}-\d{1,2}-\d{1,2}")
_KEYWORDS = {"where", "on", "join", "left", "right", "inner", "outer", "full", "cross", "group", "order",
             "having", "union", "set", "values", "select", "from", "and", "or", "using", "natural",
             "connect", "start", "for", "limit", "offset", "as", "lateral", "into", "returning"}


def load_column_types(cursor, schema: str) -> ColumnTypes:
    """``{table: {column: data_type}}`` for every table and view in ``schema``."""
    # Column order matters: an INSERT without a column list maps by position.
    cursor.execute("SELECT table_name, column_name, data_type FROM information_schema.columns "
                   "WHERE table_schema = %s ORDER BY table_name, ordinal_position", (schema,))
    out: ColumnTypes = {}
    for t, c, dt in cursor.fetchall():
        out.setdefault(str(t).lower(), {})[str(c).lower()] = str(dt).lower()
    return out


# ── lexical helpers ──────────────────────────────────────────────────────────

def _depths(s: str) -> List[int]:
    out, d, i, n = [0] * len(s), 0, 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "'":
            j = i + 1
            while j < n and not (s[j] == "'" and not s.startswith("''", j)):
                j += 2 if s.startswith("''", j) else 1
            for k in range(i, min(j + 1, n)):
                out[k] = d
            i = j + 1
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


def _split_top(s: str, sep: str = ",") -> List[Tuple[int, int]]:
    """(start, end) spans of ``s`` split on ``sep`` at depth 0, outside literals."""
    dep, spans, last, i, n, in_str = _depths(s), [], 0, 0, len(s), False
    while i < n:
        ch = s[i]
        if ch == "'":
            in_str = not in_str
        elif not in_str and ch == sep and dep[i] == 0:
            spans.append((last, i))
            last = i + 1
        i += 1
    spans.append((last, n))
    return spans


def _statements(code: str) -> List[Tuple[int, int]]:
    """Spans of the top-level statements of ``code`` (split on ';')."""
    return _split_top(code, ";")


# ── column resolution ────────────────────────────────────────────────────────

def _from_tables(stmt: str, types: ColumnTypes) -> Dict[str, str]:
    """alias-or-name -> table, for the known tables a statement reads."""
    out: Dict[str, str] = {}
    for m in re.finditer(r"(?i)(?:\bFROM|\bJOIN|\bINTO|\bUPDATE|,)\s+(?:ONLY\s+)?(?:\"?[\w$#]+\"?\.)?\"?([\w$#]+)\"?"
                         r"(?:\s+(?:AS\s+)?([A-Za-z_][\w$#]*))?", stmt):
        table = m.group(1).lower()
        if table not in types:
            continue
        out[table] = table
        alias = (m.group(2) or "").lower()
        if alias and alias not in _KEYWORDS:
            out[alias] = table
    return out


def _column_type(ref: str, tables: Dict[str, str], types: ColumnTypes) -> Optional[str]:
    parts = [p.strip('"').lower() for p in ref.split(".")]
    if len(parts) >= 2:
        table = tables.get(parts[-2])
        return types.get(table, {}).get(parts[-1]) if table else None
    hits = {types[t][parts[0]] for t in set(tables.values()) if parts[0] in types.get(t, {})}
    return hits.pop() if len(hits) == 1 else None


def _is_date(t: Optional[str]) -> bool:
    return bool(t) and t.startswith(_DATE_TYPES)


def _is_num(t: Optional[str]) -> bool:
    return bool(t) and t.startswith(_NUM_TYPES)


def _texty(expr: str) -> bool:
    """Is ``expr`` certainly text-valued?"""
    e = expr.strip()
    if not e or e.upper() == "NULL":
        return False
    if re.fullmatch(r"'(?:[^']|'')*'", e):
        return True
    if re.match(r"(?i)(TO_CHAR|SUBSTR|SUBSTRING|LPAD|RPAD|TRIM|LTRIM|RTRIM|CONCAT|REPLACE|UPPER|LOWER|INITCAP)\s*\(", e):
        return True
    dep = _depths(e)
    return any(e.startswith("||", i) and dep[i] == 0 for i in range(len(e)))


def _split_alias(item: str) -> Tuple[str, str]:
    """``expr [AS] alias`` → (expr, ' alias')."""
    # "expr AS alias" (also "...)AS alias" with no space) or "expr alias"
    m = re.search(r"(?i)(\s*\bAS\s+[A-Za-z_][\w$#]*|\s+[A-Za-z_][\w$#]*)\s*$", item)
    if m:
        head = item[:m.start()]
        if head.strip() and (head.rstrip().endswith((")", "'")) or re.match(r"(?i)\s*AS\s", m.group(1))):
            return head, item[m.start():]
    return item, ""


def _wrap(expr: str, ctype: str) -> str:
    lead = expr[:len(expr) - len(expr.lstrip())]
    trail = expr[len(expr.rstrip()):]
    core = expr.strip()
    if _is_date(ctype):
        return f"{lead}ora_to_date({core}){trail}"
    return f"{lead}({core})::numeric{trail}"


# ── repairs ──────────────────────────────────────────────────────────────────

def _repair_insert(stmt: str, types: ColumnTypes, notes: List[str]) -> str:
    m = re.match(r"(?is)(\s*INSERT\s+INTO\s+(?:\"?[\w$#]+\"?\.)?\"?([\w$#]+)\"?\s*)(\((?:[^()]|\([^()]*\))*\))?\s*",
                 stmt)
    if not m:
        return stmt
    table = m.group(2).lower()
    if table not in types:
        return stmt
    if m.group(3):
        cols = [c.strip().strip('"').lower() for c in m.group(3)[1:-1].split(",")]
    else:
        cols = list(types[table])               # column order of the table
    rest_at = m.end()
    rest = stmt[rest_at:]
    vm = re.match(r"(?is)VALUES\s*\(", rest)
    if vm:
        open_at = rest_at + vm.end() - 1
        close = _match_paren(stmt, open_at)
        if close == -1:
            return stmt
        items_text = stmt[open_at + 1:close]
        base = open_at + 1
    else:
        sm = re.match(r"(?is)\(?\s*SELECT\s+(?:DISTINCT\s+)?", rest)
        if not sm:
            return stmt
        start = rest_at + sm.end()
        dep = _depths(stmt)
        fm = None
        for f in re.finditer(r"(?i)\bFROM\b", stmt[start:]):
            if dep[start + f.start()] == dep[start]:
                fm = f
                break
        end = start + fm.start() if fm else len(stmt)
        items_text = stmt[start:end]
        base = start
    spans = _split_top(items_text)
    if len(spans) != len(cols):
        return stmt
    out, last = [], 0
    for (a, b), col in zip(spans, cols):
        ctype = types[table].get(col)
        item = items_text[a:b]
        expr, alias = _split_alias(item)
        if (_is_date(ctype) or _is_num(ctype)) and _texty(expr):
            out.append(items_text[last:a] + _wrap(expr, ctype) + alias)
            notes.append(f"{table}.{col} ({ctype}) receives text: converted the way Oracle does")
        else:
            out.append(items_text[last:b])
        last = b
    out.append(items_text[last:])
    return stmt[:base] + "".join(out) + stmt[base + len(items_text):]


def _repair_update(stmt: str, types: ColumnTypes, notes: List[str]) -> str:
    m = re.match(r"(?is)\s*UPDATE\s+(?:\"?[\w$#]+\"?\.)?\"?([\w$#]+)\"?(?:\s+(?:AS\s+)?(?!SET\b)[A-Za-z_][\w$#]*)?\s+SET\s+",
                 stmt)
    if not m or m.group(1).lower() not in types:
        return stmt
    table = m.group(1).lower()
    start = m.end()
    dep = _depths(stmt)
    wm = None
    for w in re.finditer(r"(?i)\b(WHERE|RETURNING)\b", stmt[start:]):
        if dep[start + w.start()] == dep[start]:
            wm = w
            break
    end = start + wm.start() if wm else len(stmt)
    set_text = stmt[start:end]
    out, last = [], 0
    for a, b in _split_top(set_text):
        asg = re.match(r"(?s)(\s*(?:[\w$#]+\.)?\"?([\w$#]+)\"?\s*=)(.*)$", set_text[a:b])
        if asg:
            col = asg.group(2).lower()
            ctype = types[table].get(col)
            if (_is_date(ctype) or _is_num(ctype)) and _texty(asg.group(3)):
                out.append(set_text[last:a] + asg.group(1) + _wrap(asg.group(3), ctype))
                notes.append(f"{table}.{col} ({ctype}) set from text: converted the way Oracle does")
                last = b
                continue
        out.append(set_text[last:b])
        last = b
    out.append(set_text[last:])
    return stmt[:start] + "".join(out) + stmt[end:]


_CMP = re.compile(r"(?i)(?P<col>(?<![\w$#.'])(?:[A-Za-z_][\w$#]*\.)?[A-Za-z_][\w$#]*)\s*"
                  r"(?P<op>=|<>|!=|<=|>=|<|>)\s*(?P<lit>'(?:[^']|'')*')")
_CMP_REV = re.compile(r"(?i)(?P<lit>'(?:[^']|'')*')\s*(?P<op>=|<>|!=|<=|>=|<|>)\s*"
                      r"(?P<col>(?:[A-Za-z_][\w$#]*\.)?[A-Za-z_][\w$#]*)(?![\w$#(])")
_BETWEEN = re.compile(r"(?i)(?P<col>(?<![\w$#.'])(?:[A-Za-z_][\w$#]*\.)?[A-Za-z_][\w$#]*)\s+BETWEEN\s+"
                      r"(?P<a>'(?:[^']|'')*')\s+AND\s+(?P<b>'(?:[^']|'')*')")


def _repair_comparisons(stmt: str, types: ColumnTypes, notes: List[str]) -> str:
    tables = _from_tables(stmt, types)
    if not tables:
        return stmt

    def needs(lit: str) -> bool:
        body = lit[1:-1]
        return bool(body.strip()) and not _ISO.match(body)

    def _fix(m: re.Match) -> str:
        if _is_date(_column_type(m.group("col"), tables, types)) and needs(m.group("lit")):
            notes.append(f"date column {m.group('col')} compared with {m.group('lit')}: read with "
                         f"NLS_DATE_FORMAT, as Oracle does")
            return m.group(0).replace(m.group("lit"), f"ora_to_date({m.group('lit')})", 1)
        return m.group(0)

    def _fix_between(m: re.Match) -> str:
        if not _is_date(_column_type(m.group("col"), tables, types)):
            return m.group(0)
        a, b = m.group("a"), m.group("b")
        a2 = f"ora_to_date({a})" if needs(a) else a
        b2 = f"ora_to_date({b})" if needs(b) else b
        if (a2, b2) != (a, b):
            notes.append(f"date column {m.group('col')} BETWEEN text literals: read with NLS_DATE_FORMAT")
        return f"{m.group('col')} BETWEEN {a2} AND {b2}"
    stmt = _BETWEEN.sub(_fix_between, stmt)
    stmt = _CMP.sub(_fix, stmt)
    return _CMP_REV.sub(_fix, stmt)


#: one operand of a subtraction: TRUNC(...) / a date-time keyword / a column
_OPERAND = (r"(?:TRUNC\s*\((?:[^()]|\([^()]*\))*\)|date_trunc\s*\((?:[^()]|\([^()]*\))*\)|"
            r"CURRENT_TIMESTAMP(?:\s*\(\s*\d\s*\))?|"
            r"LOCALTIMESTAMP(?:\s*\(\s*\d\s*\))?|CURRENT_DATE|SYSDATE|SYSTIMESTAMP|"
            r"\"?[A-Za-z_][\w$#]*\"?(?:\.\"?[A-Za-z_][\w$#]*\"?)?)")
_DIFF = re.compile(rf"(?i)(?<![\w$#.'\"])(?P<a>{_OPERAND})\s*-\s*(?P<b>{_OPERAND})(?![\w$#(.])")


def _datetime_expr(e: str, tables: Dict[str, str], types: ColumnTypes) -> bool:
    e = e.strip()
    if re.fullmatch(r"(?i)CURRENT_TIMESTAMP.*|LOCALTIMESTAMP.*|CURRENT_DATE|SYSDATE|SYSTIMESTAMP|"
                    r"clock_timestamp\(\)(?:::timestamp)?", e):
        return True
    # SYSDATE converts to date_trunc('second', LOCALTIMESTAMP | clock_timestamp()::timestamp)
    dt = re.fullmatch(r"(?is)date_trunc\s*\(\s*'[^']*'\s*,(.*)\)", e)
    if dt:
        return _datetime_expr(dt.group(1), tables, types)
    tm = re.fullmatch(r"(?is)TRUNC\s*\((.*)\)", e)
    if tm:
        inner = tm.group(1)
        parts = _split_top(inner, ",")
        first = inner[parts[0][0]:parts[0][1]] if parts else inner
        return _datetime_expr(first, tables, types)
    return _is_date(_column_type(e, tables, types))


def _repair_date_diff(stmt: str, types: ColumnTypes, notes: List[str]) -> str:
    """``date - date``: Oracle's result is a number of days, PostgreSQL's an
    interval (compared with a number: 'operator does not exist: interval >
    integer'). Both sides known to be dates → ``ora_days_between(a, b)``."""
    tables = _from_tables(stmt, types)

    def _fix(m: re.Match) -> str:
        if _datetime_expr(m.group("a"), tables, types) and _datetime_expr(m.group("b"), tables, types):
            notes.append(f"{m.group('a')} - {m.group('b')}: a number of days, as in Oracle")
            return f"ora_days_between({m.group('a')}, {m.group('b')})"
        return m.group(0)
    return _DIFF.sub(_fix, stmt)


def _match_paren(s: str, open_idx: int) -> int:
    dep = 0
    in_str = False
    for i in range(open_idx, len(s)):
        ch = s[i]
        if ch == "'":
            in_str = not in_str
        elif not in_str:
            if ch == "(":
                dep += 1
            elif ch == ")":
                dep -= 1
                if dep == 0:
                    return i
    return -1


def repair(sql: str, column_types: ColumnTypes) -> Tuple[str, List[str]]:
    """Apply the type-aware repairs to every statement of ``sql``."""
    notes: List[str] = []
    if not column_types:
        return sql, notes
    out, last = [], 0
    for a, b in _statements(sql):
        stmt = sql[a:b]
        fixed = stmt
        if re.search(r"(?i)\bINSERT\s+INTO\b", fixed):
            head = re.search(r"(?i)\bINSERT\s+INTO\b", fixed)
            fixed = fixed[:head.start()] + _repair_insert(fixed[head.start():], column_types, notes)
        if re.search(r"(?i)\bUPDATE\b[^;]*\bSET\b", fixed):
            head = re.search(r"(?i)\bUPDATE\b", fixed)
            if not re.search(r"(?i)\bMATCHED\s+THEN\s*$", fixed[:head.start()]):
                fixed = fixed[:head.start()] + _repair_update(fixed[head.start():], column_types, notes)
        if "'" in fixed:
            fixed = _repair_comparisons(fixed, column_types, notes)
        if "-" in fixed:
            fixed = _repair_date_diff(fixed, column_types, notes)
        out.append(sql[last:a] + fixed)
        last = b
    out.append(sql[last:])
    return "".join(out), notes
