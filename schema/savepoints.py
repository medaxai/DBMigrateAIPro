"""
SAVEPOINT / ROLLBACK TO in normal flow -> a PL/pgSQL sub-block  (catalog TXN-03).

PL/pgSQL has no SAVEPOINT statement, but a block with an EXCEPTION clause is
one: raising inside it undoes the block's database changes and execution
continues after the block. Variables keep their values — as after Oracle's
ROLLBACK TO, which undoes only database work. So::

    SAVEPOINT a;                       BEGIN
    <work>;                              <work>;
    IF bad THEN                          IF bad THEN
      ROLLBACK TO a;          ->           RAISE EXCEPTION USING ERRCODE = 'P0S01';
    END IF;                              END IF;
                                       EXCEPTION WHEN SQLSTATE 'P0S01' THEN NULL;
                                       END;

Converted only where that is exact: every ROLLBACK TO is the last thing that
runs in the region (the last statement at the savepoint's level, or the last
statement of a branch of the IF that ends the region), and the region holds
no COMMIT / ROLLBACK / other SAVEPOINT. Anything else is left with a warning.
(The exception-handler form — SAVEPOINT right after BEGIN, ROLLBACK TO in the
handler — is handled by the transpiler before this runs.)
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

ERRCODE = "P0S01"


def _mask(src: str) -> str:
    """``src`` with string literals and comments blanked (positions kept)."""
    out = list(src)
    i, n = 0, len(src)
    while i < n:
        if src.startswith("--", i):
            j = src.find("\n", i)
            j = n if j == -1 else j
            out[i:j] = " " * (j - i)
            i = j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            j = n if j == -1 else j + 2
            out[i:j] = " " * (j - i)
            i = j
        elif src[i] == "'":
            j = i + 1
            while j < n:
                if src[j] == "'" and src[j + 1:j + 2] == "'":
                    j += 2
                    continue
                if src[j] == "'":
                    break
                j += 1
            out[i + 1:j] = " " * (j - i - 1)
            i = j + 1
        else:
            i += 1
    return "".join(out)


_TOK = re.compile(r"(?i)\b(END\s+(?:IF|LOOP|CASE)\b|END\b|BEGIN\b|IF\b|LOOP\b|CASE\b|ELSIF\b|ELSE\b|"
                  r"EXCEPTION\b)|(;)")


def _region(mask: str, start: int, name: str):
    """Scan the statements after 'SAVEPOINT name;' (``start``) to the end of
    the enclosing block. Returns (region_end, rollbacks) where each rollback is
    (start, end, depth, start of its top-level statement), or None."""
    rb = re.compile(rf"(?i)\bROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?{re.escape(name)}\s*;")
    txn = re.compile(r"(?i)(COMMIT|ROLLBACK|SAVEPOINT)\b")
    depth, i, stmt_start = 0, start, start
    rollbacks: List[Tuple[int, int, int, int]] = []
    others: List[int] = []                     # COMMIT / ROLLBACK / SAVEPOINT positions
    tops: List[Tuple[int, int]] = []           # (start, end) of each top-level statement
    word_start = lambda k: k == 0 or not (mask[k - 1].isalnum() or mask[k - 1] in "_$#")
    while i < len(mask):
        if word_start(i):
            m_rb = rb.match(mask, i)
            if m_rb:
                rollbacks.append((i, m_rb.end(), depth, stmt_start))
                i = m_rb.end()
                if depth == 0:
                    tops.append((stmt_start, i))
                    stmt_start = i
                continue
            if txn.match(mask, i):
                others.append(i)
            t = _TOK.match(mask, i)
            if t and t.group(1):
                word = t.group(1).upper()
                if word.startswith("END"):
                    depth -= 1
                    if depth < 0:
                        break                        # end of the enclosing block
                elif word in ("BEGIN", "IF", "LOOP", "CASE"):
                    depth += 1
                elif word == "EXCEPTION" and depth == 0:
                    break                            # the enclosing block's handler
                i = t.end()
                continue
        if mask[i] == ";" and depth == 0:
            tops.append((stmt_start, i + 1))
            stmt_start = i + 1
        i += 1
    if not rollbacks:
        return None
    last_stmt = max(r[3] for r in rollbacks)
    region_end = next((e for s_, e in tops if s_ == last_stmt), None)
    if region_end is None or any(start <= o < region_end for o in others if
                                 not any(r[0] == o for r in rollbacks)):
        return None
    return region_end, rollbacks


def _terminal(mask: str, rollbacks, region_end: int) -> bool:
    """Every rollback is the last thing that runs in the region: it is in the
    region's last top-level statement, and is either that statement itself or
    the last statement of a branch of that statement when it is an IF."""
    last_stmt = max(r[3] for r in rollbacks)
    for s, e, depth, stmt in rollbacks:
        if stmt != last_stmt:
            return False
        if depth == 0:
            continue
        if depth != 1 or not re.match(r"(?is)\s*IF\b", mask[stmt:s]):
            return False
        if not re.match(r"(?is)\s*(ELSIF\b|ELSE\b|END\s+IF\b)", mask[e:region_end]):
            return False
    return True


_BLOCK_TOK = re.compile(r"(?i)\bEND\s+(?:IF|LOOP)\b|\bEND\s+CASE\b|\bBEGIN\b|\bCASE\b|\bEND\b|\bEXCEPTION\b(?!\s*;)(?!_)")


def wrap_handler_savepoints(src: str, warnings: List[str]) -> str:
    """``SAVEPOINT s;`` in the middle of a block whose exception handlers all
    start with ``ROLLBACK TO s`` (and nothing else rolls back to it):

        <before>                          <before>
        SAVEPOINT s;                      BEGIN
        <work>                     ->       <work>
      EXCEPTION                           EXCEPTION
        WHEN e THEN                         WHEN e THEN
          ROLLBACK TO s; <rest>               <rest>
      END;                                END;
                                        END;

    Entering a PL/pgSQL handler undoes its block's work — the work since the
    savepoint, as ROLLBACK TO does — and the handlers stay the block's last
    word, so a RAISE in them still leaves the routine."""
    for _ in range(10):
        mask = _mask(src)
        changed = False
        for sp in re.finditer(r"(?i)\bSAVEPOINT\s+([A-Za-z_][\w$#]*)\s*;", mask):
            if re.search(r"(?i)\bTO\s+$", mask[max(0, sp.start() - 12):sp.start()]):
                continue                               # ROLLBACK TO SAVEPOINT x
            name = sp.group(1)
            depth, exc, end = 0, None, None
            for t in _BLOCK_TOK.finditer(mask, sp.end()):
                w = " ".join(t.group(0).upper().split())
                if w in ("END IF", "END LOOP"):
                    continue
                if w in ("BEGIN", "CASE"):
                    depth += 1
                elif w.startswith("END"):
                    if depth == 0:
                        end = t.start()
                        break
                    depth -= 1
                elif w == "EXCEPTION" and depth == 0 and exc is None:
                    exc = t.start()
            if exc is None or end is None:
                continue
            rb = list(re.finditer(rf"(?i)\bROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?{re.escape(name)}\s*;", mask))
            if not rb or any(not (exc < r.start() < end) for r in rb):
                continue
            # the handlers' own WHEN ... THEN (depth 0 within the section)
            heads, d = [], 0
            for t in re.finditer(r"(?i)\bEND\s+(?:IF|LOOP|CASE)\b|\bBEGIN\b|\bCASE\b|\bEND\b|\bWHEN\b", mask[exc:end]):
                w = " ".join(t.group(0).upper().split())
                if w in ("END IF", "END LOOP"):
                    continue
                if w in ("BEGIN", "CASE"):
                    d += 1
                elif w.startswith("END"):
                    d -= 1
                elif d == 0:
                    heads.append(exc + t.start())
            bodies = []
            for k, h in enumerate(heads):
                then = re.search(r"(?i)\bTHEN\b", mask[h:end])
                stop = heads[k + 1] if k + 1 < len(heads) else end
                bodies.append(mask[h + then.end():stop] if then else "")
            if not heads or not all(re.match(rf"(?i)\s*ROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?{re.escape(name)}\s*;", b)
                                    for b in bodies):
                continue
            inner = src[sp.end():end]
            for r in reversed(rb):
                s0, e0 = r.start() - sp.end(), r.end() - sp.end()
                inner = inner[:s0] + inner[e0:]
            src = src[:sp.start()] + "BEGIN" + inner.rstrip() + "\n  END;\n  " + src[end:]
            warnings.append(f"SAVEPOINT {name} with ROLLBACK TO {name} in the exception handlers: the work "
                            f"after the savepoint and those handlers became a sub-block (entering its handler "
                            f"undoes that work, as ROLLBACK TO did)")
            changed = True
            break
        if not changed:
            return src
    return src


def convert_savepoints(src: str, warnings: List[str]) -> str:
    """Rewrite each convertible SAVEPOINT ... ROLLBACK TO region."""
    for _ in range(20):
        mask = _mask(src)
        found = False
        for sp in re.finditer(r"(?i)(?<!TO\s)\bSAVEPOINT\s+([A-Za-z_][\w$#]*)\s*;", mask):
            if re.search(r"(?i)\bROLLBACK\s+TO\s+$", mask[max(0, sp.start() - 20):sp.start()]):
                continue
            name = sp.group(1)
            reg = _region(mask, sp.end(), name)
            if reg is None or not _terminal(mask, reg[1], reg[0]):
                if re.search(rf"(?i)\bROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?{re.escape(name)}\b", mask[sp.end():]):
                    warnings.append(f"SAVEPOINT {name} / ROLLBACK TO {name} not converted: work runs after the "
                                    f"rollback inside the same region — restructure it as a BEGIN ... "
                                    f"EXCEPTION block by hand")
                continue
            end, rollbacks = reg
            out = src[:sp.start()] + "BEGIN"
            pos = sp.end()
            for s, e, _d, _st in rollbacks:
                out += src[pos:s] + (f"RAISE EXCEPTION USING ERRCODE = '{ERRCODE}', "
                                     f"MESSAGE = 'rollback to savepoint {name}';")
                pos = e
            out += src[pos:end] + f"\n  EXCEPTION WHEN SQLSTATE '{ERRCODE}' THEN NULL;  -- Oracle savepoint {name}\n  END;"
            src = out + src[end:]
            warnings.append(f"SAVEPOINT {name} / ROLLBACK TO {name} rewritten as a sub-block: raising inside it "
                            f"undoes its database changes, as ROLLBACK TO does")
            found = True
            break
        if not found:
            return src
    return src
