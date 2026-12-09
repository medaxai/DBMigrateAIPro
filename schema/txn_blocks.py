"""COMMIT / ROLLBACK inside a PL/pgSQL block that has an EXCEPTION section.

Oracle lets a procedure commit anywhere, including inside a block with an
exception handler and in the handler itself:

    BEGIN
      INSERT INTO step ...; COMMIT;
      run_the_work;
      UPDATE step SET status = 'DONE' ...; COMMIT;
    EXCEPTION WHEN OTHERS THEN
      ROLLBACK; UPDATE step SET status = 'FAILED' ...; COMMIT; RAISE;
    END;

PostgreSQL runs a block with handlers in a subtransaction and refuses to end
the transaction inside it ("cannot commit while a subtransaction is active"):
the converted procedure is created, then fails every time it runs. Rewritten
here so every COMMIT / ROLLBACK runs outside the protected region:

* the protected part is cut at its top-level COMMIT / ROLLBACK statements;
  each piece runs in its own block whose handlers only record which handler
  matched and the error (SQLSTATE, message);
* the transaction statements run between the pieces, only while no error;
* the matched handler runs after the pieces, outside any subtransaction, so
  its ROLLBACK / COMMIT work; SQLSTATE / SQLERRM in it read the recorded
  error and a bare RAISE re-raises it (same SQLSTATE and message).

As in Oracle, what was committed before the error stays committed, a failed
piece's changes are undone, and the handler's ROLLBACK undoes the rest of the
transaction. In a FUNCTION no transaction can end at all; there only the
autonomous bodies (``*_atx``, run in their own dblink session) are changed: a
ROLLBACK in the outermost handler is a no-op, because the block's changes are
already undone and the session holds nothing else.

Shapes left alone (and still reported by the verifier, SEM017): a COMMIT
nested in an IF / LOOP inside the protected part, a handler that reads GET
STACKED DIAGNOSTICS.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

_TOK = re.compile(r"\b(BEGIN|END|EXCEPTION|CASE|IF|LOOP|WHEN|THEN|ELSE|COMMIT|ROLLBACK|RAISE)\b|;",
                  re.IGNORECASE)


def _mask(text: str) -> str:
    """Same length; string literals, quoted identifiers and comments blanked."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
        elif c in "'\"":
            j = i + 1
            while j < n:
                if text[j] == c and j + 1 < n and text[j + 1] == c:
                    j += 2
                    continue
                if text[j] == c:
                    break
                j += 1
            j += 1
        elif c == "$":
            m = re.match(r"\$(\w*)\$", text[i:])
            if not m:
                i += 1
                continue
            close = text.find(m.group(0), i + len(m.group(0)))
            j = n if close < 0 else close + len(m.group(0))
        else:
            i += 1
            continue
        for k in range(i, min(j, n)):
            if out[k] != "\n":
                out[k] = " "
        i = j
    return "".join(out)


@dataclass
class Block:
    begin: int                       # index of BEGIN
    exception: Optional[int] = None  # index of EXCEPTION
    end: int = -1                    # index just past "END [label];"
    parent: Optional["Block"] = None
    txn: List[Tuple[int, int, str]] = field(default_factory=list)   # top-level COMMIT/ROLLBACK in protected part
    nested_txn: bool = False         # COMMIT/ROLLBACK deeper inside the protected part
    handler_txn: bool = False        # COMMIT/ROLLBACK/RAISE anywhere in the handlers
    whens: List[int] = field(default_factory=list)   # handler WHEN positions


def _starts_statement(m: str, pos: int) -> bool:
    """Does the word at ``pos`` begin a statement (after ";", THEN, ELSE,
    LOOP, BEGIN, DECLARE, a <<label>> or the start)?"""
    before = m[max(0, pos - 60):pos].rstrip()
    return (not before or before.endswith((";", ">>"))
            or bool(re.search(r"(?i)\b(?:THEN|ELSE|LOOP|BEGIN|DECLARE)$", before)))


def scan(body: str) -> List[Block]:
    """Blocks of a PL/pgSQL body (positions in ``body``), innermost first."""
    m = _mask(body)
    stack: list = []                # ("block", Block) | ("case",) | ("if",) | ("loop",)
    blocks: List[Block] = []
    toks = list(_TOK.finditer(m))
    skip = set()
    for k, t in enumerate(toks):
        if k in skip:
            continue
        w = t.group(0).upper()
        if w == ";":
            continue
        if w == "END":
            nxt = toks[k + 1] if k + 1 < len(toks) else None
            if nxt is not None and nxt.group(0).upper() in ("IF", "LOOP", "CASE") \
                    and not m[t.end():nxt.start()].strip():
                kind = nxt.group(0).lower()
                skip.add(k + 1)
                while stack and stack[-1][0] != kind:
                    stack.pop()
                if stack:
                    stack.pop()
            elif stack:
                top = stack.pop()
                if top[0] == "block":
                    b = top[1]
                    semi = m.find(";", t.end())
                    b.end = (semi + 1) if semi >= 0 else len(m)
                    blocks.append(b)
            continue
        if w == "BEGIN":
            parent = next((s[1] for s in reversed(stack) if s[0] == "block"), None)
            stack.append(("block", Block(t.start(), parent=parent)))
        elif w == "CASE":
            stack.append(("case",))
        elif w == "IF" and _starts_statement(m, t.start()):
            stack.append(("if",))
        elif w == "LOOP":
            stack.append(("loop",))
        elif w == "EXCEPTION" and not re.search(r"(?i)\bRAISE\s*$", m[:t.start()]) \
                and stack and stack[-1][0] == "block":
            stack[-1][1].exception = t.start()
        elif w == "WHEN" and stack and stack[-1][0] == "block" and stack[-1][1].exception is not None:
            stack[-1][1].whens.append(t.start())
        elif w in ("COMMIT", "ROLLBACK") and _starts_statement(m, t.start()) and not re.match(
                r"\s+TO\b", m[t.end():], re.IGNORECASE):
            semi = m.find(";", t.end())
            inner = next((s[1] for s in reversed(stack) if s[0] == "block"), None)
            direct = bool(stack) and stack[-1][0] == "block"
            for s in reversed(stack):
                if s[0] != "block":
                    continue
                b = s[1]
                if b.exception is not None:
                    b.handler_txn = True
                elif b is inner and direct:
                    b.txn.append((t.start(), semi + 1, w))
                else:
                    b.nested_txn = True
    return blocks


def protected_txn(body: str) -> List[int]:
    """Positions of COMMIT / ROLLBACK that run inside a subtransaction: in
    the protected part or a handler of a block with an EXCEPTION section, or
    in a block nested in such a protected part. Given a whole CREATE
    statement, only its body is read (positions stay those of the text)."""
    bm = _BODY.search(body)
    if bm:
        return [bm.start(2) + p for p in protected_txn(bm.group(2))]
    m = _mask(body)
    spans = [(b.begin, b.end, b.exception) for b in scan(body) if b.exception is not None]
    out = []
    for t in re.finditer(r"\b(COMMIT|ROLLBACK)\b(?!\s+TO\b)", m, re.IGNORECASE):
        p = t.start()
        if not _starts_statement(m, p):
            continue
        if any(a <= p < e for a, e, _ in spans):
            out.append(p)
    return out


# ── the rewrite ──────────────────────────────────────────────────────────────

_ROUTINE = re.compile(r"(?is)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(FUNCTION|PROCEDURE)\s+([\w.\"]+)\s*\(")
_BODY = re.compile(r"(?s)\bAS\s+(\$\w*\$)(.*)\1")


def _sub_masked(pattern: str, repl: str, text: str) -> str:
    m = _mask(text)
    out, last = [], 0
    for t in re.finditer(pattern, m, re.IGNORECASE):
        out.append(text[last:t.start()])
        out.append(repl)
        last = t.end()
    out.append(text[last:])
    return "".join(out)


def _handler_body(text: str) -> str:
    """A handler moved out of its EXCEPTION section: the recorded error."""
    text = _sub_masked(r"\bSQLSTATE\b", "__tx_state", text)
    text = _sub_masked(r"\bSQLERRM\b", "__tx_msg", text)
    return _sub_masked(r"\bRAISE\s*;", "RAISE EXCEPTION USING ERRCODE = __tx_state, MESSAGE = __tx_msg;", text)


def _rewrite_block(body: str, b: Block) -> Optional[Tuple[str, bool]]:
    m = _mask(body)
    if b.nested_txn or re.search(r"(?i)\bGET\s+STACKED\s+DIAGNOSTICS\b", m[b.exception:b.end]):
        return None
    end_kw = m.rfind("END", b.exception, b.end)
    handlers_text = body[b.exception + len("EXCEPTION"):end_kw]
    # handlers: WHEN cond THEN stmts, at this block's level
    whens = [w - (b.exception + len("EXCEPTION")) for w in b.whens]
    hm = _mask(handlers_text)
    handlers = []
    for i, w in enumerate(whens):
        stop = whens[i + 1] if i + 1 < len(whens) else len(handlers_text)
        then = re.search(r"(?i)\bTHEN\b", hm[w:stop])
        if not then:
            return None
        cond = handlers_text[w + 4:w + then.start()].strip()
        handlers.append((cond, handlers_text[w + then.end():stop].strip()))
    if not handlers:
        return None
    catch = " ".join(
        f"WHEN {cond} THEN __tx_h := {i}; GET STACKED DIAGNOSTICS __tx_state = RETURNED_SQLSTATE, "
        f"__tx_msg = MESSAGE_TEXT;" for i, (cond, _) in enumerate(handlers, 1))
    protected = body[b.begin + len("BEGIN"):b.exception]
    base = b.begin + len("BEGIN")
    out, last = [], 0
    pieces = []
    for s, e, w in b.txn:
        pieces.append((protected[last:s - base], f"{w.upper()};"))
        last = e - base
    pieces.append((protected[last:], None))
    unguarded = False
    for code, txn in pieces:
        if not code.strip(" \t\r\n;"):
            pass
        elif re.search(r"(?i)\bCALL\b", _mask(code)):
            # A CALLed procedure ends transactions itself (the converter CALLs
            # only those), which PostgreSQL refuses under any handler: this
            # piece runs unprotected, and an error in it skips the handler.
            unguarded = True
            out.append(f"  IF __tx_h = 0 THEN\n    -- not protected: the procedures it CALLs commit"
                       f" (an error here skips the handler below){code}\n  END IF;")
        else:
            out.append(f"  IF __tx_h = 0 THEN\n    BEGIN{code}\n    EXCEPTION {catch}\n    END;\n  END IF;")
        if txn:
            out.append(f"  IF __tx_h = 0 THEN {txn} END IF;")
    dispatch = " ".join(f"{'IF' if i == 1 else 'ELSIF'} __tx_h = {i} THEN\n{_handler_body(h)}\n"
                        for i, (_, h) in enumerate(handlers, 1))
    new = ("BEGIN\n  -- Oracle commits inside this block; PostgreSQL cannot end a transaction inside a\n"
           "  -- block with handlers, so the handler runs after the block (schema/txn_blocks.py)\n"
           "  DECLARE __tx_h integer := 0; __tx_state text; __tx_msg text;\n  BEGIN\n"
           + "\n".join(out) + f"\n  {dispatch}END IF;\n  END;\nEND;")
    return body[:b.begin] + new + body[b.end:], unguarded


_ANY_ROUTINE = re.compile(r"(?im)^[ \t]*CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+[\w.\"]+\s*\(")


def commit_outside_handlers(sql: str, notes: Optional[List[str]] = None) -> str:
    """Rewrite every CREATE FUNCTION / PROCEDURE in ``sql`` (an autonomous
    object is several: its body, the wrapper, a helper). See the module
    docstring. Returns ``sql`` unchanged when nothing applies."""
    if not sql or not re.search(r"(?i)\b(?:COMMIT|ROLLBACK)\b", sql):
        return sql
    starts = [m.start() for m in _ANY_ROUTINE.finditer(sql)]   # (text may open with a comment)
    if not starts:
        return sql
    parts = [sql[:starts[0]]] + [sql[a:b] for a, b in zip(starts, starts[1:] + [len(sql)])]
    return parts[0] + "".join(_one_routine(p, notes) for p in parts[1:])


def _one_routine(sql: str, notes: Optional[List[str]]) -> str:
    r = _ROUTINE.match(sql or "")
    if not r or not re.search(r"(?i)\b(?:COMMIT|ROLLBACK)\b", sql):
        return sql
    bm = _BODY.search(sql)
    if not bm:
        return sql
    kind, name = r.group(1).upper(), r.group(2).strip('"').split(".")[-1].strip('"')
    body = bm.group(2)
    changed = unguarded = False
    if kind == "PROCEDURE":
        for _ in range(20):                         # innermost first, one at a time
            todo = [b for b in scan(body) if b.exception is not None and (b.txn or b.handler_txn)
                    and not b.nested_txn]
            done = False
            for b in todo:
                new = _rewrite_block(body, b)
                if new is not None:
                    (body, ung), done, changed = new, True, True
                    unguarded = unguarded or ung
                    break
            if not done:
                break
    elif name.lower().endswith("_atx"):
        outer = [b for b in scan(body) if b.parent is None and b.exception is not None]
        for b in outer:
            seg = body[b.exception:b.end]
            new = _sub_masked(r"\bROLLBACK\s*;", "NULL;  -- ROLLBACK: PostgreSQL has undone the block; "
                                                 "the autonomous session holds nothing else", seg)
            if new != seg:
                body = body[:b.exception] + new + body[b.end:]
                changed = True
    if not changed:
        return sql
    if notes is not None:
        notes.append("COMMIT/ROLLBACK moved out of the EXCEPTION-protected block (PostgreSQL cannot end a "
                     "transaction inside one); the handler runs after it with the same error")
        if unguarded:
            notes.append(f"{name}: statements that CALL committing procedures run outside the handler "
                         f"(PostgreSQL refuses a COMMIT under one); an error there is not handled here")
    return sql[:bm.start(2)] + body + sql[bm.end(2):]


# ── a cursor kept open across COMMIT ─────────────────────────────────────────
# Oracle fetches across commits; PostgreSQL closes a PL/pgSQL cursor at
# COMMIT, so "OPEN c; LOOP FETCH c ...; COMMIT; END LOOP;" fails on the
# second fetch (cursor "<unnamed portal>" does not exist). Such a cursor
# becomes a SQL cursor WITH HOLD, which keeps its rows (the snapshot taken at
# OPEN, as Oracle's read consistency does) across COMMIT; the routine's
# variables in its query are passed as parameters.

_CURSOR_DECL = re.compile(
    r"(?is)(?P<head>^|;|\bDECLARE\b)(?P<ws>\s*)(?P<name>[A-Za-z_][\w$]*)\s+(?:NO\s+)?(?:SCROLL\s+)?CURSOR\s*"
    r"(?:\((?P<params>[^()]*)\))?\s*(?:IS|FOR)\s+(?P<query>.*?);")


def _names_declared(sql: str, body: str) -> List[str]:
    head = sql[:sql.find(body)] if body in sql else ""
    names = re.findall(r"(?i)(?:\(|,)\s*(?:IN\s+|OUT\s+|INOUT\s+)?([A-Za-z_][\w$]*)\s+[A-Za-z]", head)
    decl_end = re.search(r"(?i)\bBEGIN\b", _mask(body))
    decl = body[:decl_end.start()] if decl_end else ""
    for st in _mask(decl).split(";"):                     # one declaration per statement
        st = re.sub(r"(?is)^\s*(?:#variable_conflict\s+\w+\s*)?(?:DECLARE\b)?", "", st)
        dm = re.match(r"\s*([A-Za-z_][\w$]*)\s+[A-Za-z]", st)
        if dm and not re.search(r"(?i)\bCURSOR\b", st):
            names.append(dm.group(1))
    return [n for n in names if n.upper() not in ("DECLARE", "BEGIN", "TYPE", "CURSOR")]


def hold_cursors_across_commit(sql: str, notes: Optional[List[str]] = None) -> str:
    starts = [m.start() for m in _ANY_ROUTINE.finditer(sql or "")]
    if not starts or not re.search(r"(?i)\bOPEN\b", sql) or not re.search(r"(?i)\b(?:COMMIT|ROLLBACK)\b", sql):
        return sql
    parts = [sql[:starts[0]]] + [sql[a:b] for a, b in zip(starts, starts[1:] + [len(sql)])]
    return parts[0] + "".join(_hold_one(p, notes) for p in parts[1:])


def _hold_one(sql: str, notes: Optional[List[str]]) -> str:
    r = _ROUTINE.match(sql)
    bm = _BODY.search(sql)
    if not r or not bm or r.group(1).upper() != "PROCEDURE":
        return sql
    rname = r.group(2).strip('"').split(".")[-1].strip('"').lower()
    body = bm.group(2)
    variables = _names_declared(sql, body)
    done: set = set()
    changed = False
    while True:
        m = _mask(body)
        d = next((d for d in _CURSOR_DECL.finditer(m) if d.group("name").lower() not in done), None)
        if d is None:
            break
        name = d.group("name")
        done.add(name.lower())
        opn = re.search(rf"(?i)\bOPEN\s+{re.escape(name)}\b\s*(\((?P<args>[^;]*)\))?\s*;", m)
        if not opn:
            continue
        cls = re.search(rf"(?i)\bCLOSE\s+{re.escape(name)}\s*;", m[opn.end():])
        span_end = opn.end() + cls.start() if cls else len(m)
        if not re.search(r"(?i)\b(?:COMMIT|ROLLBACK)\b", m[opn.end():span_end]):
            continue                                      # never open across a COMMIT
        query = body[d.start("query"):d.end("query")]
        qmask = m[d.start("query"):d.end("query")]
        params = [p.split()[0] for p in (d.group("params") or "").split(",") if p.strip()]
        args = ([a.strip() for a in body[opn.start("args"):opn.end("args")].split(",")]
                if opn.group("args") else [])
        if len(args) != len(params):
            continue
        names = variables + params
        if names and re.search(r"(?i)\b(?:%s)\s*\." % "|".join(map(re.escape, names)), qmask):
            continue                                      # a record variable in the query: left as is
        using, out, last, pos = [], [], 0, {}
        for t in re.finditer(r"(?<![.\w$])([A-Za-z_][\w$]*)(?![\w$])(?!\s*\()", qmask):
            ident = t.group(1)
            src = args[params.index(ident)] if ident in params else (ident if ident in variables else None)
            if src is None:
                continue
            if src not in pos:
                using.append(src)
                pos[src] = len(using)
            out.append(query[last:t.start()] + f"${pos[src]}")
            last = t.end()
        q = "".join(out) + query[last:]
        hold = f"__hold_{rname}_{name}".lower()[:63]
        opn_txt = (f"IF EXISTS (SELECT 1 FROM pg_cursors WHERE name = '{hold}') THEN EXECUTE 'CLOSE {hold}'; END IF;\n"
                   f"  EXECUTE $hq$DECLARE {hold} CURSOR WITH HOLD FOR {q}$hq$"
                   + (f" USING {', '.join(using)}" if using else "") + ";")
        edits = [(opn.start(), opn.end(), opn_txt)]
        for f in re.finditer(rf"(?i)\bFETCH\s+(?:NEXT\s+FROM\s+)?{re.escape(name)}\s+INTO\s+([^;]+);", m):
            edits.append((f.start(), f.end(),
                          f"EXECUTE 'FETCH NEXT FROM {hold}' INTO {body[f.start(1):f.end(1)].strip()}; "
                          f"GET DIAGNOSTICS __hold_n = ROW_COUNT; PERFORM 1 WHERE __hold_n > 0;"))
        for c in re.finditer(rf"(?i)\bCLOSE\s+{re.escape(name)}\s*;", m):
            edits.append((c.start(), c.end(), f"EXECUTE 'CLOSE {hold}';"))
        edits.append((d.start("name"), d.end(),
                      f"/* cursor {name}: a SQL cursor WITH HOLD, opened below (kept across COMMIT) */"))
        for a, b, txt in sorted(edits, reverse=True):
            body = body[:a] + txt + body[b:]
        changed = True
    if not changed:
        return sql
    mk = _mask(body)
    dm, bg = re.search(r"(?i)\bDECLARE\b", mk), re.search(r"(?i)\bBEGIN\b", mk)
    if dm and (not bg or dm.start() < bg.start()):
        body = body[:dm.end()] + "\n  __hold_n integer;" + body[dm.end():]
    else:
        body = body[:bg.start()] + "DECLARE __hold_n integer;\n" + body[bg.start():]
    if notes is not None:
        notes.append("a cursor fetched across COMMIT is a SQL cursor WITH HOLD (PostgreSQL closes a "
                     "PL/pgSQL cursor at COMMIT; Oracle keeps fetching)")
    return sql[:bm.start(2)] + body + sql[bm.end(2):]


def fix_transaction_control(sql: str, notes: Optional[List[str]] = None) -> str:
    """Both rewrites, for every converted routine (migration and ai-convert)."""
    return hold_cursors_across_commit(commit_outside_handlers(sql, notes), notes)
