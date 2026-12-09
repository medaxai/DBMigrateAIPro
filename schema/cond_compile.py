"""
Oracle conditional compilation ($IF / $ELSIF / $ELSE / $END, $ERROR,
$$inquiry directives)  (catalog PLS-09).

PL/pgSQL has no preprocessor; ``$IF`` is a syntax error there. Oracle
resolves these directives when the unit is compiled, from values fixed at
that moment, so the converter can do the same:

* DBMS_DB_VERSION.VERSION / RELEASE / VER_LE_n[_m] — from the source
  database's version (the code that actually ran there is kept);
* $$PLSQL_UNIT, $$PLSQL_UNIT_TYPE, $$PLSQL_LINE, $$PLSQL_UNIT_OWNER;
* $$flags set with PLSQL_CCFLAGS, when the unit's flags are given (an
  undefined flag is NULL, as in Oracle).

Only the selected branch is kept. A condition that reads anything else (a
package constant, an unknown flag when the flags are not known) is not
guessed: the unit is left as written and reported. An active ``$ERROR`` is
the compile error Oracle raises.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

_LE = {"9": (9, 2), "9_1": (9, 1), "9_2": (9, 2), "10": (10, 2), "10_1": (10, 1), "10_2": (10, 2),
       "11": (11, 2), "11_1": (11, 1), "11_2": (11, 2), "12": (12, 2), "12_1": (12, 1), "12_2": (12, 2),
       "18": (18, 0), "19": (19, 0), "20": (20, 0), "21": (21, 0), "23": (23, 0), "26": (26, 0)}


class Unknown(Exception):
    pass


def _strings_and_comments(src: str) -> List[Tuple[int, int]]:
    """Spans of string literals and comments (directives inside them are text)."""
    spans, i, n = [], 0, len(src)
    while i < n:
        if src.startswith("--", i):
            j = src.find("\n", i)
            j = n if j == -1 else j
            spans.append((i, j))
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j == -1 else j + 2
            spans.append((i, j))
            i = j
        elif src[i] == "'":
            j = i + 1
            while j < n and not (src[j] == "'" and src[j + 1:j + 2] != "'"):
                j += 2 if src[j] == "'" else 1
            spans.append((i, j + 1))
            i = j + 1
        else:
            i += 1
    return spans


_DIR = re.compile(r"(?i)\$(IF|ELSIF|ELSE|END|THEN|ERROR)\b")


class _Eval:
    """Three-valued evaluation of a static boolean expression."""

    def __init__(self, text: str, values: Dict[str, object]):
        self.toks = re.findall(r"(?i)\$\$\w+|'(?:[^']|'')*'|\d+(?:\.\d+)?|<>|!=|<=|>=|[=<>()]|"
                               r"[A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)*", text)
        if "".join(self.toks).replace(" ", "") != re.sub(r"\s+", "", text):
            raise Unknown(f"cannot read the condition {text.strip()!r}")
        self.i, self.values = 0, values

    def peek(self):
        return self.toks[self.i].upper() if self.i < len(self.toks) else None

    def take(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def run(self):
        v = self.or_()
        if self.peek() is not None:
            raise Unknown(f"unexpected {self.peek()}")
        return v

    def or_(self):
        v = self.and_()
        while self.peek() == "OR":
            self.take()
            w = self.and_()
            v = True if (v is True or w is True) else (None if (v is None or w is None) else False)
        return v

    def and_(self):
        v = self.not_()
        while self.peek() == "AND":
            self.take()
            w = self.not_()
            v = False if (v is False or w is False) else (None if (v is None or w is None) else True)
        return v

    def not_(self):
        if self.peek() == "NOT":
            self.take()
            v = self.not_()
            return None if v is None else not v
        return self.cmp()

    def cmp(self):
        a = self.atom()
        op = self.peek()
        if op == "IS":
            self.take()
            neg = self.peek() == "NOT"
            if neg:
                self.take()
            if self.take().upper() != "NULL":
                raise Unknown("IS without NULL")
            return (a is not None) if neg else (a is None)
        if op in ("=", "<>", "!=", "<", ">", "<=", ">="):
            self.take()
            b = self.atom()
            if a is None or b is None:
                return None
            return {"=": a == b, "<>": a != b, "!=": a != b, "<": a < b, ">": a > b,
                    "<=": a <= b, ">=": a >= b}[op]
        return a

    def atom(self):
        t = self.take()
        u = t.upper()
        if t == "(":
            v = self.or_()
            if self.take() != ")":
                raise Unknown("unbalanced parentheses")
            return v
        if u in ("TRUE", "FALSE"):
            return u == "TRUE"
        if u == "NULL":
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", t):
            return float(t) if "." in t else int(t)
        if t.startswith("'"):
            return t[1:-1].replace("''", "'")
        if u in self.values:
            return self.values[u]
        if u.startswith("$$") and self.values.get("FLAGS_KNOWN"):
            return None                    # an undefined flag is NULL in Oracle
        raise Unknown(f"{t} is not known when converting")


def resolve(src: str, unit: str = "", unit_type: str = "", oracle_version: Tuple[int, int] = (19, 0),
            ccflags: Optional[Dict[str, object]] = None, owner: str = "") -> Tuple[str, List[str], List[str]]:
    """Resolve the directives in ``src``. Returns (source, warnings, blockers);
    on a blocker the source is returned unchanged."""
    warnings: List[str] = []
    if "$" not in src:
        return src, warnings, []
    ver, rel = oracle_version
    values: Dict[str, object] = {"DBMS_DB_VERSION.VERSION": ver, "DBMS_DB_VERSION.RELEASE": rel,
                                 "$$PLSQL_UNIT": unit.upper(), "$$PLSQL_UNIT_TYPE": unit_type.upper(),
                                 "$$PLSQL_UNIT_OWNER": owner.upper() or None}
    for k, (v, r) in _LE.items():
        values[f"DBMS_DB_VERSION.VER_LE_{k}"] = (ver, rel) <= (v, r) if "_" in k else ver <= v
    if ccflags is not None:
        values["FLAGS_KNOWN"] = True
        for k, v in ccflags.items():
            values[f"$${k.upper()}"] = v

    # $$PLSQL_LINE is the line in the original unit: resolve it before any
    # branch is removed (a same-length-or-shorter number keeps positions valid
    # only for what follows, so go right to left).
    spans = _strings_and_comments(src)
    for m in reversed(list(re.finditer(r"(?i)\$\$PLSQL_LINE\b", src))):
        if not any(a <= m.start() < b for a, b in spans):
            src = src[:m.start()] + str(src.count("\n", 0, m.start()) + 1) + src[m.end():]

    spans = _strings_and_comments(src)
    outside = lambda p: not any(a <= p < b for a, b in spans)
    toks = [(m.start(), m.end(), m.group(1).upper()) for m in _DIR.finditer(src) if outside(m.start())]

    if toks:
        try:
            src = _resolve_ifs(src, toks, values, warnings)
        except Unknown as why:
            return src, warnings, [f"conditional compilation not resolved: {why} — keep the branch for "
                                   f"PostgreSQL by hand"]
        if re.search(r"(?i)\$ERROR\b", src):
            m = re.search(r"(?is)\$ERROR\b(.*?)\$END\b", src)
            return src, warnings, [f"$ERROR directive is active: {(m.group(1) if m else '').strip()[:120]}"]
        warnings.append(f"conditional compilation resolved for Oracle {ver}.{rel}: only the branches that "
                        f"source compiled are kept")

    # Inquiry directives used as values in the code.
    def inquiry(m):
        name = m.group(0).upper()
        if name == "$$PLSQL_LINE":
            return str(src.count("\n", 0, m.start()) + 1)
        if name == "$$PLSQL_UNIT_OWNER" and not owner:
            return "upper(current_schema())"
        missing = object()
        v = values.get(name, None if ccflags is not None else missing)
        if v is missing:
            return m.group(0)
        if v is None:
            return "NULL"
        if isinstance(v, bool):
            return "TRUE" if v else "FALSE"
        if isinstance(v, (int, float)):
            return str(v)
        return "'" + str(v).replace("'", "''") + "'"

    spans = _strings_and_comments(src)
    out, pos = [], 0
    for m in re.finditer(r"(?i)\$\$[A-Za-z_]\w*", src):
        if any(a <= m.start() < b for a, b in spans):
            continue
        out.append(src[pos:m.start()] + inquiry(m))
        pos = m.end()
    src = "".join(out) + src[pos:]
    if re.search(r"(?i)\$\$[A-Za-z_]", "".join(c for i, c in enumerate(src)
                                                 if not any(a <= i < b for a, b in _strings_and_comments(src)))):
        return src, warnings, ["an inquiry directive ($$flag) whose value is not known: pass the unit's "
                               "PLSQL_CCFLAGS"]
    return src, warnings, []


def _resolve_ifs(src: str, toks, values, warnings) -> str:
    """Replace each outermost $IF ... $END with its selected branch (recursively)."""
    out, pos, i = [], 0, 0
    while i < len(toks):
        s, e, w = toks[i]
        if w == "ERROR":                         # a top-level $ERROR ... $END is always active
            j = next((k for k in range(i + 1, len(toks)) if toks[k][2] == "END"), None)
            if j is None:
                raise Unknown("$ERROR without $END")
            out.append(src[pos:toks[j][1]])
            pos, i = toks[j][1], j + 1
            continue
        if w != "IF":
            raise Unknown(f"${w} outside $IF")
        # find the matching $END, collecting this level's $ELSIF / $ELSE / $THEN
        depth, k, parts = 0, i, []
        while k < len(toks):
            t = toks[k][2]
            if t in ("IF", "ERROR"):
                depth += 1
            elif t == "END":
                depth -= 1
                if depth == 0:
                    break
            if depth == 1 and t in ("IF", "ELSIF", "ELSE", "THEN") and not (t == "IF" and k != i):
                parts.append(toks[k])
            k += 1
        if k >= len(toks):
            raise Unknown("$IF without $END")
        end_s, end_e = toks[k][0], toks[k][1]
        chosen = None
        j = 0
        while j < len(parts):
            ps, pe, pw = parts[j]
            if pw in ("IF", "ELSIF"):
                if j + 1 >= len(parts) or parts[j + 1][2] != "THEN":
                    raise Unknown(f"${pw} without $THEN")
                cond = src[pe:parts[j + 1][0]]
                body_s = parts[j + 1][1]
                body_e = parts[j + 2][0] if j + 2 < len(parts) else end_s
                if chosen is None and _Eval(cond, values).run() is True:
                    chosen = (body_s, body_e)
                j += 2
            elif pw == "ELSE":
                if chosen is None:
                    chosen = (pe, end_s)
                j += 1
            else:
                raise Unknown(f"misplaced ${pw}")
        out.append(src[pos:s])
        if chosen:
            inner = src[chosen[0]:chosen[1]]
            inner_toks = [(a - chosen[0], b - chosen[0], t) for a, b, t in toks if chosen[0] <= a < chosen[1]]
            out.append(_resolve_ifs(inner, inner_toks, values, warnings) if inner_toks else inner)
        pos, i = end_e, k + 1
    return "".join(out) + src[pos:]


def _flag_value(text: str):
    t = text.strip()
    u = t.upper()
    if u in ("TRUE", "FALSE"):
        return u == "TRUE"
    if u == "NULL" or not t:
        return None
    if re.fullmatch(r"-?\d+", t):
        return int(t)
    if t.startswith("'") and t.endswith("'"):
        return t[1:-1].replace("''", "'")
    return t


def parse_ccflags(text: str) -> Dict[str, object]:
    """PLSQL_CCFLAGS ('debug:TRUE, level:2') as {name: value}."""
    out: Dict[str, object] = {}
    for part in re.split(r",(?=(?:[^']*'[^']*')*[^']*$)", text or ""):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = _flag_value(v)
    return out


def oracle_cc_settings(oracle_conn, schema: str) -> Tuple[Tuple[int, int], Dict[str, Dict[str, object]]]:
    """(source version, {UNIT_NAME: its PLSQL_CCFLAGS}) for resolving $IF."""
    version = (19, 0)
    for sql in ("SELECT version FROM product_component_version WHERE product LIKE 'Oracle%'",
                "SELECT version FROM v$instance"):
        try:
            row = oracle_conn.fetchone(sql)
            if row and row[0]:
                parts = [int(x) for x in str(row[0]).split(".")[:2]]
                version = (parts[0], parts[1] if len(parts) > 1 else 0)
                break
        except Exception:
            continue
    flags: Dict[str, Dict[str, object]] = {}
    try:
        for name, _typ, cc in oracle_conn.fetchall(
                "SELECT name, type, plsql_ccflags FROM all_plsql_object_settings WHERE owner = UPPER(:s)",
                {"s": schema}):
            flags.setdefault(name.upper(), {}).update(parse_ccflags(cc))
    except Exception:
        return version, {}
    return version, flags


def db_version_constants(src: str, oracle_version: Tuple[int, int] = (19, 0)) -> str:
    """DBMS_DB_VERSION.VERSION / RELEASE / VER_LE_n[_m] used as values in the
    code itself (not in $IF): the source database's numbers and booleans, as
    the package constants are in Oracle. No dbms_db_version exists in
    PostgreSQL, so left as written the routine fails when it runs ("missing
    FROM-clause entry for table dbms_db_version")."""
    if not re.search(r"(?i)\bDBMS_DB_VERSION\s*\.", src):
        return src
    ver, rel = oracle_version
    spans = _strings_and_comments(src)

    def value(m: re.Match) -> str:
        if any(a <= m.start() < b for a, b in spans):
            return m.group(0)
        name = m.group(1).upper()
        if name == "VERSION":
            return str(ver)
        if name == "RELEASE":
            return str(rel)
        k = name[len("VER_LE_"):] if name.startswith("VER_LE_") else None
        if k in _LE:
            v, r = _LE[k]
            return "TRUE" if ((ver, rel) <= (v, r) if "_" in k else ver <= v) else "FALSE"
        return m.group(0)
    return re.sub(r"(?i)\bDBMS_DB_VERSION\s*\.\s*(\w+)\b", value, src)
