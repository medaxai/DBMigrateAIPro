"""Repair training examples from deliberately broken code.

Today's converter compiles almost every routine we own, so there are too
few real failures to teach repair. Instead, take a converted routine that
PostgreSQL accepts and put back one mistake an Oracle → PostgreSQL
converter actually makes — Oracle syntax left behind. The example is the
repair agent's exact prompt for the broken copy, answered with the original
routine in the agent's JSON answer format.

An example is kept only when the sandbox proves both halves: the original
compiles, and the broken copy fails. The PostgreSQL error in the prompt is
the one PostgreSQL actually raised, never a made-up one. PL/pgSQL checks
syntax and declarations at CREATE time but not table or function names, so
every mistake here is one that CREATE rejects.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Callable, Iterable, List, Optional

Sandbox = Callable[[str], Optional[str]]


@dataclass(frozen=True)
class Mutation:
    name: str
    explanation: str                       # the answer's explanation of the fix
    apply: Callable[[str], Optional[str]]  # converted SQL -> broken SQL, or None


def _body_sub(pattern: str, repl, flags=re.IGNORECASE):
    """Replace the first match inside the $$ body only (not the header)."""
    rx = re.compile(pattern, flags)

    def apply(sql: str) -> Optional[str]:
        m = re.search(r"\$(\w*)\$(.*)\$\1\$", sql, re.DOTALL)
        if not m:
            return None
        body = m.group(2)
        new = rx.sub(repl, body, count=1)
        return None if new == body else sql[:m.start(2)] + new + sql[m.end(2):]
    return apply


def _header_sub(pattern: str, repl, flags=re.IGNORECASE):
    """Replace the first match before the $$ body (the signature)."""
    rx = re.compile(pattern, flags)

    def apply(sql: str) -> Optional[str]:
        m = re.search(r"\$\w*\$", sql)
        if not m:
            return None
        head = sql[:m.start()]
        new = rx.sub(repl, head, count=1)
        return None if new == head else new + sql[m.start():]
    return apply


def _drop_last_end_if(sql: str) -> Optional[str]:
    hits = list(re.finditer(r"\bEND\s+IF\s*;", sql, re.IGNORECASE))
    if not hits:
        return None
    h = hits[-1]
    return sql[:h.start()] + sql[h.end():]


def _end_name(sql: str) -> Optional[str]:
    """The body's final END; → END <routine name>;"""
    head = re.match(r"(?is)\s*CREATE\s+OR\s+REPLACE\s+(?:FUNCTION|PROCEDURE)\s+([\w.\"]+)", sql)
    m = re.search(r"\$(\w*)\$(.*)\$\1\$", sql, re.DOTALL)
    if not head or not m:
        return None
    ends = list(re.finditer(r"\bEND\s*;(?=\s*$)", m.group(2), re.IGNORECASE))  # keep the trailing newline
    if not ends:
        return None
    name = head.group(1).replace('"', "").split(".")[-1]
    e = ends[-1]
    return sql[:m.start(2) + e.start()] + f"END {name};" + m.group(2)[e.end():] + sql[m.end(2):]


MUTATIONS: List[Mutation] = [
    Mutation("bare_call",
             "PL/pgSQL cannot call a function as a bare statement the way Oracle calls a "
             "procedure; a call whose result is discarded needs PERFORM.",
             # not the search_path line the tool itself adds
             _body_sub(r"\bPERFORM\s+(?!set_config\b)(?=[\w.\"]+\s*\()", "")),
    Mutation("raise_application_error",
             "RAISE_APPLICATION_ERROR is Oracle-only; PL/pgSQL raises a user error with "
             "RAISE EXCEPTION and the message.",
             _body_sub(r"\bRAISE\s+EXCEPTION\s+('(?:[^']|'')*')\s*;",
                       r"RAISE_APPLICATION_ERROR(-20001, \1);")),
    Mutation("sql_notfound",
             "Oracle's SQL%NOTFOUND cursor attribute does not exist in PL/pgSQL; the "
             "equivalent is NOT FOUND.",
             _body_sub(r"\bNOT\s+FOUND\b", "SQL%NOTFOUND")),
    Mutation("else_if",
             "ELSE IF opens a nested IF that is never closed; PL/pgSQL spells the branch "
             "ELSIF, as Oracle does.",
             _body_sub(r"\bELSIF\b", "ELSE IF")),
    Mutation("missing_end_if",
             "An IF block is not closed; every IF needs its END IF.",
             _drop_last_end_if),
    Mutation("returns_return",
             "A PostgreSQL function declares its result type with RETURNS, not Oracle's "
             "RETURN.",
             _header_sub(r"\)\s*RETURNS\b", ") RETURN")),
    Mutation("varchar2",
             "VARCHAR2 is an Oracle type; PostgreSQL uses VARCHAR (or TEXT).",
             _body_sub(r"\bVARCHAR\s*\(", "VARCHAR2(")),
    Mutation("number_type",
             "NUMBER is an Oracle type; PostgreSQL uses NUMERIC.",
             _body_sub(r"(?<=\s)NUMERIC\b(?!\s*\[)", "NUMBER")),
    # (EXECUTE IMMEDIATE is not here: PL/pgSQL accepts it at CREATE time and
    # only fails when the statement runs, so CREATE cannot prove the break.)
    Mutation("return_query",
             "A set-returning PL/pgSQL function returns rows with RETURN QUERY; a bare RETURN "
             "with a query is the Oracle (pipelined/collection) form.",
             _body_sub(r"\bRETURN\s+QUERY\s+(?!EXECUTE\b)", "RETURN ")),
    Mutation("end_name",
             "Oracle closes a routine with END <name>; in PL/pgSQL an END label must match a "
             "block label, so the routine body ends with a plain END.",
             lambda sql: _end_name(sql)),
    Mutation("is_header",
             "Oracle introduces the body with IS; PostgreSQL's CREATE FUNCTION/PROCEDURE "
             "needs AS before the dollar-quoted body.",
             _header_sub(r"\bAS(\s*)$", r"IS\1")),        # the header ends just before $$
    Mutation("outer_join_plus",
             "The Oracle (+) outer-join marker is not valid in PostgreSQL; this query is an "
             "inner join in the Oracle source, so the marker goes.",
             _body_sub(r"(\bWHERE\b[^;]*?\b\w+\.\w+\s*=\s*\w+\.\w+)(?!\s*\()", r"\1(+)")),
]

_ROUTINE = re.compile(r"(?is)^\s*CREATE\s+OR\s+REPLACE\s+(?:FUNCTION|PROCEDURE)\b")


#: Mistakes that fit nearly every routine; used only when an object has too
#: few others, so they cannot crowd out the rest of the set.
_COMMON = frozenset({"returns_return", "is_header", "end_name"})


def _pick(group: str, applicable: List[Mutation], per_object: int) -> List[Mutation]:
    """A stable choice of mutations per object (a rebuild is reproducible),
    preferring the rarer mistakes."""
    return sorted(applicable, key=lambda m: (m.name in _COMMON, hashlib.sha1(
        f"{group}|{m.name}".encode()).hexdigest()))[:per_object]


def repair_examples(pairs: Iterable[dict], sandbox: Sandbox, *, per_object: int = 2,
                    max_chars: int = 6500, stats: Optional[dict] = None):
    """Examples (data_v2.Example) for the repair agent from deliberately broken
    copies of routines that compile. ``pairs`` need oracle/postgres/name/
    schema; only a single CREATE OR REPLACE FUNCTION/PROCEDURE qualifies,
    because that is all a repair may output."""
    from ai.repair_agent import SYSTEM_PROMPT, build_prompt, validate_sql
    from .data_v2 import Example
    st = stats if stats is not None else {}
    for k in ("objects", "original_failed", "kept", "compiled_anyway", "too_long"):
        st.setdefault(k, 0)
    st.setdefault("by_mutation", {})
    out = []
    for p in pairs:
        good = p["postgres"].strip()
        if not _ROUTINE.match(good) or validate_sql(good, p["name"]):
            continue
        group = f"obj:{p['schema']}.{p['name']}"
        applicable = [m for m in MUTATIONS if m.apply(good)]
        if not applicable:
            continue
        st["objects"] += 1
        picks = _pick(group, applicable, per_object)
        # The example holds the routine twice (broken copy and answer) plus its
        # Oracle source: skip the sandbox when it cannot fit anyway.
        if len(SYSTEM_PROMPT) + len(p["oracle"]) + 2 * len(good) > max_chars:
            st["too_long"] += len(picks)
            continue
        # Always re-checked here, even with a bench verdict: the broken copy's
        # error only proves something if the original compiles in this sandbox.
        if sandbox(good) is not None:
            st["original_failed"] += 1
            continue
        for m in picks:
            broken = m.apply(good)
            err = sandbox(broken)
            if err is None:
                st["compiled_anyway"] += 1
                continue
            prompt = build_prompt(p["name"], p["oracle"], broken, err, [])
            answer = json.dumps({"sql": good, "explanation": m.explanation, "evidence": []},
                                ensure_ascii=False)
            if len(SYSTEM_PROMPT) + len(prompt) + len(answer) > max_chars:
                st["too_long"] += 1
                continue
            out.append(Example([{"role": "system", "content": SYSTEM_PROMPT},
                                {"role": "user", "content": prompt},
                                {"role": "assistant", "content": answer}],
                               "synthetic_repair", group, {"mutation": m.name}))
            st["kept"] += 1
            st["by_mutation"][m.name] = st["by_mutation"].get(m.name, 0) + 1
    return out
