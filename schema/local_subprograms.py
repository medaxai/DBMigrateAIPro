"""
Local subprograms (a PROCEDURE / FUNCTION declared inside another routine's
declaration section) → routines of their own.

PL/pgSQL has no nested functions: ``PROCEDURE add_line (...) IS ... END
add_line;`` inside a routine's DECLARE was a syntax error. Each local becomes
a routine named ``<outer>__<local>``. What it shares with the outer routine
— the outer variables and parameters it reads or writes — becomes explicit:

* a variable it reads is passed in as a parameter of the same name;
* the one variable it assigns (``v := ...``, ``SELECT ... INTO v``, a
  DBMS_LOB call that writes ``v``) is passed in and returned — a local
  PROCEDURE becomes a FUNCTION returning it, and each call
  ``add_line(x);`` becomes ``l_out := outer__add_line(x, l_out);``.

A local that writes more than one outer variable, or a local FUNCTION that
writes one, is left in place (reported by the caller when PostgreSQL rejects
it): those need a hand-made record or OUT parameters.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from schema.savepoints import _mask

_HEAD = re.compile(r"(?is)^\s*(PROCEDURE|FUNCTION)\s+\"?([\w$#]+)\"?\s*")
_LOB_WRITERS = r"(?:WRITEAPPEND|APPEND|WRITE|ERASE|TRIM|COPY|CREATETEMPORARY|LOADFROMFILE|LOADBLOBFROMFILE|" \
               r"LOADCLOBFROMFILE|CONVERTTOBLOB|CONVERTTOCLOB)"


def _balanced(text: str, open_idx: int) -> int:
    depth = 0
    for i in range(open_idx, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _split_top(text: str) -> List[str]:
    out, buf, depth = [], [], 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            out.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    if "".join(buf).strip():
        out.append("".join(buf))
    return out


def _header(src: str):
    """(kind, name, params text, return type, index just past IS/AS)."""
    m = _HEAD.match(src)
    if not m:
        return None
    pos, params = m.end(), ""
    if src[pos:pos + 1] == "(":
        close = _balanced(src, pos)
        if close < 0:
            return None
        params, pos = src[pos + 1:close], close + 1
    # "\s*\b": with no parameters (PROCEDURE p IS) _HEAD has already taken
    # the blank before IS, and requiring another one meant a parameterless
    # routine never had its local subprograms hoisted.
    rest = re.match(r"(?is)\s*(?:RETURN\s+(?P<ret>[\w$#.%]+(?:\s*\([^()]*\))?))?(?P<mods>(?:\s+[A-Z_]+)*?)"
                    r"\s*\b(?:IS|AS)\b", src[pos:])
    if not rest:
        return None
    return m.group(1).upper(), m.group(2), params, rest.group("ret") or "", pos + rest.end()


def _decl_section(src: str, after_is: int) -> Tuple[int, int]:
    """(start, end) of a routine's declaration section: after IS/AS up to the
    routine's own BEGIN (the first BEGIN at depth 0, skipping locals)."""
    from schema.package_converter import PackageConverter
    mask = _mask(src)
    locals_ = PackageConverter._members(src[after_is:])
    skip_to = after_is
    pos = after_is
    for _name, text in locals_:
        i = src.find(text, pos)
        if i >= 0:
            pos = skip_to = i + len(text)
    b = re.search(r"(?i)\bBEGIN\b", mask[skip_to:])
    return after_is, (skip_to + b.start()) if b else len(src)


def _declared(decls: str) -> Dict[str, str]:
    """{name: Oracle type} of the plain variable declarations in ``decls``."""
    out: Dict[str, str] = {}
    for stmt in re.split(r";", re.sub(r"--[^\n]*", "", decls)):
        s = " ".join(stmt.split())
        m = re.match(r"(?i)^([A-Za-z_][\w$#]*)\s+(?!CONSTANT\b|EXCEPTION\b|CURSOR\b|IS\b|AS\b)"
                     r"([\w$#.%]+(?:\s*\([^()]*\))?)", s)
        if m and m.group(1).upper() not in ("TYPE", "SUBTYPE", "PRAGMA", "CURSOR", "PROCEDURE", "FUNCTION"):
            out[m.group(1)] = m.group(2)
    return out


def _params(params: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for p in _split_top(params):
        m = re.match(r"(?is)\s*([A-Za-z_][\w$#]*)\s+(?:IN\s+OUT\s+|IN\s+|OUT\s+)?(?:NOCOPY\s+)?"
                     r"([\w$#.%]+(?:\s*\([^()]*\))?)", p)
        if m:
            out[m.group(1)] = m.group(2)
    return out


def hoist(routine: str, outer: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Return (routine without its local subprograms, [(name, source)] of the
    new routines). Unchanged (and []) when there is nothing to hoist or a
    local cannot be hoisted exactly."""
    from schema.package_converter import PackageConverter
    hdr = _header(routine)
    if not hdr:
        return routine, []
    _kind, _name, oparams, _ret, after_is = hdr
    d0, d1 = _decl_section(routine, after_is)
    decl = routine[d0:d1]
    locals_ = PackageConverter._members(decl)
    if not locals_:
        return routine, []
    outer_vars = {**_params(oparams), **_declared(_strip_locals(decl, locals_))}
    new_routines: List[Tuple[str, str]] = []
    calls: List[Tuple[str, str, List[str], Optional[str]]] = []   # (local, new, extra args, written)
    for lname, ltext in locals_:
        lh = _header(ltext)
        if not lh:
            return routine, []
        lkind, _, lparams, lret, l_after = lh
        own = {**_params(lparams), **_declared(ltext[l_after:])}
        body_mask = _mask(ltext[l_after:])
        used = [v for v in outer_vars
                if v.lower() not in {o.lower() for o in own}
                and re.search(rf"(?i)(?<![\w$#.]){re.escape(v)}\b", body_mask)]
        written = [v for v in used if re.search(
            rf"(?i)(?<![\w$#.]){re.escape(v)}\s*(?:\([^()]*\))?\s*:=|\bINTO\s+(?:[\w$#.]+\s*,\s*)*{re.escape(v)}\b"
            rf"|DBMS_LOB\s*\.\s*{_LOB_WRITERS}\s*\(\s*{re.escape(v)}\b", body_mask)]
        if len(written) > 1 or (written and lkind == "FUNCTION"):
            return routine, []
        new = f"{outer}__{lname}".lower()
        extra = [v for v in used]
        plist = [p.strip() for p in _split_top(lparams) if p.strip()] + \
            [f"{v} {outer_vars[v]}" for v in extra]
        body = ltext[l_after:]
        if written:
            w = written[0]
            body = re.sub(r"(?i)\bRETURN\s*;", f"RETURN {w};", body)
            endm = list(re.finditer(rf"(?i)\bEND\s+{re.escape(lname)}\s*;\s*$|\bEND\s*;\s*$", body))
            if not endm:
                return routine, []
            body = body[:endm[-1].start()] + f"RETURN {w};\n  END {new};"
            src = f"FUNCTION {new} ({', '.join(plist)}) RETURN {outer_vars[w]} IS{body}"
        else:
            body = re.sub(rf"(?i)\bEND\s+{re.escape(lname)}\s*;\s*$", f"END {new};", body)
            ret = f" RETURN {lret}" if lkind == "FUNCTION" else ""
            src = f"{lkind} {new}{' (' + ', '.join(plist) + ')' if plist else ''}{ret} IS{body}"
        new_routines.append((new, src))
        calls.append((lname, new, extra, written[0] if written else None))
    # the outer routine: locals removed, calls rewritten
    out = routine[:d0] + _strip_locals(decl, locals_) + routine[d1:]
    for lname, new, extra, w in calls:
        out = _rewrite_calls(out, lname, new, extra, w)
    for i, (n, s) in enumerate(new_routines):      # locals calling each other
        for lname, new, extra, w in calls:
            if new != n:
                s = _rewrite_calls(s, lname, new, extra, w)
        new_routines[i] = (n, s)
    return out, new_routines


def _strip_locals(decl: str, locals_) -> str:
    for _n, text in locals_:
        decl = decl.replace(text, "", 1)
    return decl


def _rewrite_calls(src: str, lname: str, new: str, extra: List[str], written: Optional[str]) -> str:
    mask = _mask(src)
    out, pos = [], 0
    for m in re.finditer(rf"(?i)(?<![\w$#.]){re.escape(lname)}\b(?!\s*:=)", mask):
        after = m.end()
        args = ""
        if mask[after:].lstrip().startswith("("):
            op = after + (len(mask[after:]) - len(mask[after:].lstrip()))
            close = _balanced(mask, op)
            if close < 0:
                continue
            args, after = src[op + 1:close], close + 1
        allargs = ", ".join(a for a in [args.strip()] + extra if a)
        call = f"{new}({allargs})"
        if written:
            semi = re.match(r"\s*;", mask[after:])
            if not semi:
                continue
            call = f"{written} := {call}"
        out += [src[pos:m.start()], call]
        pos = after
    return "".join(out) + src[pos:]
