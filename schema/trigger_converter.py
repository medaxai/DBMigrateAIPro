"""
Oracle trigger -> PostgreSQL converter.

Oracle exposes a trigger's source (via ALL_SOURCE) as a single blob that starts
with ``TRIGGER name`` (no CREATE) and embeds the *whole* trigger — timing,
events, table, optional WHEN clause, and a PL/SQL block. PostgreSQL needs that
split into two objects: a ``FUNCTION ... RETURNS TRIGGER`` holding the body, and
a ``CREATE TRIGGER`` that binds it to the table.

Feeding the raw Oracle text straight to PostgreSQL fails immediately with
``syntax error at or near "TRIGGER"``. This module parses the Oracle source and
emits valid, version-portable PostgreSQL DDL:

    CREATE OR REPLACE FUNCTION "<schema>"."<fn>"() RETURNS TRIGGER ... ;
    DROP TRIGGER IF EXISTS "<name>" ON "<schema>"."<table>";
    CREATE TRIGGER "<name>" <timing> <events> ON "<schema>"."<table>"
        FOR EACH ROW [WHEN (...)] EXECUTE FUNCTION "<schema>"."<fn>"();

Body translation is best-effort and covers the common Oracle idioms (``:NEW``/
``:OLD``, ``INSERTING``/``UPDATING``/``DELETING``, ``RAISE_APPLICATION_ERROR``,
``seq.NEXTVAL``, ``SYSDATE``, ``NVL``). A row-level trigger function must return a
row, so ``RETURN COALESCE(NEW, OLD)`` is appended — correct for INSERT/UPDATE
(NEW) and DELETE (OLD), and ignored by AFTER triggers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional

from schema.ora_date import sysdate


@dataclass
class ParsedTrigger:
    name: str
    timing: str            # BEFORE | AFTER | INSTEAD OF
    events: str            # e.g. "INSERT OR UPDATE OR DELETE" or "UPDATE OF col"
    table: str             # source table the trigger fires on
    when_clause: str       # contents of WHEN (...), already NEW/OLD-normalised; "" if none
    body: str              # the PL/SQL block (DECLARE.../BEGIN...END)
    row_level: bool = True                 # FOR EACH ROW (else a statement trigger)
    referencing: Optional[dict] = None     # {"n": "NEW", "o": "OLD"} from REFERENCING


# ── balanced-paren / comma helpers (string-literal aware) ────────────────────

def _match_paren(s: str, open_idx: int) -> int:
    """Index of the ')' matching the '(' at open_idx, respecting '...' literals."""
    depth = 0
    in_str = False
    i = open_idx
    while i < len(s):
        ch = s[i]
        if in_str:
            if ch == "'":
                if i + 1 < len(s) and s[i + 1] == "'":
                    i += 2
                    continue
                in_str = False
        elif ch == "'":
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _top_level_comma(s: str) -> int:
    """Index of the first comma not nested in parens or a string literal."""
    depth = 0
    in_str = False
    for i, ch in enumerate(s):
        if in_str:
            if ch == "'":
                in_str = False
        elif ch == "'":
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            return i
    return -1


# ── body translation ─────────────────────────────────────────────────────────

def _convert_raise_application_error(body: str) -> str:
    """RAISE_APPLICATION_ERROR(-20001, msg) -> RAISE EXCEPTION '%', msg.

    Uses balanced-paren scanning so messages that themselves contain parentheses
    (inside string literals, e.g. ``'order(s)'``) are handled correctly.
    """
    pat = re.compile(r"RAISE_APPLICATION_ERROR\s*\(", re.IGNORECASE)
    out: List[str] = []
    i = 0
    while True:
        m = pat.search(body, i)
        if not m:
            out.append(body[i:])
            break
        out.append(body[i:m.start()])
        open_idx = m.end() - 1
        close = _match_paren(body, open_idx)
        if close == -1:
            out.append(body[m.start():])
            break
        args = body[open_idx + 1:close]
        comma = _top_level_comma(args)
        msg = args[comma + 1:].strip() if comma != -1 else "'application error'"
        out.append(f"RAISE EXCEPTION '%', {msg}")
        i = close + 1
    return "".join(out)


def translate_trigger_body(body: str) -> str:
    """Best-effort Oracle PL/SQL -> PL/pgSQL for a trigger body."""
    b = row_event_refs(body)
    return _translate_rest(b)


def row_event_refs(body: str) -> str:
    """:NEW/:OLD row references and the INSERTING / UPDATING / DELETING
    predicates -> PostgreSQL's NEW/OLD and TG_OP (also used for compound
    triggers, whose sections are otherwise converted as routines)."""
    from schema.savepoints import _mask
    b = body
    # Row references
    b = re.sub(r":\s*NEW\.", "NEW.", b, flags=re.IGNORECASE)
    b = re.sub(r":\s*OLD\.", "OLD.", b, flags=re.IGNORECASE)
    # NEW."COL" — Oracle's quoted upper-case name; columns are created lower-case
    b = re.sub(r'\b(NEW|OLD)\."([A-Z0-9_$#]+)"', lambda m: f"{m.group(1).upper()}.{m.group(2).lower()}",
               b, flags=re.IGNORECASE)

    # Event predicates -> TG_OP (outside string literals: 'before deleting it')
    def sub(pattern, repl, text):
        mask = _mask(text)
        out, pos = [], 0
        for m in re.finditer(pattern, text, re.IGNORECASE):
            if mask[m.start()] != text[m.start()]:       # inside a string literal / comment
                continue
            out += [text[pos:m.start()], repl(m) if callable(repl) else repl]
            pos = m.end()
        return "".join(out) + text[pos:]
    b = sub(r"\bINSERTING\b", "TG_OP = 'INSERT'", b)
    b = sub(r"\bUPDATING\s*\(\s*'([A-Za-z_][\w$#]*)'\s*\)",
            lambda m: (f"(TG_OP = 'UPDATE' AND NEW.{b[m.start(1):m.end(1)].lower()} "
                       f"IS DISTINCT FROM OLD.{b[m.start(1):m.end(1)].lower()})"), b)
    b = sub(r"\bUPDATING\b", "TG_OP = 'UPDATE'", b)
    b = sub(r"\bDELETING\b", "TG_OP = 'DELETE'", b)
    return b


def _translate_rest(b: str) -> str:
    # Sequences (an owner prefix is dropped: the sequence lives in the target schema)
    b = re.sub(r'\b(?:[A-Za-z_][\w$]*\.)?([A-Za-z_][\w$]*)\.NEXTVAL\b', r"nextval('\1')", b, flags=re.IGNORECASE)
    b = re.sub(r'\b(?:[A-Za-z_][\w$]*\.)?([A-Za-z_][\w$]*)\.CURRVAL\b', r"currval('\1')", b, flags=re.IGNORECASE)
    # DUAL does not exist in PostgreSQL: 177 of SCOTT's 178 converted triggers
    # kept "... FROM dual" and failed on their first INSERT. The usual
    # "SELECT expr INTO NEW.col FROM DUAL" becomes an assignment; any other
    # FROM DUAL is dropped (a SELECT without FROM is valid PostgreSQL).
    b = re.sub(r"\bSELECT\s+([^;]+?)\s+INTO\s+((?:NEW|OLD)\.[A-Za-z_][\w$]*)\s+FROM\s+DUAL\s*;",
               r"\2 := \1;", b, flags=re.IGNORECASE)
    b = re.sub(r"\s+FROM\s+DUAL\b", "", b, flags=re.IGNORECASE)
    # Common functions / types
    b = sysdate(b)                        # whole seconds, as Oracle (schema/ora_date.py)
    b = re.sub(r"\bSYSTIMESTAMP\b", "CURRENT_TIMESTAMP", b, flags=re.IGNORECASE)
    b = re.sub(r"\bNVL\s*\(", "COALESCE(", b, flags=re.IGNORECASE)
    # NULL-propagating, as in Oracle (compatibility pack; see transpiler)
    b = re.sub(r"\bGREATEST\s*\(", "ora_greatest(", b, flags=re.IGNORECASE)
    b = re.sub(r"\bLEAST\s*\(", "ora_least(", b, flags=re.IGNORECASE)
    b = re.sub(r"\bDBMS_OUTPUT\.PUT_LINE\s*\(([^;]+?)\)\s*;",
               r"RAISE NOTICE '%', \1;", b, flags=re.IGNORECASE)
    # Declaration types (trigger DECLARE sections)
    b = re.sub(r"\bNUMBER\b", "NUMERIC", b, flags=re.IGNORECASE)
    b = re.sub(r"\bVARCHAR2\b", "VARCHAR", b, flags=re.IGNORECASE)
    # RAISE_APPLICATION_ERROR (balanced)
    b = _convert_raise_application_error(b)
    # Oracle-supplied packages, as in routines: DBMS_ALERT.SIGNAL (alerts are
    # mostly signalled from triggers), DBMS_PIPE, DBMS_AQ, DBMS_LOCK, ...
    from schema.dbms_map import convert_dbms_calls
    from schema.transpiler import convert_dbms_aq_alert, convert_dbms_pipe
    b = convert_dbms_pipe(b)
    b = convert_dbms_aq_alert(b, [])
    b, _ = convert_dbms_calls(b, [])
    # A bare call to one of these packages is a statement: PL/pgSQL needs PERFORM.
    b = re.sub(r"(?im)(^|;|\bBEGIN\b|\bTHEN\b|\bELSE\b|\bLOOP\b)(\s*)(?!PERFORM\b)"
               r"(dbms_(?:pipe|alert|aqadm|aq)\s*\.\s*\w+\s*\()", r"\1\2PERFORM \3", b)
    return b


def _split_block(body: str) -> tuple[str, str]:
    """Split a PL/SQL block into (declarations, statements).

    Handles both ``DECLARE ... BEGIN ... END`` and bare ``BEGIN ... END``.
    """
    begin = re.search(r"\bBEGIN\b", body, re.IGNORECASE)
    if not begin:
        return "", body.strip().rstrip(";").strip()
    decl_m = re.search(r"\bDECLARE\b", body[:begin.start()], re.IGNORECASE)
    decls = body[decl_m.end():begin.start()].strip() if decl_m else ""
    # statements = between BEGIN and the final END
    ends = list(re.finditer(r"\bEND\b", body, re.IGNORECASE))
    end_pos = ends[-1].start() if ends else len(body)
    stmts = body[begin.end():end_pos].strip()
    return decls, stmts


# ── header parsing ───────────────────────────────────────────────────────────

def parse_oracle_trigger(src_text: str) -> Optional[ParsedTrigger]:
    """Parse an Oracle ALL_SOURCE trigger blob into its parts, or None."""
    src = src_text.strip()
    # Tolerate an accidental leading CREATE [OR REPLACE]
    src = re.sub(r"^\s*CREATE\s+(OR\s+REPLACE\s+)?", "", src, flags=re.IGNORECASE)

    # TRIGGER "OWNER"."NAME" — the owner is optional and is not the name.
    name_m = re.match(r'\s*TRIGGER\s+(?:"?[A-Za-z_][\w$#]*"?\s*\.\s*)?"?([A-Za-z_][\w$#]*)"?',
                      src, re.IGNORECASE)
    if not name_m:
        return None
    name = name_m.group(1)

    # Body starts at the earliest DECLARE or BEGIN.
    body_m = re.search(r"\b(DECLARE|BEGIN)\b", src, re.IGNORECASE)
    if not body_m:
        return None
    header = src[name_m.end():body_m.start()]
    body = src[body_m.start():].strip()

    timing_m = re.search(r"\b(INSTEAD\s+OF|BEFORE|AFTER)\b", header, re.IGNORECASE)
    if not timing_m:
        return None
    timing = re.sub(r"\s+", " ", timing_m.group(1).upper())

    on_m = re.search(r"\bON\s+(?:\"?[A-Za-z_][\w$]*\"?\.)?\"?([A-Za-z_][\w$]*)\"?",
                     header, re.IGNORECASE)
    if not on_m:
        return None
    table = on_m.group(1)

    events = header[timing_m.end():on_m.start()].strip()
    events = re.sub(r"\s+", " ", events)

    # REFERENCING NEW AS n OLD AS o: the body says :n.col / :o.col, WHEN n.col.
    tail = header[on_m.end():]
    refs: dict = {}
    rm = re.search(r"(?is)\bREFERENCING\b(.*?)(?=\bFOR\s+EACH\b|\bWHEN\b|\bFOLLOWS\b|\bPRECEDES\b|"
                   r"\bENABLE\b|\bDISABLE\b|$)", tail)
    if rm:
        for kind, alias in re.findall(r"(?i)\b(NEW|OLD|PARENT)\s+(?:AS\s+)?([A-Za-z_][\w$#]*)", rm.group(1)):
            if alias.upper() != kind.upper():
                refs[alias.lower()] = kind.upper()
    row_level = bool(re.search(r"(?i)\bFOR\s+EACH\s+ROW\b", tail)) or timing == "INSTEAD OF"

    when_clause = ""
    when_m = re.search(r"\bWHEN\s*\(", header, re.IGNORECASE)
    if when_m:
        close = _match_paren(header, when_m.end() - 1)
        if close != -1:
            when_clause = header[when_m.end():close].strip()
            when_clause = re.sub(r":\s*NEW\.", "NEW.", when_clause, flags=re.IGNORECASE)
            when_clause = re.sub(r":\s*OLD\.", "OLD.", when_clause, flags=re.IGNORECASE)
            for alias, kind in refs.items():
                when_clause = re.sub(rf"(?i)(?<![\w$#.])(?::\s*)?{re.escape(alias)}\s*\.", f"{kind}.", when_clause)
    for alias, kind in refs.items():
        body = re.sub(rf"(?i):\s*{re.escape(alias)}\s*\.", f"{kind}.", body)

    return ParsedTrigger(name=name, timing=timing, events=events,
                         table=table, when_clause=when_clause, body=body,
                         row_level=row_level, referencing=refs or None)


def _transpiled_body(body: str, row_level: bool, transpiler=None) -> Optional[str]:
    """The trigger's PL/SQL block converted by the full PL/SQL transpiler
    (types, collections, SQL constructs, exceptions, package calls ... — the
    same conversion routines get), as a PL/pgSQL block that returns the row
    (row trigger) or NULL (statement trigger). None if it cannot be done."""
    from schema.transpiler import PLSQLTranspiler
    decls, stmts = _split_block(row_event_refs(body))
    src = f"PROCEDURE dbm_trigger_body IS\n{decls}\nBEGIN\n{stmts}\nEND dbm_trigger_body;"
    try:
        conv = (transpiler or PLSQLTranspiler()).transpile(src).converted
    except Exception:
        return None
    m = None
    for m in re.finditer(r"(?s)\bAS\s+\$\$\s*(?:#variable_conflict\s+\w+\s*)?", conv):
        pass
    if m is None:
        return None
    block = conv[m.end():]
    block = block[:block.rfind("$$")].strip() if "$$" in block else block.strip()
    ret = "RETURN COALESCE(NEW, OLD);" if row_level else "RETURN NULL;"
    block = re.sub(r"(?i)\bRETURN\s*;", ret, block)
    # PERFORM set_config('search_path', ...) of a converted PROCEDURE is not
    # needed: the trigger function gets SET search_path like every routine.
    block = re.sub(r"(?i)\s*PERFORM\s+set_config\('search_path',[^;]*\);", "", block)
    end = list(re.finditer(r"(?i)\bEND\s*;", block))
    if not end:
        return None
    last = end[-1]
    return block[:last.start()] + f"  {ret}\n" + block[last.start():]


# ── system (schema / database) triggers → event triggers ─────────────────────

_SYS_EVENTS = r"LOGON|LOGOFF|STARTUP|SHUTDOWN|SERVERERROR|SUSPEND|DDL|CREATE|ALTER|DROP|TRUNCATE|RENAME|" \
              r"GRANT|REVOKE|COMMENT|AUDIT|NOAUDIT|ANALYZE|ASSOCIATE\s+STATISTICS|DISASSOCIATE\s+STATISTICS"


def parse_system_trigger(src_text: str):
    """(name, timing, [events], 'SCHEMA'|'DATABASE', body) for a trigger ON
    SCHEMA / ON DATABASE, else None."""
    src = re.sub(r"^\s*CREATE\s+(OR\s+REPLACE\s+)?", "", src_text.strip(), flags=re.IGNORECASE)
    m = re.match(rf'(?is)\s*TRIGGER\s+(?:"?[\w$#]+"?\s*\.\s*)?"?([\w$#]+)"?\s+(BEFORE|AFTER|INSTEAD\s+OF)\s+'
                 rf'((?:{_SYS_EVENTS})(?:\s+OR\s+(?:{_SYS_EVENTS}))*)\s+ON\s+(?:"?[\w$#]+"?\s*\.\s*)?(SCHEMA|DATABASE)\b'
                 rf'(?P<rest>.*)$', src)
    if not m:
        return None
    body_m = re.search(r"(?i)\b(DECLARE|BEGIN)\b", m.group("rest"))
    if not body_m:
        return None
    events = [re.sub(r"\s+", " ", e.upper()) for e in re.split(r"(?i)\s+OR\s+", m.group(3))]
    return m.group(1), m.group(2).upper(), events, m.group(4).upper(), m.group("rest")[body_m.start():].strip()


def convert_system_trigger(src_text: str, target_schema: str, transpiler=None,
                           source_schema: str = "") -> Optional[List[str]]:
    """``AFTER DDL ON SCHEMA`` / ``AFTER LOGON ON SCHEMA`` → a PostgreSQL event
    trigger (``ddl_command_end`` / ``sql_drop`` / ``ddl_command_start``, and
    ``login``, PostgreSQL 17+). The body runs once per DDL command of the
    schema (pg_event_trigger_ddl_commands), with Oracle's event attribute
    functions mapped: ORA_SYSEVENT, ORA_DICT_OBJ_NAME / _TYPE / _OWNER,
    ORA_LOGIN_USER, ORA_SQL_TXT. Returns None for a trigger that is not a
    system trigger; raises ValueError for events PostgreSQL has no trigger
    for (LOGOFF, STARTUP, SHUTDOWN, SERVERERROR, SUSPEND)."""
    p = parse_system_trigger(src_text)
    if p is None:
        return None
    name, timing, events, scope, body = p
    from schema.identifiers import pg_ident
    from schema.transpiler import PLSQLTranspiler
    unsupported = [e for e in events if e in ("LOGOFF", "STARTUP", "SHUTDOWN", "SERVERERROR", "SUSPEND")]
    if unsupported:
        raise ValueError(f"{', '.join(unsupported)} trigger: PostgreSQL has no such event — "
                         f"use log_disconnections / server logs / an external monitor")
    schema_l = target_schema.lower()
    if events == ["LOGON"]:
        pg_events = ["login"]
    elif timing == "BEFORE":
        pg_events = ["ddl_command_start"]
    elif events == ["DROP"]:
        pg_events = ["sql_drop"]
    else:
        pg_events = ["ddl_command_end"] + (["sql_drop"] if any(e in ("DDL", "DROP") for e in events) else [])

    # Oracle event attributes → the PostgreSQL event trigger's values.
    b = re.sub(r"(?i)\bORA_NAME_LIST_T\b", "ora_name_list_t", body)
    if re.search(r"(?i)\bora_name_list_t\b", b):
        b = re.sub(r"(?is)^(\s*DECLARE\b)", r"\1\n  TYPE ora_name_list_t IS TABLE OF VARCHAR2(4000);", b, count=1)
    attr = {
        "ORA_SYSEVENT": "split_part(tg_tag, ' ', 1)",
        "ORA_DICT_OBJ_NAME": "upper(regexp_replace(__ddl.object_identity, '^.*\\.', ''))",
        "ORA_DICT_OBJ_TYPE": "upper(__ddl.object_type)",
        "ORA_DICT_OBJ_OWNER": "upper(__ddl.schema_name)",
        "ORA_LOGIN_USER": "upper(session_user::text)",
        "ORA_DATABASE_NAME": "upper(current_database())",
    }
    for k, v in attr.items():
        b = re.sub(rf"(?i)\b{k}\b", v, b)
    t = transpiler or PLSQLTranspiler()
    decls, stmts = _split_block(b)
    conv = t.transpile(f"PROCEDURE dbm_event_body IS\n{decls}\nBEGIN\n{stmts}\nEND dbm_event_body;").converted
    m = None
    for m in re.finditer(r"(?s)\bAS\s+\$\$\s*(?:#variable_conflict\s+\w+\s*)?", conv):
        pass
    if m is None:
        raise ValueError("system trigger body could not be converted")
    block = conv[m.end():]
    block = block[:block.rfind("$$")].strip()
    block = re.sub(r"(?i)\s*PERFORM\s+set_config\('search_path',[^;]*\);", "", block)
    # n := ORA_SQL_TXT(list): the statement's text, as one element
    block = re.sub(r"(?i)([A-Za-z_][\w$#]*)\s*:=\s*ORA_SQL_TXT\s*\(\s*([A-Za-z_][\w$#]*)\s*\)\s*;",
                   r"\2 := ARRAY[current_query()]; \1 := 1;", block)
    block = re.sub(r"(?i)\bRETURN\s*;", "RETURN;", block)
    fn = pg_ident(f"evt_{name}".lower())
    if pg_events == ["login"]:
        role = (source_schema or target_schema).lower()
        inner = block
        fn_body = (f"BEGIN\n  -- Oracle: AFTER LOGON ON SCHEMA — sessions of the schema's user\n"
                   f"  IF session_user::text <> '{role}' THEN RETURN; END IF;\n"
                   f"  DECLARE BEGIN\n{inner}\n  END;\nEND;") if scope == "SCHEMA" else inner
    else:
        filt = f" WHERE schema_name = '{schema_l}'" if scope == "SCHEMA" else ""
        loop = (f"    FOR __ddl IN SELECT object_identity, object_type, schema_name FROM {{src}}(){filt} LOOP\n"
                f"      DECLARE BEGIN\n{block}\n      END;\n    END LOOP;\n")
        if pg_events == ["ddl_command_start"]:
            # no command list yet: the tag and the statement only
            fn_body = ("DECLARE\n  __ddl record;\nBEGIN\n"
                       "  SELECT tg_tag AS object_identity, NULL::text AS object_type, current_schema() AS schema_name"
                       " INTO __ddl;\n"
                       f"  DECLARE BEGIN\n{block}\n  END;\nEND;")
        else:
            fn_body = ("DECLARE\n  __ddl record;\nBEGIN\n"
                       "  IF tg_event = 'sql_drop' THEN\n" + loop.format(src="pg_event_trigger_dropped_objects")
                       + "  ELSE\n" + loop.format(src="pg_event_trigger_ddl_commands") + "  END IF;\nEND;")
    fn_sql = (f'CREATE OR REPLACE FUNCTION "{target_schema}"."{fn}"() RETURNS event_trigger '
              f"LANGUAGE plpgsql AS $evt$\n{fn_body}\n$evt$")
    out = [fn_sql]
    for ev in pg_events:
        trg = pg_ident(f"{name}_{ev}".lower()) if len(pg_events) > 1 else name.lower()
        out += [f'DROP EVENT TRIGGER IF EXISTS "{trg}"',
                f'CREATE EVENT TRIGGER "{trg}" ON {ev} EXECUTE FUNCTION "{target_schema}"."{fn}"()']
    return out


# ── public entry point ───────────────────────────────────────────────────────

def convert_oracle_trigger(src_text: str, target_schema: str,
                           target_table: str, transpiler=None) -> List[str]:
    """Convert an Oracle trigger blob to a list of PostgreSQL DDL statements.

    Returns [CREATE FUNCTION, DROP TRIGGER IF EXISTS, CREATE TRIGGER].
    Raises ValueError if the source can't be parsed as a trigger.
    ``transpiler``: the run's configured PLSQLTranspiler (type catalog,
    package state, ...) for the body.
    """
    system = convert_system_trigger(src_text, target_schema, transpiler)
    if system is not None:
        return system
    parsed = parse_oracle_trigger(src_text)
    if parsed is None:
        raise ValueError("could not parse Oracle trigger source")

    from schema.identifiers import pg_ident
    fn_name = pg_ident(f"trg_{target_table}_{parsed.name}".lower())
    decls, stmts = _split_block(parsed.body)

    support: List[str] = []
    fn_body = None
    if re.search(r"(?i)\bPRAGMA\s+AUTONOMOUS_TRANSACTION\s*;", decls):
        decls = translate_trigger_body(decls).strip()
        stmts = translate_trigger_body(stmts).strip()
        decls = re.sub(r"(?i)\s*\bPRAGMA\s+AUTONOMOUS_TRANSACTION\s*;", "", decls).strip()
        fn_body, support = _autonomous_trigger_body(decls, stmts, target_schema)
    else:
        fn_body = _transpiled_body(parsed.body, parsed.row_level, transpiler)
    if fn_body is None:
        decls = translate_trigger_body(decls).strip()
        stmts = translate_trigger_body(stmts).strip()
        decl_section = f"DECLARE\n{decls}\n" if decls else ""
        fn_body = (
            f"{decl_section}BEGIN\n{stmts}\n  "
            f"{'RETURN COALESCE(NEW, OLD);' if parsed.row_level else 'RETURN NULL;'}\nEND;"
        )
    fn_sql = (
        f'CREATE OR REPLACE FUNCTION "{target_schema}"."{fn_name}"() '
        f"RETURNS TRIGGER LANGUAGE plpgsql AS $trig$\n#variable_conflict use_column\n{fn_body}\n$trig$"
    )

    when = f" WHEN ({parsed.when_clause})" if parsed.when_clause else ""
    drop_sql = f'DROP TRIGGER IF EXISTS "{parsed.name}" ON "{target_schema}"."{target_table}"'
    create_sql = (
        f'CREATE TRIGGER "{parsed.name}" '
        f'{parsed.timing} {parsed.events} ON "{target_schema}"."{target_table}" '
        f'FOR EACH {"ROW" if parsed.row_level else "STATEMENT"}{when} '
        f'EXECUTE FUNCTION "{target_schema}"."{fn_name}"()'
    )
    return support + [fn_sql, drop_sql, create_sql]


def _autonomous_trigger_body(decls: str, stmts: str, schema: str):
    """PRAGMA AUTONOMOUS_TRANSACTION in a trigger → the body in a second session.

    The trigger function opens a dblink session (``dbm_atx_open``) and runs the
    body there as a DO block, so its work commits on its own and survives a
    rollback of the triggering statement — Oracle's behaviour (the usual use
    is an audit row that must stay even when the change fails). NEW/OLD
    fields and TG_* variables do not exist in the second session; their
    values are passed in as typed literals. A body that assigns NEW.col
    cannot change the row from another session: it runs in the caller's
    transaction instead (COMMIT removed) and says so in a comment.

    Returns (function body, support DDL).
    """
    from schema.transpiler import PLSQLTranspiler
    q = f'"{schema}".'
    support = [d.replace("FUNCTION dbm_atx_", f"FUNCTION {q}dbm_atx_")
                .replace("dblink_connect(c, dbm_atx_conn())", f"dblink_connect(c, {q}dbm_atx_conn())")
               for d in PLSQLTranspiler.ATX_SUPPORT_DDL]
    body = re.sub(r"(?i)\bCOMMIT\s*;", "", stmts).strip()
    if re.search(r"(?i)\bNEW\.\w+\s*:=", body):
        decl_section = f"DECLARE\n{decls}\n" if decls else ""
        return (f"{decl_section}BEGIN\n"
                f"  -- Oracle AUTONOMOUS_TRANSACTION: this body assigns NEW, which a second\n"
                f"  -- session cannot change, so it runs in the caller's transaction.\n"
                f"{body}\n  RETURN COALESCE(NEW, OLD);\nEND;"), []
    refs: dict = {}

    def ref(m):
        key = m.group(0) if m.group(1) is None else f"{m.group(1).upper()}.{m.group(2)}"
        if key not in refs:
            refs[key] = len(refs)
        i = refs[key]
        return f"(%{2 * i + 1}$L::%{2 * i + 2}$s)"

    block = (f"DECLARE\n{decls}\n" if decls else "") + f"BEGIN\n{body}\nEND"
    block = block.replace("%", "%%")
    block = re.sub(r'(?i)\b(NEW|OLD)\.("?[A-Za-z_]\w*"?)|\bTG_[A-Za-z_]+\b', ref, block)
    args = "".join(f", {k}, pg_typeof({k})" for k in refs)
    return (
        "DECLARE\n  _c text;\nBEGIN\n"
        f"  _c := {q}dbm_atx_open();\n"
        "  BEGIN\n"
        f"    PERFORM dblink_exec(_c, format($atxt$DO $atxb$\n{block}\n$atxb$$atxt${args}));\n"
        "  EXCEPTION WHEN OTHERS THEN\n"
        "    PERFORM dblink_disconnect(_c);\n"
        "    RAISE;\n"
        "  END;\n"
        "  PERFORM dblink_disconnect(_c);\n"
        "  RETURN COALESCE(NEW, OLD);\n"
        "END;"), support
