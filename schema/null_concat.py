"""Oracle's NULL-tolerant string concatenation.

In Oracle ``'a' || NULL`` is ``'a'``: ``||`` treats NULL as the empty string
(and the empty string *is* NULL, so a chain that produces nothing is NULL).
In PostgreSQL any NULL operand makes the whole ``||`` NULL — converted code
compiles and silently returns NULL where Oracle returned text.

Every ``a || b || c`` chain in the Oracle source becomes:

* ``concat(a, b, c)`` when the chain has a non-empty string literal — the
  result can never be empty, so it can never be NULL in Oracle either;
* ``NULLIF(concat(a, b, c), '')`` otherwise — empty means NULL, as in Oracle.

Chains made only of string literals stay as they are. The rewrite runs on
the *Oracle* text before any other conversion, so the ``||`` the converter
itself emits (arrays, jsonb, bytea) is never touched: in Oracle source every
``||`` is string concatenation.

``style="coalesce"`` writes ``coalesce(oracle_compat.ora_str_i(a), '') || ...``
instead, which is IMMUTABLE (``concat`` is only STABLE) — for generated
columns, index expressions and CHECK constraints.

Each operand that is not a string literal (or a call that already returns
text, such as TO_CHAR or SUBSTR) is wrapped in the compatibility pack's
``ora_str``: a number is written as Oracle writes it — ``'x' || 1.50`` is
``x1.5`` and ``'x' || 0.5`` is ``x.5`` in Oracle, where PostgreSQL wrote
``x1.50`` and ``x0.5``. Every other type is written exactly as ``concat`` writes
it. (Measured cost: about 0.2 microseconds per numeric value.) Dynamic-SQL
pieces are not wrapped: ``5.0`` and ``.5`` are the same SQL.
"""

from __future__ import annotations

import re

_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<comment>--[^\n]*|/\*.*?\*/)
  | (?P<str>[nN]?'(?:[^']|'')*')
  | (?P<qid>"[^"]*")
  | (?P<cc>\$\$?[A-Za-z_][\w$#]*)
  | (?P<concat>\|\|)
  | (?P<op>:=|=>|<>|!=|<=|>=|\.\.|[=<>,;])
  | (?P<open>\()
  | (?P<close>\))
  | (?P<word>:?[A-Za-z_][\w$#]*)
  | (?P<num>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+)
  | (?P<other>.)
""", re.S | re.X)

# words that end an operand (statement / clause / predicate keywords)
_STOP_WORDS = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "THEN", "ELSE", "ELSIF", "WHEN", "END", "IF", "CASE",
    "AS", "INTO", "VALUES", "SET", "RETURN", "RETURNING", "IS", "IN", "LIKE", "LIKEC", "LIKE2", "LIKE4",
    "BETWEEN", "BEGIN", "LOOP", "USING", "ON", "GROUP", "ORDER", "BY", "HAVING", "UNION", "ALL",
    "INTERSECT", "MINUS", "IMMEDIATE", "EXECUTE", "DISTINCT", "ESCAPE", "WHILE", "FOR", "DECLARE",
    "EXCEPTION", "DEFAULT", "CONSTANT", "WITH", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS",
    "UPDATE", "DELETE", "INSERT", "MERGE", "OVER", "WITHIN", "COLLATE", "MULTISET", "BULK", "COLLECT",
    "FORALL", "NOCOPY", "CONNECT", "START", "PRIOR",
}
_SEP = {"ws", "comment"}

# Calls whose result is already text: wrapping them in ora_str changes nothing.
_TEXT_FUNCS = (
    r"UPPER|LOWER|INITCAP|NLS_UPPER|NLS_LOWER|SUBSTRB?|TO_N?CHAR|TO_N?CLOB|L?TRIM|RTRIM|TRIM|[LR]PAD|"
    r"REPLACE|TRANSLATE|N?CHR|CONCAT|RAWTOHEX|REGEXP_REPLACE|REGEXP_SUBSTR|LISTAGG|SYS_CONTEXT|"
    r"SOUNDEX|DUMP|ASCIISTR|UNISTR|DBMS_LOB\.SUBSTR|DBMS_UTILITY\.FORMAT_\w+")
_TEXT_CALL = re.compile(rf"(?is)(?:{_TEXT_FUNCS})\s*\(")


def _is_text(t: str) -> bool:
    """An operand that cannot be a number: SQLERRM, USER, NULL, an integer
    literal (written the same by both), or one call to a text function."""
    if re.fullmatch(r"(?i)SQLERRM|USER|NULL|\d+", t):
        return True
    m = _TEXT_CALL.match(t)
    if not m:
        return False
    depth, in_str = 0, False
    for k in range(m.end() - 1, len(t)):
        c = t[k]
        if c == "'":
            in_str = not in_str
        elif not in_str:
            depth += (c == "(") - (c == ")")
            if depth == 0:
                return k == len(t) - 1            # the call is the whole operand
    return False


def _ora_str(t: str) -> str:
    return t if _is_text(t) else f"ora_str({t})"


def _tokens(src: str) -> list[tuple[str, str]]:
    out = []
    for m in _TOKEN.finditer(src):
        out.append((m.lastgroup, m.group(0)))
    return out


def _tree(toks: list[tuple[str, str]], i: int = 0) -> tuple[list, int]:
    """Parenthesised groups as nested lists: ('group', [items]) items."""
    items = []
    while i < len(toks):
        kind, text = toks[i]
        if kind == "open":
            sub, i = _tree(toks, i + 1)
            items.append(("group", sub))
            continue
        if kind == "close":
            return items, i + 1
        items.append((kind, text))
        i += 1
    return items, i


def _flat(items: list) -> str:
    return "".join("(" + _flat(t) + ")" if k == "group" else _flat(t) if k == "case" else t
                   for k, t in items)


def _cases(items: list) -> list:
    """CASE ... END [CASE] at this level as one ("case", items) atom."""
    out, i = [], 0
    while i < len(items):
        k, t = items[i]
        if k == "word" and t.upper() == "CASE":
            depth, j = 0, i
            while j < len(items):
                kj, tj = items[j]
                if kj == "word" and tj.upper() == "CASE":
                    depth += 1
                elif kj == "word" and tj.upper() == "END":
                    depth -= 1
                    if depth == 0:
                        # END CASE (a PL/SQL CASE statement)
                        n = j + 1
                        while n < len(items) and items[n][0] in _SEP:
                            n += 1
                        if n < len(items) and items[n][0] == "word" and items[n][1].upper() == "CASE":
                            j = n
                        break
                j += 1
            if depth == 0 and j < len(items):
                out.append(("case", items[i:j + 1]))
                i = j + 1
                continue
        out.append((k, t))
        i += 1
    return out


def _is_stop(item) -> bool:
    kind, text = item
    if kind in ("op", "cc"):
        return True
    if kind == "word" and text.upper() in _STOP_WORDS:
        return True
    return kind == "other" and text in ("|",)


def _literal(item_list: list) -> str | None:
    """The string literal an operand is, or None."""
    core = [x for x in item_list if x[0] not in _SEP]
    if len(core) == 1 and core[0][0] == "str":
        return core[0][1]
    return None


def _empty_literal(lit: str) -> bool:
    return lit.lstrip("nN") == "''"


def _dynamic_sql(before: list) -> bool:
    """The chain is the statement text of EXECUTE IMMEDIATE / OPEN c FOR."""
    core = [x for x in before if x[0] not in _SEP]
    if core and core[-1][0] == "word" and core[-1][1].upper() == "IMMEDIATE":
        return True
    return (len(core) >= 3 and core[-1][1].upper() == "FOR" and core[-3][0] == "word"
            and core[-3][1].upper() == "OPEN")


def _rewrite(items: list, style: str, stats: list) -> list:
    # inner groups first; a CASE expression is one operand, rewritten inside
    items = [("group", _rewrite(t, style, stats)) if k == "group" else (k, t) for k, t in items]
    items = [("case", _rewrite_case(t, style, stats)) if k == "case" else (k, t) for k, t in _cases(items)]
    if not any(k == "concat" for k, _ in items):
        return items
    out: list = []
    i = 0
    n = len(items)
    while i < n:
        if items[i][0] != "concat":
            out.append(items[i])
            i += 1
            continue
        # the left operand: pull back from out until a stop item (at this level)
        j = len(out)
        while j > 0 and not _is_stop(out[j - 1]):
            j -= 1
        left = out[j:]
        del out[j:]
        dynamic = _dynamic_sql(out)
        operands = [left]
        start = i
        # right operands, chained
        while i < n and items[i][0] == "concat":
            k = i + 1
            while k < n and items[k][0] != "concat" and not _is_stop(items[k]):
                k += 1
            operands.append(items[i + 1:k])
            i = k
        original = left + items[start:i]
        # keep leading / trailing whitespace outside the call
        lead = []
        while operands[0] and operands[0][0][0] in _SEP:
            lead.append(operands[0].pop(0))
        trail = []
        while operands[-1] and operands[-1][-1][0] in _SEP:
            trail.insert(0, operands[-1].pop())
        texts = [_flat(op).strip() for op in operands]
        lits = [_literal(op) for op in operands]
        if any(not t for t in texts) or all(lits):
            # an operand we could not delimit (left as written), or only
            # literals ('a' || 'b' is never NULL-sensitive)
            out += original
            continue
        stats.append(1)
        if dynamic:
            # EXECUTE IMMEDIATE / OPEN c FOR: the dynamic-SQL conversions read
            # this chain as 'text' || x || 'text', so it keeps its || and each
            # piece that can be NULL is concat(x) — '' for NULL (EXECUTE of NULL is an error)
            parts = [t if lits[x] else f"concat({t})" for x, t in enumerate(texts)]
            out += lead + [("raw", " || ".join(parts))] + trail
            continue
        if style == "coalesce":
            parts = [t if lits[x] else f"coalesce(oracle_compat.ora_str_i({t}), '')"
                     for x, t in enumerate(texts)]
            expr = " || ".join(parts)
            if not any(lit and not _empty_literal(lit) for lit in lits):
                expr = f"NULLIF({expr}, '')"
            else:
                expr = f"({expr})"
        else:
            expr = f"concat({', '.join(t if lits[x] else _ora_str(t) for x, t in enumerate(texts))})"
            if not any(lit and not _empty_literal(lit) for lit in lits):
                expr = f"NULLIF({expr}, '')"
        out += lead + [("raw", expr)] + trail
    return out


def _rewrite_case(items: list, style: str, stats: list) -> list:
    """Inside CASE ... END: the keywords stop operands, so the branches are
    rewritten like any other sequence (the leading CASE is kept apart so it
    is not collapsed again)."""
    return [items[0]] + _rewrite(items[1:], style, stats)


def null_tolerant_concat(src: str, warnings: list[str] | None = None, style: str = "concat") -> str:
    """Rewrite every ``||`` chain of an Oracle SQL / PL/SQL text (see module doc)."""
    if "||" not in src:
        return src
    toks = _tokens(src)
    if not any(k == "concat" for k, _ in toks):
        return src                                # only inside literals / comments
    items, _ = _tree(toks)
    stats: list = []
    out = _flat(_rewrite(items, style, stats))
    if stats and warnings is not None:
        note = ("|| chains rewritten as concat(...) (NULLIF(..., '') when no literal): Oracle treats a NULL "
                "operand as an empty string, PostgreSQL's || returns NULL")
        if note not in warnings:
            warnings.append(note)
    return out
