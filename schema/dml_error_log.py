"""
DML error logging (LOG ERRORS INTO err$ ... REJECT LIMIT n)  (catalog SQL-15).

PostgreSQL stops a statement at its first bad row. Oracle's LOG ERRORS
writes each failing row to the error table and carries on, failing the
statement (and undoing its rows) only when more than REJECT LIMIT rows fail
(0 when the clause is left out). Converted to the same loop PL/pgSQL can
express: one row at a time, each in a sub-block, so a failing row is undone
alone and recorded::

    INSERT INTO emp (id, sal) SELECT ... LOG ERRORS INTO err$_emp ('b7') REJECT LIMIT 10;
  ->
    DECLARE __le_r record; __le_n int := 0; __le_err jsonb[] := '{}'; ...
    BEGIN
      BEGIN
        FOR __le_r IN SELECT * FROM (SELECT ...) AS __le_q (id, sal) LOOP
          BEGIN
            INSERT INTO emp (id, sal) VALUES (__le_r.id, __le_r.sal);
          EXCEPTION WHEN OTHERS THEN
            <remember the row, its error number and message>; past the limit: raise
          END;
        END LOOP;
      EXCEPTION WHEN SQLSTATE 'P0L01' THEN
        <write the remembered rows>; re-raise the row's own error   -- statement undone
      END;
      <write the remembered rows to err$_emp>
    END;

The error table gets Oracle's columns: ORA_ERR_NUMBER$ (the ORA- number of
the PostgreSQL error, ora_err_number()), ORA_ERR_MESG$, ORA_ERR_ROWID$
(ctid for UPDATE / DELETE), ORA_ERR_OPTYP$ (I / U / D), ORA_ERR_TAG$ and the
row's values by column name. UPDATE and DELETE walk the rows they select by
(tableoid, ctid).

Limits (reported): statement-level triggers fire once per row; when the
limit is passed and the caller does not handle the error, the transaction —
and with it the error rows — is rolled back (Oracle writes them in an
autonomous transaction); MERGE and RETURNING are left as written.
"""

from __future__ import annotations

import re
from typing import List, Optional

from schema.savepoints import _mask

ERRCODE = "P0L01"

_TAIL = re.compile(
    r"(?is)\s+LOG\s+ERRORS\b(?:\s+INTO\s+(?P<tbl>[\w$#.\"]+))?(?:\s*\((?P<tag>.*?)\))?"
    r"(?:\s+REJECT\s+LIMIT\s+(?P<lim>\d+|UNLIMITED))?\s*;")


def _split_top(text: str, sep: str = ",") -> List[str]:
    out, depth, start, i, n = [], 0, 0, 0, len(text)
    while i < n:
        ch = text[i]
        if ch == "'":
            j = text.find("'", i + 1)
            while j != -1 and text[j + 1:j + 2] == "'":
                j = text.find("'", j + 2)
            i = n if j == -1 else j + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == sep and depth == 0:
            out.append(text[start:i].strip())
            start = i + 1
        i += 1
    out.append(text[start:].strip())
    return out


def _err_table(tbl: Optional[str], target: str) -> str:
    if tbl:
        return tbl
    base = target.split(".")[-1].strip('"')
    return f"ERR${base[:25]}"


def _collect(optyp: str, tag: str, rowid: str, limit: Optional[int], err: str) -> str:
    lim = "" if limit is None else (f"\n          IF __le_n > {limit} THEN __le_state := SQLSTATE; __le_msg := SQLERRM; "
                                   f"RAISE EXCEPTION USING ERRCODE = '{ERRCODE}'; END IF;")
    return (f"__le_n := __le_n + 1;\n"
            f"          __le_err := __le_err || (to_jsonb(__le_r) - '__le_toid' - '__le_ctid' || jsonb_build_object("
            f"'ora_err_number$', ora_err_number(SQLSTATE, SQLERRM), 'ora_err_mesg$', SQLERRM, 'ora_err_rowid$', {rowid}, "
            f"'ora_err_optyp$', '{optyp}', 'ora_err_tag$', {tag}));{lim}")


def _wrap(loop_query: str, dml: str, optyp: str, tag: str, rowid: str, limit: Optional[int], err: str) -> str:
    write = (f"INSERT INTO {err} SELECT (jsonb_populate_record(NULL::{err}, __le_e)).* "
             f"FROM unnest(__le_err) AS __le_e;")
    handler = ""
    if limit is not None:
        handler = (f"\n  EXCEPTION WHEN SQLSTATE '{ERRCODE}' THEN   -- reject limit passed: the statement is undone\n"
                   f"    {write}\n"
                   f"    RAISE EXCEPTION USING ERRCODE = __le_state, MESSAGE = __le_msg;")
    return (f"DECLARE __le_r record; __le_n integer := 0; __le_err jsonb[] := '{{}}'; __le_state text; "
            f"__le_msg text;\n"
            f"BEGIN  -- Oracle LOG ERRORS INTO {err}\n"
            f"  BEGIN\n"
            f"    FOR __le_r IN {loop_query} LOOP\n"
            f"      BEGIN\n"
            f"        {dml};\n"
            f"      EXCEPTION WHEN OTHERS THEN\n"
            f"          {_collect(optyp, tag, rowid, limit, err)}\n"
            f"      END;\n"
            f"    END LOOP;{handler}\n"
            f"  END;\n"
            f"  {write}\n"
            f"END;")


def _convert_one(stmt: str, tail: re.Match) -> Optional[str]:
    body = stmt[:tail.start()].strip()
    lim = tail.group("lim")
    limit = None if (lim or "").upper() == "UNLIMITED" else int(lim or 0)
    tag = f"({stmt[tail.start('tag'):tail.end('tag')]})::text" if tail.group("tag") else "NULL::text"
    if re.search(r"(?i)\bRETURNING\b", _mask(body)):
        return None
    m = re.match(r"(?is)INSERT\s+INTO\s+([\w$#.\"]+)(?:\s+(?!SELECT\b|VALUES\b|WITH\b)([A-Za-z_]\w*))?\s*"
                 r"(?:\(([^()]*)\))?\s*(SELECT\b.*|WITH\b.*|VALUES\s*\((.*)\))$", body)
    if m:
        target, alias, cols, query, values = m.groups()
        err = _err_table(tail.group("tbl"), target)
        col_list = [c.strip() for c in cols.split(",")] if cols else None
        if values is not None:
            if not col_list:
                return None                       # VALUES without a column list: names unknown
            query = f"SELECT {values}"
        if col_list:
            loop_q = f"SELECT * FROM ({query}) AS __le_q ({', '.join(col_list)})"
            dml = (f"INSERT INTO {target} ({', '.join(col_list)}) VALUES "
                   f"({', '.join('__le_r.' + c for c in col_list)})")
        else:
            loop_q, dml = query, f"INSERT INTO {target} SELECT (__le_r).*"
        return _wrap(loop_q, dml, "I", tag, "NULL::text", limit, err)
    m = re.match(r"(?is)UPDATE\s+([\w$#.\"]+)(?:\s+(?!SET\b)([A-Za-z_]\w*))?\s+SET\s+(.*?)(?:\s+WHERE\s+(.*))?$", body)
    if m:
        target, alias, sets, where = m.groups()
        a = alias or target.split(".")[-1]
        err = _err_table(tail.group("tbl"), target)
        loop_q = (f"SELECT {a}.tableoid AS __le_toid, {a}.ctid AS __le_ctid, {a}.* FROM {target}"
                  f"{' ' + alias if alias else ''}{' WHERE ' + where if where else ''}")
        dml = (f"UPDATE {target}{' ' + alias if alias else ''} SET {sets} "
               f"WHERE {a}.tableoid = __le_r.__le_toid AND {a}.ctid = __le_r.__le_ctid")
        return _wrap(loop_q, dml, "U", tag, "__le_r.__le_ctid::text", limit, err)
    m = re.match(r"(?is)DELETE\s+(?:FROM\s+)?([\w$#.\"]+)(?:\s+(?!WHERE\b)([A-Za-z_]\w*))?(?:\s+WHERE\s+(.*))?$", body)
    if m:
        target, alias, where = m.groups()
        a = alias or target.split(".")[-1]
        err = _err_table(tail.group("tbl"), target)
        loop_q = (f"SELECT {a}.tableoid AS __le_toid, {a}.ctid AS __le_ctid, {a}.* FROM {target}"
                  f"{' ' + alias if alias else ''}{' WHERE ' + where if where else ''}")
        dml = (f"DELETE FROM {target}{' ' + alias if alias else ''} "
               f"WHERE {a}.tableoid = __le_r.__le_toid AND {a}.ctid = __le_r.__le_ctid")
        return _wrap(loop_q, dml, "D", tag, "__le_r.__le_ctid::text", limit, err)
    return None


def convert_log_errors(src: str, warnings: List[str]) -> str:
    mask = _mask(src)
    if not re.search(r"(?i)\bLOG\s+ERRORS\b", mask):
        return src
    edits = []
    for t in _TAIL.finditer(mask):
        # the statement starts at the first INSERT / UPDATE / DELETE after the previous ';'
        prev = mask.rfind(";", 0, t.start()) + 1
        kw = re.search(r"(?i)\b(INSERT|UPDATE|DELETE|MERGE)\b", mask[prev:t.start()])
        if not kw:
            continue
        start = prev + kw.start()
        stmt = src[start:t.end()]
        tail = _TAIL.search(_mask(stmt))
        new = _convert_one(stmt, tail) if tail else None
        if new is None:
            warnings.append(f"LOG ERRORS not converted ({' '.join(stmt.split()[:3])} ...): only INSERT / UPDATE / "
                            f"DELETE without RETURNING are converted — handle failing rows by hand")
            continue
        edits.append((start, t.end(), new))
        warnings.append(f"LOG ERRORS rewritten as a row-by-row loop: statement-level "
                        f"triggers fire per row; past the reject limit the error rows survive only if the "
                        f"caller handles the error (Oracle logs them autonomously)")
    for s, e, new in reversed(edits):
        src = src[:s] + new + src[e:]
    return src
