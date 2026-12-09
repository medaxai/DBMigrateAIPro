"""
core/oracle_native_copy.py — Oracle → Oracle schema migration.

A homogeneous copy needs no conversion: every object is re-created from the
source's own DDL (DBMS_METADATA) and every row keeps its exact value. This
engine does what a Data Pump schema import does, over two plain connections:

  1. DDL out of the source with DBMS_METADATA, schema names left out
     (EMIT_SCHEMA = false) and storage/tablespace clauses dropped
     (SEGMENT_ATTRIBUTES = false) so it fits any target; created on the target
     under ALTER SESSION SET CURRENT_SCHEMA = <target schema>.
  2. Order: sequences, types, tables (no constraints) → data → NOT NULL /
     primary / unique / check constraints and indexes → foreign keys → views,
     materialized views, synonyms, PL/SQL (package specs before bodies) →
     triggers (after the data, so they never fire during the load) →
     comments → identity and sequence positions → schema recompile.
  3. Data, per table:
       * same database (source and target schemas side by side): one
         server-side INSERT /*+ APPEND */ … SELECT — exact for every type,
         nothing crosses the network;
       * otherwise: array fetch → executemany, with timestamps, intervals and
         time-zone values carried as full-precision text under identical NLS
         settings on both sessions (python datetimes would cut nanoseconds and
         drop the zone), LOBs as values, BFILE locators and XMLType rebuilt.
     Identity columns that are GENERATED ALWAYS are switched to BY DEFAULT for
     the load and restored — with the source's next value — afterwards.
  4. Verification: per table row count plus per-column ORA_HASH sums on both
     sides; object counts by type; objects left INVALID.

Anything not copied (grants, database links, jobs, queues, domain indexes,
columns of user-defined object types on the cross-database path) is listed
in the result, never dropped silently.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from loguru import logger


# ── Result / progress ─────────────────────────────────────────────────────────

@dataclass
class OraCopyResult:
    tables_ok: int = 0
    tables_err: int = 0
    total_rows: int = 0
    elapsed_s: float = 0.0
    errors: List[str] = field(default_factory=list)
    ddl_failed: int = 0
    not_copied: List[str] = field(default_factory=list)
    invalid_after: List[str] = field(default_factory=list)
    verified: Dict[str, bool] = field(default_factory=dict)   # table -> content matched
    method: Dict[str, str] = field(default_factory=dict)      # table -> "server" | "client"
    warnings: List[str] = field(default_factory=list)

    def summary(self) -> str:
        bad = sum(1 for v in self.verified.values() if not v)
        return (f"Oracle copy: {self.tables_ok} tables OK, {self.tables_err} failed, "
                f"{self.total_rows:,} rows in {self.elapsed_s:.1f}s; "
                f"{self.ddl_failed} DDL failures, {len(self.invalid_after)} invalid objects, "
                f"{bad} tables with content differences")


@dataclass
class DDLItem:
    stage: str          # ordering bucket, see _STAGES
    kind: str
    name: str
    sql: str
    table: str = ""


#: Order in which the DDL buckets run.
_STAGES = ("sequence", "type", "table",                    # before the data
           "notnull", "index", "constraint", "fk",          # after the data
           "view", "mview", "synonym", "type_body", "code_spec", "code", "code_body",
           "trigger", "comment")
_PRE = {"sequence", "type", "table"}

#: Session formats shared by both connections on the client data path: the
#: value goes out as text and comes back in through the same mask, losslessly.
_NLS = {
    "NLS_DATE_FORMAT": "SYYYY-MM-DD HH24:MI:SS",
    "NLS_TIMESTAMP_FORMAT": "SYYYY-MM-DD HH24:MI:SS.FF9",
    "NLS_TIMESTAMP_TZ_FORMAT": "SYYYY-MM-DD HH24:MI:SS.FF9 TZR",
    "NLS_NUMERIC_CHARACTERS": ".,",
}
_TEXT_TYPES = re.compile(r"^(TIMESTAMP|INTERVAL)")


def qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def remap_schema(text: str, src: str, tgt: str) -> str:
    """Rewrite references qualified with the source schema ("SRC". / SRC.)."""
    if src.upper() == tgt.upper():
        return text
    pat = r'(?<![\w$#"])(?:"%s"|%s)\.(?=[\w"])' % (re.escape(src.upper()), re.escape(src.upper()))
    return re.sub(pat, qi(tgt.upper()) + ".", text, flags=re.IGNORECASE)


def split_trigger_ddl(ddl: str) -> List[str]:
    """DBMS_METADATA appends ALTER TRIGGER … ENABLE/DISABLE to a trigger's
    CREATE; they are separate statements."""
    parts = re.split(r'\n\s*(?=ALTER TRIGGER "[^"]+" (?:ENABLE|DISABLE)\s*$)', ddl.strip(),
                     flags=re.MULTILINE)
    return [p.strip() for p in parts if p.strip()]


def is_oracle_internal_grant(grantee: str, privilege: str,
                             table_name: str, owner: str) -> bool:
    """
    True for a grant Oracle created by itself, which nobody needs telling about.

    From 12c every CREATE USER implicitly adds
    ``GRANT INHERIT PRIVILEGES ON USER <u> TO PUBLIC``. It shows up in
    all_tab_privs with the user as both grantor and object, so a naive count of
    "grants this schema made" is never zero — and the copy reported "1 object
    grants not copied" for every schema, including ones with no grants at all.
    The target user gets its own on creation, so there is nothing to carry over.
    """
    return (
        (privilege or "").upper() == "INHERIT PRIVILEGES"
        and (grantee or "").upper() == "PUBLIC"
        and (table_name or "").upper() == (owner or "").upper()
    )


def _read(v):
    return v.read() if hasattr(v, "read") else v


# ── Engine ────────────────────────────────────────────────────────────────────

class OracleNativeCopy:
    """Copy one Oracle schema to another schema (same or different database).

    ``src`` / ``tgt`` are open python-oracledb connections. The target
    connection must be able to create objects in ``tgt_schema`` (connect as
    that user, or as a DBA). ``tables``, if given, limits the table-scoped
    objects to those tables; schema-wide code is copied either way.
    """

    def __init__(self, src, tgt, src_schema: str, tgt_schema: str,
                 tables: Optional[List[str]] = None, batch_rows: int = 5000,
                 force_client: bool = False, verify: bool = True, with_data: bool = True,
                 row_filter: str = "", nologging: bool = False,
                 log: Optional[Callable[[str], None]] = None,
                 on_table: Optional[Callable[[str, int, str], None]] = None):
        self.src, self.tgt = src, tgt
        self.S, self.T = src_schema.upper(), tgt_schema.upper()
        self.tables_filter = {t.upper() for t in tables} if tables else None
        self.batch_rows = batch_rows
        self.force_client = force_client
        self.verify = verify and with_data
        self.with_data = with_data
        # "selected data": only rows matching this condition are copied
        # (and the source side of the verification is filtered the same way)
        self.where = f" WHERE {row_filter}" if row_filter.strip() else ""
        # Load without archived redo (Data Pump's DISABLE_ARCHIVE_LOGGING):
        # tables and LOBs NOLOGGING for the direct-path load, restored after.
        # The loaded rows are then not recoverable from archived logs until
        # the next backup of the target — opt-in only.
        self.nologging = nologging
        self._log = log or (lambda m: logger.info(m))
        self.on_table = on_table
        self.result = OraCopyResult()

    # ── helpers ──────────────────────────────────────────────────────────
    def log(self, msg: str) -> None:
        self._log(msg)

    def _q(self, conn, sql, **binds):
        cur = conn.cursor()
        cur.execute(sql, binds)
        return cur.fetchall()

    def _wanted_table(self, table: str) -> bool:
        return self.tables_filter is None or table.upper() in self.tables_filter

    def _ddl(self, kind: str, name: str) -> str:
        (v,), = self._q(self.src, "SELECT DBMS_METADATA.GET_DDL(:k, :n, :o) FROM dual",
                        k=kind, n=name, o=self.S)
        return remap_schema(_read(v).strip(), self.S, self.T)

    def _set_metadata_transforms(self) -> None:
        self.src.cursor().execute("""
            BEGIN
              DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'SEGMENT_ATTRIBUTES', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'EMIT_SCHEMA', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'CONSTRAINTS', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'REF_CONSTRAINTS', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'SQLTERMINATOR', FALSE);
              DBMS_METADATA.SET_TRANSFORM_PARAM(DBMS_METADATA.SESSION_TRANSFORM, 'PRETTY', TRUE);
            END;""")

    # ── catalog → DDL list ───────────────────────────────────────────────
    def extract(self) -> List[DDLItem]:
        self._set_metadata_transforms()
        S, out = self.S, []
        nc = self.result.not_copied

        def add(stage, kind, name, getter, table=""):
            try:
                sql = getter()
            except Exception as e:
                nc.append(f"{kind} {name} (DDL not readable: {str(e).splitlines()[0]})")
                return
            out.append(DDLItem(stage, kind, name, sql, table))

        # Tables that are storage for something else are not copied as tables.
        skip_tables = {r[0] for r in self._q(self.src, """
            SELECT mview_name FROM all_mviews WHERE owner = :o
            UNION SELECT log_table FROM all_mview_logs WHERE log_owner = :o
            UNION SELECT queue_table FROM all_queue_tables WHERE owner = :o
            UNION SELECT table_name FROM all_nested_tables WHERE owner = :o""", o=S)}
        tables = [r for r in self._q(self.src, """
            SELECT table_name, temporary, iot_type FROM all_tables
            WHERE owner = :o AND dropped = 'NO' AND secondary = 'N'
              AND table_name NOT LIKE 'BIN$%' AND table_name NOT LIKE 'DR$%'
              AND table_name NOT LIKE 'AQ$%' AND table_name NOT LIKE 'SYS\\_%' ESCAPE '\\'
              AND (iot_type IS NULL OR iot_type = 'IOT')
            ORDER BY table_name""", o=S)
            if r[0] not in skip_tables and self._wanted_table(r[0])]
        self._tables = [t for t, _tmp, _iot in tables]
        self._temporary = {t for t, tmp, _ in tables if tmp == "Y"}
        self._iot = {t for t, _tmp, iot in tables if iot == "IOT"}

        identity_seqs = {r[0] for r in self._q(self.src,
            "SELECT sequence_name FROM all_tab_identity_cols WHERE owner = :o", o=S)}
        for (name,) in self._q(self.src, "SELECT sequence_name FROM all_sequences "
                                         "WHERE sequence_owner = :o ORDER BY 1", o=S):
            if name not in identity_seqs:
                add("sequence", "sequence", name, lambda n=name: self._ddl("SEQUENCE", n))

        for name, typecode in self._q(self.src, """
                SELECT type_name, typecode FROM all_types WHERE owner = :o
                ORDER BY type_name""", o=S):
            add("type", "type", name, lambda n=name: self._ddl("TYPE_SPEC", n))
        for (name,) in self._q(self.src, """
                SELECT DISTINCT name FROM all_source WHERE owner = :o AND type = 'TYPE BODY'""", o=S):
            add("type_body", "type body", name, lambda n=name: self._ddl("TYPE_BODY", n))

        for t in self._tables:
            # An index-organized table needs its primary key in the CREATE.
            if t in self._iot:
                def iot_ddl(n=t):
                    self.src.cursor().execute("BEGIN DBMS_METADATA.SET_TRANSFORM_PARAM("
                                              "DBMS_METADATA.SESSION_TRANSFORM, 'CONSTRAINTS', TRUE); END;")
                    try:
                        return self._ddl("TABLE", n)
                    finally:
                        self.src.cursor().execute("BEGIN DBMS_METADATA.SET_TRANSFORM_PARAM("
                                                  "DBMS_METADATA.SESSION_TRANSFORM, 'CONSTRAINTS', FALSE); END;")
                add("table", "table", t, iot_ddl, t)
            else:
                add("table", "table", t, lambda n=t: self._ddl("TABLE", n), t)

        # Constraints: NOT NULL before the rest; PK/UK/CHECK after the indexes
        # (an existing index on the key is then used, as Data Pump does).
        cons = self._q(self.src, """
            SELECT c.constraint_name, c.constraint_type, c.table_name, c.search_condition_vc,
                   c.generated, c.status, c.index_name
            FROM all_constraints c
            WHERE c.owner = :o AND c.constraint_type IN ('P', 'U', 'C', 'R')
              AND c.table_name NOT LIKE 'BIN$%'
            ORDER BY c.table_name, c.constraint_name""", o=S)
        for name, ctype, table, cond, generated, status, _idx in cons:
            if table not in self._tables:
                continue
            if ctype in ("P",) and table in self._iot:
                continue                          # created with the table
            if ctype == "C" and generated == "GENERATED NAME" and cond and \
                    re.fullmatch(r'"[^"]+" IS NOT NULL', cond.strip()):
                col = cond.strip()[:-len(" IS NOT NULL")]
                dis = "" if status == "ENABLED" else " DISABLE"
                out.append(DDLItem("notnull", "not null", f"{table}.{col}",
                                   f"ALTER TABLE {qi(table)} MODIFY ({col} NOT NULL{dis})", table))
                continue
            kind, getter = ("fk", "REF_CONSTRAINT") if ctype == "R" else ("constraint", "CONSTRAINT")
            add(kind, "foreign key" if ctype == "R" else "constraint", f"{table}.{name}",
                lambda n=name, g=getter: self._ddl(g, n), table)

        for name, table, itype, generated in self._q(self.src, """
                SELECT index_name, table_name, index_type, generated FROM all_indexes
                WHERE owner = :o AND table_owner = :o AND index_type NOT IN ('LOB', 'IOT - TOP')
                  AND dropped = 'NO' ORDER BY index_name""", o=S):
            if table not in self._tables:
                continue
            if itype == "DOMAIN":
                nc.append(f"domain index {name} on {table}")
                continue
            if generated == "Y":
                continue                          # re-created by its constraint
            add("index", "index", name, lambda n=name: self._ddl("INDEX", n), table)

        for (name,) in self._q(self.src, "SELECT view_name FROM all_views WHERE owner = :o "
                                         "ORDER BY 1", o=S):
            add("view", "view", name, lambda n=name: self._ddl("VIEW", n))
        for (name,) in self._q(self.src, "SELECT mview_name FROM all_mviews WHERE owner = :o", o=S):
            add("mview", "materialized view", name,
                lambda n=name: self._ddl("MATERIALIZED_VIEW", n))
        for (name,) in self._q(self.src, "SELECT synonym_name FROM all_synonyms WHERE owner = :o "
                                         "AND db_link IS NULL", o=S):
            add("synonym", "synonym", name, lambda n=name: self._ddl("SYNONYM", n))

        code = self._q(self.src, """
            SELECT object_name, object_type FROM all_objects WHERE owner = :o
              AND object_type IN ('PACKAGE', 'PACKAGE BODY', 'PROCEDURE', 'FUNCTION')
            ORDER BY object_name""", o=S)
        for name, otype in code:
            if otype == "PACKAGE":
                add("code_spec", "package", name, lambda n=name: self._ddl("PACKAGE_SPEC", n))
            elif otype == "PACKAGE BODY":
                add("code_body", "package body", name, lambda n=name: self._ddl("PACKAGE_BODY", n))
            else:
                add("code", otype.lower(), name, lambda n=name, k=otype: self._ddl(k, n))

        for name, table in self._q(self.src, """
                SELECT trigger_name, table_name FROM all_triggers WHERE owner = :o
                ORDER BY trigger_name""", o=S):
            if table and table not in self._tables and self.tables_filter is not None:
                continue
            try:
                parts = split_trigger_ddl(self._ddl("TRIGGER", name))
            except Exception as e:
                nc.append(f"trigger {name} (DDL not readable: {str(e).splitlines()[0]})")
                continue
            for i, part in enumerate(parts):
                out.append(DDLItem("trigger", "trigger", name if i == 0 else f"{name} (state)",
                                   part, table or ""))

        for table, ttype, text in self._q(self.src, """
                SELECT table_name, table_type, comments FROM all_tab_comments
                WHERE owner = :o AND comments IS NOT NULL""", o=S):
            if ttype == "TABLE" and table not in self._tables:
                continue
            what = "TABLE" if ttype in ("TABLE", "VIEW") else "MATERIALIZED VIEW"
            out.append(DDLItem("comment", "comment", table,
                               f"COMMENT ON {what} {qi(table)} IS '{text.replace(chr(39), chr(39) * 2)}'",
                               table if ttype == "TABLE" else ""))
        for table, col, text in self._q(self.src, """
                SELECT table_name, column_name, comments FROM all_col_comments
                WHERE owner = :o AND comments IS NOT NULL""", o=S):
            if table in skip_tables or (table not in self._tables and
                                        not self._q(self.src, "SELECT 1 FROM all_views WHERE owner = :o "
                                                    "AND view_name = :v", o=S, v=table)):
                continue
            out.append(DDLItem("comment", "comment", f"{table}.{col}",
                               f"COMMENT ON COLUMN {qi(table)}.{qi(col)} IS "
                               f"'{text.replace(chr(39), chr(39) * 2)}'", table))

        # Not copied — said out loud.
        try:
            granted = [g for g in self._q(
                self.src,
                "SELECT grantee, privilege, table_name FROM all_tab_privs "
                "WHERE grantor = :o", o=S)
                if not is_oracle_internal_grant(g[0], g[1], g[2], S)]
            if granted:
                nc.append(f"{len(granted)} object grants")
        except Exception:
            pass

        for what, sql in (
                ("database links", "SELECT COUNT(*) FROM all_db_links WHERE owner = :o"),
                ("scheduler jobs", "SELECT COUNT(*) FROM all_scheduler_jobs WHERE owner = :o"),
                ("queues", "SELECT COUNT(*) FROM all_queues WHERE owner = :o")):
            try:
                (n,), = self._q(self.src, sql, o=S)
            except Exception:
                n = 0
            if n:
                nc.append(f"{n} {what}")
        out.sort(key=lambda d: _STAGES.index(d.stage))
        return out

    # ── DDL apply ────────────────────────────────────────────────────────
    def _target_session(self, conn) -> None:
        conn.cursor().execute(f"ALTER SESSION SET CURRENT_SCHEMA = {qi(self.T)}")

    def apply(self, items: List[DDLItem]) -> List[Tuple[DDLItem, str]]:
        """Run DDL in order; failures are retried after the rest of their
        group (dependency order inside a group is not known up front)."""
        self._target_session(self.tgt)
        cur = self.tgt.cursor()
        failed_all = []
        for stage in _STAGES:
            pending = [d for d in items if d.stage == stage]
            errors: dict = {}
            while pending:
                failed = []
                for d in pending:
                    try:
                        cur.execute(d.sql)
                        errors.pop(id(d), None)
                    except Exception as e:
                        msg = str(e).strip().splitlines()[0]
                        # ORA-00955 name already used / ORA-02260 table can have only one PK /
                        # ORA-02261 unique key exists / ORA-01442 already NOT NULL
                        if msg.startswith(("ORA-00955", "ORA-02260", "ORA-02261", "ORA-01442",
                                           "ORA-02275", "ORA-01408")):
                            errors.pop(id(d), None)
                            continue
                        errors[id(d)] = msg
                        failed.append(d)
                if len(failed) == len(pending):
                    break
                pending = failed
            failed_all.extend((d, errors[id(d)]) for d in pending)
        return failed_all

    # ── data ─────────────────────────────────────────────────────────────
    def _same_database(self) -> bool:
        if self.force_client:
            return False
        q = ("SELECT SYS_CONTEXT('USERENV', 'DB_UNIQUE_NAME') || '/' || "
             "SYS_CONTEXT('USERENV', 'CON_NAME') FROM dual")
        try:
            same = self._q(self.src, q)[0][0] == self._q(self.tgt, q)[0][0]
            if same:
                # the target session must be able to read the source schema
                self._q(self.tgt, f"SELECT 1 FROM {qi(self.S)}.{qi(self._tables[0])} WHERE 1 = 0") \
                    if self._tables else None
            return same
        except Exception:
            return False

    def _columns(self, table: str):
        """[(name, data_type, virtual, identity_generation)] of loadable columns."""
        ident = dict(self._q(self.src, """
            SELECT column_name, generation_type FROM all_tab_identity_cols
            WHERE owner = :o AND table_name = :t""", o=self.S, t=table))
        cols = []
        for name, dtype, virt, hidden in self._q(self.src, """
                SELECT column_name, data_type, virtual_column, hidden_column FROM all_tab_cols
                WHERE owner = :o AND table_name = :t AND user_generated = 'YES'
                ORDER BY column_id""", o=self.S, t=table):
            if virt == "YES":
                continue
            cols.append((name, dtype, ident.get(name)))
        return cols

    def _load_table(self, table: str, same_db: bool) -> int:
        cols = self._columns(table)
        if not cols:
            return 0
        tcur = self.tgt.cursor()
        always = [c for c, _t, gen in cols if gen == "ALWAYS"]
        for c in always:
            tcur.execute(f"ALTER TABLE {qi(table)} MODIFY ({qi(c)} GENERATED BY DEFAULT AS IDENTITY)")
        restore = self._nologging_on(table) if self.nologging else []
        try:
            has_long = any(t in ("LONG", "LONG RAW") for _c, t, _g in cols)
            if same_db and not has_long:
                self.result.method[table] = "server"
                names = ", ".join(qi(c) for c, _t, _g in cols)
                tcur.execute(f"INSERT /*+ APPEND */ INTO {qi(table)} ({names}) "
                             f"SELECT {names} FROM {qi(self.S)}.{qi(table)}{self.where}")
                n = tcur.rowcount
                self.tgt.commit()
                return n
            self.result.method[table] = "client"
            return self._client_copy(table, cols)
        finally:
            for c in always:
                tcur.execute(f"ALTER TABLE {qi(table)} MODIFY ({qi(c)} GENERATED ALWAYS AS IDENTITY)")
            for stmt in restore:
                tcur.execute(stmt)

    # ── client-side wire format (cross-database path, day-wise sync) ──────
    @staticmethod
    def _check_wireable(cols) -> None:
        unsupported = [c for c, t, _g in cols
                       if not re.match(r"^(NUMBER|FLOAT|BINARY_|VARCHAR2|NVARCHAR2|CHAR|NCHAR|"
                                       r"CLOB|NCLOB|BLOB|RAW|LONG|DATE|TIMESTAMP|INTERVAL|ROWID|"
                                       r"UROWID|BFILE|XMLTYPE)", t)]
        if unsupported:
            raise RuntimeError(f"columns of user-defined types need the same-database path: "
                               f"{', '.join(unsupported)}")

    @staticmethod
    def _wire(cols):
        """One SELECT expression and one VALUES expression per column, with
        named binds: v<i> for the value, d<i>/f<i> for a BFILE's directory and
        file name. Timestamps / intervals travel as text under identical NLS
        masks; numbers as text (no float rounding)."""
        sel, exprs = [], []
        for i, (c, t, _g) in enumerate(cols):
            q = qi(c)
            if t == "BFILE":
                sel.append(q)
                exprs.append(f"CASE WHEN :d{i} IS NULL THEN NULL ELSE BFILENAME(:d{i}, :f{i}) END")
            elif t == "XMLTYPE":
                sel.append(f"CASE WHEN {q} IS NULL THEN NULL ELSE XMLSERIALIZE(CONTENT {q} AS CLOB) END")
                exprs.append(f"CASE WHEN :v{i} IS NULL THEN NULL ELSE XMLTYPE(:v{i}) END")
            elif _TEXT_TYPES.match(t):
                sel.append(f"TO_CHAR({q})")
                exprs.append(f":v{i}")
            elif t in ("ROWID", "UROWID"):
                sel.append(f"CAST({q} AS VARCHAR2(4000))")
                exprs.append(f":v{i}")
            else:
                sel.append(q)
                exprs.append(f":v{i}")
        return sel, exprs

    def _open_source(self, table: str, sel: List[str], where: str = "", binds=None):
        import oracledb

        for conn in (self.src, self.tgt):
            for k, v in _NLS.items():
                conn.cursor().execute(f"ALTER SESSION SET {k} = '{v}'")
        scur = self.src.cursor()
        scur.arraysize = self.batch_rows
        scur.prefetchrows = self.batch_rows + 1

        def handler(cursor, metadata):
            if metadata.type_code in (oracledb.DB_TYPE_CLOB, oracledb.DB_TYPE_NCLOB):
                return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
            if metadata.type_code is oracledb.DB_TYPE_BLOB:
                return cursor.var(oracledb.DB_TYPE_LONG_RAW, arraysize=cursor.arraysize)
            if metadata.type_code is oracledb.DB_TYPE_NUMBER:
                return cursor.var(oracledb.DB_TYPE_VARCHAR, arraysize=cursor.arraysize,
                                  outconverter=lambda v: v)
        scur.outputtypehandler = handler
        scur.execute(f"SELECT {', '.join(sel)} FROM {qi(self.S)}.{qi(table)}{where}", binds or {})
        return scur

    @staticmethod
    def _row_binds(row, cols) -> dict:
        binds = {}
        for i, ((_c, t, _g), v) in enumerate(zip(cols, row)):
            if t == "BFILE":
                binds[f"d{i}"], binds[f"f{i}"] = v.getfilename() if v is not None else (None, None)
            else:
                binds[f"v{i}"] = v
        return binds

    def _client_copy(self, table: str, cols) -> int:
        self._check_wireable(cols)
        sel, exprs = self._wire(cols)
        names = ", ".join(qi(c) for c, _t, _g in cols)
        hint = "/*+ APPEND_VALUES */ " if self.nologging else ""   # direct path: NOLOGGING applies
        insert = f"INSERT {hint}INTO {qi(table)} ({names}) VALUES ({', '.join(exprs)})"
        scur = self._open_source(table, sel, self.where)
        tcur = self.tgt.cursor()
        total = 0
        while True:
            rows = scur.fetchmany(self.batch_rows)
            if not rows:
                break
            tcur.executemany(insert, [self._row_binds(r, cols) for r in rows])
            total += len(rows)
            self.tgt.commit()
        return total

    # ── day-wise (incremental by a date column) ──────────────────────────
    def sync_changed(self, table: str, ts_column: str, since: Optional[str] = None):
        """Copy the rows of ``table`` changed since the watermark ``since``
        (text in the session's NLS mask, e.g. '2026-10-21 00:00:00'): new rows
        are inserted, rows already on the target are updated by primary key.
        ``>=`` re-reads the boundary so a row committed later with a timestamp
        equal to the watermark is not missed (the write is idempotent).
        Deletes on the source are not seen by a timestamp — use CDC for those.
        Returns (rows_written, new_watermark)."""
        table, ts_column = table.upper(), ts_column.upper()
        self._target_session(self.tgt)
        cols = self._columns(table)
        self._check_wireable(cols)
        names = [c for c, _t, _g in cols]
        if ts_column not in names:
            raise ValueError(f"{table} has no column {ts_column}")
        pk = [r[0] for r in self._q(self.src, """
            SELECT cc.column_name FROM all_constraints c
            JOIN all_cons_columns cc ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name
            WHERE c.owner = :o AND c.table_name = :t AND c.constraint_type = 'P'
            ORDER BY cc.position""", o=self.S, t=table)]
        if not pk:
            raise ValueError(f"{table} has no primary key — day-wise sync needs one to update rows")
        sel, exprs = self._wire(cols)
        sel.append(f"TO_CHAR({qi(ts_column)})")              # watermark, in the NLS mask
        insert = (f"INSERT INTO {qi(table)} ({', '.join(qi(c) for c in names)}) "
                  f"VALUES ({', '.join(exprs)})")
        set_part = ", ".join(f"{qi(c)} = {e}" for c, e in zip(names, exprs) if c not in pk)
        where_part = " AND ".join(f"{qi(c)} = {exprs[names.index(c)]}" for c in pk)
        update = f"UPDATE {qi(table)} SET {set_part} WHERE {where_part}" if set_part else None
        where = f" WHERE {qi(ts_column)} >= :since" if since else ""
        scur = self._open_source(table, sel, where + " ORDER BY " + qi(ts_column),
                                 {"since": since} if since else None)
        tcur = self.tgt.cursor()
        always = [c for c, _t, gen in cols if gen == "ALWAYS"]
        for c in always:
            tcur.execute(f"ALTER TABLE {qi(table)} MODIFY ({qi(c)} GENERATED BY DEFAULT AS IDENTITY)")
        total, mark = 0, since
        try:
            while True:
                rows = scur.fetchmany(self.batch_rows)
                if not rows:
                    break
                batch = [self._row_binds(r[:-1], cols) for r in rows]
                tcur.executemany(insert, batch, batcherrors=True)
                dup = []
                for err in tcur.getbatcherrors():
                    if err.code != 1:
                        raise RuntimeError(f"{table}: ORA-{err.code:05d}: {err.message}")
                    dup.append(batch[err.offset])
                if dup and update:
                    tcur.executemany(update, dup)
                self.tgt.commit()
                total += len(rows)
                mark = rows[-1][-1] or mark
        finally:
            for c in always:
                tcur.execute(f"ALTER TABLE {qi(table)} MODIFY ({qi(c)} GENERATED ALWAYS AS IDENTITY)")
        return total, mark

    def _nologging_on(self, table: str) -> List[str]:
        """Switch a target table and its LOB segments to NOLOGGING; returns
        the statements that put back exactly what was there."""
        cur = self.tgt.cursor()
        rows = self._q(self.tgt, "SELECT NVL(logging, 'YES') FROM all_tables "
                                 "WHERE owner = :o AND table_name = :t", o=self.T, t=table)
        logging = rows[0][0] if rows else "YES"
        restore = []
        if logging != "NO":
            cur.execute(f"ALTER TABLE {qi(table)} NOLOGGING")
            restore.append(f"ALTER TABLE {qi(table)} LOGGING")
        for col, cache, lg in self._q(self.tgt, """
                SELECT column_name, cache, logging FROM all_lobs
                WHERE owner = :o AND table_name = :t""", o=self.T, t=table):
            if lg == "NO":
                continue
            cache_kw = {"YES": "CACHE", "CACHEREADS": "CACHE READS"}.get(cache, "NOCACHE")
            # NOLOGGING needs NOCACHE or CACHE READS
            off = "CACHE READS" if cache_kw == "CACHE READS" else "NOCACHE"
            cur.execute(f"ALTER TABLE {qi(table)} MODIFY LOB ({qi(col)}) ({off} NOLOGGING)")
            restore.append(f"ALTER TABLE {qi(table)} MODIFY LOB ({qi(col)}) ({cache_kw} LOGGING)")
        return restore

    def preflight(self) -> None:
        """Say up front how much redo the load will archive, and whether it fits."""
        r = self.result
        try:
            (mode, force), = self._q(self.tgt, "SELECT log_mode, force_logging FROM v$database")
        except Exception:
            return                                   # no access to v$database: nothing to say
        size = 0
        for sql in ("SELECT NVL(SUM(bytes), 0) FROM dba_segments WHERE owner = :o",
                    "SELECT NVL(SUM(bytes), 0) FROM user_segments WHERE :o IS NOT NULL"):
            try:
                (size,), = self._q(self.src, sql, o=self.S)
                break
            except Exception:
                continue
        gb = size / 1024 ** 3
        if mode != "ARCHIVELOG":
            return
        if self.nologging and force == "YES":
            r.warnings.append("the target database is in FORCE LOGGING mode — NOLOGGING has no "
                              f"effect; the load archives about {gb:.1f} GB of redo")
        elif not self.nologging:
            r.warnings.append(f"the target database is in ARCHIVELOG mode — loading ~{gb:.1f} GB "
                              f"archives about as much redo again; make sure the archive "
                              f"destination has room (or load with NOLOGGING and back up after)")
        try:
            (limit, used, reclaim), = self._q(self.tgt, """
                SELECT space_limit, space_used, space_reclaimable FROM v$recovery_file_dest""")
            free = (limit or 0) - (used or 0) + (reclaim or 0)
            if limit and not self.nologging and free < size:
                r.warnings.append(f"the recovery area has {free / 1024 ** 3:.1f} GB free for "
                                  f"~{gb:.1f} GB of redo — the archiver will stop the database")
        except Exception:
            pass
        for w in r.warnings:
            self.log(f"[O2O] WARNING: {w}")

    def _restore_positions(self) -> None:
        """Identity columns and sequences continue where the source is now."""
        cur = self.tgt.cursor()
        for table, col, gen, seq in self._q(self.src, """
                SELECT table_name, column_name, generation_type, sequence_name
                FROM all_tab_identity_cols WHERE owner = :o""", o=self.S):
            if table not in self._tables:
                continue
            (nxt,), = self._q(self.src, "SELECT last_number FROM all_sequences "
                                        "WHERE sequence_owner = :o AND sequence_name = :s",
                              o=self.S, s=seq)
            how = "ALWAYS" if gen == "ALWAYS" else "BY DEFAULT ON NULL" if gen == "BY DEFAULT ON NULL" \
                else "BY DEFAULT"
            try:
                cur.execute(f"ALTER TABLE {qi(table)} MODIFY ({qi(col)} GENERATED {how} "
                            f"AS IDENTITY (START WITH {nxt}))")
            except Exception as e:
                self.result.errors.append(f"identity {table}.{col}: {e}")
        for name, last in self._q(self.src, """
                SELECT sequence_name, last_number FROM all_sequences WHERE sequence_owner = :o
                  AND sequence_name NOT IN (SELECT sequence_name FROM all_tab_identity_cols
                                            WHERE owner = :o)""", o=self.S):
            try:
                cur.execute(f"ALTER SEQUENCE {qi(name)} RESTART START WITH {last}")
            except Exception as e:
                self.result.errors.append(f"sequence {name}: {e}")

    # ── verification ─────────────────────────────────────────────────────
    def _fingerprint(self, conn, owner: str, table: str, cols, where: str = "") -> tuple:
        exprs = ["COUNT(*)"]
        for c, t, _g in cols:
            q = qi(c)
            if t in ("LONG", "LONG RAW", "BFILE"):
                continue
            if t in ("CLOB", "NCLOB"):
                e = f"DBMS_LOB.GETLENGTH({q}) || ':' || DBMS_LOB.SUBSTR({q}, 2000, 1)"
            elif t == "BLOB":
                e = f"DBMS_LOB.GETLENGTH({q}) || ':' || RAWTOHEX(DBMS_LOB.SUBSTR({q}, 1000, 1))"
            elif t == "XMLTYPE":
                e = f"DBMS_LOB.SUBSTR(XMLSERIALIZE(CONTENT {q} AS CLOB), 2000, 1)"
            elif _TEXT_TYPES.match(t) or t == "DATE":
                e = f"TO_CHAR({q})"
            elif t in ("ROWID", "UROWID"):
                e = f"CAST({q} AS VARCHAR2(4000))"
            else:
                e = q
            exprs.append(f"SUM(NVL(ORA_HASH({e}), 0))")
        for k, v in _NLS.items():
            conn.cursor().execute(f"ALTER SESSION SET {k} = '{v}'")
        return tuple(self._q(conn, f"SELECT {', '.join(exprs)} FROM {qi(owner)}.{qi(table)}{where}")[0])

    def _verify(self) -> None:
        for t in self._tables:
            if t in self._temporary:
                continue
            cols = self._columns(t)
            try:
                a = self._fingerprint(self.src, self.S, t, cols, self.where)
                b = self._fingerprint(self.tgt, self.T, t, cols)
                self.result.verified[t] = a == b
                if a != b:
                    self.result.errors.append(f"{t}: content differs (source {a[0]:,} rows, "
                                              f"target {b[0]:,} rows)")
            except Exception as e:
                self.result.verified[t] = False
                self.result.errors.append(f"{t}: verification failed: {str(e).splitlines()[0]}")

    # ── run ──────────────────────────────────────────────────────────────
    def run(self) -> OraCopyResult:
        # One INSERT … SELECT of a multi-GB LOB table, or the fingerprint of
        # it, runs far longer than a connector's per-call timeout (300 s by
        # default — it cut the 13 GB AUDIT_LOG copy off). Lift it for the
        # copy and put it back afterwards.
        saved = [(c, getattr(c, "call_timeout", 0)) for c in (self.src, self.tgt)]
        for c, _ in saved:
            try:
                c.call_timeout = 0
            except Exception:
                pass
        try:
            return self._run()
        finally:
            for c, ms in saved:
                try:
                    c.call_timeout = ms
                except Exception:
                    pass

    def _run(self) -> OraCopyResult:
        t0 = time.monotonic()
        r = self.result
        self.log(f"[O2O] Reading {self.S} with DBMS_METADATA…")
        items = self.extract()
        self.log(f"[O2O] {len(items)} DDL statements, {len(self._tables)} tables")

        pre = [d for d in items if d.stage in _PRE]
        post = [d for d in items if d.stage not in _PRE]
        for d, err in self.apply(pre):
            r.errors.append(f"{d.kind} {d.name}: {err}")
            r.ddl_failed += 1

        if self.with_data:
            self.preflight()
        same_db = self._same_database()
        self.log(f"[O2O] Loading data — "
                 f"{'server-side INSERT … SELECT (same database)' if same_db else 'array copy'}")
        self._target_session(self.tgt)
        for t in self._tables:
            if t in self._temporary or not self.with_data:
                r.tables_ok += 1
                continue
            try:
                n = self._load_table(t, same_db)
                r.total_rows += n
                r.tables_ok += 1
                if self.on_table:
                    self.on_table(t, n, "OK")
            except Exception as e:
                self.tgt.rollback()
                r.tables_err += 1
                r.errors.append(f"{t}: load failed: {str(e).splitlines()[0]}")
                if self.on_table:
                    self.on_table(t, 0, str(e).splitlines()[0])

        self.log("[O2O] Indexes, constraints, views, code, triggers, comments…")
        for d, err in self.apply(post):
            r.errors.append(f"{d.kind} {d.name}: {err}")
            r.ddl_failed += 1
        self._restore_positions()

        self.log("[O2O] Recompiling the target schema…")
        try:
            self.tgt.cursor().execute(
                "BEGIN DBMS_UTILITY.COMPILE_SCHEMA(schema => :s, compile_all => FALSE); END;",
                s=self.T)
        except Exception as e:
            r.errors.append(f"recompile: {str(e).splitlines()[0]}")
        r.invalid_after = [f"{t} {n}" for n, t in self._q(self.tgt, """
            SELECT object_name, object_type FROM all_objects
            WHERE owner = :o AND status <> 'VALID' ORDER BY 2, 1""", o=self.T)]

        if self.verify:
            self.log("[O2O] Verifying row counts and column fingerprints…")
            self._verify()
        r.elapsed_s = time.monotonic() - t0
        self.log(f"[O2O] {r.summary()}")
        return r
