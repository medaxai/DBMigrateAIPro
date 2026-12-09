"""
Oracle COMPOUND TRIGGER -> PostgreSQL triggers sharing state  (catalog TRG-04).

Oracle::

    TRIGGER t FOR INSERT OR UPDATE ON tab COMPOUND TRIGGER
      <declarations: shared by every timing point, reset per statement>
      BEFORE STATEMENT IS BEGIN ... END BEFORE STATEMENT;
      BEFORE EACH ROW  IS BEGIN ... END BEFORE EACH ROW;
      AFTER EACH ROW   IS BEGIN ... END AFTER EACH ROW;
      AFTER STATEMENT  IS BEGIN ... END AFTER STATEMENT;
    END t;

PostgreSQL has no compound trigger, so each timing point becomes its own
trigger and function, and the shared declarations become state carried
between them:

* every function declares the shared variables (converted like any routine:
  collections become arrays, NUMBER -> NUMERIC, ...);
* a BEFORE ... FOR EACH STATEMENT trigger always exists: it runs the
  declarations' initial values — Oracle re-initialises the state at the start
  of every triggering statement — then the BEFORE STATEMENT section, if any;
* each function loads the state at its start and saves it at its end, in
  transaction-local settings (``set_config(..., true)``), as the value's text
  form (arrays keep their bounds, NULL is kept as NULL);
* row-level functions return ``COALESCE(NEW, OLD)`` (a BEFORE row trigger
  can still change NEW); statement-level ones return NULL.

What differs, and is reported: PostgreSQL queues AFTER ROW triggers to the end
of the statement, so a BEFORE EACH ROW section that reads state written by
AFTER EACH ROW for an earlier row sees it later than in Oracle; and a
statement that fires the same compound trigger again from inside it (on the
same table) shares one copy of the state.

Not converted (None is returned with the reason): procedures or functions
declared in the shared section, or a source this parser does not recognise.
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

_POINT = re.compile(r"(?is)\b(BEFORE|AFTER|INSTEAD\s+OF)\s+(STATEMENT|EACH\s+ROW)\s+IS\b")
_SUFFIX = {("BEFORE", "STATEMENT"): "bs", ("BEFORE", "EACH ROW"): "br",
           ("AFTER", "EACH ROW"): "ar", ("AFTER", "STATEMENT"): "as",
           ("INSTEAD OF", "EACH ROW"): "io"}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().upper())


def parse_compound(src: str):
    """(name, events, table, when, shared_decls, {(timing, level): section}) or None."""
    src = re.sub(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?", "", src.strip(), flags=re.I)
    hm = re.match(r'(?is)\s*TRIGGER\s+(?:"?[\w$#]+"?\s*\.\s*)?"?([A-Za-z_][\w$#]*)"?\s+FOR\s+(.+?)\s+'
                  r'ON\s+(?:"?[\w$#]+"?\s*\.\s*)?"?([A-Za-z_][\w$#]*)"?(.*?)\bCOMPOUND\s+TRIGGER\b', src)
    if not hm:
        return None
    name, events, table, rest = hm.group(1), _norm(hm.group(2)), hm.group(3), hm.group(4)
    when = ""
    wm = re.search(r"(?is)\bWHEN\s*\((.*)\)", rest)
    if wm:
        when = re.sub(r"(?i):\s*(NEW|OLD)\.", r"\1.", wm.group(1).strip())
    body = src[hm.end():]
    points = list(_POINT.finditer(body))
    if not points:
        return None
    shared = body[:points[0].start()].strip()
    sections = {}
    for p in points:
        key = (_norm(p.group(1)), _norm(p.group(2)))
        end = re.compile(rf"(?is)\bEND\s+{p.group(1).split()[0]}\s+(?:OF\s+)?{p.group(2).split()[0]}"
                         rf"(?:\s+ROW)?\s*;").search(body, p.end())
        if not end or key in sections or key not in _SUFFIX:
            return None
        sections[key] = body[p.end():end.start()].strip()
    return name, events, table, when, shared, sections


def _row_refs(text: str) -> str:
    """:NEW/:OLD and INSERTING/UPDATING/DELETING, as in ordinary triggers."""
    from schema.trigger_converter import row_event_refs
    return row_event_refs(text)


def _shared_vars(shared: str) -> List[Tuple[str, bool]]:
    """(name, is_constant) of each variable in the shared declarations."""
    out = []
    for stmt in shared.split(";"):
        s = stmt.strip()
        m = re.match(r"(?is)^([A-Za-z_][\w$#]*)\s+(CONSTANT\s+)?\S", s)
        if not m or m.group(1).upper() in ("TYPE", "SUBTYPE", "CURSOR", "PRAGMA", "PROCEDURE",
                                           "FUNCTION"):
            continue
        if re.match(r"(?is)^[A-Za-z_][\w$#]*\s+EXCEPTION\b", s):
            continue
        out.append((m.group(1), bool(m.group(2))))
    return out


def _decl_type(declare: str, var: str) -> Optional[str]:
    m = re.search(rf"(?im)^\s*{re.escape(var)}\s+(.+?)\s*(?::=|\bDEFAULT\b|;)", declare)
    if not m:
        return None
    return re.sub(r"(?i)\s+NOT\s+NULL\s*$", "", m.group(1)).strip()


def convert_compound_trigger(src_text: str, target_schema: str, target_table: str,
                             transpiler=None) -> Tuple[Optional[List[str]], List[str]]:
    """(DDL statements, notes); (None, [reason]) when not converted."""
    parsed = parse_compound(src_text)
    if parsed is None:
        return None, ["compound trigger not recognised — split it into separate triggers by hand"]
    name, events, _table, when, shared, sections = parsed
    if re.search(r"(?i)\b(PROCEDURE|FUNCTION)\s+[A-Za-z_]", shared):
        return None, ["compound trigger declares its own procedures/functions — split it by hand"]
    from schema.identifiers import pg_ident
    from schema.transpiler import PLSQLTranspiler
    tp = transpiler or PLSQLTranspiler()
    shared_vars = _shared_vars(shared)
    notes: List[str] = []
    stmts: List[str] = []
    q_table = f'"{target_schema}"."{target_table}"'
    trg_base = name.lower()
    if ("BEFORE", "STATEMENT") not in sections:
        sections = {("BEFORE", "STATEMENT"): "BEGIN NULL;", **sections}

    def key_of(var: str) -> str:
        return "dbm_ctrg." + re.sub(r"[^a-z0-9_]", "_", f"{trg_base}__{var.lower()}")

    order = [k for k in _SUFFIX if k in sections]
    for timing, level in order:
        sec = _row_refs(sections[(timing, level)])
        bm = re.search(r"(?i)\bBEGIN\b", sec)
        if not bm:
            return None, [f"{timing} {level} section has no BEGIN — split it by hand"]
        # The section's own END is the "END <timing point>;" already cut off.
        local, body = sec[:bm.start()].strip(), sec[bm.end():].strip()
        proc = (f"PROCEDURE zz_ctrg_section IS\n{_row_refs(shared)}\n{local}\n"
                f"BEGIN\n{body}\nEND;")
        res = tp.transpile(proc)
        if res.blockers:
            return None, [f"{timing} {level}: " + "; ".join(res.blockers)]
        m = re.search(r"(?s)\bAS \$\$\n(.*)\n\$\$;\s*$", res.converted)
        if not m:
            return None, [f"{timing} {level} section did not convert"]
        fn_body = m.group(1)
        dm = re.search(r"(?s)^(.*?\bDECLARE\b)(.*?)^BEGIN\b(.*)\bEND;\s*$", fn_body, re.M)
        if not dm:
            return None, [f"{timing} {level} section did not convert"]
        head, declare, inner = dm.group(1), dm.group(2), dm.group(3)
        loads, saves = [], []
        for var, const in shared_vars:
            if const:
                continue
            typ = _decl_type(declare, var)
            if not typ:
                return None, [f"shared variable {var} not found after conversion"]
            k = key_of(var)
            loads.append(f"  {var} := CASE WHEN left(current_setting('{k}', true), 1) = 'v' "
                         f"THEN substr(current_setting('{k}', true), 2)::{typ} END;")
            saves.append(f"  PERFORM set_config('{k}', coalesce('v' || ({var})::text, 'n'), true);")
        is_init = (timing, level) == ("BEFORE", "STATEMENT")
        inner = re.sub(r"(?i)\bRETURN\s*;", "EXIT __ctrg;", inner)
        ret = "COALESCE(NEW, OLD)" if level == "EACH ROW" else "NULL"
        body_sql = (f"{head}{declare}BEGIN\n"
                    + ("" if is_init else "\n".join(loads) + "\n")
                    + f"  <<__ctrg>>\n  BEGIN\n{inner.rstrip()}\n  END __ctrg;\n"
                    + "\n".join(saves) + f"\n  RETURN {ret};\nEND;")
        suffix = _SUFFIX[(timing, level)]
        fn = pg_ident(f"trg_{target_table}_{trg_base}_{suffix}")
        tname = f"{name}_{suffix.upper()}"
        stmts.append(f'CREATE OR REPLACE FUNCTION "{target_schema}"."{fn}"() RETURNS TRIGGER '
                     f"LANGUAGE plpgsql AS $trig$\n{body_sql}\n$trig$")
        stmts.append(f'DROP TRIGGER IF EXISTS "{tname}" ON {q_table}')
        w = f" WHEN ({when})" if when and level == "EACH ROW" else ""
        stmts.append(f'CREATE TRIGGER "{tname}" {timing} {events} ON {q_table} '
                     f'FOR EACH {"ROW" if level == "EACH ROW" else "STATEMENT"}{w} '
                     f'EXECUTE FUNCTION "{target_schema}"."{fn}"()')
    notes.append(f"compound trigger {name} split into {len(order)} triggers; its shared state is "
                 f"carried in transaction-local settings and reset before each statement")
    if ("BEFORE", "EACH ROW") in sections and ("AFTER", "EACH ROW") in sections and shared_vars:
        notes.append("PostgreSQL runs AFTER EACH ROW at the end of the statement: a BEFORE EACH ROW "
                     "section that reads state set by AFTER EACH ROW for an earlier row sees it later "
                     "than in Oracle")
    return stmts, notes
