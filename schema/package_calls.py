"""
Rewrite calls into an Oracle package for its flattened PostgreSQL form.

PackageConverter turns ``PKG.ROUTINE`` into ``<schema>.<pkg>__<routine>``
(private routines get a leading underscore and are not callable from
outside, so they never appear here). Every *other* object that calls the
package — a trigger, a standalone procedure, another package — still says
``PKG_ACCOUNT_ENGINE.audit_now(...)``, which PostgreSQL rejects with
``syntax error at or near "PKG_ACCOUNT_ENGINE"``.

A call used as a statement needs a verb in PL/pgSQL — ``CALL`` for a
procedure, ``PERFORM`` for a function whose result is discarded; inside an
expression only the name changes. Which a routine is comes from the package
spec.
"""

from __future__ import annotations

import re
from typing import Dict

_PROC = re.compile(r"\bPROCEDURE\s+(\w+)", re.IGNORECASE)
_FUNC = re.compile(r"\bFUNCTION\s+(\w+)", re.IGNORECASE)


def strip_comments(src: str) -> str:
    """Remove ``--`` and ``/* */`` comments, leaving string literals intact.
    A regex over ``--[^\\n]*`` also ate the inside of a banner like
    ``/*---- name ----*/`` (leaving an unterminated ``/*``) and any ``--``
    inside a literal."""
    out, i, n = [], 0, len(src or "")
    while i < n:
        c = src[i]
        if c == "'":
            j = i + 1
            while j < n:
                if src[j] == "'":
                    if j + 1 < n and src[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append(src[i:j + 1])
            i = j + 1
        elif src.startswith("--", i):
            j = src.find("\n", i)
            i = n if j == -1 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            out.append(" ")
            i = n if j == -1 else j + 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def package_routines(spec_source: str, body_source: str = "") -> Dict[str, str]:
    """``{ROUTINE: kind}`` for a package's public routines: "FUNCTION",
    "PROCEDURE" (it commits, so it is converted to a PROCEDURE and CALLed) or
    "VOID" (a procedure converted to a function returning void — PERFORMed;
    CALL on a function fails with "is not a procedure")."""
    spec = strip_comments(spec_source or "")
    body = strip_comments(body_source or "")
    out = {}
    for m in _PROC.finditer(spec):
        name = m.group(1).upper()
        out[name] = "PROCEDURE" if _commits(body, name) else "VOID"
    out.update({m.group(1).upper(): "FUNCTION" for m in _FUNC.finditer(spec)})
    return out


def _commits(body: str, name: str) -> bool:
    """Does procedure ``name``'s body in a package body COMMIT/ROLLBACK?"""
    m = re.search(rf"(?is)\bPROCEDURE\s+{re.escape(name)}\b(.*?)\bEND\s+{re.escape(name)}\s*;", body)
    if not m:
        return False
    from schema.transpiler import PLSQLTranspiler
    return PLSQLTranspiler.has_txn_control(m.group(1))


def rewrite_package_calls(text: str, packages: Dict[str, Dict[str, str]],
                          target_schema: str) -> str:
    """Rewrite ``PKG.ROUTINE`` references in *text* for every package in
    *packages* (``{PKG: {ROUTINE: kind}}``). Unknown routines are left alone
    — guessing a name would turn a clear error into a wrong call."""
    for pkg, routines in packages.items():
        prefix = pkg.lower()

        def target(name: str) -> str:
            return f"{target_schema}.{prefix}__{name.lower()}"

        # Statement position: a line that starts with the call, after the end
        # of the previous statement (not a continuation line of an
        # expression, such as the next VALUES item).
        def stmt(m: re.Match) -> str:
            name = m.group(2)
            kind = routines.get(name.upper())
            if kind is None:
                return m.group(0)
            before = re.sub(r"--[^\n]*", "", text[:m.start()]).rstrip()
            if before and not re.search(r"(?i)(?:;|\bBEGIN|\bTHEN|\bELSE|\bLOOP|\bEXCEPTION|\bDECLARE"
                                        r"|\bIS|\bAS|\$\$|>>)$", before):
                return m.group(0)
            verb = "CALL" if kind == "PROCEDURE" else "PERFORM"
            if m.group(3):                       # "pkg.proc(" — arguments follow
                return f"{m.group(1)}{verb} {target(name)}("
            return f"{m.group(1)}{verb} {target(name)}();"   # "pkg.proc;" (was "(();")

        text = re.sub(
            rf"(?im)^([ \t]*){re.escape(pkg)}\.(\w+)\s*(?:(\()|;)",
            stmt, text)

        # Anywhere else (an expression): only the name changes.
        def expr(m: re.Match) -> str:
            name = m.group(1)
            if name.upper() not in routines:
                return m.group(0)
            return target(name) + m.group(2)

        text = re.sub(rf"(?i)(?<![\w.]){re.escape(pkg)}\.(\w+)(\s*\()", expr, text)
    return text
