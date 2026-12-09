"""
PL/SQL → PL/pgSQL Transpiler
Converts Oracle stored procedures, functions, packages, and anonymous blocks
to PostgreSQL-compatible PL/pgSQL.

Strategy:
  1. Try sqlglot first (handles DML inside routines well)
  2. Apply 50+ Oracle-specific regex / AST transformations
  3. Return TranspileResult with converted code + warnings
"""
from __future__ import annotations

import os
import re
import textwrap
from dataclasses import dataclass, field
from typing import Optional

from loguru import logger
from schema.null_concat import null_tolerant_concat
from schema.ora_date import SYSDATE_CLOCK, cast_as_date, sysdate
from schema.spatial_map import convert_spatial

# ── Result ────────────────────────────────────────────────────────────────────

@dataclass
class TranspileResult:
    original: str
    converted: str
    warnings: list[str] = field(default_factory=list)
    object_type: str = "unknown"   # procedure / function / package / block
    object_name: str = ""
    #: Constructs left in the output that PL/pgSQL cannot express (a GOTO
    #: with no structured equivalent, a compound trigger). Output carrying a
    #: blocker is not a conversion — it is a draft for a person — so it is
    #: reported as needing review instead of being sent to the server to fail
    #: with a syntax error that names the symptom, not the cause.
    blockers: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        return bool(self.converted.strip()) and not self.blockers

    def __str__(self) -> str:
        lines = [self.converted]
        for w in self.warnings:
            lines.append(f"-- WARNING: {w}")
        return "\n".join(lines)


# Text with balanced parentheses up to five levels deep (a parameter's
# DEFAULT LAST_DAY(ADD_MONTHS(TRUNC(SYSDATE), -1)) nests three).
_BALANCED = r"[^()]*"
for _ in range(5):
    _BALANCED = rf"(?:[^()]|\({_BALANCED}\))*"


# ── Main transpiler ───────────────────────────────────────────────────────────

class PLSQLTranspiler:
    """
    Convert Oracle PL/SQL to PostgreSQL PL/pgSQL.

    Usage::

        t = PLSQLTranspiler()
        result = t.transpile(oracle_source)
        print(result.converted)

    ``type_catalog`` ({NAME: schema.type_converter.TypeInfo}) lists the
    schema's Oracle object/collection types; with it, constructors, BULK
    COLLECT, collection methods and collection-returning functions convert.
    """

    def __init__(self, type_catalog: Optional[dict] = None,
                 txn_procedures: Optional[set] = None,
                 oracle_version: tuple = (19, 0), ccflags: Optional[dict] = None,
                 synonyms: Optional[dict] = None, package_exceptions: Optional[dict] = None):
        # Conditional compilation ($IF) is resolved for the source database's
        # version and the unit's PLSQL_CCFLAGS (schema/cond_compile.py).
        self.oracle_version, self.ccflags = oracle_version, ccflags
        # {"PKG.E_NAME": "-20101" | None}: exceptions declared in package specs
        # (PackageConverter.exceptions_by_package), referenced as pkg.e_name.
        self.package_exceptions = dict(package_exceptions or {})
        # {PKG: {"consts": ..., "vars": ...}} of every package spec
        # (PackageConverter.state_by_package): pkg.c_x / pkg.g_x elsewhere.
        self.package_state: dict = {}
        # {PKG: (type sources, rename)} (PackageConverter.types_by_package).
        self.package_types: dict = {}
        # (TABLE, COLUMN) -> PostgreSQL type, for collections of t.c%TYPE.
        self.column_resolver = None
        # {NAME | PKG.NAME: return type} of PIPELINED functions: TABLE(f(...)).
        self.pipelined: dict = {}
        # Names of the source's packages: pkg.f(...) is a call, not a method.
        self.package_names: set = set()
        # Database links that point back to the source database and schema
        # (obj@link is then the local object): PLSQLTranspiler.loopback_links_of.
        self.loopback_links: set = set()
        #: Oracle's NULL-tolerant || as concat(...) (routines, views) or as
        #: IMMUTABLE coalesce(x::text, '') || ... (generated columns)
        self.concat_style: str = "concat"
        # Sequence / routine / package synonyms: {NAME: (kind, target)}
        # (schema/synonyms.py code_map); table synonyms become views.
        self.synonyms = dict(synonyms or {})
        self._cc_blockers: list[str] = []
        self.types = {k.upper(): v for k, v in (type_catalog or {}).items()}
        # Oracle's own index-by collection types (DBMS_SQL.NUMBER_TABLE, ...):
        # arrays of the element type.
        from schema.type_converter import TypeInfo
        for n, elem in self._BUILTIN_COLLECTIONS.items():
            self.types.setdefault(n, TypeInfo(n, "collection", elem=elem, index_by="BINARY_INTEGER"))
        # Oracle procedures that COMMIT/ROLLBACK, directly or through a callee
        # (see txn_procedures()): they become PROCEDUREs and are CALLed.
        self.txn_procs = {n.upper() for n in (txn_procedures or ())}

    #: DBMS_SQL / DBMS_UTILITY collection types → element type.
    _BUILTIN_COLLECTIONS = {
        "NUMBER_TABLE": "NUMBER", "VARCHAR2_TABLE": "VARCHAR2(4000)", "VARCHAR2A": "VARCHAR2(32767)",
        "DATE_TABLE": "DATE", "CLOB_TABLE": "CLOB", "BLOB_TABLE": "BLOB",
        "TIMESTAMP_TABLE": "TIMESTAMP", "UNCL_ARRAY": "VARCHAR2(227)",
        # DESCRIBE_COLUMNS results (compat pack's dbms_sql.desc_rec)
        "DESC_TAB": "DBMS_SQL.DESC_REC", "DESC_TAB2": "DBMS_SQL.DESC_REC", "DESC_TAB3": "DBMS_SQL.DESC_REC",
    }

    #: SQL*Plus's statement terminator: a line holding only "/" after the
    #: object. It is a client command, not PL/SQL, and every Oracle script and
    #: DDL export ends objects with it; left in, it lands inside the
    #: dollar-quoted body as "/;" and PostgreSQL rejects the function. A lone
    #: "/" line is never valid PL/SQL (division needs operands), so only the
    #: trailing terminator is removed.
    _SQLPLUS_TERMINATOR = re.compile(r"(?:\n[ \t]*/[ \t]*)+\Z")

    def transpile(self, source: str) -> TranspileResult:
        result = self._transpile(source)
        if self.package_state and result.converted:
            result.converted = self.package_state_refs(result.converted, self.package_state)
        return result

    @staticmethod
    def package_state_refs(text: str, package_state: dict, own: str = "") -> str:
        """``pkg.c_name`` (a spec constant) → ``pkg__c_name()``; ``pkg.g_name``
        (a spec variable) read → its session setting, ``pkg.g_name := x;`` →
        ``PERFORM set_config(...)``. ``package_state`` is
        PackageConverter.state_by_package(): {PKG: {"consts": {C: pg_type},
        "vars": {V: (pg_type, default)}}}. Applied to converted text: the
        transpiler leaves qualified names it does not know alone."""
        from schema.savepoints import _mask
        for pkg, st in (package_state or {}).items():
            P = re.escape(pkg)
            for v, (pg_type, default) in st.get("vars", {}).items():
                key = f"{pkg.lower()}.{v.lower()}"
                read = PLSQLTranspiler.setting_read(key, pg_type, default)
                ref = rf"(?i)(?<![\w$#.]){P}\s*\.\s*{re.escape(v)}(?![\w$#])"
                text = re.sub(rf"(?im)((?:^|;|\bBEGIN\b|\bTHEN\b|\bELSE\b|\bLOOP\b)[ \t]*){P}\s*\.\s*{re.escape(v)}\s*:=\s*(.+?);",
                              lambda m, _k=key, _r=ref, _rd=read: f"{m.group(1)}PERFORM set_config('{_k}', "
                              f"({re.sub(_r, _rd, m.group(2))})::text, false);", text)
                mask = _mask(text)
                for m in reversed(list(re.finditer(ref, mask))):
                    text = text[:m.start()] + read + text[m.end():]
            for c in st.get("consts", {}):
                mask = _mask(text)
                for m in reversed(list(re.finditer(
                        rf"(?i)(?<![\w$#.]){P}\s*\.\s*{re.escape(c)}(?![\w$#])(?!\s*\()", mask))):
                    text = text[:m.start()] + f"{pkg.lower()}__{c.lower()}()" + text[m.end():]
        return text

    @staticmethod
    def setting_read(key: str, pg_type: str, default: str = "NULL") -> str:
        """Read a package variable held as a session setting."""
        d = (default or "NULL").strip()
        if d.upper() == "NULL":
            return f"NULLIF(current_setting('{key}', true), '')::{pg_type}"
        lit = (d[1:-1].replace("''", "'") if d.startswith("'") and d.endswith("'") else d).replace("'", "''")
        return f"COALESCE(NULLIF(current_setting('{key}', true), ''), '{lit}')::{pg_type}"

    #: Oracle package procedures with OUT parameters, emulated by functions
    #: that return them (schema/compat_packages.py): (call, OUT arg position,
    #: kept argument positions).
    _OUT_CALLS = {
        "DBMS_SQL.COLUMN_VALUE": (2, (0, 1, 2)), "DBMS_SQL.VARIABLE_VALUE": (2, (0, 1, 2)),
        "UTL_FILE.GET_LINE": (1, (0, 2)), "UTL_HTTP.READ_TEXT": (1, (0, 2)), "UTL_HTTP.READ_LINE": (1, (0, 2)),
    }
    _PKG_CONSTANTS = {
        "DBMS_SQL.NATIVE": "1", "DBMS_SQL.V6": "0", "DBMS_SQL.V7": "2",
        "DBMS_XMLGEN.DROP_NULLS": "0", "DBMS_XMLGEN.NULL_ATTR": "1", "DBMS_XMLGEN.EMPTY_TAG": "2",
        "UTL_TCP.CRLF": "(chr(13) || chr(10))", "UTL_HTTP.HTTP_OK": "200",
        "UTL_HTTP.HTTP_NOT_FOUND": "404", "UTL_HTTP.HTTP_INTERNAL_SERVER_ERROR": "500",
    }

    def _runtime_packages(self, src: str, warnings: list[str]) -> str:
        """Calls to Oracle packages the compatibility pack emulates at run time
        (DBMS_SQL beyond the static rewrite, DBMS_XMLGEN, UTL_FILE, UTL_SMTP,
        UTL_HTTP): OUT-parameter procedures become assignments, argument-less
        functions get their parentheses, constants and types their values."""
        if not re.search(r"(?i)\b(?:DBMS_SQL|DBMS_XMLGEN|UTL_FILE|UTL_SMTP|UTL_HTTP|UTL_TCP)\s*\.", src):
            return src
        from schema.dbms_sql import _args
        for name, val in self._PKG_CONSTANTS.items():
            pkg, mem = name.split(".")
            src = re.sub(rf"(?i)\b{pkg}\s*\.\s*{mem}\b(?!\s*\()", val, src)
        src = re.sub(r"(?i)\bDBMS_SQL\s*\.\s*OPEN_CURSOR\b(?!\s*\()", "dbms_sql.open_cursor()", src)
        src = re.sub(r"(?i)\bDBMS_SQL\s*\.\s*DESC_TAB[23]?\b", "dbms_sql.desc_rec[]", src)
        src = re.sub(r"(?i)\bDBMS_SQL\s*\.\s*DESC_REC[23]?\b", "dbms_sql.desc_rec", src)
        src = re.sub(r"(?i)\bDBMS_XMLGEN\s*\.\s*CTXHANDLE\b", "INTEGER", src)
        # DESCRIBE_COLUMNS[2|3](c, n, t) → SELECT ... INTO n, t FROM ...
        for m in reversed(list(re.finditer(r"(?i)(?:\bPERFORM\s+)?\bDBMS_SQL\s*\.\s*(DESCRIBE_COLUMNS[23]?)\s*\(", src))):
            args, end = _args(src, m.end() - 1)
            if len(args) == 3 and re.match(r"\s*;", src[end:]):
                src = (src[:m.start()] + f"SELECT col_cnt, desc_t INTO {args[1]}, {args[2]} "
                       f"FROM dbms_sql.{m.group(1).lower()}({args[0]})" + src[end:])
        # OUT-parameter procedures → v := pkg.f(other args)
        for name, (out_pos, keep) in self._OUT_CALLS.items():
            pkg, mem = name.split(".")
            for m in reversed(list(re.finditer(rf"(?i)(?:\bPERFORM\s+)?\b{pkg}\s*\.\s*{mem}\s*\(", src))):
                args, end = _args(src, m.end() - 1)
                if len(args) <= out_pos or not re.match(r"\s*;", src[end:]):
                    continue
                target = args[out_pos].strip()
                if name.startswith("DBMS_SQL"):
                    call_args = [a.strip() for a in args[:3]]
                else:
                    call_args = [args[i].strip() for i in keep if i < len(args) and i != out_pos]
                src = src[:m.start()] + f"{target} := {pkg.lower()}.{mem.lower()}({', '.join(call_args)})" + src[end:]
        if re.search(r"(?i)\bUTL_(?:SMTP|HTTP)\s*\.", src):
            warnings.append("UTL_SMTP / UTL_HTTP run through the compatibility pack: mail is queued in "
                            "utl_smtp.outbox (delivered by a sender process); HTTP needs PL/Python")
        if re.search(r"(?i)\bUTL_FILE\s*\.", src):
            warnings.append("UTL_FILE runs through the compatibility pack: directory objects map to "
                            "server paths in utl_file.directories")
        return src

    def _json_object_types(self, src: str, warnings: list[str]) -> str:
        """PL/SQL's JSON object types → jsonb (Oracle source, before the other
        transforms).

        * JSON_OBJECT_T / JSON_ARRAY_T / JSON_ELEMENT_T variables are jsonb;
          JSON_KEY_LIST a collection of VARCHAR2;
        * constructors and parse(): ``JSON_OBJECT_T()`` → ``'{}'::jsonb``,
          ``JSON_OBJECT_T.parse(x)`` / ``JSON_OBJECT_T(x)`` → ``(x)::jsonb``;
        * member procedures: ``o.put(k, v)`` → ``o := o || jsonb_build_object(k, v)``,
          ``a.append(v)``, ``o.remove(k)``, ``o.put_null(k)``;
        * member functions: get_string / get_number / get_date / get_boolean /
          get_object / get_array / get / has / get_keys / get_size /
          to_string / to_clob / stringify / is_object / is_array."""
        if not re.search(r"(?i)\bJSON_(?:OBJECT|ARRAY|ELEMENT)_T\b|\bJSON_KEY_LIST\b", src):
            return src
        jvars = {m.group(1).lower() for m in re.finditer(
            r"(?i)(?<![\w$#.])([A-Za-z_][\w$#]*)\s+(?:IN\s+(?:OUT\s+)?|OUT\s+)?(?:NOCOPY\s+)?"
            r"JSON_(?:OBJECT|ARRAY|ELEMENT)_T\b", src)}
        # JSON_KEY_LIST: a local collection of VARCHAR2 (the collection
        # machinery then handles (i) and .COUNT)
        if re.search(r"(?i)\bJSON_KEY_LIST\b", src):
            src = re.sub(r"(?i)\bJSON_KEY_LIST\b", "dbm_json_key_list", src)
            src = re.sub(r"(?is)(\b(?:IS|AS)\b)", r"\1\n  TYPE dbm_json_key_list IS TABLE OF VARCHAR2(4000);",
                         src, count=1)
        # constructors / parse
        src = re.sub(r"(?i)\bJSON_OBJECT_T\s*\(\s*\)", "'{}'::jsonb", src)
        src = re.sub(r"(?i)\bJSON_ARRAY_T\s*\(\s*\)", "'[]'::jsonb", src)
        for t in ("JSON_OBJECT_T", "JSON_ARRAY_T", "JSON_ELEMENT_T"):
            src = self._replace_calls(src, f"{t}.parse", lambda a: f"(({a})::jsonb)")
            src = self._replace_calls(src, t, lambda a: f"(({a})::jsonb)")
        src = re.sub(r"(?i)\bJSON_(?:OBJECT|ARRAY|ELEMENT)_T\b", "jsonb", src)

        from schema.dbms_sql import _args
        for v in sorted(jvars, key=len, reverse=True):
            V = re.escape(v)
            for m in reversed(list(re.finditer(rf"(?i)(?<![\w$#.]){V}\s*\.\s*([A-Za-z_]+)\s*\(", src))):
                if self._in_string_or_comment(src, m.start()):
                    continue
                meth = m.group(1).lower()
                args, end = _args(src, m.end() - 1)
                args = [a.strip() for a in args if a.strip()]
                stmt = re.match(r"\s*;", src[end:]) is not None
                a0 = args[0] if args else ""
                rep = None
                if stmt and meth == "put" and len(args) >= 2:
                    rep = f"{v} := coalesce({v}, '{{}}'::jsonb) || jsonb_build_object({a0}, {args[1]})"
                elif stmt and meth == "put_null" and args:
                    rep = f"{v} := coalesce({v}, '{{}}'::jsonb) || jsonb_build_object({a0}, NULL)"
                elif stmt and meth == "append" and args:
                    rep = f"{v} := coalesce({v}, '[]'::jsonb) || jsonb_build_array({a0})"
                elif stmt and meth == "remove" and args:
                    rep = f"{v} := {v} - ({a0})"
                elif meth == "get_string":
                    rep = f"({v} ->> {a0})"
                elif meth == "get_number":
                    rep = f"(({v} ->> {a0})::numeric)"
                elif meth in ("get_date", "get_timestamp"):
                    rep = f"(({v} ->> {a0})::timestamp)"
                elif meth == "get_boolean":
                    rep = f"(({v} ->> {a0})::boolean)"
                elif meth in ("get", "get_object", "get_array"):
                    rep = f"({v} -> {a0})"
                elif meth in ("has", "exists"):
                    rep = f"({v} ? {a0})"
                elif meth == "get_keys":
                    rep = f"ARRAY(SELECT jsonb_object_keys({v}))"
                elif meth == "get_size":
                    rep = (f"(CASE jsonb_typeof({v}) WHEN 'array' THEN jsonb_array_length({v}) "
                           f"ELSE (SELECT count(*)::int FROM jsonb_object_keys({v})) END)")
                elif meth in ("to_string", "to_clob", "stringify"):
                    rep = f"({v}::text)"
                elif meth == "is_object":
                    rep = f"(jsonb_typeof({v}) = 'object')"
                elif meth == "is_array":
                    rep = f"(jsonb_typeof({v}) = 'array')"
                if rep is not None:
                    src = src[:m.start()] + rep + src[end:]
        warnings.append("JSON_OBJECT_T / JSON_ARRAY_T variables are jsonb; their methods map to jsonb "
                        "operators and functions")
        return src

    def _select_into_assign(self, src: str) -> str:
        """``SELECT expr INTO [STRICT] v;`` with no FROM (Oracle's ``FROM DUAL``,
        dropped) → ``v := expr;`` — one row, always: the plain assignment."""
        def _fix(m: re.Match) -> str:
            expr = m.group("expr")
            if len(self._split_top_level(expr)) != 1 or re.search(r"(?i)\b(?:FROM|DISTINCT)\b",
                                                                   self._blank_literals(expr)):
                return m.group(0)
            return f"{m.group('lead')}{m.group('target')} := {expr.strip()};"
        return re.sub(r"(?is)(?P<lead>(?:^|;|\bBEGIN\b|\bTHEN\b|\bELSE\b|\bLOOP\b)\s*)SELECT\s+(?P<expr>[^;]+?)\s+"
                      r"INTO\s+(?:STRICT\s+)?(?P<target>[A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*;",
                      _fix, src)

    def _bfiles_and_refs(self, src: str, warnings: list[str]) -> str:
        """Oracle source pre-pass:

        * BFILE — a read-only locator of a file in a DIRECTORY: a text
          'DIRECTORY|file' (BFILENAME); DBMS_LOB's file calls go to the
          compatibility pack's utl_file.bfile_* (directories mapped in
          utl_file.directories); FILEOPEN / FILECLOSE are no-ops.
        * REF / DEREF / TREAT / IS OF — PostgreSQL has no object references
          or substitutable composite types: a REF holds a copy of the object
          (REF(x) is the row, DEREF(r) is r), TREAT(x AS t) rebuilds x as t by
          attribute name, x IS OF (t) compares the value's type."""
        from schema.dbms_sql import _args
        if re.search(r"(?i)\bBFILE\b|\bBFILENAME\s*\(", src):
            bvars = {m.group(1).lower() for m in re.finditer(r"(?i)(?<![\w$#.])([A-Za-z_][\w$#]*)\s+(?:IN\s+)?BFILE\b", src)}
            src = re.sub(r"(?i)\bBFILE\b", "VARCHAR2(4000)", src)
            src = self._replace_calls(src, "BFILENAME", lambda a: f"(upper({a.split(',', 1)[0].strip()}) || '|' || "
                                                                    f"{a.split(',', 1)[1].strip()})" if "," in a else a)
            src = re.sub(r"(?is)\bDBMS_LOB\s*\.\s*FILE(?:OPEN|CLOSE)\s*\([^;]*\)\s*;", "NULL;", src)
            src = re.sub(r"(?is)\bDBMS_LOB\s*\.\s*FILECLOSEALL\b\s*(?:\(\s*\))?\s*;", "NULL;", src)
            src = re.sub(r"(?i)\bDBMS_LOB\s*\.\s*FILEISOPEN\s*\([^()]*\)", "1", src)
            src = re.sub(r"(?i)\bDBMS_LOB\s*\.\s*FILEEXISTS\s*\(", "utl_file.bfile_exists(", src)
            for v in bvars:
                src = re.sub(rf"(?i)\bDBMS_LOB\s*\.\s*GETLENGTH\s*\(\s*{re.escape(v)}\s*\)", f"utl_file.bfile_length({v})", src)
            for m in reversed(list(re.finditer(r"(?i)\bDBMS_LOB\s*\.\s*LOAD(BLOB|CLOB)?FROMFILE\s*\(", src))):
                args, end = _args(src, m.end() - 1)
                if len(args) < 3 or not re.match(r"\s*;", src[end:]):
                    continue
                dest, bfile, amt = args[0].strip(), args[1].strip(), args[2].strip()
                soff = args[4].strip() if len(args) > 4 else "1"
                piece = f"substring(utl_file.bfile_read({bfile}) from ({soff}) for ({amt}))"
                if (m.group(1) or "").upper() == "CLOB":
                    src = src[:m.start()] + f"{dest} := coalesce({dest}, '') || convert_from({piece}, 'UTF8')" + src[end:]
                else:
                    src = src[:m.start()] + f"{dest} := coalesce({dest}, ''::bytea) || {piece}" + src[end:]
            warnings.append("BFILE → a 'DIRECTORY|file' text read through utl_file.bfile_* (map the directory "
                            "objects to server paths in utl_file.directories)")
        if re.search(r"(?i)\bREF\s+[\w$#]|\bREF\s*\(|\bDEREF\s*\(|\bTREAT\s*\(|\bIS\s+OF\b", src):
            src = re.sub(r"(?i)(?<![\w$#.])([A-Za-z_][\w$#]*\s+)REF\s+([\w$#.]+)(?=\s*[;,)]|\s*:=)", r"\1\2", src)
            src = re.sub(r"(?i)\bREF\s*\(\s*([A-Za-z_][\w$#]*)\s*\)", r"\1.*", src)
            src = self._replace_calls(src, "DEREF", lambda a: f"({a})")
            src = re.sub(r"(?i)([A-Za-z_][\w$#.]*)\s+IS\s+OF\s*(?:TYPE\s*)?\(\s*(?:ONLY\s+)?([\w$#.]+)\s*\)",
                         lambda m: f"(pg_typeof({m.group(1)}) = '{m.group(2).lower()}'::regtype)", src)

            def _treat(a: str) -> str:
                tm = re.match(r"(?is)(.+)\s+AS\s+(?:REF\s+)?([\w$#.]+)\s*$", a)
                return (f"jsonb_populate_record(NULL::{tm.group(2).lower()}, to_jsonb({tm.group(1).strip()}))"
                        if tm else f"TREAT({a})")
            src = self._replace_calls(src, "TREAT", _treat)
            warnings.append("REF / DEREF / TREAT / IS OF: object references hold a copy of the object in "
                            "PostgreSQL (no references or substitutable types)")
        return src

    def _cursor_expressions(self, src: str, warnings: list[str]) -> str:
        """``CURSOR(SELECT ...)`` in a select list (a cursor per row) →
        ``ora_open_cursor('<query>')``: opens a refcursor for the row's
        subquery at run time and returns it. The subquery's references to the
        outer row (an alias its own FROM does not define) are inlined as
        literals — that is what correlates it to the row."""
        out_parts, pos = [], 0
        for m in re.finditer(r"(?i)\bCURSOR\s*\(\s*(?=SELECT\b|WITH\b)", src):
            if m.start() < pos or self._in_string_or_comment(src, m.start()):
                continue
            open_idx = src.index("(", m.start())
            close = self._match_paren(src, open_idx)
            if close == -1:
                continue
            q = src[open_idx + 1:close].strip()
            mask = self._blank_literals(q)
            inner = {a.lower() for a in re.findall(
                r"(?i)(?:\bFROM|\bJOIN|,)\s+[\w$#.\"]+\s+(?:AS\s+)?([A-Za-z_][\w$#]*)", mask)}
            inner |= {t.lower().split(".")[-1] for t in re.findall(r"(?i)(?:\bFROM|\bJOIN|,)\s+([\w$#.\"]+)", mask)}
            pieces, last = [], 0
            for r in re.finditer(r"(?<![\w$#.'])([A-Za-z_][\w$#]*)\.([A-Za-z_][\w$#]*)\b(?!\s*\()", mask):
                if r.group(1).lower() in inner:
                    continue
                pieces.append(q[last:r.start()].replace("'", "''"))
                pieces.append(f"' || quote_nullable({r.group(0)}) || '")
                last = r.end()
            pieces.append(q[last:].replace("'", "''"))
            out_parts += [src[pos:m.start()], "ora_open_cursor('" + "".join(pieces) + "')"]
            pos = close + 1
            warnings.append("CURSOR(subquery) expression → ora_open_cursor(...): a refcursor opened per row")
        out_parts.append(src[pos:])
        return "".join(out_parts)

    @staticmethod
    def loopback_links_of(oracle_conn, schema: str, source_cfg: dict) -> set:
        """Names of the schema's (and PUBLIC) database links whose target is
        the source database itself, connected as the same schema."""
        out = set()
        try:
            rows = oracle_conn.fetchall(
                "SELECT db_link, username, host FROM all_db_links WHERE owner IN (UPPER(:s), 'PUBLIC')", {"s": schema})
        except Exception:
            return out
        svc = str(source_cfg.get("database") or source_cfg.get("service_name") or "").lower()
        hosts = {str(source_cfg.get("host") or "").lower(), "localhost", "127.0.0.1"}
        for link, user, host in rows:
            h = str(host or "").lower()
            m = re.match(r"(?:(?P<host>[^:/]+)(?::(?P<port>\d+))?/)?(?P<svc>[\w.$#-]+)$", h.strip())
            same_db = bool(m) and m.group("svc") == svc and (m.group("host") or "localhost") in hosts
            if same_db and str(user or schema).upper() == schema.upper():
                out.add(str(link).upper())
        return out

    def _odci_aggregate(self, src: str) -> Optional[TranspileResult]:
        """``FUNCTION f (p x) RETURN y [PARALLEL_ENABLE] AGGREGATE USING t`` →
        CREATE AGGREGATE f(x) over the ODCIAggregate type t's converted methods
        (schema/type_methods._odci_aggregate_methods)."""
        m = re.match(r"(?is)^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?FUNCTION\s+\"?([\w$#]+)\"?\s*\((.*?)\)\s*"
                     r"RETURN\s+([\w$#.]+(?:\s*\([^()]*\))?)\s+(?:PARALLEL_ENABLE\s+)?AGGREGATE\s+USING\s+"
                     r"(?:\"?[\w$#]+\"?\.)?\"?([\w$#]+)\"?\s*;?\s*/?\s*$", src)
        if not m:
            return None
        name, params, ret, impl = m.group(1).lower(), m.group(2), m.group(3), m.group(4).lower()
        pm = re.match(r"(?is)\s*\"?[\w$#]+\"?\s+(?:IN\s+)?(.+)$", params.strip())
        arg = self._map_type(pm.group(1).strip()) if pm else "text"
        rt = self._map_type(ret)
        ddl = (f"CREATE OR REPLACE FUNCTION {name}__sfunc(state {impl}, val {arg}) RETURNS {impl}\n"
               f"  LANGUAGE sql AS $$ SELECT {impl}__odciaggregateiterate("
               f"coalesce(state, {impl}__odciaggregateinitialize()), val) $$;\n\n"
               f"CREATE OR REPLACE FUNCTION {name}__ffunc(state {impl}) RETURNS {rt}\n"
               f"  LANGUAGE sql AS $$ SELECT {impl}__odciaggregateterminate("
               f"coalesce(state, {impl}__odciaggregateinitialize()), 0) $$;\n\n"
               f"DROP AGGREGATE IF EXISTS {name}({arg});\n"
               f"CREATE AGGREGATE {name}({arg}) (SFUNC = {name}__sfunc, STYPE = {impl}, "
               f"FINALFUNC = {name}__ffunc, FINALFUNC_MODIFY = READ_WRITE)")
        return TranspileResult(original=src, converted=ddl, object_type="function", object_name=name.upper(),
                               warnings=[f"user-defined aggregate over {impl} (ODCIAggregate) → CREATE AGGREGATE"])

    def _call_spec(self, src: str) -> Optional[TranspileResult]:
        """``... AS LANGUAGE C LIBRARY l NAME "f"`` / ``AS LANGUAGE JAVA NAME
        'Class.method(...)'``: the routine's code is outside the database. A
        stub with the same signature is written (so dependent code compiles)
        and the object is reported for review: the C library must be rebuilt
        for PostgreSQL (LANGUAGE C) or the Java method run with PL/Java — or
        the logic reimplemented."""
        m = re.match(r"(?is)^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?(FUNCTION|PROCEDURE)\s+\"?([\w$#]+)\"?\s*"
                     r"(\(.*?\))?\s*(?:RETURN\s+([\w$#.]+(?:\s*\([^()]*\))?))?\s*(?:AUTHID\s+\w+\s+)?"
                     r"(?:IS|AS)\s+(?:LANGUAGE\s+(C|JAVA)|EXTERNAL)\b(?P<rest>.*)$", src)
        if not m:
            return None
        kind, name, params, ret, lang = m.group(1).upper(), m.group(2).lower(), m.group(3) or "", m.group(4), \
            (m.group(5) or "C").upper()
        plist, _ = self._convert_params(params.strip()[1:-1] if params else "", [])
        target = re.search(r"(?is)\bNAME\s+(\"[^\"]+\"|'[^']+')", m.group("rest"))
        lib = re.search(r"(?is)\bLIBRARY\s+([\w$#.\"]+)", m.group("rest"))
        what = (f"Java method {target.group(1).strip(chr(39))}" if lang == "JAVA"
                else f"C function {target.group(1) if target else name} in library "
                     f"{lib.group(1) if lib else '?'}")
        how = ("run it with PL/Java (CREATE FUNCTION ... LANGUAGE java) or reimplement it in PL/pgSQL"
               if lang == "JAVA" else "rebuild it against PostgreSQL's C API (CREATE FUNCTION ... LANGUAGE C "
                                      "'library', 'symbol') or reimplement it in PL/pgSQL")
        rtype = self._map_type(ret) if ret else "void"
        stub = (f"CREATE OR REPLACE FUNCTION {name}({plist}) RETURNS {rtype}\n  LANGUAGE plpgsql AS $$\n"
                f"BEGIN\n  RAISE EXCEPTION 'external routine {name} ({what}) is not available in PostgreSQL'\n"
                f"    USING ERRCODE = 'feature_not_supported';\nEND;\n$$")
        return TranspileResult(original=src, converted=stub, object_type=kind.lower(), object_name=name.upper(),
                               blockers=[f"external {lang} routine: {what} — {how}"])

    def _dynamic_blocks(self, src: str, warnings: list[str]) -> str:
        """Dynamic PL/SQL blocks.

        * ``EXECUTE IMMEDIATE '<fixed block>' [USING ...];`` — the block's text
          is known: it is put inline (a nested block), its binds replaced by
          the USING arguments (positionally, by first appearance of each
          name, as Oracle binds a PL/SQL block), and converted with the rest.
        * ``EXECUTE IMMEDIATE 'BEGIN ' || x || ' END;'`` — built at run time:
          ``ora_exec_block(text)`` from the compatibility pack runs it."""
        def lit_end(s: str, i: int) -> int:
            j = i + 1
            while j < len(s):
                if s[j] == "'":
                    if s.startswith("''", j):
                        j += 2
                        continue
                    return j
                j += 1
            return -1

        bind = re.compile(r"(?<![\w:]):([A-Za-z_][\w$#]*)")
        out, pos = [], 0
        for m in re.finditer(r"(?i)\bEXECUTE\s+IMMEDIATE\s+'", src):
            if m.start() < pos or self._in_string_or_comment(src, m.start()):
                continue
            q = m.end() - 1
            e = lit_end(src, q)
            if e < 0:
                continue
            body = src[q + 1:e].replace("''", "'")
            # 'text' || 'more text' ...: still fixed text
            while True:
                cm = re.match(r"\s*\|\|\s*'", src[e + 1:])
                if not cm:
                    break
                q2 = e + cm.end()
                e2 = lit_end(src, q2)
                if e2 < 0:
                    break
                body += src[q2 + 1:e2].replace("''", "'")
                e = e2
            um = re.match(r"(?is)\s*(?:USING\s+(?P<using>[^;]*?))?\s*;", src[e + 1:])
            if not um or not re.match(r"(?is)\s*(?:DECLARE|BEGIN)\b", body):
                continue
            masked = self._blank_literals(body)
            names: list[str] = []
            for b in bind.finditer(masked):
                if b.group(1).lower() not in names:
                    names.append(b.group(1).lower())
            args = [re.sub(r"(?i)^\s*(?:IN\s+OUT|IN|OUT)\s+", "", a).strip()
                    for a in self._split_top_level(um.group("using") or "")] if um.group("using") else []
            if len(args) != len(names):
                continue
            for b in reversed(list(bind.finditer(masked))):
                body = body[:b.start()] + args[names.index(b.group(1).lower())] + body[b.end():]
            block = body.strip()
            out += [src[pos:m.start()], block if block.endswith(";") else block + ";"]
            pos = e + 1 + um.end()
            warnings.append("EXECUTE IMMEDIATE of a fixed PL/SQL block converted inline as a nested block "
                            "(its binds are the USING variables)")
        out.append(src[pos:])
        src = "".join(out)

        def runtime(m: re.Match) -> str:
            if re.search(r"(?i)\b(?:USING|INTO)\b", self._blank_literals(m.group(1))):
                return m.group(0)
            warnings.append("EXECUTE IMMEDIATE of a PL/SQL block built at run time: runs through "
                            "ora_exec_block() (each routine call in it becomes CALL/PERFORM)")
            return f"ora_exec_block({m.group(1)});"
        return re.sub(r"(?is)\bEXECUTE\s+IMMEDIATE\s+('\s*(?:BEGIN|DECLARE)\b(?:[^']|'')*'"
                      r"(?:[^;']|'(?:[^']|'')*')*?)\s*;", runtime, src)

    def _transpile(self, source: str) -> TranspileResult:
        source = self._convert_q_quotes(self._SQLPLUS_TERMINATOR.sub("", source.strip()))
        # Oracle's || ignores NULL operands (catalog SEM-02); done on the
        # Oracle text, before the converter writes its own || (arrays, jsonb).
        concat_notes: list[str] = []
        source = null_tolerant_concat(source, concat_notes, self.concat_style)
        special = self._odci_aggregate(source) or self._call_spec(source)
        if special is not None:
            return special
        if re.search(r"(?i)\bEXECUTE\s+IMMEDIATE\s+'\s*(?:DECLARE|BEGIN)\b", source):
            source = self._dynamic_blocks(source, [])
        source = self._json_object_types(source, [])
        source = self._bfiles_and_refs(source, [])
        obj_type, obj_name = self._detect_object_type(source)
        self._current_name = obj_name or ""
        self._pre_ddl: list[str] = []      # statements that must run before the object

        warnings: list[str] = list(concat_notes)
        self._cc_blockers = []
        if "$" in source:                          # $IF / $$PLSQL_UNIT (catalog PLS-09)
            from schema.cond_compile import resolve
            unit_type = {"package": "PACKAGE BODY"}.get(obj_type, (obj_type or "").upper())
            source, cc_warn, self._cc_blockers = resolve(source, obj_name or "", unit_type,
                                                         self.oracle_version, self.ccflags)
            warnings += cc_warn + self._cc_blockers
        if "DBMS_DB_VERSION" in source.upper():    # used as a value, outside $IF
            from schema.cond_compile import db_version_constants
            source = db_version_constants(source, self.oracle_version)
        source = self._rowid_to_key(source, warnings)      # before collection types take ROWID
        if self.synonyms:                          # catalog SQL-10
            from schema.synonyms import rewrite_code
            source = rewrite_code(source, self.synonyms, warnings)
        if any(getattr(t, "methods", None) for t in self.types.values()):   # catalog COL-10
            from schema.type_methods import rewrite_method_calls
            source = rewrite_method_calls(source, self.types, warnings)
        if self.package_exceptions:
            source = self._package_exception_refs(source, warnings)
        converted = source
        # Carries facts discovered by one transform that a later one needs —
        # chiefly whether the header opened a dollar-quoted body.
        state: dict = {}

        # A package has no PostgreSQL counterpart: it has to be flattened into
        # one function per routine. Regex transforms cannot express that, so
        # delegate before they run.
        if obj_type == "package":
            flattened = self._flatten_package(source, obj_name, warnings)
            if flattened is not None:
                return TranspileResult(
                    original=source,
                    converted=flattened,
                    warnings=warnings,
                    object_type=obj_type,
                    object_name=obj_name,
                )

        # A trigger is the same shape of problem: Oracle inlines the body in
        # CREATE TRIGGER, PostgreSQL needs a function plus a binding, and no
        # regex over the original text can produce two objects from one.
        if obj_type == "trigger":
            rebuilt = self._convert_trigger(source, obj_name, warnings)
            if rebuilt is not None:
                return TranspileResult(
                    original=source,
                    converted=rebuilt,
                    warnings=warnings,
                    object_type=obj_type,
                    object_name=obj_name,
                )

        # PRAGMA AUTONOMOUS_TRANSACTION: two objects again — the body, run in a
        # separate session, and a wrapper with the original name and signature.
        if obj_type in ("procedure", "function") and self._is_autonomous(source):
            rebuilt = self._convert_autonomous(source, obj_type, obj_name, warnings)
            if rebuilt is not None:
                return TranspileResult(
                    original=source,
                    converted=rebuilt,
                    warnings=warnings,
                    object_type=obj_type,
                    object_name=obj_name,
                )

        # Step 1: sqlglot is a SQL transpiler, not a PL/SQL one — it mangles
        # routine bodies (procedure/function/package/trigger). Only run it on
        # anonymous DML blocks where it's reliable.
        if obj_type == "block":
            converted = self._sqlglot_pass(converted, warnings)

        # Step 2: structural transforms
        converted = self._drop_undeclared_loop_labels(converted, warnings)
        converted = self._transform_header(converted, obj_type, warnings, state)
        converted = self._strip_bind_colons(converted, warnings)
        converted = self._ensure_declare(converted)
        converted = self._transform_declarations(converted, warnings)
        converted = self._transform_exceptions(converted, warnings)
        converted = self._transform_cursors(converted, warnings)
        converted = self._transform_collections(converted, warnings, state)
        converted = self._transform_dml(converted, warnings)
        # Before the builtins: their INSTR/SUBSTR rewrites would otherwise
        # also match inside DBMS_LOB.INSTR( / DBMS_LOB.SUBSTR( and break them.
        converted = self._transform_dbms(converted, warnings)
        converted = self._runtime_packages(converted, warnings)
        converted = self._transform_builtins(converted, warnings)
        converted = self._sql_constructs(converted, warnings)
        converted = self._transform_types(converted, warnings)
        converted = self._transform_pragmas(converted, warnings)
        converted = self._transform_calls(converted, warnings)
        converted = self._transform_footer(
            converted, obj_type, obj_name, warnings, state)
        converted = self._select_into_assign(converted)
        converted = self._declare_loop_records(converted)
        blockers: list[str] = list(self._cc_blockers)
        converted = self._convert_goto(converted, warnings, blockers)
        # Oracle resolves a name that is both a column and a variable to the
        # column; PL/pgSQL raises "column reference is ambiguous". This option
        # (first line of the body) gives PL/pgSQL Oracle's rule.
        converted = re.sub(r"(?is)(CREATE\s+OR\s+REPLACE\s+(?:FUNCTION|PROCEDURE)\b.*?\bAS\s+\$\$)(?!\s*#variable_conflict)",
                           r"\1\n#variable_conflict use_column", converted, count=1)
        if self._pre_ddl:
            converted = "".join(d + ";\n\n" for d in self._pre_ddl) + converted

        return TranspileResult(
            original=source,
            converted=converted,
            warnings=warnings,
            object_type=obj_type,
            object_name=obj_name,
            blockers=blockers,
        )

    # ── Autonomous transactions ───────────────────────────────────────────────

    #: Connection helper + extension every autonomous wrapper relies on.
    #: ``dbmigrate.atx_conn`` overrides the connection: a libpq string or the
    #: name of a dblink foreign server with a user mapping (managed services,
    #: where a non-superuser dblink connection needs a password).
    ATX_SUPPORT_DDL = [
        # SCHEMA public: without it the extension (database-wide) landed in the
        # first schema on the search_path — the migration's target schema — and
        # dropping that schema to re-run a migration removed dblink for everyone.
        "DO $atx$ BEGIN\n"
        "  CREATE EXTENSION IF NOT EXISTS dblink SCHEMA public;\n"
        "EXCEPTION WHEN insufficient_privilege OR undefined_file THEN\n"
        "  RAISE NOTICE 'dblink extension not installed: autonomous transactions need it "
        "(CREATE EXTENSION dblink, as a privileged user)';\n"
        "END $atx$",
        "CREATE OR REPLACE FUNCTION dbm_atx_conn() RETURNS text\n"
        "  LANGUAGE sql STABLE AS\n"
        "$atx$\n"
        "  SELECT COALESCE(NULLIF(current_setting('dbmigrate.atx_conn', true), ''),\n"
        "         format('dbname=%s port=%s host=%s user=%s', current_database(),\n"
        "                current_setting('port'), COALESCE(host(inet_server_addr()), 'localhost'),\n"
        "                current_user))\n"
        "$atx$",
        # One named connection per call: SET and CALL must be separate
        # statements — sent together they share one implicit transaction and
        # the body's COMMIT fails with "invalid transaction termination".
        "CREATE OR REPLACE FUNCTION dbm_atx_open() RETURNS text\n"
        "  LANGUAGE plpgsql VOLATILE AS\n"
        "$atx$\n"
        "DECLARE c text := 'dbm_atx_' || md5(random()::text || clock_timestamp()::text);\n"
        "BEGIN\n"
        "  PERFORM dblink_connect(c, dbm_atx_conn());\n"
        "  PERFORM dblink_exec(c, format('SET search_path TO %s', current_setting('search_path')));\n"
        # The caller's current error (ora_set_error): Oracle's autonomous body,
        # called from a handler, reads it with SQLCODE / SQLERRM.
        "  PERFORM dblink_exec(c, format('SET ora.sqlstate TO %L', "
        "COALESCE(current_setting('ora.sqlstate', true), '')));\n"
        "  PERFORM dblink_exec(c, format('SET ora.sqlerrm TO %L', "
        "COALESCE(current_setting('ora.sqlerrm', true), '')));\n"
        "  RETURN c;\n"
        "END\n"
        "$atx$",
    ]

    def _is_autonomous(self, source: str) -> bool:
        code = self._COMMENTS_RE.sub(" ", source)
        return bool(re.search(r"(?i)\bPRAGMA\s+AUTONOMOUS_TRANSACTION\s*;", code))

    def _convert_autonomous(self, source: str, obj_type: str, obj_name: str,
                            warnings: list[str]) -> Optional[str]:
        """Oracle PRAGMA AUTONOMOUS_TRANSACTION → body in its own session.

        PostgreSQL has no autonomous transactions. The established mapping
        (ora2pg, AWS SCT) runs the body through dblink in a second session:

        * ``<name>_atx`` — the original body, converted as usual. A procedure
          that commits becomes a PROCEDURE (CALLed at the top level of the
          second session, where COMMIT is allowed); in a function the COMMIT
          is dropped because the second session commits when the call returns.
        * ``<name>`` — a wrapper with the original name and parameters that
          sends ``CALL/SELECT <name>_atx(...)`` over dblink with the caller's
          search_path, and passes back OUT values and the return value.

        The work commits on its own and survives a rollback in the caller, as
        in Oracle; like Oracle, it does not see the caller's uncommitted rows.
        """
        if not obj_name:
            return None
        nm = re.search(rf"(?i)\b(?:PROCEDURE|FUNCTION)\s+(?:\"?\w+\"?\.)?\"?({re.escape(obj_name)})\b", source)
        name = nm.group(1) if nm else obj_name          # keep the source's spelling
        atx = f"{name}_atx" if name.islower() or not name.isupper() else f"{name}_ATX"
        body = re.sub(r"(?i)\bPRAGMA\s+AUTONOMOUS_TRANSACTION\s*;", "", source, count=1)
        body, n = re.subn(rf"(?is)(\b(?:PROCEDURE|FUNCTION)\s+(?:\"?\w+\"?\.)?\"?){re.escape(name)}\b",
                          rf"\g<1>{atx}", body, count=1)
        if not n:
            return None
        body = re.sub(rf"(?i)(\bEND\s+){re.escape(name)}(\s*;\s*/?\s*)$", rf"\g<1>{atx}\g<2>", body.rstrip())
        if obj_type == "function":
            body = re.sub(r"(?i)\bCOMMIT(\s+WORK)?\s*;",
                          "NULL;  -- COMMIT: the autonomous session commits when the call returns", body)
            if re.search(r"(?i)\bROLLBACK\b(?!\s+TO\b)", self._COMMENTS_RE.sub(" ", body)):
                warnings.append(f"{name}: ROLLBACK inside an autonomous FUNCTION is not supported "
                                f"in the dblink session — rewrite it to raise an error instead")

        inner = PLSQLTranspiler.__new__(PLSQLTranspiler)
        inner.__dict__.update(self.__dict__)
        res = inner.transpile(body)
        self._pre_ddl = []
        if not res.success or not res.converted.strip():
            return None
        warnings.extend(res.warnings)

        m = re.search(rf"(?is)CREATE\s+OR\s+REPLACE\s+(PROCEDURE|FUNCTION)\s+(\"?{re.escape(atx)}\"?)\s*\(",
                      res.converted)
        if not m:
            return None
        atx_kind, atx_ident = m.group(1).upper(), m.group(2)
        depth, i = 1, m.end()
        while i < len(res.converted) and depth:
            depth += {"(": 1, ")": -1}.get(res.converted[i], 0)
            i += 1
        params_text = res.converted[m.end():i - 1]
        rm = re.match(r"(?is)\s*RETURNS\s+(.+?)\s*\n\s*LANGUAGE\b", res.converted[i:])
        returns = rm.group(1).strip() if rm else None

        params = []
        for raw in self._split_top_level(params_text) if params_text.strip() else []:
            p = re.sub(r"(?is)\s+DEFAULT\s+.*$", "", raw.strip())
            mode = "IN"
            mm = re.match(r"(?i)^(IN\s+OUT|INOUT|OUT|IN)\s+(\S+)\s+(.+)$", p)
            if mm:
                mode, pname, ptype = mm.group(1).upper().replace("IN OUT", "INOUT"), mm.group(2), mm.group(3)
            else:
                mm = re.match(r"(?i)^(\S+)\s+(?:(IN\s+OUT|INOUT|OUT|IN)\s+)?(.+)$", p)
                if not mm:
                    return None
                pname, ptype = mm.group(1), mm.group(3)
                if mm.group(2):
                    mode = mm.group(2).upper().replace("IN OUT", "INOUT")
            params.append((mode, pname, ptype.strip()))

        outs = [(n_, t) for md, n_, t in params if md in ("OUT", "INOUT")]
        if atx_kind == "PROCEDURE":
            args = [(f"%L::{t}" if md != "OUT" else f"NULL::{t}", n_ if md != "OUT" else None)
                    for md, n_, t in params]
            call = f"CALL {atx_ident}(" + ", ".join(a for a, _ in args) + ")"
        else:
            args = [(f"%L::{t}", n_) for md, n_, t in params if md != "OUT"]
            call = (f"SELECT * FROM {atx_ident}(" if outs else f"SELECT {atx_ident}(") \
                + ", ".join(a for a, _ in args) + ")"
        fmt_args = "".join(f", {n_}" for _, n_ in args if n_)
        sql_expr = f"format('{call}'{fmt_args})" if fmt_args else f"'{call}'"

        wrapper_ret = None
        if outs:
            cols = ", ".join(f"{n_}_r {t}" for n_, t in outs)
            targets = ", ".join(n_ for n_, _ in outs)
            sel = ", ".join(f"{n_}_r" for n_, _ in outs)
            action = (f"    SELECT {sel} INTO {targets}\n"
                      f"      FROM dblink(_c, {sql_expr}) AS r({cols});\n")
        elif atx_kind == "FUNCTION" and returns and returns.lower() != "void":
            wrapper_ret = returns
            action = f"    SELECT r INTO _result FROM dblink(_c, {sql_expr}) AS t(r {returns});\n"
        else:
            action = f"    PERFORM dblink_exec(_c, {sql_expr});\n"
        if not outs and not wrapper_ret:
            wrapper_ret = "void"

        ident = (atx_ident[:-5] + atx_ident[-1]) if atx_ident.endswith('"') else atx_ident[:-4]
        header = f"CREATE OR REPLACE FUNCTION {ident}({params_text})\n"
        if wrapper_ret:
            header += f"  RETURNS {wrapper_ret}\n"
        has_result = "_result" in action
        declare = "DECLARE\n  _c text;\n" + (f"  _result {wrapper_ret};\n" if has_result else "")
        wrapper = (f"{header}  LANGUAGE plpgsql VOLATILE\nAS $$\n"
                   f"-- Oracle PRAGMA AUTONOMOUS_TRANSACTION: the body ({atx_ident}) runs in its own\n"
                   f"-- session through dblink, so it commits on its own and survives a rollback here.\n"
                   f"{declare}BEGIN\n"
                   f"  _c := dbm_atx_open();\n"
                   f"  BEGIN\n{action}"
                   f"  EXCEPTION WHEN OTHERS THEN\n"
                   f"    PERFORM dblink_disconnect(_c);\n"
                   f"    RAISE;\n"
                   f"  END;\n"
                   f"  PERFORM dblink_disconnect(_c);\n"
                   + ("  RETURN _result;\n" if has_result else "")
                   + "END;\n$$")
        warnings.append(f"{name}: PRAGMA AUTONOMOUS_TRANSACTION converted — body in {atx_ident} run "
                        f"through dblink by the wrapper {ident} (needs the dblink extension; set "
                        f"dbmigrate.atx_conn if the second session needs a password)")
        support = "".join(d + ";\n\n" for d in self.ATX_SUPPORT_DDL)
        return support + res.converted.rstrip().rstrip(";") + ";\n\n" + wrapper + ";\n"

    # ── Plain queries (views) ─────────────────────────────────────────────────

    _ORA_TYPE = r"(?:N?VARCHAR2|VARCHAR|N?CHAR|NUMBER|INTEGER|INT|FLOAT|BINARY_(?:FLOAT|DOUBLE)|DATE|TIMESTAMP" \
                r"(?:\s*\(\s*\d+\s*\))?(?:\s+WITH(?:\s+LOCAL)?\s+TIME\s+ZONE)?|CLOB|NCLOB|BLOB|RAW|BOOLEAN|" \
                r"PLS_INTEGER|XMLTYPE)(?:\s*\(\s*\d+(?:\s*,\s*-?\d+)?(?:\s+(?:CHAR|BYTE))?\s*\))?"

    def _sql_constructs(self, src: str, warnings: list[str]) -> str:
        """Oracle SQL constructs with a PostgreSQL 16+/17 counterpart of a
        different spelling — shared by views and routine bodies."""
        # Oracle Spatial (SDO_GEOM / SDO_RELATE / SDO_GEOMETRY(...)) → PostGIS
        src = convert_spatial(src, warnings)
        # x IS JSON (STRICT) / LAX / WITH UNIQUE KEYS → PostgreSQL's IS JSON
        if re.search(r"(?i)\bIS\s+(?:NOT\s+)?JSON\b", src):
            from schema.metadata_migrator import MetadataMigrator
            src = MetadataMigrator._is_json_predicate(src)
        # EMPTY_BLOB() / EMPTY_CLOB(): an empty (not NULL) LOB.
        src = re.sub(r"(?i)\bEMPTY_BLOB\s*\(\s*\)", "''::bytea", src)
        src = re.sub(r"(?i)\bEMPTY_N?CLOB\s*\(\s*\)", "''::text", src)
        # STANDARD_HASH(x [, 'SHA256']) → pgcrypto digest (SHA1 by default)
        algos = {"SHA1": "sha1", "SHA256": "sha256", "SHA384": "sha384", "SHA512": "sha512", "MD5": "md5"}
        for m in reversed(list(re.finditer(r"(?i)\bSTANDARD_HASH\s*\(", src))):
            close = self._match_paren(src, m.end() - 1)
            if close == -1 or self._in_string_or_comment(src, m.start()):
                continue
            args = self._split_top_level(src[m.end():close])
            algo = algos.get(args[1].strip().strip("'").upper(), None) if len(args) > 1 else "sha1"
            if algo:
                src = src[:m.start()] + f"digest({args[0].strip()}, '{algo}')" + src[close + 1:]
        # INTERVAL DAY(n) TO SECOND(m) / YEAR(n) TO MONTH: PostgreSQL has no
        # leading-field precision (only the seconds' fraction).
        src = re.sub(r"(?i)\bINTERVAL\s+DAY\s*\(\s*\d+\s*\)\s+TO\s+SECOND\b", "INTERVAL DAY TO SECOND", src)
        src = re.sub(r"(?i)\bINTERVAL\s+YEAR\s*\(\s*\d+\s*\)\s+TO\s+MONTH\b", "INTERVAL YEAR TO MONTH", src)
        masked = self._blank_literals(src)

        def sub_masked(pattern: str, repl, text: str, flags=0) -> str:
            m_ = self._blank_literals(text)
            out, pos = [], 0
            for m in re.finditer(pattern, m_, flags):
                out += [text[pos:m.start()], repl(m, text)]
                pos = m.end()
            return "".join(out) + text[pos:]

        T = self._ORA_TYPE
        # Oracle type names where SQL names a type: CAST(x AS t), RETURNING t,
        # JSON_TABLE / XMLTABLE column definitions.
        if re.search(rf"(?i)\b(?:AS|RETURNING)\s+{T}", masked) or re.search(r"(?i)\b(?:JSON_TABLE|XMLTABLE)\b", masked):
            # the match is on the literal-blanked copy: rebuild from the real
            # text, or CAST(SUBSTR('abc',1,2) AS ...) lost its literals
            src = sub_masked(rf"(?i)\b(CAST\s*\((?:[^()]|\([^()]*\))*?\bAS\s+)({T})(?=\s*\))",
                             lambda m, t: t[m.start(1):m.end(1)] + self._map_type(t[m.start(2):m.end(2)]), src)
            src = sub_masked(rf"(?i)(\bRETURNING\s+)({T})(?=\s|\))",
                             lambda m, t: m.group(1) + self._map_type(t[m.start(2):m.end(2)]), src)
            src = sub_masked(rf"(?i)((?:\bCOLUMNS\s*\(?|,)\s*[A-Za-z_][\w$#]*\s+)({T})(?=\s+(?:PATH|FORMAT|DEFAULT|EXISTS)\b|\s*[,)])",
                             lambda m, t: m.group(1) + self._map_type(t[m.start(2):m.end(2)]), src)
        # SQL/JSON functions take json/jsonb: the column is often text (a CLOB
        # with an IS JSON check).
        src = sub_masked(r"(?i)\b(JSON_(?:VALUE|QUERY|EXISTS|TABLE))\s*\(\s*([A-Za-z_][\w$#.]*)\s*(?=,)",
                         lambda m, t: f"{m.group(1)}(({m.group(2)})::jsonb", src)
        # JSON_ARRAYAGG(DISTINCT x) — not in PostgreSQL's SQL/JSON; json_agg
        # is (ABSENT ON NULL, Oracle's default, by the FILTER).
        for m in reversed(list(re.finditer(r"(?i)\bJSON_ARRAYAGG\s*\(\s*DISTINCT\b", self._blank_literals(src)))):
            close = self._match_paren(src, src.index("(", m.start()))
            if close == -1:
                continue
            arg = src[m.end():close].strip()
            src = src[:m.start()] + f"json_agg(DISTINCT {arg}) FILTER (WHERE ({arg}) IS NOT NULL)" + src[close + 1:]
        # JSON_MERGEPATCH(target, patch [RETURNING t]) → RFC 7396 merge
        # (compatibility pack); text unless it returns JSON.
        for m in reversed(list(re.finditer(r"(?i)\bJSON_MERGEPATCH\s*\(", self._blank_literals(src)))):
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            inner = src[m.end():close]
            rm = re.search(r"(?is)\s+RETURNING\s+([\w ()]+?)(?:\s+(?:PRETTY|ASCII|TRUNCATE|"
                           r"(?:NULL|ERROR)\s+ON\s+ERROR))*\s*$", inner)
            ret = rm.group(1).strip().upper() if rm else "TEXT"
            if rm:
                inner = inner[:rm.start()]
            parts = self._split_top_level(inner)
            if len(parts) != 2:
                continue
            cast = "" if ret.startswith("JSON") else "::text"
            src = (src[:m.start()] + f"(ora_json_mergepatch(({parts[0].strip()})::jsonb, "
                   f"({parts[1].strip()})::jsonb){cast})" + src[close + 1:])
        # XMLELEMENT(name, ...) → XMLELEMENT(NAME name, ...); an unquoted name
        # is upper case in Oracle.
        src = sub_masked(r"(?i)\bXMLELEMENT\s*\(\s*(?!NAME\b|EVALNAME\b)(\"[^\"]+\"|[A-Za-z_][\w$#]*)",
                         lambda m, t: "XMLELEMENT(NAME " + (m.group(1) if m.group(1).startswith('"')
                                                            else f'"{m.group(1).upper()}"'), src)
        # XMLTABLE with a default namespace (PostgreSQL has none): a prefix,
        # and every element step of the paths qualified with it.
        src = self._xmltable_default_ns(src)
        # Recursive subquery factoring: PostgreSQL wants WITH RECURSIVE, and a
        # CYCLE clause needs USING <path column> (SEARCH ... SET is the same).
        wm = re.match(r"(?is)(\s*WITH\s+)(?!RECURSIVE\b)([A-Za-z_][\w$#]*)\b", src)
        if wm:
            body_start = src.find("(", wm.end())
            if body_start != -1 and re.search(rf"(?is)\bAS\s*\(.*\b(?:FROM|JOIN)\s+{re.escape(wm.group(2))}\b",
                                              src[wm.end():]):
                src = src[:wm.end(1)] + "RECURSIVE " + src[wm.end(1):]
                # CAST(x AS VARCHAR2(4000)) seeds a path column Oracle then
                # concatenates to; PostgreSQL types the column from the seed,
                # and varchar(n) || ... is text — so the seed is text too.
                src = re.sub(r"(?i)(\bCAST\s*\((?:[^()]|\([^()]*\))*?\bAS\s+)(?:VARCHAR2?|NVARCHAR2|CHAR)"
                             r"\s*\(\s*\d+(?:\s+(?:CHAR|BYTE))?\s*\)(?=\s*\))", r"\1TEXT", src)
        src = re.sub(r"(?is)(\bCYCLE\s+[\w$#,\s]+?\s+SET\s+[\w$#]+(?:\s+TO\s+'[^']*'\s+DEFAULT\s+'[^']*')?)"
                     r"(?!\s+USING\b)(?=\s+SELECT\b|\s*\)|\s*,)", r"\1 USING __cycle_path", src)
        # SEARCH ... SET x: Oracle's x is the row's ordinal; PostgreSQL's is a
        # row array (not even a valid view column). The main query gets the
        # ordinal back with row_number() over it.
        sm = re.search(r"(?is)\bSEARCH\s+(?:DEPTH|BREADTH)\s+FIRST\s+BY\s+.+?\s+SET\s+([A-Za-z_][\w$#]*)", src)
        if sm and not sm.group(1).startswith("__search_"):
            x, hidden = sm.group(1), f"__search_{sm.group(1)}"
            head, tail = src[:sm.start(1)] + hidden, src[sm.end(1):]
            main = re.search(r"(?is)\bSELECT\b", tail)
            if main:
                frm = re.search(r"(?is)\bFROM\b", tail[main.end():])
                sel_end = main.end() + (frm.start() if frm else len(tail) - main.end())
                sel = re.sub(rf"(?i)(?<![\w$#.]){re.escape(x)}(?=\s*(?:,|$))",
                             f"row_number() OVER (ORDER BY {hidden}) AS {x}", tail[main.end():sel_end])
                rest = re.sub(rf"(?i)(?<![\w$#.]){re.escape(x)}\b", hidden, tail[sel_end:])
                src = head + tail[:main.end()] + sel + rest
        # RATIO_TO_REPORT(x) OVER (w) → x / SUM(x) OVER (w)
        for m in reversed(list(re.finditer(r"(?i)\bRATIO_TO_REPORT\s*\(", self._blank_literals(src)))):
            close = self._match_paren(src, m.end() - 1)
            ov = re.match(r"\s*OVER\s*\(", src[close + 1:]) if close != -1 else None
            if not ov:
                continue
            wo = close + 1 + ov.end() - 1
            wclose = self._match_paren(src, wo)
            arg, win = src[m.end():close], src[wo:wclose + 1]
            src = src[:m.start()] + f"(({arg}) / NULLIF(SUM({arg}) OVER {win}, 0))" + src[wclose + 1:]
        # AGG(x) KEEP (DENSE_RANK FIRST|LAST ORDER BY k [DESC]) → the
        # compatibility pack's ora_keep(...) aggregates.
        for m in reversed(list(re.finditer(r"(?i)\b(SUM|MIN|MAX|COUNT|AVG)\s*\(", self._blank_literals(src)))):
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            km = re.match(r"(?is)\s*KEEP\s*\(\s*DENSE_RANK\s+(FIRST|LAST)\s+ORDER\s+BY\s+(.+?)(\s+(?:ASC|DESC))?"
                          r"(?:\s+NULLS\s+(?:FIRST|LAST))?\s*\)", src[close + 1:])
            if not km:
                continue
            last = (km.group(1).upper() == "LAST") != bool(km.group(3) and km.group(3).strip().upper() == "DESC")
            arg = src[m.end():close].strip()
            if arg == "*":
                arg = "1"
            src = (src[:m.start()] + f"ora_keep_{m.group(1).lower()}(({arg})::numeric, ora_sortkey({km.group(2)}), "
                   f"{'true' if last else 'false'})" + src[close + 1 + km.end():])
            warnings.append(f"{m.group(1).upper()}(...) KEEP (DENSE_RANK {km.group(1).upper()} ...) → "
                            f"ora_keep_{m.group(1).lower()} (compatibility pack)")
        return src

    def _query_collections_and_methods(self, src: str, warnings: list[str]) -> str:
        """In a query (a view):

        * ``FROM t a, TABLE(a.coll_col) x`` — a nested-table / VARRAY column —
          → ``unnest(a.coll_col) AS x`` (an implicit LATERAL), with the element
          named COLUMN_VALUE when the query reads it as such (a collection of
          scalars);
        * ``x.method(args)`` / ``a.obj_col.method(args)`` — an object type's
          member function — → ``type__method(x, args)``, when exactly one
          type has a method of that name and ``x`` is not a package."""
        mask = self._blank_literals(src)
        for m in reversed(list(re.finditer(
                r"(?i)(\b(?:FROM|JOIN)\s+|,\s*)TABLE\s*\(\s*([A-Za-z_][\w$#]*\.[A-Za-z_][\w$#]*)\s*\)"
                r"(?:\s+(?:AS\s+)?([A-Za-z_][\w$#]*))?", mask))):
            alias = m.group(3) if m.group(3) and m.group(3).upper() not in self._NOT_ALIAS else None
            scalar = bool(alias) and re.search(rf"(?i)\b{re.escape(alias)}\s*\.\s*column_value\b", mask) or \
                (not alias and re.search(r"(?i)\bcolumn_value\b", mask))
            rep = f"{m.group(1)}unnest({m.group(2)})"
            if alias:
                rep += f" AS {alias}" + ("(column_value)" if scalar else "")
            elif scalar:
                rep += " AS column_value"
            end = m.end() if m.group(3) and alias else m.end(2) + mask[m.end(2):].index(")") + 1
            src = src[:m.start()] + rep + src[end:]
        from schema.type_methods import method_map, fn_name
        owners: dict = {}
        for tname, meths in method_map(self.types).items():
            for meth, (_kind, what) in meths.items():
                if what == "FUNCTION":
                    owners.setdefault(meth, set()).add(tname)
        packages = {p.upper() for p in (self.package_names or set())}
        mask = self._blank_literals(src)
        for m in reversed(list(re.finditer(
                r"(?i)(?<![\w$#.])([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\.\s*([A-Za-z_][\w$#]*)\s*\(", mask))):
            meth, obj = m.group(2).upper(), m.group(1)
            if len(owners.get(meth, ())) != 1 or obj.split(".")[0].upper() in packages:
                continue
            if "." not in obj and obj.upper() in self.types:          # Type.static(...)
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            args = src[m.end():close].strip()
            T = next(iter(owners[meth]))
            src = src[:m.start()] + f"{fn_name(T, meth)}({obj}{', ' + args if args else ''})" + src[close + 1:]
            warnings.append(f"{obj}.{meth.lower()}() → {fn_name(T, meth)}({obj}) (object type method)")
        return self._object_attributes(src)

    def _object_attributes(self, src: str) -> str:
        """``a.obj_col.attr`` — an attribute of an object-type column read
        through the table alias — → ``(a.obj_col).attr``: PostgreSQL reads
        ``a.obj_col`` as schema.table and needs the composite in parentheses."""
        attrs = {a.upper() for t in (self.types or {}).values() if getattr(t, "kind", "") == "object"
                 for a, _ in t.attrs}
        if not attrs:
            return src
        mask = self._blank_literals(src)
        aliases = {m.group(2).upper() for m in re.finditer(
            r"(?i)(?:\b(?:FROM|JOIN)|,)\s+(?!\()([A-Za-z_][\w$#.]*)\s+(?:AS\s+)?([A-Za-z_][\w$#]*)", mask)
            if m.group(2).upper() not in self._NOT_ALIAS}
        if not aliases:
            return src
        out, pos = [], 0
        for m in re.finditer(r"(?i)(?<![\w$#.(])([A-Za-z_][\w$#]*)\s*\.\s*([A-Za-z_][\w$#]*)\s*\.\s*"
                             r"([A-Za-z_][\w$#]*)\b(?!\s*[.(])", mask):
            if m.group(1).upper() in aliases and m.group(3).upper() in attrs:
                out += [src[pos:m.start()], f"({src[m.start(1):m.end(1)]}.{src[m.start(2):m.end(2)]})."
                                            f"{src[m.start(3):m.end(3)]}"]
                pos = m.end()
        return "".join(out) + src[pos:]

    @classmethod
    def _unquote_upper(cls, src: str) -> str:
        """``"LOAN_KIND"`` → ``loan_kind`` (outside literals): in Oracle a
        quoted upper-case name is the unquoted identifier, which PostgreSQL
        folds to lower case. Reserved words stay quoted (lower case)."""
        from schema.identifiers import pg_ident
        mask = cls._blank_literals(src)
        out, pos = [], 0
        for m in re.finditer(r'"([A-Z][A-Z0-9_$#]*)"', mask):
            name = pg_ident(m.group(1).lower())
            out += [src[pos:m.start()], f'"{name}"' if name in cls._PG_RESERVED else name]
            pos = m.end()
        return "".join(out) + src[pos:]

    #: PostgreSQL's reserved (and type/function-name) key words: as column
    #: names they must stay quoted.
    _PG_RESERVED = frozenset("""all analyse analyze and any array as asc asymmetric both case cast check collate
        column constraint create current_catalog current_date current_role current_time current_timestamp
        current_user default deferrable desc distinct do else end except false fetch for foreign from grant group
        having in initially intersect into lateral leading limit localtime localtimestamp not null offset on only
        or order placing primary references returning select session_user some symmetric system_user table then
        to trailing true union unique user using variadic when where window with authorization binary collation
        concurrently cross current_schema freeze full ilike inner is isnull join left like natural notnull outer
        overlaps right similar tablesample verbose""".split())

    @staticmethod
    def _xmltable_default_ns(src: str) -> str:
        m = re.search(r"(?is)\bXMLNAMESPACES\s*\(\s*DEFAULT\s+('[^']*')\s*\)", src)
        if not m:
            return src
        src = src[:m.start()] + f"XMLNAMESPACES({m.group(1)} AS dflt)" + src[m.end():]

        def qualify(path: str) -> str:
            steps = re.split(r"(/+)", path)
            out = []
            for s in steps:
                if not s or s.startswith("/") or s.startswith("@") or ":" in s.split("[")[0] or \
                        s in (".", "..", "*") or s.endswith("()") or not re.match(r"[A-Za-z_]", s):
                    out.append(s)
                else:
                    out.append("dflt:" + s)
            return "".join(out)
        start = m.start()
        rest = src[start:]
        rest = re.sub(r"(?is)(\bXMLNAMESPACES\s*\([^)]*\)\s*,\s*)'([^']*)'",
                      lambda k: k.group(1) + "'" + qualify(k.group(2)) + "'", rest, count=1)
        rest = re.sub(r"(?i)(\bPATH\s+)'([^']*)'", lambda k: k.group(1) + "'" + qualify(k.group(2)) + "'", rest)
        return src[:start] + rest

    def convert_query(self, sql: str) -> TranspileResult:
        """Convert a standalone Oracle SELECT (a view's text) — the SQL-level
        rewrites only: quoting, database links, CONNECT BY, (+) joins,
        Oracle-supplied packages, built-in functions (NVL, DECODE, ROWNUM,
        LISTAGG, MINUS, DUAL ...) and TABLE(...)."""
        warnings: list[str] = []
        self._current_name, self._pre_ddl = "", []
        src = self._convert_q_quotes(sql.strip().rstrip(";").rstrip())
        src = null_tolerant_concat(src, warnings, self.concat_style)
        if "@" in src:
            src = self._transform_db_links(src, warnings)
        from schema.dictionary_views import rewrite_dictionary_refs
        src = rewrite_dictionary_refs(src, warnings)
        # The hierarchical rewrite finds a query's end by its ';' (as in a
        # routine body); a view's text has none, so every hierarchical view
        # was left unconverted. Give it one for the rewrite, then drop it.
        src = self._transform_connect_by(src + ";", warnings).rstrip().rstrip(";").rstrip()
        if re.search(r"(?i)\b(?:UN)?PIVOT\b", src):
            from schema.pivot import convert_pivots
            src = convert_pivots(src, warnings)
        if re.search(r"(?i)\bMATCH_RECOGNIZE\b|\bMODEL\s+(?:PARTITION|DIMENSION)\b", src):
            from schema.model_match import convert_match_recognize, convert_model
            src = convert_model(convert_match_recognize(src, warnings), warnings)
        src = self._transform_legacy_outer_join(src, warnings)
        src = self._transform_dbms(src, warnings)
        src = self._transform_builtins(src, warnings)
        src = self._sql_constructs(src, warnings)
        src = self._query_collections_and_methods(src, warnings)
        # WITH READ ONLY: no view clause in PostgreSQL (revoke INSERT/UPDATE/
        # DELETE instead); WITH CHECK OPTION exists as it is.
        if re.search(r"(?i)\bWITH\s+READ\s+ONLY\b", src):
            src = re.sub(r"(?is)\s*\bWITH\s+READ\s+ONLY(?:\s+CONSTRAINT\s+[\w$#\"]+)?\s*$", "", src)
            warnings.append("WITH READ ONLY dropped — grant only SELECT on the view to keep it read-only")
        src = re.sub(r"(?is)(\bWITH\s+CHECK\s+OPTION)\s+CONSTRAINT\s+[\w$#\"]+\s*$", r"\1", src)
        # Oracle's view text quotes names it generated ("LOAN_KIND"): an
        # upper-case quoted name is the plain identifier.
        src = self._unquote_upper(src)
        src = re.sub(r"(?i)(\b(?:FROM|JOIN|IN)\s*\(?\s*|,\s*)TABLE\s*\(\s*([\w.$]+\s*\([^()]*\))\s*\)",
                     r"\1\2", src)
        src = re.sub(r"(?i)(\b(?:FROM|JOIN)\s+|,\s*)TABLE\s*\(\s*([A-Za-z_][\w$#.]*)\s*\)", r"\1\2()", src)
        src = re.sub(r"\bROWID\b", "ctid", src, flags=re.IGNORECASE)
        return TranspileResult(original=sql, converted=src, warnings=warnings,
                               object_type="view", object_name="")

    # ── Literals and bind variables ───────────────────────────────────────────

    _Q_CLOSE = {"[": "]", "{": "}", "(": ")", "<": ">"}

    @classmethod
    def _convert_q_quotes(cls, src: str) -> str:
        """Oracle alternative quoting ``q'[it's]'`` → ``'it''s'``."""
        out, i = [], 0
        while True:
            m = re.search(r"(?<![\w'])[nN]?[qQ]'(.)", src[i:])
            if not m:
                out.append(src[i:])
                return "".join(out)
            start = i + m.start()
            opener = m.group(1)
            closer = cls._Q_CLOSE.get(opener, opener)
            body_start = i + m.end()
            end = src.find(closer + "'", body_start)
            if end == -1:
                out.append(src[i:])
                return "".join(out)
            body = src[body_start:end]
            out.append(src[i:start] + "'" + body.replace("'", "''") + "'")
            i = end + 2

    def _strip_bind_colons(self, src: str, warnings: list[str]) -> str:
        """``WHERE c = :p_dept`` in static SQL → ``p_dept``: inside a routine
        an Oracle bind reference is just the variable (":" is a syntax error
        in PL/pgSQL). Dynamic SQL keeps its placeholders — they are in string
        literals, which this skips; ":=" and "::" are left alone."""
        body = re.search(r"AS\s+\$\$", src, re.IGNORECASE)
        if not body:
            return src
        head, rest = src[:body.end()], src[body.end():]
        changed = []

        def _sub(m: re.Match) -> str:
            if self._in_string_or_comment(rest, m.start()):
                return m.group(0)
            changed.append(m.group(1))
            return m.group(1)
        rest = re.sub(r"(?<![:\w$#'])\:([A-Za-z_][\w$#]*)(?![\w$#])(?!\s*=)", _sub, rest)
        if changed:
            warnings.append("Bind references " + ", ".join(sorted({":" + c for c in changed}))
                            + " in static SQL now use the variables directly")
        return head + rest

    # ── Implicit loop records ─────────────────────────────────────────────────

    @staticmethod
    def _declare_loop_records(src: str) -> str:
        """Oracle declares a cursor-FOR loop's record implicitly; PL/pgSQL
        requires it for a loop over a query ("loop variable of loop over rows
        must be a record variable"). Declare ``<name> RECORD;`` for every
        ``FOR <name> IN (query)`` / ``FOR <name> IN SELECT|WITH`` not already
        declared. Loops over a bound cursor declare their own record in
        PL/pgSQL and are left alone."""
        names = []
        for m in re.finditer(r"\bFOR\s+(\w+)\s+IN\s*(?:\(\s*)?(?:SELECT|WITH)\b",
                             src, re.IGNORECASE):
            if m.group(1).lower() not in names:
                names.append(m.group(1).lower())
        extra = []
        if re.search(r"\b__row_count\b", src):
            extra.append(("__row_count", "INTEGER", "SQL%ROWCOUNT"))
        for v in sorted(set(re.findall(r"\b__rc_\w+\b", src))):
            extra.append((v, "INTEGER := 0", "cursor %ROWCOUNT"))
        if re.search(r"\b__bulk_idx\b", src):
            extra += [("__bulk_idx", "INTEGER[]", "SQL%BULK_EXCEPTIONS"),
                      ("__bulk_code", "TEXT[]", "SQL%BULK_EXCEPTIONS"),
                      ("__bulk_msg", "TEXT[]", "SQL%BULK_EXCEPTIONS")]
        for v in sorted(set(re.findall(r"\b__dsql_\w+\b", src))):
            extra.append((v, "TEXT", "DBMS_SQL cursor statement"))
        for v in sorted(set(re.findall(r"\b__dcur_\w+\b", src))):
            extra.append((v, "REFCURSOR", "DBMS_SQL query cursor"))
        if not names and not extra:
            return src
        body = re.search(r"AS\s+\$\$", src, re.IGNORECASE)
        if not body:
            return src
        decl = re.search(r"\bDECLARE\b", src[body.end():], re.IGNORECASE)
        first_begin = re.search(r"\bBEGIN\b", src[body.end():], re.IGNORECASE)
        if not decl or (first_begin and first_begin.start() < decl.start()):
            # No declaration section yet (a routine with no variables): open one.
            if not first_begin:
                return src
            src = src[:body.end() + first_begin.start()] + "DECLARE\n" + src[body.end() + first_begin.start():]
            decl = re.search(r"\bDECLARE\b", src[body.end():], re.IGNORECASE)
        at = body.end() + decl.end()
        begin = re.search(r"\bBEGIN\b", src[at:], re.IGNORECASE)
        section = src[at:at + begin.start()] if begin else ""
        declared = lambda n: re.search(rf"^\s*{re.escape(n)}\s+", section,
                                       re.IGNORECASE | re.MULTILINE)
        lines = "".join(f"\n  {n} RECORD;  -- implicit in Oracle's cursor FOR loop"
                        for n in names if not declared(n))
        lines += "".join(f"\n  {n} {t};  -- replaces Oracle's {why}"
                         for n, t, why in extra if not declared(n))
        if not lines:
            return src
        # Each added line ends in a "--" comment: when the declarations (or
        # BEGIN) follow on the same line, as in "IS v NUMBER; BEGIN", start
        # them on a new line or the comment swallows them.
        rest = src[at:]
        sep = "" if re.match(r"[ \t]*(?:\r?\n|$)", rest) else "\n  "
        return src[:at] + lines + sep + rest.lstrip(" \t") if sep else src[:at] + lines + rest

    # ── GOTO ──────────────────────────────────────────────────────────────────

    _LOOP_END_LABEL = re.compile(
        r"<<\s*(?P<label>\w+)\s*>>\s*NULL\s*;\s*END\s+LOOP(?:\s+(?P<loop>\w+))?\s*;",
        re.IGNORECASE)

    @staticmethod
    def _blank_literals(src: str) -> str:
        """Same-length copy of ``src`` with string literals and comments
        replaced by spaces, so keyword scans can't be fooled and offsets
        still index the original text."""
        out, i, n = list(src), 0, len(src)
        while i < n:
            if src[i] == "'":
                j = i + 1
                while j < n and not (src[j] == "'" and not src.startswith("''", j)):
                    j += 2 if src.startswith("''", j) else 1
                end = min(j + 1, n)
            elif src.startswith("--", i):
                end = src.find("\n", i)
                end = n if end == -1 else end
            elif src.startswith("/*", i):
                end = src.find("*/", i + 2)
                end = n if end == -1 else end + 2
            else:
                i += 1
                continue
            for k in range(i, end):
                if out[k] != "\n":
                    out[k] = " "
            i = end
        return "".join(out)

    _BLOCK_TOKEN = re.compile(
        r"\bEND\s+(?:IF|LOOP|CASE)\b|\bEND\b|\bBEGIN\b|\bLOOP\b|\bIF\b|\bCASE\b"
        r"|\bEXCEPTION\b|\b(?:EXIT|CONTINUE)\b(?:\s+(?!WHEN\b)\w+)?",
        re.IGNORECASE)

    def _convert_backward_goto(self, src: str, warnings: list[str]) -> str:
        """Rewrite the retry idiom — ``<<L>> stmt; ... GOTO L; ...`` with every
        GOTO after its label in the same block — as a labelled loop::

            <<L>> LOOP stmt; ... CONTINUE L; ... EXIT L; END LOOP L;

        Applied only when that is provably the same control flow: the label
        heads a plain statement (not a loop or block, which PL/pgSQL labels
        natively), each GOTO lies before the end of the label's block (or its
        EXCEPTION section), and no unlabelled EXIT/CONTINUE in that span
        would be captured by the new loop."""
        for m in list(re.finditer(r"<<\s*(\w+)\s*>>", src)):
            label = m.group(1)
            masked = self._blank_literals(src)
            lm = re.search(rf"<<\s*{label}\s*>>", masked)
            if not lm:
                continue
            after = masked[lm.end():]
            if re.match(r"\s*(?:LOOP|FOR|WHILE|DECLARE|BEGIN)\b", after, re.IGNORECASE):
                continue
            gotos = list(re.finditer(rf"\bGOTO\s+{label}\s*;", masked, re.IGNORECASE))
            if not gotos or any(g.start() < lm.end() for g in gotos):
                continue
            depth = loops = 0
            loop_stack: list[bool] = []
            stop = None
            safe = True
            for t in self._BLOCK_TOKEN.finditer(masked, lm.end()):
                tok = t.group(0).upper().split()
                head = tok[0]
                if head == "END":
                    if depth == 0:
                        stop = t.start()
                        break
                    depth -= 1
                    if loop_stack and loop_stack.pop():
                        loops -= 1
                elif head == "EXCEPTION" and depth == 0:
                    stop = t.start()
                    break
                elif head in ("EXIT", "CONTINUE"):
                    if len(tok) == 1 and loops == 0:
                        safe = False
                        break
                elif head in ("BEGIN", "LOOP", "IF", "CASE"):
                    depth += 1
                    loop_stack.append(head == "LOOP")
                    loops += head == "LOOP"
            if not safe or stop is None or any(g.start() > stop for g in gotos):
                continue
            indent = re.search(r"[ \t]*$", src[:lm.start()]).group(0)
            body_end = len(src[:stop].rstrip())
            close_indent = re.search(r"[ \t]*$", src[:stop]).group(0)
            src = (src[:lm.end()] + "\n" + indent + "LOOP"
                   + src[lm.end():body_end]
                   + f"\n{indent}  EXIT {label};\n{indent}END LOOP {label};\n"
                   + close_indent + src[stop:])
            src = re.sub(rf"\bGOTO\s+{label}\s*;", f"CONTINUE {label};", src,
                         flags=re.IGNORECASE)
            warnings.append(
                f"GOTO {label} (jump back to retry) rewritten as a labelled LOOP "
                f"with CONTINUE {label}")
        return src

    def _convert_goto(self, src: str, warnings: list[str], blockers: list[str]) -> str:
        """PL/pgSQL has no GOTO. Two common Oracle idioms are rewritten:
        a jump to a label sitting on ``NULL;`` just before ``END LOOP`` means
        "next iteration", which is CONTINUE (``CONTINUE <loop>`` when the loop
        is named, so it stays correct from inside nested blocks); a jump back
        to an earlier label in the same block is a retry, which becomes a
        labelled LOOP. Any other GOTO is a blocker for a person to restructure."""
        src = self._convert_backward_goto(src, warnings)
        for m in list(self._LOOP_END_LABEL.finditer(src)):
            label, loop = m.group("label"), m.group("loop")
            gotos = list(re.finditer(rf"\bGOTO\s+{label}\s*;", src[:m.start()], re.IGNORECASE))
            if not gotos:
                continue
            if not loop:
                # Unnamed loop: a bare CONTINUE is only right if no other loop
                # opens between the GOTO and the label.
                between = src[gotos[0].end():m.start()]
                if re.search(r"\bLOOP\b", re.sub(r"\bEND\s+LOOP\b", "", between,
                                                  flags=re.IGNORECASE), re.IGNORECASE):
                    continue
            target = f"CONTINUE {loop};" if loop else "CONTINUE;"
            src = re.sub(rf"\bGOTO\s+{label}\s*;", target, src, flags=re.IGNORECASE)
            src = re.sub(rf"<<\s*{label}\s*>>\s*", "", src, count=1)
            warnings.append(f"GOTO {label} (jump to the end of the loop) rewritten as {target}")
        if not re.search(r"\bGOTO\b", src, re.IGNORECASE):
            # An earlier pass warns "GOTO is not supported" on sight; once
            # every GOTO has been rewritten that warning is simply untrue.
            warnings[:] = [w for w in warnings if not w.startswith("GOTO is not supported")]
        for g in re.finditer(r"\bGOTO\s+(\w+)", src, re.IGNORECASE):
            blockers.append(
                f"GOTO {g.group(1)} has no PL/pgSQL equivalent — restructure it "
                f"(e.g. with EXIT / CONTINUE or an IF) and apply by hand")
        return src

    # ── Package flattening ────────────────────────────────────────────────────

    @staticmethod
    def _flatten_package(
        source: str, obj_name: str, warnings: list[str],
    ) -> Optional[str]:
        """
        Flatten an Oracle package into standalone PostgreSQL functions.

        Returns None when flattening is not possible, in which case the caller
        falls back to the ordinary transform chain.
        """
        try:
            from schema.package_converter import PackageConverter
        except ImportError:                     # pragma: no cover - defensive
            warnings.append("PackageConverter unavailable — package not flattened")
            return None

        # A package arrives as SPEC, BODY, or both. Splitting on the BODY marker
        # keeps whichever halves are present.
        body_match = re.search(r"CREATE\s+(?:OR\s+REPLACE\s+)?PACKAGE\s+BODY\b",
                               source, re.IGNORECASE)
        if body_match:
            spec_source = source[:body_match.start()]
            body_source = source[body_match.start():]
        else:
            spec_source, body_source = source, source

        try:
            result = PackageConverter().convert(
                obj_name or "pkg", spec_source, body_source)
        except Exception as exc:                # pragma: no cover - defensive
            warnings.append(f"Package flattening failed: {exc}")
            return None

        if not result.pg_sql.strip() or result.objects_done == 0:
            warnings.append(
                "Package body contained no convertible routines — convert by hand"
            )
            return None

        warnings.append(
            f"Package flattened into {result.objects_done} standalone "
            f"function(s). Package-level variables become a config table and "
            f"lose their session-persistent state; update every call site from "
            f"PKG.routine(...) to the new prefixed function name."
        )
        warnings.extend(result.warnings)
        for item in result.manual_items:
            warnings.append(f"{item}: manual conversion required")
        return result.pg_sql

    # ── Trigger conversion ────────────────────────────────────────────────────

    #: An Oracle trigger header. Oracle inlines the body after the event
    #: clause; PostgreSQL has no such form, so every part has to be captured
    #: and redistributed across a function and a CREATE TRIGGER.
    _TRIGGER_RE = re.compile(
        r"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+(?P<name>[\w.]+)\s+"
        r"(?P<timing>BEFORE|AFTER|INSTEAD\s+OF)\s+"
        r"(?P<events>.+?)\s+ON\s+(?P<table>[\w.]+)\s*"
        r"(?P<refs>REFERENCING\b.+?)?"
        r"(?P<forrow>FOR\s+EACH\s+ROW\b\s*)?"
        r"(?:WHEN\s*\((?P<when>.*?)\)\s*)?"
        r"(?P<body>(?:DECLARE|BEGIN)\b.*)$",
        re.IGNORECASE | re.DOTALL,
    )

    def _convert_trigger(
        self, source: str, obj_name: str, warnings: list[str],
    ) -> Optional[str]:
        """Split an Oracle trigger into a PostgreSQL function plus a binding.

        Oracle writes the body inline in CREATE TRIGGER. PostgreSQL requires a
        separate ``RETURNS trigger`` function and a CREATE TRIGGER that calls
        it, so the Oracle form cannot be patched into shape by the ordinary
        regex chain — it has to be taken apart and rebuilt.

        Returns None when the header doesn't parse, so the caller falls back to
        the ordinary chain rather than emitting something worse.
        """
        m = self._TRIGGER_RE.search(source)
        if not m:
            warnings.append(
                "Trigger header could not be parsed — convert it by hand into a "
                "RETURNS trigger function plus a CREATE TRIGGER that calls it"
            )
            return None

        name = m.group("name")
        timing = re.sub(r"\s+", " ", m.group("timing")).upper()
        events = re.sub(r"\s+", " ", m.group("events")).strip().upper()
        table = m.group("table")
        for_each_row = bool(m.group("forrow"))
        when = (m.group("when") or "").strip()
        body = m.group("body")

        if m.group("refs"):
            warnings.append(
                "REFERENCING clause dropped — PostgreSQL always names the row "
                "variables NEW and OLD"
            )

        # Run the body through the ordinary body transforms. The header/footer
        # steps are deliberately skipped: this routine writes those itself.
        body = self._transform_trigger_body(body, warnings)

        # What a trigger function must return is decided by when it fires, and
        # getting it wrong silently drops the row.
        if timing == "AFTER":
            # The return value is ignored for AFTER; NULL is the convention.
            ret = "NULL"
        elif "DELETE" in events and "INSERT" not in events and "UPDATE" not in events:
            ret = "OLD"          # NEW does not exist in a DELETE trigger
        else:
            ret = "NEW"

        if not for_each_row:
            # A statement-level trigger has no NEW/OLD at all.
            ret = "NULL"
            if re.search(r"\b(NEW|OLD)\s*\.", body):
                warnings.append(
                    "Statement-level trigger references NEW/OLD, which do not "
                    "exist outside a row trigger — add FOR EACH ROW or rewrite"
                )

        fn_name = f"{name}_fn"
        body = self._ensure_trigger_return(body, ret)

        when_clause = ""
        if when:
            # PostgreSQL's WHEN sees NEW/OLD without Oracle's colon prefix.
            when_clause = f"\nWHEN ({re.sub(r':(NEW|OLD)\b', r'\1', when, flags=re.IGNORECASE)})"

        level = "FOR EACH ROW" if for_each_row else "FOR EACH STATEMENT"
        warnings.append(
            f"Trigger split into function {fn_name}() plus a CREATE TRIGGER "
            f"that calls it — PostgreSQL has no inline trigger body"
        )
        return (
            f"CREATE OR REPLACE FUNCTION {fn_name}()\n"
            f"  RETURNS trigger\n"
            f"  LANGUAGE plpgsql\n"
            f"AS $$\n"
            f"{body}\n"
            f"$$;\n\n"
            f"CREATE TRIGGER {name}\n"
            f"{timing} {events} ON {table}\n"
            f"{level}{when_clause}\n"
            f"EXECUTE FUNCTION {fn_name}();"
        )

    def _transform_trigger_body(self, body: str, warnings: list[str]) -> str:
        """Body-only transform chain, plus the :NEW/:OLD rewrite."""
        # Oracle binds the row variables with a colon; PostgreSQL does not.
        body = re.sub(r":(NEW|OLD)\b", lambda m: m.group(1).upper(), body,
                      flags=re.IGNORECASE)

        # SELECT seq.NEXTVAL INTO NEW.col FROM DUAL -> a plain assignment.
        # Left as a SELECT it is legal but pointlessly round-trips the planner.
        body = re.sub(
            r"SELECT\s+(\w+)\.NEXTVAL\s+INTO\s+(NEW\.\w+)\s*(?:FROM\s+DUAL\s*)?;",
            r"\2 := nextval('\1');",
            body, flags=re.IGNORECASE,
        )

        body = self._transform_declarations(body, warnings)
        body = self._transform_exceptions(body, warnings)
        body = self._transform_cursors(body, warnings)
        body = self._transform_dml(body, warnings)
        body = self._transform_builtins(body, warnings)
        body = self._transform_types(body, warnings)
        body = self._transform_pragmas(body, warnings)
        body = self._transform_dbms(body, warnings)
        return body.strip()


    #: EXECUTE IMMEDIATE 'ALTER TABLE t DISABLE|ENABLE [NO]VALIDATE CONSTRAINT c ...'
    #: as one literal, or built as 'ALTER TABLE ' || t || ' DISABLE CONSTRAINT ' || c.
    _TOGGLE_LIT = re.compile(
        r"(?is)\bEXECUTE\s+IMMEDIATE\s+'\s*ALTER\s+TABLE\s+(?P<t>[\w$#.\"]+)\s+(?P<op>DISABLE|ENABLE)"
        r"(?:\s+(?P<v>NO)?VALIDATE)?\s+CONSTRAINT\s+(?P<c>[\w$#\"]+)(?P<tail>(?:\s+\w+)*)\s*'\s*;")
    _TOGGLE_CAT = re.compile(
        r"(?is)\bEXECUTE\s+IMMEDIATE\s+'\s*ALTER\s+TABLE\s*'\s*\|\|\s*(?P<t>[^|;]+?)\s*\|\|\s*"
        r"'\s*(?P<op>DISABLE|ENABLE)(?:\s+(?P<v>NO)?VALIDATE)?\s+CONSTRAINT\s*'\s*\|\|\s*(?P<c>[^|;]+?)"
        r"(?P<tail>)\s*;")

    def _constraint_toggles(self, src: str, warnings: list[str]) -> str:
        """Oracle can disable a constraint and enable it again (re-checking
        every row unless NOVALIDATE); PostgreSQL cannot disable one. The usual
        use — switch a foreign key off while a key value is changed in both
        tables, then back on — becomes oracle_compat.ora_disable_constraint
        (saves the definition, drops the constraint) and ora_enable_constraint
        (adds it back from the saved definition: it validates, and fails on a
        violating row as Oracle's ENABLE does; NOVALIDATE adds it NOT VALID)."""
        def _sub(m: re.Match, literal: bool) -> str:
            tail = (m.group("tail") or "").upper()
            if "CASCADE" in tail:
                warnings.append("DISABLE CONSTRAINT ... CASCADE left as is — the dependent foreign keys "
                                "must be dropped and re-added by hand")
                return m.group(0)
            # concat(t): a dynamic-SQL piece made NULL-tolerant (schema/null_concat.py)
            q = (lambda x: "'" + x.replace('"', "").replace("'", "''") + "'") if literal else \
                (lambda x: re.sub(r"(?is)^concat\((.*)\)$", r"\1", x.strip()))
            if m.group("op").upper() == "DISABLE":
                return f"PERFORM ora_disable_constraint({q(m.group('t'))}, {q(m.group('c'))});"
            validate = "false" if m.group("v") else "true"
            return f"PERFORM ora_enable_constraint({q(m.group('t'))}, {q(m.group('c'))}, {validate});"
        new = self._TOGGLE_LIT.sub(lambda m: _sub(m, True), src)
        new = self._TOGGLE_CAT.sub(lambda m: _sub(m, False), new)
        if new != src:
            warnings.append("ALTER TABLE ... DISABLE/ENABLE CONSTRAINT rewritten: PostgreSQL cannot disable a "
                            "constraint, so it is dropped (definition saved) and added back on ENABLE")
        return new

    def _transform_legacy_outer_join(self, src: str, warnings: list[str]) -> str:
        """Oracle's ``(+)`` outer-join operator -> ANSI LEFT JOINs.

        ``(+)`` is a syntax error in PostgreSQL. schema.outer_join rewrites
        every query block with any number of tables; a block it cannot
        resolve unambiguously is left as is with a warning, because a wrong
        join direction silently changes the result set. (The former
        two-table fallback turned "a.id = b.id (+) OR a.k = 1" into
        "WHERE OR a.k = 1".)
        """
        if not re.search(r"[(]\s*[+]\s*[)]", src):
            return src
        from schema.outer_join import rewrite_outer_joins
        src, ow = rewrite_outer_joins(src)
        warnings.extend(ow)
        return src

    @staticmethod
    def _rewrite_pipe_row(src: str) -> str:
        """``PIPE ROW(expr);`` -> ``RETURN NEXT expr;``, matching parens properly.

        A character-class match like ``\\(([^)]*)\\)`` stops at the first
        closing paren, so ``PIPE ROW(product_rec(a, b));`` was left untouched —
        and silently, because the row-constructor call is exactly the common
        case. Scanning for the balanced paren is the only way to get it right.
        """
        out: list[str] = []
        pos = 0
        for m in re.finditer(r"\bPIPE\s+ROW\s*\(", src, re.IGNORECASE):
            if m.start() < pos:
                continue
            depth, i, in_str = 1, m.end(), False
            while i < len(src) and depth:
                ch = src[i]
                if ch == "'":
                    in_str = not in_str
                elif not in_str:
                    if ch == "(":
                        depth += 1
                    elif ch == ")":
                        depth -= 1
                i += 1
            if depth:                       # unbalanced — leave it alone
                continue
            inner = src[m.end():i - 1].strip()
            tail = re.match(r"\s*;", src[i:])
            end = i + (tail.end() if tail else 0)
            out.append(src[pos:m.start()])
            out.append(f"RETURN NEXT {inner};")
            pos = end
        out.append(src[pos:])
        return "".join(out)

    @staticmethod
    def _ensure_trigger_return(body: str, ret: str) -> str:
        """Guarantee the function returns — without one the row is dropped."""
        if re.search(r"\bRETURN\s+(NEW|OLD|NULL)\s*;", body, re.IGNORECASE):
            return body
        # Insert before the final END; of the outermost block.
        m = None
        for m in re.finditer(r"\bEND\s*;\s*$", body, re.IGNORECASE):
            pass
        if m:
            return f"{body[:m.start()]}  RETURN {ret};\n{body[m.start():]}"
        return f"{body}\n  RETURN {ret};"

    # ── Detection ─────────────────────────────────────────────────────────────

    #: Comments, stripped before an object is identified. The detector used to
    #: search the raw text with the CREATE prefix optional, so any prose
    #: containing the word package, function, procedure or trigger followed by
    #: a word produced an object: the banner "A package that uses the
    #: constructs transpilers struggle with" was reported, converted and
    #: counted as PACKAGE THAT. Phantom objects inflate every per-object
    #: figure, and they compile cleanly — because they are comments — so they
    #: inflate a conversion rate in the flattering direction.
    _COMMENTS_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)

    def _detect_object_type(self, source: str) -> tuple[str, str]:
        upper = self._COMMENTS_RE.sub(" ", source.upper()).lstrip()
        pattern = (
            r"(?P<type>PROCEDURE|FUNCTION|PACKAGE\s+BODY|PACKAGE|TRIGGER)"
            r"\s+(?P<name>\w+)"
        )
        # A real definition is anchored on CREATE. Prefer that reading, and
        # only fall back to a bare match for the callers that hand over a
        # body with its CREATE header already removed.
        m = re.search(r"CREATE\s+(?:OR\s+REPLACE\s+)?" + pattern, upper) \
            or re.match(pattern, upper)
        if m:
            return m.group("type").split()[0].lower(), m.group("name")
        return "block", ""

    # ── sqlglot first pass ────────────────────────────────────────────────────

    def _sqlglot_pass(self, src: str, warnings: list[str]) -> str:
        # Skip sqlglot for PL/SQL procedural blocks — sqlglot mangles the body
        # (strips declarations, built-in calls, exception blocks, etc.).
        # The regex-based transforms below handle PL/SQL correctly.
        upper = src.upper()
        if re.search(
            r"\b(PROCEDURE|FUNCTION|PACKAGE|TRIGGER|BEGIN)\b",
            upper,
        ):
            return src

        try:
            import sqlglot
            result = sqlglot.transpile(src, read="oracle", write="postgres", error_level=sqlglot.ErrorLevel.WARN)
            if result and result[0] and result[0].strip():
                return result[0]
        except Exception as e:
            warnings.append(f"sqlglot pass skipped: {e}")
        return src

    # ── Header transforms ─────────────────────────────────────────────────────

    #: An Oracle routine header. The parameter list, the RETURN type and the
    #: trailing modifiers are each optional, so this matches a parameterless
    #: procedure and a DETERMINISTIC function alike. Anchoring on the closing
    #: IS/AS is what makes the whole header rewritable in one pass.
    #: CREATE OR REPLACE is optional because routines extracted from a package
    #: body arrive as a bare ``PROCEDURE name (...) IS``.
    _HEADER_RE = re.compile(
        r"(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?"
        r"(?P<kind>PROCEDURE|FUNCTION)\s+"
        r"(?P<name>[\w.]+)\s*"
        # Parameter defaults may hold calls — DEFAULT TRUNC(SYSDATE) — so
        # allow nested parentheses (a [^)]* list stopped at the first ")" and
        # left the whole header unconverted).
        rf"(?:\(\s*(?P<params>{_BALANCED}?)\s*\))?"
        r"(?:\s+RETURN\s+(?P<rettype>[\w.%$#]+(?:\s*\(\s*\d+(?:\s*,\s*\d+)?\s*\))?))?"
        r"(?P<mods>(?:\s+(?:DETERMINISTIC|PIPELINED|PARALLEL_ENABLE(?:\s*\([^()]*\))?"
        r"|RESULT_CACHE(?:\s+RELIES_ON\s*\([^()]*\))?"
        r"|AUTHID\s+(?:CURRENT_USER|DEFINER)|ACCESSIBLE\s+BY\s*\([^()]*\)))*)"
        r"\s+(?:IS|AS)\b",
        re.IGNORECASE,
    )

    def _transform_header(
        self, src: str, obj_type: str, warnings: list[str], state: dict,
    ) -> str:
        m = self._HEADER_RE.search(src)
        if not m:
            if re.search(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:PROCEDURE|FUNCTION)\b",
                         src, re.IGNORECASE):
                warnings.append(
                    "Routine header could not be parsed — the body was converted "
                    "but the CREATE FUNCTION header needs writing by hand"
                )
            return src

        name = m.group("name")
        params, has_out = self._convert_params(m.group("params") or "", warnings)
        mods = re.sub(r"\s+", " ", (m.group("mods") or "")).upper()
        rettype = m.group("rettype")

        if "PIPELINED" in mods:
            base = self._map_type(rettype) if rettype else "record"
            if rettype and self._collection(rettype):
                # A pipelined function returns the collection's ROWS.
                base = self._elem_pg(self._collection(rettype))
            # A user-defined Oracle collection type has no PostgreSQL
            # counterpart and _map_type passes it through unchanged. Emitting
            # it as though PostgreSQL knew it produces DDL that fails at
            # creation, so say which type has to exist first.
            if rettype and base.upper() == rettype.upper() \
                    and base.upper() not in self.TYPE_MAP:
                warnings.append(
                    f"Return type {rettype} is a user-defined Oracle collection "
                    f"type with no PostgreSQL equivalent — create a composite "
                    f"type (or use RETURNS TABLE(...)) before this function will "
                    f"install"
                )
            returns = f"SETOF {base}"
            warnings.append(
                "PIPELINED function converted to RETURNS SETOF — replace each "
                "PIPE ROW(x) with RETURN NEXT x"
            )
        elif rettype and self._collection(rettype):
            # A function returning a collection is how Oracle reports hand
            # rows to TABLE(fn(...)); in PostgreSQL that is a set-returning
            # function, and callers' TABLE(fn()) becomes fn().
            returns = f"SETOF {self._elem_pg(self._collection(rettype))}"
            state["setof_collection"] = True
        elif rettype:
            returns = self._map_type(rettype)
        elif has_out:
            # PostgreSQL derives the result type from the OUT parameters, and
            # rejects an explicit RETURNS void alongside them.
            returns = None
        else:
            returns = "void"

        # Oracle DETERMINISTIC is the same contract as PostgreSQL IMMUTABLE.
        # Everything else is marked VOLATILE explicitly rather than left to the
        # default. The default is VOLATILE either way, so this changes no
        # behaviour — but an unmarked function is indistinguishable from one
        # nobody assessed, and VOLATILE blocks index use and parallel plans.
        # Where a better marker looks available, say so instead of guessing:
        # a wrong IMMUTABLE silently returns stale results from an index.
        if "DETERMINISTIC" in mods:
            volatility = "\n  IMMUTABLE"
        else:
            volatility = "\n  VOLATILE"
            if not re.search(
                r"\b(INSERT|UPDATE|DELETE|MERGE|TRUNCATE|NEXTVAL|nextval)\b",
                src[m.end():], re.IGNORECASE,
            ):
                warnings.append(
                    f"{name} marked VOLATILE (the PostgreSQL default) but writes "
                    f"nothing — if it only reads, STABLE lets the planner reuse "
                    f"the result within a statement; if it touches no tables at "
                    f"all, IMMUTABLE allows it in an index expression"
                )
        if "AUTHID CURRENT_USER" in mods:
            warnings.append(
                "AUTHID CURRENT_USER maps to SECURITY INVOKER, which is the "
                "PostgreSQL default — no clause needed"
            )

        returns_clause = f"  RETURNS {returns}\n" if returns else ""
        header = (
            f"CREATE OR REPLACE FUNCTION {name}({params})\n"
            f"{returns_clause}"
            f"  LANGUAGE plpgsql{volatility}\n"
            f"AS $$"
        )
        # COMMIT/ROLLBACK is only allowed in a PROCEDURE (run with CALL): in a
        # function it fails at run time with "invalid transaction termination".
        if obj_type == "procedure" and (name.upper() in self.txn_procs
                                        or self.has_txn_control(src[m.end():])):
            plist = self._split_top_level(params)
            last_out = max((i for i, p in enumerate(plist)
                            if re.match(r"(?i)\s*(?:(OUT|INOUT)\s+\w+|\w+\s+(OUT|INOUT)\b)", p)), default=-1)
            if any(re.search(r"(?i)\sDEFAULT\s", p) for p in plist[:last_out]):
                # A procedure's OUT arguments are part of the CALL, and
                # PostgreSQL rejects them after a parameter with a default.
                plist = [re.sub(r"(?i)\s+DEFAULT\s+.*$", "", p) if i < last_out else p
                         for i, p in enumerate(plist)]
                params = ", ".join(plist)
                warnings.append(f"{name}: DEFAULT values before an OUT parameter dropped (PostgreSQL "
                                f"procedures do not allow them there) — callers must pass those arguments")
            header = f"CREATE OR REPLACE PROCEDURE {name}({params})\n  LANGUAGE plpgsql\nAS $$"
            warnings.append(f"{name} commits or rolls back (itself or through a callee): created as a "
                            f"PROCEDURE — call it with CALL, from a procedure or the top level")
        state["opened_dollar"] = True
        return src[:m.start()] + header + src[m.end():]

    _TXN_RE = re.compile(r"(?i)\b(?:COMMIT|ROLLBACK)\b(?!\s+TO\b)(?:\s+WORK)?\s*;")

    @classmethod
    def has_txn_control(cls, body: str) -> bool:
        """True when ``body`` COMMITs or ROLLBACKs (ignoring comments; ROLLBACK
        TO SAVEPOINT is not transaction control). An autonomous transaction
        does not count: its COMMIT ends only its own work in Oracle, whereas
        a PostgreSQL PROCEDURE's COMMIT would end the caller's transaction
        too — a silent change. It stays a function, flagged for redesign."""
        code = cls._drop_undeclared_loop_labels(cls._COMMENTS_RE.sub(" ", body))
        if re.search(r"(?i)\bPRAGMA\s+AUTONOMOUS_TRANSACTION\b", code):
            return False
        return bool(cls._TXN_RE.search(code))

    @staticmethod
    def _drop_undeclared_loop_labels(src: str, warnings: Optional[list] = None) -> str:
        """``END LOOP name;`` where no ``<<name>>`` exists → ``END LOOP;``.

        Oracle accepts it, which makes a missing ';' invisible: "end loop" +
        newline + "commit;" is END LOOP with the label COMMIT — that COMMIT
        never runs in Oracle. PL/pgSQL rejects the label ("end label commit
        specified for unlabeled block"); dropping it keeps Oracle's behaviour."""
        labels = {m.group(1).lower() for m in re.finditer(r"<<\s*([A-Za-z_][\w$#]*)\s*>>", src)}

        def _end(m: re.Match) -> str:
            if m.group(1).lower() in labels:
                return m.group(0)
            if warnings is not None:
                warnings.append(f"END LOOP {m.group(1)}: Oracle read '{m.group(1)}' as a loop label "
                                f"(a ';' is missing after END LOOP), so it never ran — dropped")
            return "END LOOP;"
        return re.sub(r"(?i)\bEND\s+LOOP\s+([A-Za-z_][\w$#]*)\s*;", _end, src)

    @classmethod
    def txn_procedures(cls, procedures: dict) -> set:
        """Names of Oracle procedures that must become PROCEDUREs: those that
        COMMIT/ROLLBACK, plus every procedure that calls one (a function
        cannot run a procedure that commits). ``procedures``: {NAME: source}."""
        out = {n.upper() for n, s in procedures.items() if cls.has_txn_control(s)}
        changed = True
        while changed:
            changed = False
            for n, s in procedures.items():
                if n.upper() in out:
                    continue
                code = cls._COMMENTS_RE.sub(" ", s)
                if any(re.search(rf"(?i)(?<![\w$#.]){re.escape(c)}\s*[(;]", code) for c in out):
                    out.add(n.upper())
                    changed = True
        return out

    # ── Parameter list ────────────────────────────────────────────────────────

    @staticmethod
    def _split_top_level(text: str) -> list[str]:
        """Split on commas that are not nested inside parens or a literal."""
        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        in_str = False
        for ch in text:
            if ch == "'":
                in_str = not in_str
            if not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 0:
                    parts.append("".join(buf))
                    buf = []
                    continue
            buf.append(ch)
        if "".join(buf).strip():
            parts.append("".join(buf))
        return [p.strip() for p in parts if p.strip()]

    def _convert_params(self, raw: str, warnings: list[str]) -> tuple[str, bool]:
        """
        Oracle writes ``name mode type``; PostgreSQL writes ``mode name type``.
        Getting this backwards silently changes the signature, so the mode is
        moved rather than dropped.

        Returns the rewritten list and whether it contains any OUT/INOUT
        parameter, which decides how the RETURNS clause is written.
        """
        if not raw.strip():
            return "", False
        out: list[str] = []
        has_out = False
        seen_default = False
        for param in self._split_top_level(raw):
            param = re.sub(r"\bNOCOPY\b", " ", param, flags=re.IGNORECASE)
            # The mode must be followed by whitespace, not merely start the
            # next word: without that, "p int" parses as mode IN + type "t",
            # and "p integer" as mode IN + type "teger". The parameter list is
            # the function's signature, so a corrupted type here is silent and
            # total.
            m = re.match(
                r"(?P<pname>\w+)\s+(?:(?P<mode>IN\s+OUT|INOUT|OUT|IN)\s+)?(?P<rest>.+)$",
                param.strip(), re.IGNORECASE | re.DOTALL,
            )
            if not m:
                out.append(param.strip())
                continue

            mode = re.sub(r"\s+", " ", (m.group("mode") or "IN")).upper()
            mode = "INOUT" if mode == "IN OUT" else mode
            rest = m.group("rest").strip()

            default = ""
            dm = re.search(r"\s(?:DEFAULT\s|:=\s*)(.+)$", rest,
                           re.IGNORECASE | re.DOTALL)
            if dm:
                default = f" DEFAULT {dm.group(1).strip()}"
                rest = rest[:dm.start()].strip()

            if "%ROWTYPE" in rest.upper():
                warnings.append(
                    f"Parameter {m.group('pname')} uses %ROWTYPE — PostgreSQL "
                    "does not allow %ROWTYPE as a parameter type; declare a "
                    "composite type for the table instead"
                )

            if mode in ("OUT", "INOUT"):
                has_out = True
            # PostgreSQL: every input parameter after one with a default needs
            # one too. Oracle allows the gap (callers name the later ones);
            # DEFAULT NULL keeps those calls working.
            if mode != "OUT":
                if default:
                    seen_default = True
                elif seen_default:
                    default = " DEFAULT NULL"
                    warnings.append(f"Parameter {m.group('pname')} follows one with a default: given "
                                    f"DEFAULT NULL (PostgreSQL requires it; Oracle callers name it)")
            prefix = "" if mode == "IN" else f"{mode} "
            out.append(f"{prefix}{m.group('pname')} {self._map_type(rest)}{default}")
        return ", ".join(out), has_out

    # ── Declaration section ───────────────────────────────────────────────────

    @staticmethod
    def _ensure_declare(src: str) -> str:
        """
        Oracle implies the declaration section after IS/AS. PL/pgSQL requires
        the DECLARE keyword, and omitting it is a compile error — so insert it
        whenever declarations sit between the body delimiter and BEGIN.
        """
        m = re.search(r"AS\s+\$\$", src, re.IGNORECASE)
        if not m:
            return src
        rest = src[m.end():]
        begin = re.search(r"\bBEGIN\b", rest, re.IGNORECASE)
        if not begin:
            return src
        # Judge on the code, not comments: "-- Declare a cursor" counted as a
        # DECLARE and the real one was never inserted.
        from schema.package_calls import strip_comments
        head = strip_comments(rest[:begin.start()]).replace("#variable_conflict use_column", "")
        if not head.strip() or re.search(r"\bDECLARE\b", head, re.IGNORECASE):
            return src
        return src[:m.end()] + "\nDECLARE" + rest

    # ── Declaration block ─────────────────────────────────────────────────────

    def _transform_declarations(self, src: str, warnings: list[str]) -> str:
        # Oracle has no DECLARE before BEGIN inside a named block - pg needs it
        # Named block: AS $$ BEGIN ... → AS $$ DECLARE\nBEGIN ...
        src = re.sub(
            r"(AS\s+\$\$\s*\n)(BEGIN\b)",
            r"\1DECLARE\n\2",
            src, flags=re.IGNORECASE,
        )

        # %TYPE attribute — keep as-is with warning
        if "%TYPE" in src.upper():
            warnings.append("%TYPE attribute used — ensure referenced table/column exists in PG")

        # table%ROWTYPE is native PL/pgSQL and keeps the field types; only
        # cursor%ROWTYPE has no counterpart and becomes RECORD. (Turning every
        # %ROWTYPE into RECORD made "r.col := x" fail at run time: an
        # unassigned RECORD has no fields.)
        cursors = {m.group(1).lower() for m in
                   re.finditer(r"\bCURSOR\s+([A-Za-z_][\w$#]*)", src, re.IGNORECASE)}

        body_at = re.search(r"AS\s+\$\$", src, re.IGNORECASE)
        body_at = body_at.end() if body_at else 0

        def _rowtype(m: re.Match) -> str:
            name = m.group(2)
            if name.lower() in cursors:
                return "RECORD"
            # CREATE FUNCTION accepts %TYPE but not %ROWTYPE in its signature;
            # there the table's own row type (its name) is the exact equivalent.
            return name if m.start() < body_at else f"{name}%ROWTYPE"
        src = re.sub(r"\b(?:([A-Za-z_][\w$#]*)\.)?([A-Za-z_][\w$#]*)\s*%ROWTYPE\b", _rowtype, src,
                     flags=re.IGNORECASE)
        # INSERT INTO t VALUES rec;  →  VALUES (rec.*)
        src = re.sub(r"(?i)(\bINSERT\s+INTO\s+[\w$#.\"]+\s+VALUES\s+)([A-Za-z_][\w$#.]*)\s*;", r"\1(\2.*);", src)

        # TYPE r IS RECORD (...) → a composite type created beside the routine
        # (PL/pgSQL cannot declare types). The old rewrite left a "--" comment
        # that swallowed the rest of the line, and the RECORD it suggested has
        # no fields until assigned.
        src = self._record_types(src, warnings)

        # VARCHAR2(30 CHAR) / (30 BYTE): PostgreSQL lengths are characters.
        src = re.sub(r"\b(N?VARCHAR2?|N?CHAR)\s*\(\s*(\d+)\s+(?:CHAR|BYTE)\s*\)", r"\1(\2)", src,
                     flags=re.IGNORECASE)

        # REF CURSOR types and SYS_REFCURSOR → refcursor.
        for rc in re.findall(r"(?i)\bTYPE\s+([A-Za-z_][\w$#]*)\s+IS\s+REF\s+CURSOR\b", src):
            src = re.sub(rf"(?i)\bTYPE\s+{rc}\s+IS\s+REF\s+CURSOR\b[^;]*;",
                         f"/* REF CURSOR type {rc}: refcursor */", src)
            src = re.sub(rf"(?i)(?<![\w$#.]){rc}\b(?=\s*(?:;|,|\)|:=|DEFAULT\b))", "REFCURSOR", src)
        src = re.sub(r"\bSYS_REFCURSOR\b", "REFCURSOR", src, flags=re.IGNORECASE)

        # TYPE ... IS TABLE OF → PG array. Left in place, because the
        # declarations that use the type name would have to change too, but
        # never silently: this is one of the constructs that needs a human.
        collection = re.search(
            r"TYPE\s+(\w+)\s+IS\s+TABLE\s+OF\s+([\w%.\(\), ]+?)\s*;", src, re.IGNORECASE
        )
        if collection:
            element = collection.group(2).strip()
            warnings.append(
                f"TYPE {collection.group(1)} IS TABLE OF {element} — PG has no "
                f"collection types; declare the variable as {element}[] and "
                f"index it with [i] instead of (i)"
            )

        # Oracle NUMBER → NUMERIC
        src = re.sub(r"\bNUMBER\b", "NUMERIC", src, flags=re.IGNORECASE)

        # VARCHAR2 → VARCHAR
        src = re.sub(r"\bVARCHAR2\b", "VARCHAR", src, flags=re.IGNORECASE)

        # BOOLEAN default (PG supports it natively in plpgsql)
        # PLS_INTEGER → INTEGER
        src = re.sub(r"\bPLS_INTEGER\b", "INTEGER", src, flags=re.IGNORECASE)
        # BINARY_INTEGER → INTEGER
        src = re.sub(r"\bBINARY_INTEGER\b", "INTEGER", src, flags=re.IGNORECASE)
        # SIMPLE_INTEGER → INTEGER
        src = re.sub(r"\bSIMPLE_INTEGER\b", "INTEGER", src, flags=re.IGNORECASE)

        return src

    def _record_types(self, src: str, warnings: list[str]) -> str:
        """``TYPE r IS RECORD (a NUMBER, b VARCHAR2(10));`` → a composite type
        ``<routine>_r`` emitted before the routine (``self._pre_ddl``), and
        every declaration using ``r`` switched to it."""
        from schema.identifiers import pg_ident
        routine = (getattr(self, "_current_name", "") or "plsql").lower()
        out, pos = [], 0
        for m in re.finditer(r"\bTYPE\s+([A-Za-z_][\w$#]*)\s+IS\s+RECORD\s*\(", src, re.IGNORECASE):
            if m.start() < pos:
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            end = close + 1
            semi = re.match(r"\s*;", src[end:])
            if semi:
                end += semi.end()
            name = m.group(1)
            fields = []
            anchored = False
            for f in self._split_top_level(src[m.end():close]):
                fm = re.match(r'"?([A-Za-z_][\w$#]*)"?\s+(.+?)(?:\s+NOT\s+NULL)?(?:\s*(?::=|DEFAULT)\s*.+)?$',
                              f.strip(), re.IGNORECASE | re.DOTALL)
                if not fm:
                    anchored = True
                    break
                ftype = fm.group(2).strip()
                if re.search(r"%(?:ROW)?TYPE\b", ftype, re.IGNORECASE):
                    # table.column%TYPE: the column's type from the source
                    # dictionary, when the run has one (a composite type
                    # needs real field types; RECORD has no fields).
                    tc = re.match(r"(?i)^([\w$#]+)\.([\w$#]+)%TYPE$", ftype)
                    resolved = self.column_resolver(tc.group(1), tc.group(2)) \
                        if (tc and self.column_resolver) else None
                    if not resolved:
                        anchored = True
                        break
                    fields.append(f"{fm.group(1).lower()} {resolved}")
                    continue
                fields.append(f"{fm.group(1).lower()} {self._map_type(ftype)}")
            out.append(src[pos:m.start()])
            if anchored or not fields:
                out.append(f"/* TYPE {name} IS RECORD: declared as RECORD (a field uses %TYPE) */")
                src_rest_target = "RECORD"
                warnings.append(f"Record type {name} uses %TYPE fields — its variables are RECORD and "
                                f"have no fields until a row is assigned to them")
            else:
                tname = pg_ident(f"{routine}_{name}".lower())
                self._pre_ddl.append("DO $rt$ BEGIN\n  CREATE TYPE " + tname + " AS (" + ", ".join(fields)
                                     + ");\nEXCEPTION WHEN duplicate_object THEN NULL;\nEND $rt$")
                out.append(f"/* TYPE {name} IS RECORD: composite type {tname} */")
                src_rest_target = tname
                warnings.append(f"Record type {name} created as composite type {tname}")
            pos = end
            rest = src[pos:]
            rest = re.sub(rf"(?i)(?<![\w$#.]){re.escape(name)}\b(?=\s*(?:;|,|\)|:=|DEFAULT\b|INDEX\b|NOT\b))",
                          src_rest_target, rest)
            rest = re.sub(rf"(?i)(\bOF\s+){re.escape(name)}\b", rf"\g<1>{src_rest_target}", rest)
            src = src[:pos] + rest
        out.append(src[pos:])
        return "".join(out)

    # ── Exception handling ────────────────────────────────────────────────────

    #: ORA- codes (as used in PRAGMA EXCEPTION_INIT) → PostgreSQL conditions.
    ORA_CONDITIONS = {
        1: "unique_violation", 1400: "not_null_violation", 1407: "not_null_violation",
        2290: "check_violation", 2291: "foreign_key_violation", 2292: "foreign_key_violation",
        1476: "division_by_zero", 1722: "invalid_text_representation", 6502: "invalid_text_representation",
        1403: "no_data_found", 100: "no_data_found", 1422: "too_many_rows",
        54: "lock_not_available", 30006: "lock_not_available", 60: "deadlock_detected",
        12899: "string_data_right_truncation", 1438: "numeric_value_out_of_range",
        942: "undefined_table", 904: "undefined_column", 1031: "insufficient_privilege",
        1013: "query_canceled", 1830: "invalid_datetime_format", 1843: "invalid_datetime_format",
        1861: "invalid_datetime_format", 1847: "datetime_field_overflow", 6511: "duplicate_cursor",
        1001: "invalid_cursor_state",
        # ORA-24381 "error(s) in array DML" — raised by a converted
        # FORALL ... SAVE EXCEPTIONS with this SQLSTATE.
        24381: "UB381",
        # Advanced Queuing errors, raised with these SQLSTATEs by the
        # compatibility pack's dbms_aq (compat_pack.AQ_SQL).
        25228: "UA228",     # dequeue timeout / no message (NO_WAIT)
        25207: "UA207",     # enqueue disabled
        25226: "UA226",     # dequeue disabled
        24010: "UA010",     # queue does not exist
        24033: "UA033",     # no recipients for message
        24039: "UA039",     # recipient list on a single-consumer queue
        25231: "UA231",     # consumer_name not specified on a multi-consumer queue
    }

    @staticmethod
    def _app_errcode(code: str) -> Optional[str]:
        """-20001 → 'U0001': one SQLSTATE per RAISE_APPLICATION_ERROR code, so
        a handler for an exception mapped to that code still matches."""
        m = re.fullmatch(r"\s*-\s*(20\d{3})\s*", code or "")
        return f"U{int(m.group(1)) - 20000:04d}" if m else None

    def _package_exception_refs(self, src: str, warnings: list[str]) -> str:
        """``RAISE pkg.e_x`` / ``WHEN pkg.e_x`` for an exception declared in
        another package's spec: declare it locally as pkg__e_x with the spec's
        EXCEPTION_INIT code, so _user_exceptions maps it to the same SQLSTATE
        in every routine (raiser and handler agree)."""
        from schema.package_converter import PackageConverter
        from schema.savepoints import _mask
        mask = _mask(src)
        found: dict = {}
        for m in re.finditer(r"(?i)(?<![\w$#.])([A-Za-z_][\w$#]*)\s*\.\s*([A-Za-z_][\w$#]*)\b", mask):
            key = f"{m.group(1).upper()}.{m.group(2).upper()}"
            if key in self.package_exceptions:
                found.setdefault(key, []).append((m.start(), m.end()))
        if not found:
            return src
        edits = sorted(((s, e, k.replace(".", "__").lower()) for k, spans in found.items() for s, e in spans),
                       reverse=True)
        for s, e, local in edits:
            src = src[:s] + local + src[e:]
        decls = []
        for key in found:
            local = key.replace(".", "__").lower()
            code = self.package_exceptions[key]
            decls.append(f"{local} EXCEPTION;" + (f" PRAGMA EXCEPTION_INIT({local}, {code});" if code else ""))
        warnings.append("package exceptions " + ", ".join(k.lower() for k in found)
                        + " declared locally with their spec's error codes")
        return PackageConverter._inject_declarations(src, decls)

    def _user_exceptions(self, src: str, warnings: list[str]) -> str:
        """``e EXCEPTION;`` + ``RAISE e`` + ``WHEN e THEN`` → a SQLSTATE.

        PL/pgSQL cannot declare exception names; "type exception does not
        exist" was the result. Each name gets the PostgreSQL condition its
        PRAGMA EXCEPTION_INIT code maps to, U0nnn for -20nnn application
        codes, or a unique UE0nn of its own."""
        names = [m.group(1) for m in re.finditer(r"(?im)(?:^|;)\s*([A-Za-z_][\w$#]*)\s+EXCEPTION\s*;", src)
                 if m.group(1).upper() not in ("WHEN", "THEN", "END", "BEGIN")]
        if not names:
            return src
        codes: dict = {}
        for i, n in enumerate(names, 1):
            pm = re.search(rf"(?i)PRAGMA\s+EXCEPTION_INIT\s*\(\s*{re.escape(n)}\s*,\s*(-?\s*\d+)\s*\)\s*;", src)
            cond = None
            if pm:
                num = int(pm.group(1).replace(" ", ""))
                cond = self.ORA_CONDITIONS.get(abs(num)) or self._app_errcode(str(num))
                src = src[:pm.start()] + src[pm.end():]
                if cond is None:
                    warnings.append(f"Exception {n} was mapped to ORA{num}, which has no known "
                                    f"PostgreSQL condition — it now has its own SQLSTATE")
            codes[n.lower()] = cond or f"UE{i:03d}"
        for n in names:
            code = codes[n.lower()]
            src = re.sub(rf"(?im)(^|;)(\s*){re.escape(n)}\s+EXCEPTION\s*;",
                         rf"\1\2/* exception {n} -> SQLSTATE {code} */", src, count=1)
            src = re.sub(rf"(?i)\bRAISE\s+{re.escape(n)}\s*;",
                         f"RAISE EXCEPTION '{n}' USING ERRCODE = '{code}';", src)
            when = f"SQLSTATE '{code}'" if re.fullmatch(r"[A-Z0-9]{5}", code) else code
            src = re.sub(rf"(?i)(\bWHEN\s+|\bOR\s+){re.escape(n)}\b(?=\s+(?:THEN|OR)\b)",
                         rf"\g<1>{when}", src)
        warnings.append("User-defined exceptions mapped to SQLSTATE codes: "
                        + ", ".join(f"{n} -> {codes[n.lower()]}" for n in names))
        return src

    def _transform_exceptions(self, src: str, warnings: list[str]) -> str:
        src = self._user_exceptions(src, warnings)
        # EXCEPTION section → keep but remap Oracle named exceptions
        oracle_exceptions = {
            "NO_DATA_FOUND": "NO_DATA_FOUND",           # same in PG
            "TOO_MANY_ROWS": "TOO_MANY_ROWS",           # same
            "DUP_VAL_ON_INDEX": "unique_violation",
            # ORA-06502: conversion, overflow and truncation alike.
            "VALUE_ERROR": "invalid_text_representation OR numeric_value_out_of_range "
                           "OR string_data_right_truncation",
            "ZERO_DIVIDE": "division_by_zero",
            # ORA-06548: a PIPELINED function's caller stopped fetching.
            # A set-returning function's result is materialised in
            # PostgreSQL, so this never happens: a code nothing raises.
            "NO_DATA_NEEDED": "SQLSTATE 'U6548'",
            "INVALID_NUMBER": "invalid_text_representation",
            "CURSOR_ALREADY_OPEN": "duplicate_cursor",
            "LOGIN_DENIED": "invalid_password",
            "NOT_LOGGED_ON": "connection_does_not_exist",
            "PROGRAM_ERROR": "internal_error",
            "STORAGE_ERROR": "out_of_memory",
            "TIMEOUT_ON_RESOURCE": "query_canceled",
            "OTHERS": "OTHERS",
        }
        # UTL_FILE.INVALID_PATH & co.: the SQLSTATEs the compatibility
        # pack's emulations raise (schema/compat_packages.py).
        from schema.compat_packages import EXCEPTION_CODES
        oracle_exceptions.update({k: f"SQLSTATE '{v}'" for k, v in EXCEPTION_CODES.items()})
        # Every name of a handler's WHEN a OR b OR c list, not only the first
        # (WHEN VALUE_ERROR OR INVALID_NUMBER failed on the second).
        def _handler(m: re.Match) -> str:
            names = re.split(r"(?i)\s+OR\s+", m.group(1))
            out: list[str] = []
            for n in names:
                for p in re.split(r"\s+OR\s+", oracle_exceptions.get(n.upper(), n)):
                    if p.lower() not in (o.lower() for o in out):
                        out.append(p)
            return f"WHEN {' OR '.join(out)} THEN"
        src = re.sub(r"(?i)\bWHEN\s+((?:[A-Za-z_][\w$#.]*|SQLSTATE\s+'\w+')"
                     r"(?:\s+OR\s+(?:[A-Za-z_][\w$#.]*|SQLSTATE\s+'\w+'))*)\s+THEN\b",
                     lambda m: _handler(m) if any(n.upper() in oracle_exceptions for n in
                                                  re.split(r"(?i)\s+OR\s+", m.group(1))) else m.group(0),
                     src)

        # RAISE_APPLICATION_ERROR(code, msg) → RAISE EXCEPTION '%', msg — with
        # balanced parsing: the message is often built from calls, and a
        # `[^)]+` regex stopped inside the first one, moving its closing
        # parenthesis to the end of the statement.
        def _rae(a):
            code = self._app_errcode(a[0])
            if code:
                return f"RAISE EXCEPTION '%', {a[1]} USING ERRCODE = '{code}'"
            if not re.fullmatch(r"\s*[-+]?\s*\d+\s*", a[0]):
                # a code held in a variable (PKG_ERRORS.RAISE_ERROR(p_code, ...)):
                # the SQLSTATE is computed at run time, so SQLCODE still reads -20101
                return f"RAISE EXCEPTION '%', {a[1]} USING ERRCODE = ora_app_errcode({a[0].strip()})"
            return f"RAISE EXCEPTION '%', {a[1]}"
        src = self._rewrite_call(src, "RAISE_APPLICATION_ERROR", 2, _rae, warnings)
        src = self._rewrite_call(src, "RAISE_APPLICATION_ERROR", 3, _rae, warnings)
        # SQLCODE is Oracle's numeric code; PL/pgSQL has SQLSTATE (text), and
        # only inside a handler. In a handler: ora_sqlcode(SQLSTATE), Oracle's
        # number for it (so "SQLCODE = -24381" and "n NUMBER := SQLCODE" keep
        # working). Before the routine's first handler (a logging routine
        # called from another's handler reads the caller's error):
        # ora_sqlcode() / ora_sqlerrm(), the error a WHEN OTHERS handler that
        # calls out recorded with ora_set_error.
        # DBMS_UTILITY.FORMAT_ERROR_STACK / _BACKTRACE follow the same rule (they
        # were mapped to a bare SQLERRM later, which PL/pgSQL rejects outside a
        # handler). Measured on Oracle 19c: the stack is SQLERRM followed by a
        # newline, NULL when there is no error; a routine called from a handler
        # (autonomous ones too) sees the caller's error. The backtrace has no
        # PostgreSQL equivalent as an expression: the message stands in for it.
        _stack = r"(?i)\bDBMS_UTILITY\s*\.\s*FORMAT_ERROR_STACK\b(?!\s*\()"
        _trace = r"(?i)\bDBMS_UTILITY\s*\.\s*FORMAT_ERROR_BACKTRACE\b(?!\s*\()"
        if re.search(r"\b(?:SQLCODE|SQLERRM|FORMAT_ERROR_STACK|FORMAT_ERROR_BACKTRACE)\b",
                     src, re.IGNORECASE):
            first = re.search(r"(?i)\bEXCEPTION\s+WHEN\b", src)
            cut = first.start() if first else len(src)
            head, tail = src[:cut], src[cut:]
            head = re.sub(_stack, "ora_error_stack()", head)
            head = re.sub(_trace, "ora_error_stack()", head)
            tail = re.sub(_stack, "(SQLERRM || chr(10))", tail)
            tail = re.sub(_trace, "(SQLERRM || chr(10))", tail)
            head = re.sub(r"(?i)\bSQLCODE\b", "ora_sqlcode()", head)
            head = re.sub(r"(?i)\bSQLERRM\b(?!\s*\()", "ora_sqlerrm()", head)
            tail = re.sub(r"(?i)\bSQLCODE\b", "ora_sqlcode(SQLSTATE)", tail)
            src = head + tail
            warnings.append("SQLCODE → ora_sqlcode(SQLSTATE): Oracle's error number for the "
                            "PostgreSQL SQLSTATE (compatibility pack)")
        # Any handler that calls out records the error, not only WHEN OTHERS: a
        # named one (WHEN UTL_SMTP.TRANSIENT_ERROR THEN ... log_error) logged
        # "normal, successful completion". Only exception conditions are
        # matched (SQLSTATE literals and the condition names above), so a
        # CASE WHEN expression is never touched. The call may be the handler's
        # first statement, on the THEN line.
        _conds = sorted({p.strip() for v in oracle_exceptions.values()
                         for p in re.split(r"\s+OR\s+", v) if not p.startswith("SQLSTATE")},
                        key=len, reverse=True)
        _cond = r"(?:SQLSTATE\s+'\w+'|" + "|".join(re.escape(c) for c in _conds) + r")"
        src = self._record_handler_errors(src, re.compile(
            r"(?is)\bWHEN\s+" + _cond + r"(?:\s+OR\s+" + _cond + r")*\s+THEN\b"))

        # RAISE <exception_name>; → RAISE EXCEPTION '<exception_name>';
        src = re.sub(
            r"\bRAISE\s+(\w+)\s*;",
            lambda m: f"RAISE EXCEPTION '{m.group(1)}';"
            if m.group(1).upper() not in ("EXCEPTION", "NOTICE", "WARNING", "INFO", "DEBUG", "LOG")
            else m.group(0),
            src, flags=re.IGNORECASE,
        )

        # PRAGMA EXCEPTION_INIT → remove with warning
        src = re.sub(
            r"PRAGMA\s+EXCEPTION_INIT\s*\([^)]+\)\s*;",
            "-- PRAGMA EXCEPTION_INIT removed (map manually in PG)",
            src, flags=re.IGNORECASE,
        )
        if "EXCEPTION_INIT" in src.upper():
            warnings.append("PRAGMA EXCEPTION_INIT removed — map Oracle error codes manually")

        return src

    # a statement that calls a routine: at the start of the handler or after
    # ; / THEN / ELSE (not any line start: VALUES (...) of an INSERT is not one)
    _HANDLER_CALL = re.compile(
        r"(?i)(?:\A|;|\bTHEN\b|\bELSE\b)\s*(?!RAISE|DBMS_OUTPUT|NULL\b|ROLLBACK|COMMIT|END\b|IF\b)"
        r"[A-Za-z_][\w$#]*(?:\.[\w$#]+)?\s*\(")
    _HANDLER_TOKEN = re.compile(r"(?i)\b(?:BEGIN|CASE|WHEN|END(?:\s+(?:IF|LOOP|CASE)\b)?)\b")

    @classmethod
    def _record_handler_errors(cls, src: str, head: "re.Pattern") -> str:
        """``PERFORM ora_set_error(SQLSTATE, SQLERRM);`` at the start of each
        handler whose statements call a routine, so a logging routine it calls
        reads the error with SQLCODE / SQLERRM as in Oracle. A handler runs to
        the next WHEN or the END of its exception section at the same depth;
        nested BEGIN ... END blocks and CASE ... END inside it are skipped over
        (a regex stopped at the first nested END and missed the call after it).
        A leading ``ROLLBACK TO sp;`` stays first: the savepoint rewrite looks
        for it right after THEN."""
        from schema.txn_blocks import _mask
        # the routine's own $$ quotes are not literals here: keep its body visible
        masked = _mask(re.sub(r"\$\w*\$", lambda d: " " * len(d.group(0)), src))
        inserts = []
        for m in head.finditer(src):
            depth, stop = 0, len(src)
            for t in cls._HANDLER_TOKEN.finditer(masked, m.end()):
                w = t.group(0).upper()
                if w in ("BEGIN", "CASE"):
                    depth += 1
                elif w == "WHEN":
                    if depth == 0:
                        stop = t.start()
                        break
                elif not re.search(r"\s(?:IF|LOOP)$", w):      # END, END CASE
                    depth -= 1
                    if depth < 0:
                        stop = t.start()
                        break
            if cls._HANDLER_CALL.search(masked[m.end():stop]):
                rb = re.match(r"(?i)\s*ROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?\w+\s*;", masked[m.end():stop])
                inserts.append(m.end() + (rb.end() if rb else 0))
        for pos in reversed(inserts):
            src = src[:pos] + " PERFORM ora_set_error(SQLSTATE, SQLERRM);" + src[pos:]
        return src

    # ── Cursor transforms ─────────────────────────────────────────────────────

    @staticmethod
    def _convert_cursor_param(param: str) -> str:
        """``p IN NUMBER DEFAULT 1`` → ``p NUMBER``: a PL/pgSQL cursor
        argument is just a name and a type (types are mapped later)."""
        p = re.sub(r"\s+(?:DEFAULT|:=)\s+.*$", "", param.strip(), flags=re.IGNORECASE | re.DOTALL)
        return re.sub(r"^(\w+)\s+IN\s+", r"\1 ", p, flags=re.IGNORECASE)

    def _transform_cursors(self, src: str, warnings: list[str]) -> str:
        # CURSOR c [(params)] IS query → c CURSOR [(params)] IS query.
        # PL/pgSQL puts the name first (it accepts IS for FOR); the Oracle
        # order was left as-is and was a syntax error in 27 SCOTT routines.
        def _cursor_decl(m: re.Match) -> str:
            params = m.group("params") or ""
            if params:
                params = " (" + ", ".join(
                    self._convert_cursor_param(p) for p in self._split_top_level(params[1:-1])
                ) + ")"
            return f"{m.group('name')} CURSOR{params} IS"
        src = re.sub(
            r"(?<![\w.])CURSOR\s+(?P<name>[A-Za-z_][\w$#]*)\s*(?P<params>\([^()]*\))?\s*(?:RETURN\s+[\w.%]+\s+)?IS\b",
            _cursor_decl, src, flags=re.IGNORECASE)

        # OPEN c FOR <dynamic> → same in PG
        # FOR rec IN (SELECT ...) LOOP → same syntax in PG — fine

        src = self._cursor_expressions(src, warnings)
        # c%ROWCOUNT (an explicit cursor): a counter set by OPEN, advanced by
        # each FETCH that returned a row.
        for c in sorted({m.group(1).lower() for m in re.finditer(r"(?i)\b([A-Za-z_][\w$#]*)%ROWCOUNT\b", src)
                         if m.group(1).upper() != "SQL"}):
            C = re.escape(c)
            src = re.sub(rf"(?i)\b{C}%ROWCOUNT\b", f"__rc_{c}", src)
            src = re.sub(rf"(?is)(\bOPEN\s+{C}\b[^;]*;)", rf"\1 __rc_{c} := 0;", src)
            src = re.sub(rf"(?is)(\bFETCH\s+{C}\s+INTO\b[^;]*;)",
                         rf"\1 IF FOUND THEN __rc_{c} := __rc_{c} + 1; END IF;", src)
        # %NOTFOUND → NOT FOUND
        src = re.sub(r"(\w+)%NOTFOUND", r"NOT FOUND", src, flags=re.IGNORECASE)
        # %FOUND → FOUND
        src = re.sub(r"(\w+)%FOUND", r"FOUND", src, flags=re.IGNORECASE)
        # c%ISOPEN → is c's portal open: a cursor variable holds its portal's
        # name (a bound cursor's is its own name), and pg_cursors lists the
        # session's open portals. SQL%ISOPEN is always FALSE in Oracle.
        src = re.sub(r"(?i)\bSQL%ISOPEN\b", "FALSE", src)
        src = re.sub(r"(?i)\b([A-Za-z_][\w$#]*)%ISOPEN\b",
                     r"(\1 IS NOT NULL AND EXISTS (SELECT 1 FROM pg_cursors WHERE name = \1::text))", src)

        # SQL%ROWCOUNT → GET DIAGNOSTICS. The old rewrite emitted
        # "v_row_count -- use: GET DIAGNOSTICS ...", and that comment swallowed
        # the statement's ';' — a syntax error at the next line. Now the
        # statement reading SQL%ROWCOUNT is preceded by a real
        # GET DIAGNOSTICS (it must follow the DML it describes, which in
        # Oracle code is the statement just before), and the variable is
        # declared by _declare_loop_records' sibling below.
        if re.search(r"\bSQL%ROWCOUNT\b", src, re.IGNORECASE):
            def _diag(m):
                indent = m.group(1)
                return (f"{indent}GET DIAGNOSTICS __row_count = ROW_COUNT;\n"
                        f"{indent}{m.group(2)}")
            # The statement reading SQL%ROWCOUNT starts at a line start or right
            # after the previous statement's ";" (single-line code has both).
            src = re.sub(r"(?m)(?:^|(?<=;))([ \t]*)((?:(?!\bBEGIN\b)[^\n;])*\bSQL%ROWCOUNT\b)", _diag, src,
                         flags=re.IGNORECASE)
            src = re.sub(r"\bSQL%ROWCOUNT\b", "__row_count", src, flags=re.IGNORECASE)

        return src

    # ── DML / control flow ────────────────────────────────────────────────────

    #: A single-table hierarchical query. START WITH is optional; anything
    #: more involved (a join in the FROM, CONNECT BY on several columns) is
    #: left for a human rather than guessed at.
    _CONNECT_BY_RE = re.compile(
        r"\bSELECT\s+(?P<sel>.+?)"
        r"(?:\s+INTO\s+(?P<strict>STRICT\s+)?(?P<into>[\w.]+))?"
        r"\s+FROM\s+(?P<table>[\w.]+)(?:\s+(?!START\b|CONNECT\b)(?P<alias>[A-Za-z_][\w$#]*))?\s+"
        r"(?:START\s+WITH\s+(?P<start>.+?)\s+)?"
        # Ends a statement (";") or a cursor-FOR query ("FOR r IN ( ... ) LOOP"),
        # the most common home of a hierarchical query in PL/SQL; only ";" was
        # recognised, so every cursor-loop CONNECT BY was left verbatim.
        r"CONNECT\s+BY\s+(?:NOCYCLE\s+)?(?P<conn>.+?)\s*(?P<term>;|\)\s*LOOP\b)",
        re.IGNORECASE | re.DOTALL,
    )

    def _transform_connect_by(self, src: str, warnings: list[str]) -> str:
        """Oracle CONNECT BY -> a PostgreSQL recursive CTE.

        PostgreSQL has no hierarchical-query syntax, so this is a structural
        rewrite rather than a substitution: the START WITH predicate becomes
        the anchor arm, the CONNECT BY predicate becomes the join in the
        recursive arm, and Oracle's pseudo-column LEVEL becomes a counter the
        CTE carries.
        """
        if not re.search(r"\bCONNECT\s+BY\b", src, re.IGNORECASE):
            return src
        src = self._connect_by_idioms(src, warnings)
        if not re.search(r"\bCONNECT\s+BY\b", src, re.IGNORECASE):
            return src

        m = self._CONNECT_BY_RE.search(src)
        if not m:
            warnings.append(
                "CONNECT BY could not be rewritten automatically — PostgreSQL "
                "has no hierarchical-query syntax; restructure it as a WITH "
                "RECURSIVE CTE by hand"
            )
            return src

        conn = m.group("conn").strip()
        # ORDER SIBLINGS BY k: depth-first output with each level's siblings
        # sorted by k — reproduced by carrying the path of k values and
        # ordering by it. A plain trailing ORDER BY is kept as it is.
        order_siblings = order_plain = ""
        om = re.search(r"(?is)\s+ORDER\s+SIBLINGS\s+BY\s+(.+)$", conn)
        if om:
            order_siblings, conn = om.group(1).strip(), conn[:om.start()].strip()
        else:
            om = re.search(r"(?is)\s+ORDER\s+BY\s+(.+)$", conn)
            if om:
                order_plain, conn = om.group(1).strip(), conn[:om.start()].strip()
        # PRIOR marks the parent side of the relationship, whichever way round
        # the predicate is written.
        pm = re.match(r"PRIOR\s+(?P<parent>[\w.]+)\s*=\s*(?P<child>[\w.]+)$",
                      conn, re.IGNORECASE)
        if not pm:
            pm = re.match(r"(?P<child>[\w.]+)\s*=\s*PRIOR\s+(?P<parent>[\w.]+)$",
                          conn, re.IGNORECASE)
        if not pm:
            warnings.append(
                f"CONNECT BY predicate '{conn}' is not a simple PRIOR equality — "
                f"rewrite it as a WITH RECURSIVE CTE by hand"
            )
            return src

        table = m.group("table")
        parent = pm.group("parent").split(".")[-1]
        child = pm.group("child").split(".")[-1]
        start = (m.group("start") or "").strip()
        sel = m.group("sel").strip()
        into = m.group("into")
        strict = m.group("strict") or ""

        # The alias (or the bare table name) names the rows in every arm and
        # in the outer SELECT, so "a.col" references keep resolving.
        alias = m.group("alias") or table.split(".")[-1]

        # The hierarchical pseudo-functions become columns the CTE carries
        # (JOIN-06). Each is computed per row in the arm where Oracle computes it.
        carry0: list[str] = []      # anchor arm
        carry1: list[str] = []      # recursive arm
        sel, carry0, carry1 = self._connect_by_pseudo(sel, alias, table, parent, child, warnings)

        # Oracle's LEVEL pseudo-column becomes a column the CTE carries.
        sel_out = re.sub(r"\bLEVEL\b", "level", sel, flags=re.IGNORECASE)

        anchor_where = f"\n         WHERE {start}" if start else ""
        into_clause = f" INTO {strict}{into}" if into else ""
        term = ";" if m.group("term").strip() == ";" else ") LOOP"
        path0 = "".join(f", {c}" for c in carry0)
        path1 = "".join(f", {c}" for c in carry1)
        order = ""
        if order_siblings:
            key = order_siblings.split(",")[0].strip()
            key = re.sub(r"(?i)\s+(ASC|DESC)$", "", key)
            if re.fullmatch(r"[A-Za-z_][\w$#]*", key):
                key = f"{alias}.{key}"            # the CTE has the same column: qualify it
            # array_cat(...) drops the column's typmod (varchar(80)[] would
            # not match the recursive term's varchar[]).
            path0 += f", array_cat(ARRAY[{key}], NULL) AS __path"
            path1 += f", __hier.__path || {key}"
            order = " ORDER BY __path"
            if re.search(r"(?i)\bDESC\b", order_siblings):
                # Descending on the path would put children before their parent.
                warnings.append("ORDER SIBLINGS BY ... DESC converted in ascending order — reverse "
                                "the sibling key (e.g. negate a number) to keep Oracle's order")
        elif order_plain:
            order = f" ORDER BY {order_plain}"
        cte = (
            f"WITH RECURSIVE __hier AS (\n"
            f"        SELECT {alias}.*, 1 AS level{path0}\n"
            f"          FROM {table} {alias}{anchor_where}\n"
            f"         UNION ALL\n"
            f"        SELECT {alias}.*, __hier.level + 1{path1}\n"
            f"          FROM {table} {alias}\n"
            f"          JOIN __hier ON {alias}.{child} = __hier.{parent}\n"
            f"      )\n"
            f"      SELECT {sel_out}{into_clause} FROM __hier {alias}{order}{term}"
        )
        warnings.append(
            "CONNECT BY rewritten as a WITH RECURSIVE CTE and LEVEL as a "
            "carried counter — add a cycle guard if the data can contain one, "
            "which Oracle's NOCYCLE handled for you"
        )
        return src[:m.start()] + cte + src[m.end():]

    @staticmethod
    def _connect_by_pseudo(sel: str, alias: str, table: str, parent: str, child: str,
                           warnings: list[str]):
        """Rewrite the hierarchical pseudo-functions of a CONNECT BY select list.

        * ``SYS_CONNECT_BY_PATH(x, '/')`` → a text column built down the tree:
          the anchor row starts it with ``'/' || x``, each child appends
          ``'/' || x``. A NULL ``x`` adds an empty segment, as in Oracle (where
          ``'/' || NULL`` is ``'/'``).
        * ``CONNECT_BY_ROOT x`` → the anchor row's ``x``, copied to every
          descendant.
        * ``CONNECT_BY_ISLEAF`` → 1 when no row of the table names this row as
          its parent, else 0 (evaluated on the final rows, as Oracle does).

        Returns ``(select list, anchor columns, recursive columns)``.
        """
        carry0: list[str] = []
        carry1: list[str] = []
        done: list[str] = []
        keywords = {"and", "or", "not", "null", "case", "when", "then", "else", "end", "as", "is",
                    "in", "like", "between", "true", "false", "distinct", "level"}

        def _qualify(expr: str) -> str:
            """Qualify bare column names with the row alias: in the recursive
            arm both the table and __hier have every column, so a bare name
            is ambiguous. Strings, qualified names and function names stay."""
            parts = re.split(r"('(?:[^']|'')*')", expr)
            for k in range(0, len(parts), 2):
                parts[k] = re.sub(
                    r"(?<![\w$#.:])([A-Za-z_][\w$#]*)(?![\w$#]*\s*[.(])",
                    lambda t: t.group(1) if t.group(1).lower() in keywords else f"{alias}.{t.group(1)}",
                    parts[k])
            return "".join(parts)

        def _args(text: str, open_at: int):
            """(args text, index after the closing paren) for the call whose
            '(' is at ``open_at``; quotes and nesting respected."""
            depth, i = 0, open_at
            while i < len(text):
                ch = text[i]
                if ch == "'":
                    j = text.find("'", i + 1)
                    while j != -1 and text[j + 1:j + 2] == "'":
                        j = text.find("'", j + 2)
                    i = (j if j != -1 else len(text) - 1) + 1
                    continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return text[open_at + 1:i], i + 1
                i += 1
            return None, None

        def _split_last_comma(args: str):
            depth, quote = 0, False
            for i in range(len(args) - 1, -1, -1):
                ch = args[i]
                if ch == "'":
                    quote = not quote
                elif quote:
                    continue
                elif ch == ")":
                    depth += 1
                elif ch == "(":
                    depth -= 1
                elif ch == "," and depth == 0:
                    return args[:i].strip(), args[i + 1:].strip()
            return None, None

        # SYS_CONNECT_BY_PATH(expr, sep)
        n = 0
        while True:
            pm = re.search(r"(?i)\bSYS_CONNECT_BY_PATH\s*\(", sel)
            if not pm:
                break
            args, end = _args(sel, pm.end() - 1)
            expr, sep = _split_last_comma(args or "")
            if args is None or expr is None:
                warnings.append("SYS_CONNECT_BY_PATH call could not be parsed — build the path "
                                "column in the recursive CTE by hand")
                break
            n += 1
            col = f"__sys_path{n}"
            # concat() skips NULLs, as Oracle's || does ('/' || NULL = '/').
            seg = f"concat({sep}, {_qualify(expr)})"
            carry0.append(f"{seg} AS {col}")
            carry1.append(f"__hier.{col} || {seg}")
            sel = sel[:pm.start()] + f"{alias}.{col}" + sel[end:]
            done.append("SYS_CONNECT_BY_PATH")

        # PRIOR expr in the select list: the parent row's value — NULL on a
        # root, the parent's expr below it (carried as text, the one type
        # the seed's NULL and every level agree on).
        priors: dict = {}

        def _prior(pm_: re.Match) -> str:
            expr = pm_.group(1)
            if expr.lower() not in priors:
                priors[expr.lower()] = col = f"__prior{len(priors) + 1}"
                carry0.append(f"NULL::text AS {col}")
                carry1.append(f"(__hier.{expr.split('.')[-1]})::text")
            return f"{alias}.{priors[expr.lower()]}"
        new_sel = re.sub(r"(?i)\bPRIOR\s+([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)", _prior, sel)
        if new_sel != sel:
            done.append("PRIOR")
            sel = new_sel

        # CONNECT_BY_ROOT expr  (an operator: binds to one column / qualified column)
        roots: dict = {}

        def _root(rm: re.Match) -> str:
            expr = rm.group("a") or rm.group("b")
            if expr.lower() not in roots:
                roots[expr.lower()] = col = f"__root{len(roots) + 1}"
                carry0.append(f"{_qualify(expr)} AS {col}")
                carry1.append(f"__hier.{col}")
            return f"{alias}.{roots[expr.lower()]}"
        ident = r"[A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?"
        new_sel = re.sub(rf"(?i)\bCONNECT_BY_ROOT(?:\s*\(\s*(?P<a>{ident})\s*\)|\s+(?P<b>{ident}))",
                         _root, sel)
        if new_sel != sel:
            done.append("CONNECT_BY_ROOT")
            sel = new_sel

        # CONNECT_BY_ISLEAF
        if re.search(r"(?i)\bCONNECT_BY_ISLEAF\b", sel):
            leaf = (f"(CASE WHEN EXISTS (SELECT 1 FROM {table} __child "
                    f"WHERE __child.{child} = {alias}.{parent}) THEN 0 ELSE 1 END)")
            sel = re.sub(r"(?i)\bCONNECT_BY_ISLEAF\b", leaf, sel)
            done.append("CONNECT_BY_ISLEAF")

        if re.search(r"(?i)\bCONNECT_BY_ISCYCLE\b", sel):
            warnings.append("CONNECT_BY_ISCYCLE has no direct equivalent — add CYCLE ... SET "
                            "is_cycle to the recursive CTE by hand")
        if done:
            warnings.append(f"{', '.join(dict.fromkeys(done))} rewritten as column(s) carried by the "
                            f"recursive CTE")
        return sel, carry0, carry1

    def _connect_by_idioms(self, src: str, warnings: list[str]) -> str:
        """The two non-hierarchical uses of CONNECT BY, which dominate real
        code (7 SCOTT routines):

        * split a delimited string into rows —
          ``SELECT REGEXP_SUBSTR(x, '[^,]+', 1, LEVEL) FROM t CONNECT BY ...``
          → ``SELECT __split.tok[1] FROM t, LATERAL regexp_matches(x, '[^,]+', 'g') AS __split(tok)``
          (same tokens: regexp_matches with 'g' yields every match, in order);
        * generate N rows — ``FROM DUAL CONNECT BY LEVEL <= n``
          → ``FROM generate_series(1, n) AS __gen(level)``.
        """
        out, pos = [], 0
        for cm in re.finditer(r"\bCONNECT\s+BY\s+(?:NOCYCLE\s+)?", src, re.IGNORECASE):
            if cm.start() < pos:
                continue
            # predicate end: ')' closing the enclosing query, ';', or a clause keyword
            depth, i = 0, cm.end()
            while i < len(src):
                ch = src[i]
                if ch == "'":
                    j = src.find("'", i + 1)
                    i = (j if j != -1 else len(src) - 1) + 1
                    continue
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        break
                    depth -= 1
                elif ch == ";" and depth == 0:
                    break
                elif depth == 0 and re.match(r"\b(?:ORDER|GROUP|UNION|MINUS|INTERSECT)\b", src[i:], re.IGNORECASE):
                    break
                i += 1
            pred_end = i
            pred = src[cm.end():pred_end]
            # the SELECT this CONNECT BY belongs to: last SELECT at the same depth
            sel_start = None
            for sm in re.finditer(r"\bSELECT\b", src[pos:cm.start()], re.IGNORECASE):
                seg = src[pos + sm.start():cm.start()]
                if seg.count("(") == seg.count(")") and ";" not in seg:
                    sel_start = pos + sm.start()
                    break
            if sel_start is None:
                continue
            query = src[sel_start:cm.start()]
            split = re.search(r"(?i)REGEXP_SUBSTR\s*\(\s*(?P<str>'(?:[^']|'')*'|[^,()]+(?:\([^()]*\))?)\s*,\s*(?P<pat>'[^']*')"
                              r"\s*,\s*1\s*,\s*(?:LEVEL|ROWNUM)\s*\)", query)
            gen = re.match(r"(?is)\s*(?:LEVEL|ROWNUM)\s*(?P<op><=|<)\s*(?P<n>.+?)\s*$", pred)
            if split and re.search(r"\b(?:LEVEL|ROWNUM)\b", pred, re.IGNORECASE):
                q = (query[:split.start()] + "__split.tok[1]" + query[split.end():]).rstrip()
                fn = f"regexp_matches({split.group('str').strip()}, {split.group('pat')}, 'g') AS __split(tok) "
                if re.search(r"\bFROM\s+DUAL$", q, re.IGNORECASE):
                    q = re.sub(r"\bFROM\s+DUAL$", "FROM " + fn, q, flags=re.IGNORECASE)
                else:
                    q += ", LATERAL " + fn
                out.append(src[pos:sel_start] + q)
                pos = pred_end
                warnings.append("CONNECT BY string split rewritten with regexp_matches(..., 'g')")
            elif gen and re.search(r"\bFROM\s+DUAL\s*$", query, re.IGNORECASE):
                n = gen.group("n") if gen.group("op") == "<=" else f"({gen.group('n')}) - 1"
                q = re.sub(r"\bFROM\s+DUAL\s*$", f"FROM generate_series(1, {n}) AS __gen(level) ", query,
                           flags=re.IGNORECASE)
                q = re.sub(r"\bROWNUM\b", "level", q, flags=re.IGNORECASE)
                out.append(src[pos:sel_start] + q)
                pos = pred_end
                warnings.append("CONNECT BY LEVEL row generator rewritten with generate_series")
        out.append(src[pos:])
        return "".join(out)

    def _transform_db_links(self, src: str, warnings: list[str]) -> str:
        """``[owner.]object@link`` → ``link.object``: a remote object becomes a
        foreign table in a schema named after the link, which
        ``IMPORT FOREIGN SCHEMA`` (oracle_fdw / postgres_fdw) fills."""
        links: dict = {}

        loop = {l.upper().split(".")[0] for l in (self.loopback_links or ())}

        def _sub(m: re.Match) -> str:
            if self._in_string_or_comment(src, m.start()):
                return m.group(0)
            owner, obj, link = m.group(1), m.group(2), m.group(3)
            if link.upper().split(".")[0] in loop:
                # a link back to this very database and schema: the object is local
                warnings.append(f"Database link {link.upper()} points back to the source schema itself: "
                                f"{obj.lower()}@{link.lower()} is the local {obj.lower()}")
                return obj.lower()
            schema = re.sub(r"\W", "_", link.split(".")[0]).lower()
            links.setdefault(schema, set()).add((owner or "").upper())
            return f"{schema}.{obj.lower()}"
        src = re.sub(r"(?<![\w$#.@])(?:([A-Za-z_][\w$#]*)\.)?([A-Za-z_][\w$#]*)@([A-Za-z_][\w$#.]*)",
                     _sub, src)
        for schema, owners in sorted(links.items()):
            remote = ", ".join(sorted(o for o in owners if o)) or "<remote schema>"
            warnings.append(
                f"Database link {schema.upper()}: objects now read from schema {schema} — create it "
                f"with oracle_fdw: CREATE SERVER {schema} FOREIGN DATA WRAPPER oracle_fdw ...; "
                f"IMPORT FOREIGN SCHEMA \"{remote}\" FROM SERVER {schema} INTO {schema}")
        return src

    #: words that follow FROM / JOIN / UPDATE / INTO but are not an alias
    _NOT_ALIAS = {"WHERE", "SET", "ON", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "GROUP",
                  "ORDER", "CONNECT", "START", "UNION", "MINUS", "INTERSECT", "VALUES", "SELECT",
                  "USING", "AS", "FOR", "RETURNING", "LOG", "PARTITION", "SAMPLE", "WITH", "HAVING"}

    def _rowid_to_key(self, src: str, warnings: list[str]) -> str:
        """ROWID used on one table that has a single-column primary key ->
        that key. Oracle's ROWID never changes for a row; PostgreSQL's ctid
        changes on every UPDATE, so ROWIDs collected in one statement and used
        in a later one (FETCH ... BULK COLLECT, then FORALL UPDATE ... WHERE
        ROWID = ...) silently miss any row updated in between. The key is
        stable. Needs the table's key (column_resolver.primary_key, read from
        the source or the target); otherwise ROWID stays ctid."""
        pk_of = getattr(getattr(self, "column_resolver", None), "primary_key", None)
        if pk_of is None or not re.search(r"(?i)\bU?ROWID\b", src) or \
                re.search(r"(?i)\b(?:CHARTOROWID|ROWIDTOCHAR|DBMS_ROWID)\b", src):
            return src
        masked = self._blank_literals(src)
        tables, aliases = set(), {}
        for m in re.finditer(r"(?i)\b(?:FROM|JOIN|UPDATE|INTO)\s+([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)"
                             r"(?:\s+(?:AS\s+)?([A-Za-z_][\w$#]*))?", masked):
            t = m.group(1).split(".")[-1].upper()
            a = m.group(2)
            if a and a.upper() not in self._NOT_ALIAS:
                aliases[a.upper()] = t
            aliases.setdefault(t, t)
        used = set()
        for m in re.finditer(r"(?i)\b([A-Za-z_][\w$#]*)\s*\.\s*ROWID\b", masked):
            used.add(aliases.get(m.group(1).upper(), "?"))
        for stmt in re.split(r";", masked):              # bare ROWID: the statement's table
            if re.search(r"(?i)(?<![.\w])ROWID\b(?!\s*;)", stmt) and re.search(
                    r"(?i)\b(?:SELECT|UPDATE|DELETE|INSERT|MERGE)\b", stmt):
                ts = {m.group(1).split(".")[-1].upper() for m in re.finditer(
                    r"(?i)\b(?:FROM|UPDATE|INTO)\s+([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)", stmt)}
                used |= ts if len(ts) == 1 else {"?"}
        if len(used) != 1 or "?" in used:
            return src
        table = used.pop()
        key = pk_of(table)
        if not key or not key[1]:
            return src
        col, typ = key
        out = re.sub(r"(?i)\b([A-Za-z_][\w$#]*)\s*\.\s*ROWID\b", lambda m: f"{m.group(1)}.{col}", src)
        # the type of variables / collection elements that hold those values
        out = re.sub(r"(?i)(\bOF\s+)U?ROWID\b", rf"\g<1>{typ}", out)
        out = re.sub(r"(?im)^(\s*[A-Za-z_][\w$#]*\s+)U?ROWID\b(?=\s*(?:;|:=|DEFAULT\b|NOT\b))", rf"\g<1>{typ}", out)
        out = re.sub(r"(?i)(\(\s*|,\s*)([A-Za-z_][\w$#]*\s+(?:IN\s+|OUT\s+|IN\s+OUT\s+)?)U?ROWID\b(?=\s*[,)])",
                     rf"\g<1>\g<2>{typ}", out)
        out = re.sub(r"(?i)(?<![.\w])ROWID\b", col, out)
        if out != src:
            warnings.append(f"ROWID of {table.lower()} rewritten to its primary key {col}: a ctid changes "
                            f"on every UPDATE, the key does not")
        return out

    def _transform_dml(self, src: str, warnings: list[str]) -> str:
        if re.search(r"(?i)\bLOG\s+ERRORS\b", src):
            from schema.dml_error_log import convert_log_errors
            src = convert_log_errors(src, warnings)            # catalog SQL-15
        if "@" in src:
            src = self._transform_db_links(src, warnings)
        from schema.dictionary_views import rewrite_dictionary_refs
        src = rewrite_dictionary_refs(src, warnings)       # USER_* / ALL_* / DBA_* (DICT-01)
        src = self._transform_connect_by(src, warnings)
        if re.search(r"(?i)\bINSERT\s+(?:ALL|FIRST)\b", src):
            from schema.multi_insert import convert_multi_insert
            src = convert_multi_insert(src, warnings)
        if re.search(r"(?i)\b(?:UN)?PIVOT\b", src):
            from schema.pivot import convert_pivots
            src = convert_pivots(src, warnings)
        # RETURNING INTO (same in PG plpgsql — fine)

        # ROWID / UROWID as a *type* (a variable, a collection element) is tid;
        # as a pseudo-column (SELECT s.ROWID, WHERE ROWID = ...) it is ctid.
        src = re.sub(r"(?i)(\bOF\s+)U?ROWID\b", r"\1tid", src)
        src = re.sub(r"(?im)^(\s*[A-Za-z_][\w$#]*\s+)U?ROWID\b(?=\s*(?:;|:=|DEFAULT\b|NOT\b))", r"\1tid", src)
        src = re.sub(r"(?i)(\(\s*|,\s*)([A-Za-z_][\w$#]*\s+(?:IN\s+|OUT\s+|IN\s+OUT\s+)?)U?ROWID\b(?=\s*[,)])",
                     r"\1\2tid", src)
        src = re.sub(r"(?i)\bUROWID\b", "ctid", src)
        # INSERT INTO ... VALUES ... RETURNING rowid → RETURNING ctid
        src = re.sub(r"\bROWID\b", "ctid", src, flags=re.IGNORECASE)

        # COMMIT / ROLLBACK inside procedure: PG allows in procedures, not functions
        # Just warn
        if re.search(r"\bCOMMIT\b|\bROLLBACK\b", src, re.IGNORECASE):
            warnings.append("COMMIT/ROLLBACK inside PL/pgSQL: use CREATE PROCEDURE (not FUNCTION) in PG 11+")

        # FOR i IN REVERSE lo..hi: Oracle counts down from hi to lo, PL/pgSQL
        # from the FIRST bound to the second — copied as is, the loop ran
        # zero times. The bounds are swapped (PostgreSQL 18 manual §41.13).
        def _reverse(m: re.Match) -> str:
            rng = m.group("rng")
            dep, cut = 0, -1
            for i, ch in enumerate(rng):
                if ch == "(":
                    dep += 1
                elif ch == ")":
                    dep -= 1
                elif dep == 0 and rng.startswith("..", i):
                    cut = i
                    break
            if cut == -1:
                return m.group(0)
            lo, hi = rng[:cut].strip(), rng[cut + 2:].strip()
            return f"{m.group('head')}REVERSE {hi} .. {lo}{m.group('tail')}"
        src = re.sub(r"(?is)(?P<head>\bFOR\s+[A-Za-z_][\w$#]*\s+IN\s+)REVERSE\s+(?P<rng>.+?)(?P<tail>\s+LOOP\b)",
                     _reverse, src)

        # SAVEPOINT s at the start of a block + ROLLBACK TO s in its exception
        # handler: PL/pgSQL rolls the block back on any caught exception, so
        # both are redundant there (PostgreSQL 18 manual §41.13.2.1).
        # "SAVEPOINT s; BEGIN ..." (just before the block) is the same thing.
        src = re.sub(r"(?i)\bSAVEPOINT\s+([A-Za-z_][\w$#]*)\s*;(\s*)BEGIN\b", r"BEGIN\2SAVEPOINT \1;", src)
        for sp in set(re.findall(r"(?i)\bBEGIN\s+SAVEPOINT\s+([A-Za-z_][\w$#]*)\s*;", src)):
            every = len(re.findall(rf"(?i)\bROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?{sp}\b", src))
            # Only a ROLLBACK TO that is the first statement of an exception
            # handler (EXCEPTION ... WHEN x THEN ROLLBACK TO sp, before the
            # block's END) is redundant; one in an IF ... THEN branch is not —
            # dropping it silently kept work Oracle undid.
            handler = re.compile(rf"(?is)(\bEXCEPTION\b(?:(?!\bEND\b).)*?\bWHEN\b[^;]*?\bTHEN)\s+"
                                 rf"ROLLBACK\s+TO\s+(?:SAVEPOINT\s+)?{sp}\s*;")
            in_handler = len(handler.findall(src))
            if every and every == in_handler:      # used only in that style: safe to drop
                src = re.sub(rf"(?i)(\bBEGIN)\s+SAVEPOINT\s+{sp}\s*;", r"\1", src)
                src = handler.sub(r"\1", src)
                warnings.append(f"SAVEPOINT {sp} / ROLLBACK TO {sp} around an exception handler dropped — "
                                f"PL/pgSQL rolls the block back on a caught exception")
        # The other forms (ROLLBACK TO in the normal flow): a sub-block that
        # raises to undo its work (schema/savepoints.py).
        if re.search(r"(?i)\bROLLBACK\s+TO\b", src):
            from schema.savepoints import convert_savepoints, wrap_handler_savepoints
            src = wrap_handler_savepoints(src, warnings)
            src = convert_savepoints(src, warnings)

        # FOR UPDATE OF <column list>: Oracle names columns, PostgreSQL tables.
        # Without OF, the rows of every table in the query are locked — the
        # same rows for the usual single-table query. WAIT n has no clause
        # form in PostgreSQL (lock_timeout does that job).
        def _for_update(m: re.Match) -> str:
            tail = m.group("tail") or ""
            if re.match(r"(?i)\s*WAIT\b", tail):
                warnings.append("FOR UPDATE WAIT n dropped — set lock_timeout for the same effect")
                tail = ""
            return "FOR UPDATE" + tail
        src = re.sub(r"(?is)\bFOR\s+UPDATE\s+OF\s+[\w$#.\"]+(?:\s*,\s*[\w$#.\"]+)*"
                     r"(?P<tail>\s+(?:NOWAIT|SKIP\s+LOCKED|WAIT\s+\d+))?", _for_update, src)
        src = re.sub(r"(?i)\bFOR\s+UPDATE\s+WAIT\s+\d+", "FOR UPDATE", src)

        src = self._constraint_toggles(src, warnings)

        # EXECUTE IMMEDIATE → EXECUTE
        src = re.sub(r"\bEXECUTE\s+IMMEDIATE\b", "EXECUTE", src, flags=re.IGNORECASE)
        if re.search(r"\b(?:EXECUTE|OPEN\s+[\w$#]+\s+FOR)\b[^;]*\bUSING\b", src, re.IGNORECASE):
            src = self._dynamic_sql_binds(src, warnings)
        # OPEN c FOR <text in a variable> (no binds): dynamic too.
        src = re.sub(r"(?i)(\bOPEN\s+[\w$#]+\s+FOR\s+)(?=[A-Za-z_][\w$#.]*\s*(?:;|\|\|))(?!EXECUTE\b|SELECT\b|WITH\b)",
                     r"\1EXECUTE ", src)

        # FORALL i IN lo..hi <dml>;  ->  FOR i IN lo..hi LOOP <dml>; END LOOP;
        # Same rows, same order; Oracle's bulk binding is only a round-trip
        # optimisation PL/pgSQL does not need (the DML runs in the server).
        # The old rewrite emitted "FOREACH i IN ARRAY -- review", which is not
        # valid PL/pgSQL.
        def _forall(m: re.Match) -> str:
            var, rng, dml = m.group("var"), m.group("rng").strip(), m.group("dml")
            im = re.match(r"(?i)INDICES\s+OF\s+([\w$#.]+)", rng)
            if im:
                rng = f"1 .. coalesce(cardinality({im.group(1)}), 0)"
            elif re.match(r"(?i)VALUES\s+OF\b", rng):
                return m.group(0)
            if not m.group("save"):
                return f"FOR {var} IN {rng} LOOP\n    {dml.strip()};\n  END LOOP;"
            # SAVE EXCEPTIONS: every row is attempted, failures are collected
            # (SQL%BULK_EXCEPTIONS) and ORA-24381 is raised afterwards.
            return (f"__bulk_idx := '{{}}'; __bulk_code := '{{}}'; __bulk_msg := '{{}}';\n"
                    f"  FOR {var} IN {rng} LOOP\n"
                    f"    BEGIN\n      {dml.strip()};\n"
                    f"    EXCEPTION WHEN OTHERS THEN\n"
                    f"      __bulk_idx := __bulk_idx || {var}; __bulk_code := __bulk_code || SQLSTATE;"
                    f" __bulk_msg := __bulk_msg || SQLERRM;\n"
                    f"    END;\n  END LOOP;\n"
                    f"  IF cardinality(__bulk_idx) > 0 THEN\n"
                    f"    RAISE EXCEPTION 'ORA-24381: error(s) in array DML' USING ERRCODE = 'UB381';\n"
                    f"  END IF;")
        if re.search(r"\bFORALL\b", src, re.IGNORECASE):
            src = re.sub(r"(?is)\bFORALL\s+(?P<var>[\w$#]+)\s+IN\s+(?P<rng>.+?)\s+(?P<save>SAVE\s+EXCEPTIONS\s+)?"
                         r"(?P<dml>(?:INSERT|UPDATE|DELETE|MERGE|EXECUTE)\b[^;]*);", _forall, src)
            # SQL%BULK_EXCEPTIONS(i).ERROR_INDEX / .ERROR_CODE / .COUNT
            src = re.sub(r"(?i)\bSQLERRM\s*\(\s*-?\s*SQL%BULK_EXCEPTIONS\s*\(([^()]*)\)\.ERROR_CODE\s*\)",
                         r"__bulk_msg[\1]", src)
            src = re.sub(r"(?i)\bSQL%BULK_EXCEPTIONS\s*\(([^()]*)\)\.ERROR_INDEX\b", r"__bulk_idx[\1]", src)
            src = re.sub(r"(?i)\bSQL%BULK_EXCEPTIONS\s*\(([^()]*)\)\.ERROR_CODE\b", r"__bulk_code[\1]", src)
            src = re.sub(r"(?i)\bSQL%BULK_EXCEPTIONS\.COUNT\b", "coalesce(cardinality(__bulk_idx), 0)", src)
            if re.search(r"\bFORALL\b", src, re.IGNORECASE):
                warnings.append("FORALL ... VALUES OF has no direct equivalent — rewrite as a FOR loop by hand")

        # SELECT ... INTO -> SELECT ... INTO STRICT.
        # This is a silent-wrong-answer case, not a style point. Oracle raises
        # NO_DATA_FOUND when the query returns nothing and TOO_MANY_ROWS when it
        # returns several; PL/pgSQL without STRICT assigns NULL and keeps the
        # first row, so Oracle code whose error handling depended on those
        # exceptions just stops raising them. STRICT restores the source
        # behaviour, and any matching EXCEPTION handler keeps working.
        def _strict(match: re.Match) -> str:
            head, target = match.group(1), match.group(2)
            # "FOR r IN (SELECT ...) LOOP INSERT INTO t" has no ';' between
            # the loop's SELECT and the INSERT, so the match spans into the
            # INSERT; "INSERT INTO STRICT t" was a syntax error in 15 SCOTT
            # routines. Only a SELECT's own INTO gets STRICT.
            if re.search(r"\b(?:INSERT|MERGE)\s+$|\bLOOP\b", head, re.IGNORECASE):
                return match.group(0)
            return f"{head}INTO STRICT {target}"

        before = src
        src = re.sub(
            # Only a procedural SELECT ... INTO. "INSERT INTO" cannot match
            # because the statement must begin with SELECT, and BULK COLLECT
            # INTO is excluded — it is a different construct, warned below.
            # The span may not cross LOOP: in "FOR r IN (SELECT ...) LOOP
            # BEGIN SELECT x INTO v" a match from the loop's SELECT reached the
            # inner INTO, was refused, and the inner SELECT was never tried
            # again, so it lost its STRICT (NO_DATA_FOUND stopped being raised).
            r"(\bSELECT\b(?:(?!\bBULK\s+COLLECT\b|\bLOOP\b)[^;])*?\b)INTO\s+(?!STRICT\b)([\w.]+)",
            _strict,
            src, flags=re.IGNORECASE,
        )
        if src != before:
            warnings.append(
                "SELECT ... INTO given STRICT to preserve Oracle's NO_DATA_FOUND "
                "/ TOO_MANY_ROWS behaviour — drop STRICT on any query that is "
                "genuinely allowed to return no rows"
            )

        # BULK COLLECT INTO — keep but warn (PG: SELECT … INTO array, or array_agg)
        if re.search(r"\bBULK\s+COLLECT\s+INTO\b", src, re.IGNORECASE):
            warnings.append(
                "BULK COLLECT INTO: PG has no direct equivalent — "
                "use SELECT array_agg(col) INTO arr FROM ..."
            )

        # PIPELINED function → SETOF; PIPE ROW(x) → RETURN NEXT x.
        # The RETURN … PIPELINED header is normally consumed by
        # _transform_header, so this must not be gated on the PIPELINED keyword
        # still being present. PIPE ROW is Oracle-only, so rewriting it
        # unconditionally is always correct.
        if re.search(r"\bRETURN\s+(\w+(?:\.\w+)*)\s+PIPELINED\b", src, re.IGNORECASE):
            warnings.append(
                "PIPELINED function rewritten as SETOF — use RETURN NEXT (PG has no PIPE ROW)"
            )
            src = re.sub(
                r"\bRETURN\s+(\w+(?:\.\w+)*)\s+PIPELINED\b",
                r"RETURNS SETOF \1",
                src, flags=re.IGNORECASE,
            )
        src = self._rewrite_pipe_row(src)

        src = self._transform_legacy_outer_join(src, warnings)

        # MERGE (PG 15+ supports MERGE, earlier need ON CONFLICT or INSERT...SELECT)
        if re.search(r"\bMERGE\s+INTO\b", src, re.IGNORECASE):
            warnings.append("MERGE INTO: PG 15+ supports MERGE; for older PG use INSERT ... ON CONFLICT")

        # EXIT WHEN condition → EXIT WHEN condition; (same)

        # GOTO → not supported
        if re.search(r"\bGOTO\b", src, re.IGNORECASE):
            warnings.append("GOTO is not supported in PL/pgSQL — restructure logic")

        return src

    # ── Built-in function mapping ─────────────────────────────────────────────

    def _transform_builtins(self, src: str, warnings: list[str]) -> str:
        src = self._oracle_clock_and_like(src)
        replacements = [
            # String functions
            (r"\bNVL\s*\(", "COALESCE("),
            # NVL2, DECODE, INSTR, ADD_MONTHS, MONTHS_BETWEEN and LAST_DAY are
            # handled below with balanced-argument parsing: a `[^,]+` regex
            # cut NVL2(x, LEAST(GREATEST(...), 0), 30), 15) at the first inner
            # comma and emitted `LEAST(GREATEST(ROUND(x) ELSE 0 END`.
            # ora_length: Oracle counts a CHAR value's blank padding (catalog
            # SEM-21) and gives NULL for ''; the same as length otherwise.
            (r"(?<![.\w])LENGTH\s*\(", "ora_length("),
            # SUBSTR exists in PostgreSQL with the same signature, so it is
            # left alone apart from the negative-offset form handled below.
            (r"\bTRIM\s*\(LEADING\s+", "LTRIM("),
            (r"\bTRIM\s*\(TRAILING\s+", "RTRIM("),
            (r"\bCHR\s*\(", "CHR("),
            (r"\bASCII\s*\(", "ASCII("),
            (r"\bTO_CHAR\s*\(", "TO_CHAR("),              # same name, different formats
            (r"\bTO_NUMBER\s*\(", "TO_NUMBER("),
            (r"\bTO_DATE\s*\(", "TO_DATE("),
            (r"\bTO_TIMESTAMP\s*\(", "TO_TIMESTAMP("),
            # Numeric
            # Oracle's GREATEST / LEAST return NULL if any argument is NULL;
            # PostgreSQL's ignore NULLs. The compatibility pack keeps Oracle's rule.
            (r"\bGREATEST\s*\(", "ora_greatest("),
            (r"\bLEAST\s*\(", "ora_least("),
            (r"\bCEIL\s*\(", "CEIL("),
            (r"\bFLOOR\s*\(", "FLOOR("),
            (r"\bMOD\s*\(([^,]+),\s*([^)]+)\)", r"MOD(\1, \2)"),
            (r"\bPOWER\s*\(", "POWER("),
            (r"\bROUND\s*\(", "ROUND("),
            (r"\bTRUNC\s*\(", "TRUNC("),
            # Date
            (r"\bSYSTIMESTAMP\b", "CURRENT_TIMESTAMP"),
            (r"\bNEXT_DAY\s*\(", "-- NEXT_DAY not in PG: use custom function -- NEXT_DAY("),
            (r"\bTRUNC\s*\(([^,)]+),\s*'(YEAR|MONTH|DAY|HH|MI)'\)",
             r"DATE_TRUNC('\2', \1)"),
            # Conversion
            (r"\bHEXTORAW\b", "decode"),
            (r"\bRAWTOHEX\b", "encode"),
            (r"\bUIDTORAW\b", "-- UIDTORAW not in PG"),
            # Misc
            # ROWNUM is handled by _convert_rownum: rewriting it to
            # ROW_NUMBER() OVER () produces SQL PostgreSQL rejects, because a
            # window function cannot appear in WHERE.
            (r"\s+FROM\s+DUAL\b", ""),
            # Sequence names are kept as written (an older rule turned every
            # SEQ_* name into the placeholder 'seq_name'); an owner prefix is
            # dropped — the sequence is created in the target schema.
            (r"\b(?:\w+\.)?(\w+)\.NEXTVAL\b", r"nextval('\1')"),
            (r"\b(?:\w+\.)?(\w+)\.CURRVAL\b", r"currval('\1')"),
        ]

        # Converters that need balanced-argument parsing run before the plain
        # substitutions, so the substitutions never see a half-rewritten call.
        src = self._convert_decode(src, warnings)
        src = self._rewrite_call(src, "NVL2", 3, lambda a: (
            f"CASE WHEN {a[0]} IS NOT NULL THEN {a[1]} ELSE {a[2]} END"), warnings)
        src = self._rewrite_call(src, "ADD_MONTHS", 2, lambda a: (
            f"({a[0]} + ({a[1]}) * INTERVAL '1 month')"), warnings)

        # NUMTODSINTERVAL(n, 'DAY') / NUMTOYMINTERVAL(n, 'MONTH') → n * INTERVAL '1 unit'
        def _numto(a, units):
            u = a[1].strip().strip("'").upper()
            if u not in units:               # the unit in a variable: same words in PostgreSQL
                return f"(({a[0]}) * ('1 ' || {a[1]})::interval)"
            return f"(({a[0]}) * INTERVAL '1 {units[u]}')"
        src = self._rewrite_call(src, "NUMTODSINTERVAL", 2, lambda a: _numto(
            a, {"DAY": "day", "HOUR": "hour", "MINUTE": "minute", "SECOND": "second"}), warnings)
        src = self._rewrite_call(src, "NUMTOYMINTERVAL", 2, lambda a: _numto(
            a, {"YEAR": "year", "MONTH": "month"}), warnings)
        # Oracle returns fractional months (day difference / 31); the
        # compatibility pack's oracle_months_between reproduces that exactly.
        src = self._rewrite_call(src, "MONTHS_BETWEEN", 2, lambda a: (
            f"oracle_months_between({a[0]}, {a[1]})"), warnings)
        src = self._rewrite_call(src, "LAST_DAY", 1, lambda a: (
            f"(DATE_TRUNC('month', {a[0]}) + INTERVAL '1 month' - INTERVAL '1 day')::DATE"),
            warnings)
        src = self._empty_string_args_to_null(src)
        src = self._convert_listagg(src, warnings)
        src = self._oracle_query_extras(src, warnings)
        # TO_DATE(s, fmt) with a time in the format: Oracle's DATE keeps the
        # time of day, PostgreSQL's to_date() returns a date and drops it.
        # to_timestamp(...)::timestamp keeps it (a DATE argument resolves to
        # the compatibility pack's to_timestamp(timestamp, text)).
        src = self._rewrite_call(
            src, "TO_DATE", 2,
            lambda a: (f"to_timestamp({a[0]}, {a[1]})::timestamp"
                       if not re.fullmatch(r"'[^']*'", a[1]) or re.search(r"(?i)HH|MI|SS", a[1])
                       else f"TO_DATE({a[0]}, {a[1]})"), [])
        # SYS_CONTEXT(ns, attr[, length]): the length cap is dropped.
        ctx_warn: list[str] = []
        src = self._rewrite_call(src, "SYS_CONTEXT", 3, lambda a: sys_context_sql(a[0], a[1]), ctx_warn)
        src = self._rewrite_call(src, "SYS_CONTEXT", 2, lambda a: sys_context_sql(a[0], a[1]), warnings)
        # TO_CLOB / TO_NCLOB: a CLOB is text in PostgreSQL.
        for fn in ("TO_CLOB", "TO_NCLOB"):
            src = self._rewrite_call(src, fn, 1, lambda a: f"({a[0]})::text", warnings)
        src = self._merge_set_alias(self._merge_clauses(src))
        # SYS_GUID() is a RAW(16); the same 16 bytes from a random UUID.
        src = re.sub(r"\bSYS_GUID\s*\(\s*\)", "decode(replace(gen_random_uuid()::text, '-', ''), 'hex')",
                     src, flags=re.IGNORECASE)
        # MINUS is EXCEPT in PostgreSQL (same set semantics).
        src = re.sub(r"\bMINUS\b", lambda m: m.group(0) if self._in_string_or_comment(src, m.start())
                     else "EXCEPT", src, flags=re.IGNORECASE)
        src = self._convert_instr(src, warnings)
        src = self._convert_regexp_replace(src, warnings)
        src = self._convert_rownum(src, warnings)

        # Fractional seconds in a format mask: Oracle FF1..FF9, PostgreSQL US
        # (microseconds; PostgreSQL timestamps hold no more precision).
        src = re.sub(r"(SS)\.FF[1-9]?\b", r"\1.US", src, flags=re.IGNORECASE)

        # Oracle SUBSTR(s, -n) counts back from the end of the string;
        # PostgreSQL substr does not. right() is the faithful equivalent.
        src = re.sub(
            r"\bSUBSTR\s*\(\s*([^,()]+?)\s*,\s*-\s*(\d+)\s*\)",
            r"right(\1, \2)", src, flags=re.IGNORECASE,
        )

        for pattern, replacement in replacements:
            try:
                src = re.sub(pattern, replacement, src, flags=re.IGNORECASE)
            except re.error:
                pass

        if "NEXT_DAY" in src.upper():
            warnings.append("NEXT_DAY() not in PostgreSQL — implement as custom function")
        if "NEXTVAL" in src.lower() or "CURRVAL" in src.lower():
            warnings.append("Sequence calls converted to nextval()/currval() — verify sequence names")

        return oracle_division(src)

    _KEEP_RE = re.compile(
        r"\b(MAX|MIN)\s*\(\s*((?:[^()]|\([^()]*\))+?)\s*\)\s*KEEP\s*\(\s*DENSE_RANK\s+(FIRST|LAST)\s+"
        r"ORDER\s+BY\s+((?:[^()]|\([^()]*\))+?)\s*\)(?!\s*OVER\b)", re.IGNORECASE)

    @staticmethod
    def _reverse_order_key(key: str) -> str:
        """``a`` -> ``a DESC NULLS FIRST``: the exact reverse of Oracle's order
        (ASC sorts NULLs last, DESC sorts them first)."""
        m = re.match(r"(?is)^(.*?)(?:\s+(ASC|DESC))?(?:\s+NULLS\s+(FIRST|LAST))?\s*$", key.strip())
        expr, direc, nulls = m.group(1), (m.group(2) or "ASC").upper(), m.group(3)
        if nulls is None:
            nulls = "LAST" if direc == "ASC" else "FIRST"
        return f"{expr} {'DESC' if direc == 'ASC' else 'ASC'} NULLS {'FIRST' if nulls.upper() == 'LAST' else 'LAST'}"

    def _oracle_query_extras(self, src: str, warnings: list[str]) -> str:
        """Oracle query features with a faithful PostgreSQL form.

        * LNNVL(cond) is TRUE when cond is FALSE or UNKNOWN:
          NOT COALESCE((cond), false).
        * MAX/MIN(e) KEEP (DENSE_RANK FIRST|LAST ORDER BY k): the extreme e
          among the rows ranked first (or last) by k. array_agg ordered by k,
          then by e (so the MAX/MIN of tied rows comes first), first element.
          SUM/AVG/COUNT ... KEEP need a subquery and are reported.
        * t SAMPLE (p) [SEED (s)] [alias] -> t [alias] TABLESAMPLE BERNOULLI (p)
          [REPEATABLE (s)]; SAMPLE BLOCK uses the SYSTEM method.
        * Flashback queries (AS OF SCN / TIMESTAMP, VERSIONS BETWEEN) have no
          PostgreSQL equivalent and are reported.
        """
        src = self._rewrite_call(src, "LNNVL", 1, lambda a: f"(NOT COALESCE(({a[0]}), false))", warnings)

        def keep(m):
            fn, expr, which, order = m.group(1).upper(), m.group(2), m.group(3).upper(), m.group(4)
            keys = [k.strip() for k in self._split_top_commas(order)]
            if which == "LAST":
                keys = [self._reverse_order_key(k) for k in keys]
            tie = f"{expr} {'DESC' if fn == 'MAX' else 'ASC'} NULLS LAST"
            return f"(array_agg({expr} ORDER BY {', '.join(keys + [tie])}))[1]"
        src = self._KEEP_RE.sub(keep, src)
        if re.search(r"\bKEEP\s*\(\s*DENSE_RANK\b", src, re.IGNORECASE):
            warnings.append("KEEP (DENSE_RANK FIRST/LAST) with SUM/AVG/COUNT or OVER(): "
                            "rewrite with a ranked subquery")

        stop = r"(?:WHERE|GROUP|ORDER|HAVING|UNION|INTERSECT|EXCEPT|MINUS|CONNECT|START|JOIN|LEFT|RIGHT|INNER|FULL|CROSS|ON|FOR|FETCH)\b"
        src = re.sub(
            r"(?i)\bSAMPLE(\s+BLOCK)?\s*\(\s*([\d.]+)\s*\)(?:\s+SEED\s*\(\s*(\d+)\s*\))?"
            r"(\s+(?!" + stop + r")(?:AS\s+)?[A-Za-z_]\w*)?",
            lambda m: (f"{m.group(4) or ''} TABLESAMPLE {'SYSTEM' if m.group(1) else 'BERNOULLI'} "
                       f"({m.group(2)})" + (f" REPEATABLE ({m.group(3)})" if m.group(3) else "")),
            src)

        if re.search(r"\bAS\s+OF\s+(?:SCN|TIMESTAMP)\b|\bVERSIONS\s+BETWEEN\b", src, re.IGNORECASE):
            warnings.append("Flashback query (AS OF / VERSIONS BETWEEN) has no PostgreSQL equivalent: "
                            "keep history in a temporal/audit table or query a restored copy")
        return src

    @staticmethod
    def _split_top_commas(text: str) -> list[str]:
        parts, depth, cur, in_str = [], 0, [], False
        for ch in text:
            if ch == "'":
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                elif ch == "," and depth == 0:
                    parts.append("".join(cur)); cur = []
                    continue
            cur.append(ch)
        parts.append("".join(cur))
        return parts

    @staticmethod
    def _oracle_clock_and_like(src: str) -> str:
        """Two Oracle behaviours PostgreSQL does not share.

        * SYSDATE / SYSTIMESTAMP read the clock at each statement;
          CURRENT_TIMESTAMP is frozen for the whole transaction, so the
          "t0 := SYSDATE; ...; t1 := SYSDATE" timing idiom measured 0.
          A plain assignment (or SELECT SYSDATE INTO v FROM DUAL) reads
          clock_timestamp(); SYSDATE inside a query keeps the stable
          CURRENT_TIMESTAMP so it does not change row by row.
        * Oracle LIKE has no escape character unless ESCAPE is given;
          PostgreSQL's default is backslash, so LIKE 'A\\_%' changed meaning.
          A literal pattern containing a backslash gets ESCAPE ''.
        """
        src = cast_as_date(src)          # Oracle DATE truncates fractional seconds
        clock = {"SYSDATE": SYSDATE_CLOCK,
                 "SYSTIMESTAMP": "clock_timestamp()"}
        src = re.sub(
            r"(?i)\bSELECT\s+(SYSDATE|SYSTIMESTAMP)\s+INTO\s+(?:STRICT\s+)?([A-Za-z_][\w$#.]*)\s+FROM\s+DUAL\b",
            lambda m: f"{m.group(2)} := {clock[m.group(1).upper()]}", src)
        src = re.sub(r"(?i):=\s*(SYSDATE|SYSTIMESTAMP)\s*;",
                     lambda m: f":= {clock[m.group(1).upper()]};", src)
        src = sysdate(src)               # any other SYSDATE: statement time, whole seconds
        src = re.sub(r"(?i)(\bLIKE\s+'(?:[^']|'')*\\(?:[^']|'')*')(?!\s*ESCAPE\b)",
                     r"\1 ESCAPE ''", src)
        return src

    # ── Balanced-argument builtins ────────────────────────────────────────────

    @staticmethod
    def _match_paren(src: str, open_idx: int) -> int:
        """Index of the ')' closing the '(' at ``open_idx``, or -1."""
        depth = 0
        in_str = False
        for i in range(open_idx, len(src)):
            ch = src[i]
            if ch == "'":
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        return i
        return -1

    def _rewrite_call(self, src: str, name: str, nargs: int, build, warnings: list[str]) -> str:
        """Rewrite every ``NAME(arg, ...)`` call with exactly *nargs* top-level
        arguments as ``build(args)``. Arguments are split on top-level commas
        only, so nested calls survive intact, and calls are rewritten from the
        innermost outwards (rightmost first), so a call nested in another's
        argument is converted before its parent is assembled."""
        pattern = re.compile(rf"\b{name}\s*\(", re.IGNORECASE)
        for m in reversed(list(pattern.finditer(src))):
            # Inside a string literal it is text of dynamic SQL/PL/SQL: rewritten
            # with its quotes doubled when the whole call is in that literal;
            # one that spans literals ('ADD_MONTHS(' || v || ', 1)') is left
            # as it is — the compatibility pack defines the Oracle names for
            # code that reaches PostgreSQL that way.
            in_literal = src.count("'", 0, m.start()) % 2 == 1
            if not in_literal and self._in_string_or_comment(src, m.start()):
                continue
            open_idx = m.end() - 1
            close = self._match_paren(src, open_idx)
            if close == -1:
                warnings.append(f"{name}( has no closing parenthesis — left unconverted")
                continue
            if in_literal and "'" in src[m.start():close + 1]:
                continue
            args = [a.strip() for a in self._split_top_level(src[open_idx + 1:close])]
            if len(args) != nargs:
                warnings.append(f"{name} with {len(args)} argument(s) — left unconverted")
                continue
            rep = build(args)
            src = src[:m.start()] + (rep.replace("'", "''") if in_literal else rep) + src[close + 1:]
        return src

    def _convert_decode(self, src: str, warnings: list[str]) -> str:
        """
        DECODE(expr, s1, r1, s2, r2, ..., default)
            -> CASE expr WHEN s1 THEN r1 WHEN s2 THEN r2 ... ELSE default END

        A regex cannot do this: the arguments are positional, variable in
        number, and may themselves contain commas inside nested calls.
        """
        pattern = re.compile(r"\bDECODE\s*\(", re.IGNORECASE)
        pos = 0
        while True:
            m = pattern.search(src, pos)
            if not m:
                return src
            open_idx = m.end() - 1
            close = self._match_paren(src, open_idx)
            if close == -1:
                warnings.append(
                    "DECODE( has no closing parenthesis — left unconverted")
                return src

            args = self._split_top_level(src[open_idx + 1:close])
            if len(args) < 3:
                warnings.append(
                    "DECODE with fewer than three arguments — left unconverted")
                pos = close + 1
                continue

            expr, rest = args[0], args[1:]
            pairs = [(rest[i], rest[i + 1]) for i in range(0, len(rest) - 1, 2)]
            default = rest[-1] if len(rest) % 2 else None

            if any(s.strip().upper() == "NULL" for s, _ in pairs):
                warnings.append(
                    "DECODE treats NULL as equal to NULL but CASE does not — "
                    "rewrite that branch as a searched CASE with IS NULL"
                )

            parts = [f"CASE {expr}"]
            parts += [f" WHEN {s} THEN {r}" for s, r in pairs]
            if default is not None:
                parts.append(f" ELSE {default}")
            parts.append(" END")
            replacement = "".join(parts)

            src = src[:m.start()] + replacement + src[close + 1:]
            pos = m.start() + len(replacement)

    #: Oracle match_parameter letters -> PostgreSQL ARE flags. Oracle's
    #: 'n' lets . match a newline (PostgreSQL's default); 'm' makes ^ and $
    #: match at line ends ('n' alone in PostgreSQL, 'w' together with 'n').
    @staticmethod
    def _regexp_flags(lit: str) -> str:
        f = lit.strip("'")
        out = "".join(ch for ch in f if ch in "icx")
        if "m" in f:
            out += "w" if "n" in f else "n"
        return f"'{out}'"

    def _convert_regexp_replace(self, src: str, warnings: list[str]) -> str:
        """REGEXP_REPLACE replaces every match in Oracle (occurrence 0, the
        default); PostgreSQL replaces the first unless told 'g', and from a
        start position it replaces one match. Measured on Oracle 19c:
        REGEXP_REPLACE('aaa', 'a', 'b') = 'bbb', (.., 2) = 'abb',
        (.., 1, 2) = 'aba', REGEXP_REPLACE('abc', 'b') = 'ac'."""
        pattern = re.compile(r"(?<![.\w])REGEXP_REPLACE\s*\(", re.IGNORECASE)
        pos = 0
        while True:
            m = pattern.search(src, pos)
            if not m:
                return src
            if self._in_string_or_comment(src, m.start()):
                pos = m.end()
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                return src
            args = [a.strip() for a in self._split_top_level(src[m.end():close])]
            if len(args) == 2:
                args += ["''", "'g'"]
            elif len(args) == 3:
                args += ["'g'"]
            elif len(args) == 4:                      # from a position: every match after it
                args += ["0"]
            elif len(args) == 6 and re.fullmatch(r"'[A-Za-z]*'", args[5]):
                args[5] = self._regexp_flags(args[5])
            # PostgreSQL 16+ takes (source, pattern, replacement, start, N, flags);
            # N = 0 is every match, as Oracle's occurrence 0.
            rep = f"regexp_replace({', '.join(args)})"
            src = src[:m.start()] + rep + src[close + 1:]
            pos = m.start() + len(rep)

    def _convert_instr(self, src: str, warnings: list[str]) -> str:
        """
        INSTR(str, sub) -> strpos(str, sub), which keeps Oracle's argument
        order. POSITION() reverses it, so mapping to POSITION with comma
        arguments is both a syntax error and a logic inversion.
        """
        # not a qualified name: DBMS_LOB.INSTR became "DBMS_LOB.oracle_instr"
        pattern = re.compile(r"(?<![.\w])INSTR\s*\(", re.IGNORECASE)
        pos = 0
        while True:
            m = pattern.search(src, pos)
            if not m:
                return src
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                return src

            args = self._split_top_level(src[m.end():close])
            if len(args) == 2:
                replacement = f"strpos({args[0]}, {args[1]})"
            else:
                warnings.append(
                    "INSTR with a start position or occurrence count has no "
                    "PostgreSQL equivalent — implement oracle_instr() as a "
                    "user-defined function"
                )
                replacement = f"oracle_instr({', '.join(args)})"

            src = src[:m.start()] + replacement + src[close + 1:]
            pos = m.start() + len(replacement)

    #: ROWNUM predicates that can be turned into LIMIT without changing which
    #: rows survive. Anything else is left in place and reported.
    _ROWNUM_AND = re.compile(
        r"\s+AND\s+ROWNUM\s*(?:<=|<|=)\s*(\d+)", re.IGNORECASE)
    _ROWNUM_ONLY = re.compile(
        r"\s+WHERE\s+ROWNUM\s*(?:<=|<|=)\s*(\d+)(?=\s*(?:\)|;|$))",
        re.IGNORECASE | re.MULTILINE)

    @staticmethod
    def _statement_end(src: str, start: int) -> int:
        """
        Index at which the statement containing ``start`` ends: its semicolon,
        or the closing parenthesis of an enclosing subquery.
        """
        depth = 0
        in_str = False
        for i in range(start, len(src)):
            ch = src[i]
            if ch == "'":
                in_str = not in_str
            elif not in_str:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    if depth == 0:
                        return i
                    depth -= 1
                elif ch == ";":
                    return i
        return len(src)

    def _convert_rownum(self, src: str, warnings: list[str]) -> str:
        """
        Turn a ROWNUM row-limit into LIMIT where that is provably equivalent.

        Oracle applies ROWNUM before ORDER BY and LIMIT applies after, so this
        only fires on the shapes where the predicate is a pure row cap.
        """
        # DELETE / UPDATE ... WHERE ... AND ROWNUM <= n (batched purges):
        # PostgreSQL has no LIMIT on DELETE/UPDATE — the first n matching rows
        # are picked in a subquery by (tableoid, ctid), which also identifies
        # a row of a partitioned table.
        def _dml_cap(m: re.Match) -> str:
            verb, table, alias, setc = m.group("verb"), m.group("table"), m.group("alias") or "", m.group("set") or ""
            cond = " AND ".join(c for c in (m.group("pre"), m.group("post")) if c and c.strip())
            n = m.group("n") if m.group("op") != "<" else f"{m.group('n')} - 1"
            inner = f"SELECT tableoid, ctid FROM {table}{alias}" + (f" WHERE {cond}" if cond else "") + f" LIMIT {n}"
            warnings.append(f"{verb.split()[0].upper()} ... ROWNUM <= n: the rows are picked by (tableoid, ctid) "
                            f"in a LIMIT subquery (PostgreSQL has no LIMIT on {verb.split()[0].upper()})")
            return f"{verb} {table}{alias}{setc} WHERE (tableoid, ctid) IN ({inner});"
        src = re.sub(r"(?is)\b(?P<verb>DELETE\s+FROM|DELETE|UPDATE)\s+(?P<table>[\w$#.\"]+)"
                     r"(?P<alias>\s+(?!WHERE\b|SET\b)[A-Za-z_][\w$#]*)?(?P<set>\s+SET\s+[^;]*?)?\s+WHERE\s+"
                     r"(?:(?P<pre>[^;]*?)\s+AND\s+)?ROWNUM\s*(?P<op><=|<|=)\s*(?P<n>\d+)"
                     r"(?:\s+AND\s+(?P<post>[^;]*?))?\s*;", _dml_cap, src)
        converted = src
        for pattern in (self._ROWNUM_AND, self._ROWNUM_ONLY):
            while True:
                m = pattern.search(converted)
                if not m:
                    break
                n = m.group(1)
                # Drop the predicate, then re-attach the cap at the end of the
                # statement it belonged to — not simply at the next semicolon,
                # which would land on an unrelated declaration.
                converted = converted[:m.start()] + converted[m.end():]
                end = self._statement_end(converted, m.start())
                converted = (converted[:end] + f"\n   LIMIT {n}"
                             + converted[end:])
                warnings.append(
                    f"ROWNUM row cap converted to LIMIT {n}. Oracle applied "
                    f"ROWNUM before ORDER BY and LIMIT applies after, so "
                    f"verify the rows selected are the ones intended."
                )

        if re.search(r"\bROWNUM\b", converted, re.IGNORECASE):
            warnings.append(
                "ROWNUM remains in a position that has no direct PostgreSQL "
                "equivalent — use LIMIT for row caps, or ROW_NUMBER() OVER "
                "(ORDER BY ...) in a subquery when a rank is needed"
            )
        return converted

    # ── Data type conversions ─────────────────────────────────────────────────

    def _transform_types(self, src: str, warnings: list[str]) -> str:
        type_map = {
            r"\bNUMBER\b": "NUMERIC",
            r"\bVARCHAR2\b": "VARCHAR",
            r"\bNVARCHAR2\b": "VARCHAR",
            r"\bCHAR\b": "CHAR",
            r"\bCLOB\b": "TEXT",
            r"\bNCLOB\b": "TEXT",
            r"\bBLOB\b": "BYTEA",
            # Order matters: LONG RAW before RAW and LONG (it became
            # "TEXT BYTEA"), and RAW(n) drops its length — bytea takes no
            # type modifier ("type modifier is not allowed for type bytea").
            r"\bLONG\s+RAW\b": "BYTEA",
            r"\bRAW\s*\(\s*\d+\s*\)": "BYTEA",
            r"\bRAW\b": "BYTEA",
            r"\bLONG\b": "TEXT",
            r"\bDATE\b": "TIMESTAMP",   # Oracle DATE includes time
            r"\bINTERVAL\s+YEAR\s+TO\s+MONTH\b": "INTERVAL YEAR TO MONTH",
            r"\bINTERVAL\s+DAY\s+TO\s+SECOND\b": "INTERVAL DAY TO SECOND",
            r"\bBINARY_FLOAT\b": "REAL",
            r"\bBINARY_DOUBLE\b": "DOUBLE PRECISION",
            r"\bXMLTYPE\b": "XML",
        }
        for pattern, pg_type in type_map.items():
            src = re.sub(pattern, pg_type, src, flags=re.IGNORECASE)
        return src

    # ── PRAGMA transforms ─────────────────────────────────────────────────────

    def _transform_pragmas(self, src: str, warnings: list[str]) -> str:
        pragmas = [
            r"PRAGMA\s+AUTONOMOUS_TRANSACTION\s*;",
            r"PRAGMA\s+EXCEPTION_INIT\s*\([^)]+\)\s*;",
            r"PRAGMA\s+SERIALLY_REUSABLE\s*;",
            r"PRAGMA\s+INLINE\s*\([^)]+\)\s*;",
            r"PRAGMA\s+RESTRICT_REFERENCES\s*\([^)]+\)\s*;",
        ]
        for p in pragmas:
            if re.search(p, src, re.IGNORECASE):
                # Extract human-readable pragma name from pattern
                name_match = re.search(r"PRAGMA\\s\+(\w+)", p)
                pragma_label = name_match.group(1) if name_match else "unknown"
                warnings.append(f"PRAGMA {pragma_label} removed")
                src = re.sub(p, f"-- PRAGMA {pragma_label} removed", src, flags=re.IGNORECASE)

        # PRAGMA AUTONOMOUS_TRANSACTION → PG uses dblink or separate connection
        if "AUTONOMOUS_TRANSACTION" in src.upper():
            warnings.append(
                "PRAGMA AUTONOMOUS_TRANSACTION: use dblink or separate connection in PG"
            )

        return src

    # ── DBMS_* package calls ──────────────────────────────────────────────────

    def _transform_dbms(self, src: str, warnings: list[str]) -> str:
        if re.search(r"(?i)\bDBMS_SQL\s*\.", src):
            from schema.dbms_sql import convert_dbms_sql
            src = convert_dbms_sql(src, warnings)               # catalog DBMS-06
        # DBMS_OUTPUT.PUT_LINE → RAISE NOTICE
        src = re.sub(
            r"DBMS_OUTPUT\.PUT_LINE\s*\(([^;]+)\)\s*;",
            r"RAISE NOTICE '%', \1;",
            src, flags=re.IGNORECASE,
        )
        src = re.sub(
            r"DBMS_OUTPUT\.PUT\s*\(([^;]+)\)\s*;",
            r"RAISE NOTICE '%', \1;",
            src, flags=re.IGNORECASE,
        )

        # Every other catalogued DBMS_/UTL_ member: converted where PostgreSQL
        # has an equivalent, otherwise left as written with specific advice
        # (schema/dbms_map.py — the same catalog the reports use).
        src = convert_dbms_pipe(src)
        src = convert_dbms_aq_alert(src, warnings)
        from schema.dbms_map import convert_dbms_calls
        src, _extensions = convert_dbms_calls(src, warnings)
        return src

    # ── Collections & object types ────────────────────────────────────────────

    def _collection(self, type_ref: str, local: Optional[dict] = None):
        """TypeInfo when ``type_ref`` names a collection type, else None."""
        key = re.sub(r'^.*\.', "", (type_ref or "").strip().strip('"')).upper()
        info = (local or {}).get(key) or self.types.get(key)
        return info if info is not None and info.kind == "collection" else None

    def _elem_pg(self, info) -> str:
        """PostgreSQL type of a collection's element."""
        elem = info.elem.strip()
        m = re.match(r"([\w$#.]+)%ROWTYPE$", elem, re.IGNORECASE)
        if m:                                  # a table's row type is a type in PG
            return m.group(1).split(".")[-1].lower()
        base = re.match(r"[\w$#]+", elem)
        if base and base.group(0).upper() in self.types:
            return base.group(0).lower()
        return self._map_type(elem)

    def _replace_calls(self, src: str, name: str, build) -> str:
        """Replace every ``name(args)`` (balanced, outside literals) with
        ``build(args_text)``; ``name`` must not be preceded by '.' or a word."""
        out, pos = [], 0
        for m in re.finditer(rf"(?<![\w.$#]){re.escape(name)}\s*\(", src, re.IGNORECASE):
            if m.start() < pos or self._in_string_or_comment(src, m.start()):
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            out.append(src[pos:m.start()])
            out.append(build(src[m.end():close].strip()))
            pos = close + 1
        out.append(src[pos:])
        return "".join(out)

    _OPERAND = r"[A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)*"

    def _multiset_ops(self, src: str, warnings: list[str]) -> str:
        """Nested-table operators → the compatibility pack's array functions."""
        if not re.search(r"(?i)\bMULTISET\b|\bMEMBER\s+OF\b|\bSUBMULTISET\b|\bIS\s+(?:NOT\s+)?(?:EMPTY|A\s+SET)\b"
                         r"|\bSET\s*\(|\bINSERT\s+INTO\s+TABLE\s*\(", src):
            return src
        X = self._OPERAND
        before = src
        # CAST(MULTISET(subquery) AS t) → ARRAY(subquery)::t
        for m in reversed(list(re.finditer(r"(?i)\bCAST\s*\(\s*MULTISET\s*\(", src))):
            inner_close = self._match_paren(src, m.end() - 1)
            if inner_close == -1:
                continue
            am = re.match(r"(?is)\s*AS\s+([\w$#.]+)\s*\)", src[inner_close + 1:])
            if not am:
                continue
            src = (src[:m.start()] + f"ARRAY({src[m.end():inner_close].strip()})::{am.group(1)}"
                   + src[inner_close + 1 + am.end():])
        for op, fn in (("UNION", "ora_multiset_union"), ("INTERSECT", "ora_multiset_intersect"),
                       ("EXCEPT", "ora_multiset_except")):
            src = re.sub(rf"(?i)(?<![\w$#.])({X})\s+MULTISET\s+{op}(?:\s+(ALL|DISTINCT))?\s+({X})(?![\w$#.(])",
                         lambda m, fn=fn: f"{fn}({m.group(1)}, {m.group(3)}, "
                                          f"{'true' if (m.group(2) or '').upper() == 'DISTINCT' else 'false'})", src)
        # e [NOT] MEMBER [OF] c
        src = re.sub(rf"(?i)(?<![\w$#.])('(?:[^']|'')*'|{X}|\d+(?:\.\d+)?)\s+(NOT\s+)?MEMBER\s+(?:OF\s+)?({X})(?![\w$#.(])",
                     lambda m: (f"(NOT coalesce({m.group(1)} = ANY({m.group(3)}), false))" if m.group(2)
                                else f"coalesce({m.group(1)} = ANY({m.group(3)}), false)"), src)
        src = re.sub(rf"(?i)(?<![\w$#.])({X})\s+(NOT\s+)?SUBMULTISET\s+(?:OF\s+)?({X})(?![\w$#.(])",
                     lambda m: f"({'NOT ' if m.group(2) else ''}ora_submultiset({m.group(1)}, {m.group(3)}))", src)
        src = re.sub(rf"(?i)(?<![\w$#.])({X})\s+IS\s+(NOT\s+)?EMPTY\b",
                     lambda m: f"(coalesce(cardinality({m.group(1)}), 0) {'>' if m.group(2) else '='} 0)", src)
        src = re.sub(rf"(?i)(?<![\w$#.])({X})\s+IS\s+(NOT\s+)?A\s+SET\b",
                     lambda m: f"(cardinality({m.group(1)}) {'<>' if m.group(2) else '='} "
                               f"cardinality(ora_set({m.group(1)})))", src)
        src = re.sub(rf"(?i)(?<![\w$#.:])SET\s*\(\s*({X})\s*\)(?!\s*=)", r"ora_set(\1)", src)
        # INSERT INTO TABLE (SELECT col FROM t WHERE w) VALUES (v)  →  append to the nested table
        src = re.sub(r"(?is)\bINSERT\s+INTO\s+TABLE\s*\(\s*SELECT\s+([\w$#.]+)\s+FROM\s+([\w$#.]+)"
                     r"(?:\s+[A-Za-z_][\w$#]*)?\s+WHERE\s+([^;]+?)\)\s*VALUES\s*\((.+?)\)\s*;",
                     lambda m: (f"UPDATE {m.group(2)} SET {m.group(1).split('.')[-1]} = "
                                f"coalesce({m.group(1).split('.')[-1]}, '{{}}') || ARRAY[{m.group(4)}] "
                                f"WHERE {m.group(3)};"), src)
        if src != before:
            warnings.append("MULTISET / MEMBER OF / SUBMULTISET / SET() → array functions of the "
                            "compatibility pack (ora_multiset_*, ora_set, ora_submultiset)")
        return src

    def _transform_collections(self, src: str, warnings: list[str], state: dict) -> str:
        """Oracle object types and collections → composite types and arrays.

        Needs the schema's type catalog for user-defined types; types declared
        locally (``TYPE t IS TABLE OF x [INDEX BY PLS_INTEGER];``) are handled
        on their own."""
        from schema.type_converter import TypeInfo
        src = self._multiset_ops(src, warnings)

        # Local collection types: PL/pgSQL cannot declare types, so the
        # declaration goes and each variable becomes an array of the element.
        local: dict = {}

        def _local_type(m: re.Match) -> str:
            name, elem, index_by = m.group("name"), m.group("elem").strip(), m.group("idx")
            info = TypeInfo(name.upper(), "collection", elem=elem, index_by=(index_by or "").strip())
            if info.string_keyed:
                # INDEX BY VARCHAR2: a jsonb object keyed by the strings.
                local[name.upper()] = info
                return f"/* TYPE {name} (associative array): its variables are jsonb */"
            if re.search(r"%TYPE\b", elem, re.IGNORECASE):
                # table.column%TYPE: the column's type, from the source dictionary
                tc = re.match(r"(?i)^([\w$#]+)\.([\w$#]+)%TYPE$", elem)
                resolved = self.column_resolver(tc.group(1), tc.group(2)) \
                    if (tc and self.column_resolver) else None
                if resolved:       # else t.c%TYPE[] itself (PostgreSQL 17+)
                    info = TypeInfo(name.upper(), "collection", elem=resolved, index_by=(index_by or "").strip())
            local[name.upper()] = info
            return f"/* TYPE {name} (Oracle collection): its variables are arrays */"
        # Declarations start a line or follow the previous declaration's ";".
        src = re.sub(
            r"(?im)(?:^|(?<=;)|(?<=\bIS)|(?<=\bAS)|(?<=DECLARE))[ \t]*TYPE\s+(?P<name>[A-Za-z_][\w$#]*)\s+IS\s+(?:TABLE|VARRAY\s*\(\s*\d+\s*\)|"
            r"VARYING\s+ARRAY\s*\(\s*\d+\s*\))\s+OF\s+(?P<elem>[^;]+?)(?:\s+NOT\s+NULL)?"
            r"(?:\s+INDEX\s+BY\s+(?P<idx>[^;]+))?\s*;", _local_type, src)
        local_vars: dict = {}          # variable -> TypeInfo, recorded as declarations are rewritten
        for lname, info in local.items():
            pg_arr = "jsonb" if info.string_keyed else f"{self._elem_pg(info)}[]"

            def _decl(m: re.Match, info=info, pg_arr=pg_arr) -> str:
                local_vars[m.group("var").lower()] = info
                return f"{m.group('lead')}{pg_arr}{m.group('tail')}"
            src = re.sub(rf"(?im)(?P<lead>(?:^|(?<=;)|(?<=\*/))\s*(?P<var>[A-Za-z_][\w$#]*)\s+)"
                         rf"{re.escape(lname)}(?P<tail>\s*(?:;|:=|DEFAULT\b))", _decl, src)

        all_types = {**self.types, **local}
        if not all_types and not re.search(r"\bTABLE\s*\(\s*CAST\b", src, re.IGNORECASE):
            return src

        # Variables / parameters declared with a collection type.
        coll_vars: dict = {}
        for m in re.finditer(r"(?im)(?:^|[(,;]|\*/)\s*([A-Za-z_][\w$#]*)\s+(?:(?:IN\s+OUT|IN|OUT)\s+)?"
                             r"(?:NOCOPY\s+)?([A-Za-z_][\w$#.]*)(?:\[\])?\s*(?=;|,|\)|:=|DEFAULT\b)",
                             src):
            info = self._collection(m.group(2), local)
            if info is not None:
                coll_vars[m.group(1).lower()] = info
        coll_vars.update(local_vars)            # variables of local types (rewritten above)
        # obj.attr where obj is an object variable (SELF in a type method)
        # and attr a collection: self.vals.EXTEND, self.vals(i), .COUNT ...
        for m in re.finditer(r"(?im)(?:^|[(,;]|\*/)\s*([A-Za-z_][\w$#]*)\s+(?:(?:IN\s+OUT|IN|OUT)\s+)?"
                             r"(?:NOCOPY\s+)?([A-Za-z_][\w$#.]*)\s*(?=;|,|\)|:=|DEFAULT\b)", src):
            t = self.types.get(m.group(2).split(".")[-1].upper())
            if t is not None and t.kind == "object":
                for an, at in t.attrs:
                    info = self._collection(re.sub(r"\s.*$", "", at.strip()), local)
                    if info is not None:
                        coll_vars[f"{m.group(1).lower()}.{an.lower()}"] = info
        # DBMS_SQL.NUMBER_TABLE & co. are not created on the target: declare
        # their variables as arrays of the element type.
        for bname, elem in self._BUILTIN_COLLECTIONS.items():
            src = re.sub(rf"(?i)\b(?:DBMS_SQL|DBMS_UTILITY)\.{bname}\b", f"{self._map_type(elem)}[]", src)

        # Constructors: collection(...) → ARRAY[...]::t; object(...) → ROW(...)::t.
        for tname, info in self.types.items():
            if not re.search(rf"(?<![\w.$#]){re.escape(tname)}\s*\(", src, re.IGNORECASE):
                continue
            pg = info.pg_name
            if info.kind == "collection":
                src = self._replace_calls(src, tname, lambda a, pg=pg:
                                          f"'{{}}'::{pg}" if not a else f"ARRAY[{a}]::{pg}")
            else:
                src = self._replace_calls(src, tname, lambda a, pg=pg: f"ROW({a})::{pg}")

        # SELECT ... BULK COLLECT INTO v FROM ... ;  →  v := ARRAY(SELECT ... FROM ...);
        def _bulk(m: re.Match) -> str:
            sel, targets, rest = m.group("sel").strip(), m.group("into"), m.group("rest").rstrip()
            targets = [t.strip() for t in targets.split(",")]
            distinct = ""
            dm = re.match(r"(DISTINCT|UNIQUE)\s+", sel, re.IGNORECASE)
            if dm:
                distinct, sel = "DISTINCT ", sel[dm.end():]
            items = self._split_top_level(sel)
            if len(targets) == 1:
                star = re.fullmatch(r"(?:([A-Za-z_][\w$#]*)\s*\.\s*)?\*", items[0]) if len(items) == 1 else None
                frm = re.match(r"(?is)FROM\s+([A-Za-z_][\w$#.]*)(?:\s+(?:AS\s+)?(?!WHERE\b|JOIN\b|GROUP\b|ORDER\b"
                               r"|CONNECT\b|START\b|FOR\b|UNION\b|INNER\b|LEFT\b)([A-Za-z_][\w$#]*))?\s*"
                               r"(?!,|\b(?:JOIN|INNER|LEFT|RIGHT|FULL|CROSS)\b)", rest)
                if star and (star.group(1) or frm):
                    # SELECT * / t.* into a collection of rows: ARRAY() takes one
                    # column, so the row itself ("subquery must return only one
                    # column" otherwise, found running PKG_PROVISIONING)
                    expr = star.group(1) or frm.group(2) or frm.group(1).split(".")[-1]
                elif len(items) == 1:
                    expr = items[0]
                else:
                    info = coll_vars.get(targets[0].lower())
                    cast = f"::{self._elem_pg(info)}" if info else ""
                    expr = f"ROW({sel}){cast}"
                return f"{targets[0]} := ARRAY(SELECT {distinct}{expr} {rest});"
            if len(items) == len(targets):
                warnings.append("BULK COLLECT INTO several collections rewritten as one ARRAY(...) "
                                "query per collection — the query runs once per target")
                return " ".join(f"{t} := ARRAY(SELECT {distinct}{e} {rest});" for t, e in zip(targets, items))
            return m.group(0)
        # Comments are masked first: a commented-out "/* SELECT ... */" just
        # before the real statement was taken as its start.
        masked, comments = self._mask_comments(src)
        masked = re.sub(r"(?is)\bSELECT\s+(?P<sel>[^;]+?)\s+BULK\s+COLLECT\s+INTO\s+"
                        r"(?P<into>[\w$#]+(?:\s*,\s*[\w$#]+)*)\s+(?P<rest>FROM\b[^;]*);", _bulk, masked)
        src = self._unmask_comments(masked, comments)

        # FETCH c BULK COLLECT INTO a[, b] [LIMIT n];  →  a loop of single-row
        # FETCHes appending to each array, stopping after n rows. FOUND (and so
        # a later "EXIT WHEN c%NOTFOUND") ends as Oracle's %NOTFOUND does: false
        # only when the limit was reached.
        def _fetch_bulk(m: re.Match) -> str:
            cur, limit = m.group("cur"), m.group("limit")
            targets = [t.strip() for t in m.group("into").split(",")]
            if not all(t.lower() in coll_vars for t in targets):
                return m.group(0)
            for t in targets:
                bulk_decl[t.lower()] = self._elem_pg(coll_vars[t.lower()])
            recs = ", ".join(f"__bc_{t}" for t in targets)
            reset = " ".join(f"{t} := '{{}}';" for t in targets)
            add = " ".join(f"{t} := {t} || __bc_{t};" for t in targets)
            stop = f" EXIT WHEN cardinality({targets[0]}) >= ({limit});" if limit else ""
            return (f"{reset}\n  LOOP FETCH {cur} INTO {recs}; EXIT WHEN NOT FOUND; {add}{stop} END LOOP;")
        bulk_decl: dict = {}
        src = re.sub(r"(?is)\bFETCH\s+(?P<cur>[\w$#]+)\s+BULK\s+COLLECT\s+INTO\s+"
                     r"(?P<into>[\w$#]+(?:\s*,\s*[\w$#]+)*)(?:\s+LIMIT\s+(?P<limit>[^;]+?))?\s*;", _fetch_bulk, src)
        for t, elem in bulk_decl.items():
            # declared right after the array itself (on its own line or not)
            src = re.sub(rf"(?i)((?:^|;|\*/|\bIS\b|\bAS\b|\bDECLARE\b)\s*{re.escape(t)}\s+[A-Za-z_][^;\n]*;)",
                         rf"\1 __bc_{t} {elem};", src, count=1)

        src = self._table_collections(src, coll_vars)
        # TABLE(CAST(x AS t)) / TABLE(collection_var) → unnest(...)
        src = re.sub(r"(?i)\bTABLE\s*\(\s*CAST\s*\(\s*([\w$#.]+)\s+AS\s+[\w$#.]+\s*\)\s*\)", r"unnest(\1)", src)

        for v, info in coll_vars.items():
            if info.string_keyed:
                src = self._assoc_array(src, v, info)
                continue
            V = re.escape(v)
            src = re.sub(rf"(?i)\bTABLE\s*\(\s*({V})\s*\)", r"unnest(\1)", src)
            src = re.sub(rf"(?i)\b({V})\.COUNT\b(?!\s*\()", r"coalesce(cardinality(\1), 0)", src)
            src = re.sub(rf"(?i)\b({V})\.FIRST\b(?!\s*\()", r"array_lower(\1, 1)", src)
            src = re.sub(rf"(?i)\b({V})\.LAST\b(?!\s*\()", r"array_upper(\1, 1)", src)
            if info.index_by:
                # INDEX BY PLS_INTEGER: keys may be negative or sparse (PKG_ERRORS
                # keys messages by -20101 ...); a missing key reads as NULL
                src = re.sub(rf"(?i)\b({V})\.EXISTS\s*\(([^()]*)\)", r"((\1)[\2] IS NOT NULL)", src)
            src = re.sub(rf"(?i)\b({V})\.EXISTS\s*\(([^()]*)\)",
                         r"((\2) BETWEEN 1 AND coalesce(cardinality(\1), 0))", src)
            src = re.sub(rf"(?i)\b({V})\.NEXT\s*\(([^()]*)\)",
                         r"(CASE WHEN (\2) < cardinality(\1) THEN (\2) + 1 END)", src)
            src = re.sub(rf"(?i)\b({V})\.PRIOR\s*\(([^()]*)\)",
                         r"(CASE WHEN (\2) > 1 THEN (\2) - 1 END)", src)
            elem = self._elem_pg(info)
            src = re.sub(rf"(?i)\b({V})\.EXTEND\s*\(\s*([^()]+?)\s*\)\s*;",
                         rf"\1 := coalesce(\1, '{{}}') || array_fill(NULL::{elem}, ARRAY[\2]);", src)
            src = re.sub(rf"(?i)\b({V})\.EXTEND\s*;", rf"\1 := coalesce(\1, '{{}}') || NULL::{elem};", src)
            src = re.sub(rf"(?i)\b({V})\.DELETE\s*;", r"\1 := '{}';", src)
            src = re.sub(rf"(?i)\b({V})\.TRIM\s*;", r"\1 := \1[1:cardinality(\1) - 1];", src)
            # Element access v(i) → v[i]; v(i).f is read as (v[i]).f, assigned as v[i].f
            src = self._replace_elem(src, v)

        if state.get("setof_collection"):
            src = re.sub(r"(?i)\bRETURN\s+(?!NEXT\b|QUERY\b)([^;]+?)\s*;",
                         r"RETURN QUERY SELECT * FROM unnest(\1); RETURN;", src)
        return src

    _NOT_ALIAS = {"WHERE", "JOIN", "ON", "LEFT", "RIGHT", "INNER", "FULL", "CROSS", "GROUP", "ORDER", "UNION",
                  "CONNECT", "START", "HAVING", "WINDOW", "LIMIT", "FETCH", "FOR", "MINUS", "INTERSECT",
                  "EXCEPT", "USING", "NATURAL", "OUTER", "INTO", "SET", "VALUES", "RETURNING", "LOOP", "THEN"}

    def _pipelined_call(self, inner: str):
        """Return type (upper-case Oracle name) when ``inner`` is a call of a
        known PIPELINED function, else None."""
        cm = re.match(r"(?is)([A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\(.*\)$", inner)
        if not cm or not self.pipelined:
            return None
        name = cm.group(1).upper()
        ret = self.pipelined.get(name)
        return ret.split(".")[-1].upper() if ret else None

    @staticmethod
    def pipelined_functions(sources: dict) -> dict:
        """{NAME or PKG.NAME: return type} of every PIPELINED function in
        ``sources`` ({name: standalone source, or package spec})."""
        out = {}
        for owner, text in (sources or {}).items():
            for m in re.finditer(r"(?is)\bFUNCTION\s+([A-Za-z_][\w$#]*)\s*(?:\((?:[^()]|\([^()]*\))*\))?\s*"
                                 r"RETURN\s+([\w$#.]+)\s+PIPELINED\b", text or ""):
                key = m.group(1).upper()
                if owner and owner.upper() != key:
                    key = f"{owner.upper()}.{key}"
                out[key] = m.group(2).upper()
        return out

    def _scalar_elem(self, info) -> bool:
        """Is the collection's element a scalar (not an object/row type)?"""
        elem = (info.elem or "").strip()
        if re.search(r"(?i)%ROWTYPE", elem):
            return False
        base = re.match(r"[\w$#]+", elem)
        t = self.types.get(base.group(0).upper()) if base else None
        return not (t is not None and t.kind == "object")

    def _table_collections(self, src: str, coll_vars: dict) -> str:
        """``FROM TABLE(coll) [alias]`` → ``unnest(coll) AS alias(column_value)``
        for a collection of scalars — Oracle names the element COLUMN_VALUE,
        and code selects it by that name; a collection of objects unnests to
        the object's own columns. ``coll`` is a collection variable,
        ``ARRAY[...]::type`` (a converted constructor) or ``CAST(x AS type)``."""
        for m in reversed(list(re.finditer(r"(?i)\bTABLE\s*\(", src))):
            if self._in_string_or_comment(src, m.start()):
                continue
            if not re.search(r"(?i)(?:\bFROM|\bJOIN|,)\s*$", src[:m.start()]):
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            inner, info = src[m.end():close].strip(), None
            cm = re.match(r"(?is)CAST\s*\(\s*([\w$#.]+)\s+AS\s+([\w$#.]+)\s*\)$", inner)
            if cm:
                inner = cm.group(1)
                info = self.types.get(cm.group(2).upper()) or coll_vars.get(inner.lower())
            elif inner.lower() in coll_vars:
                info = coll_vars[inner.lower()]
            elif self._pipelined_call(inner) is not None:
                # TABLE(pipelined_fn(...)): the function already returns rows.
                ret = self._pipelined_call(inner)
                info = self.types.get(ret) or next(
                    (t for k, t in self.types.items() if k.endswith("__" + ret)), None)
                scalar = info is None or self._scalar_elem(info)
                rest = src[close + 1:]
                al = re.match(r"\s+(?:AS\s+)?([A-Za-z_][\w$#]*)\b(?!\s*\()", rest)
                if al and al.group(1).upper() not in self._NOT_ALIAS:
                    src = (src[:m.start()] + f"{inner} AS {al.group(1)}" + ("(column_value)" if scalar else "")
                           + rest[al.end():])
                else:
                    src = src[:m.start()] + inner + (" AS column_value" if scalar else "") + rest
                continue
            else:
                am = re.match(r"(?is)(?:ARRAY\s*\[.*\]|'\{\}')\s*::\s*([\w$#]+)$", inner)
                if not am:
                    continue
                info = self.types.get(am.group(1).upper())
            if info is not None and info.string_keyed:
                continue
            scalar = info is None or self._scalar_elem(info)
            rest = src[close + 1:]
            al = re.match(r"\s+(?:AS\s+)?([A-Za-z_][\w$#]*)\b(?!\s*\()", rest)
            if al and al.group(1).upper() not in self._NOT_ALIAS:
                rep = f"unnest({inner}) AS {al.group(1)}" + ("(column_value)" if scalar else "")
                src = src[:m.start()] + rep + rest[al.end():]
            else:
                src = src[:m.start()] + f"unnest({inner})" + (" AS column_value" if scalar else "") + rest
        return src

    def _assoc_array(self, src: str, v: str, info) -> str:
        """An associative array indexed by strings, held as a jsonb object.

        ``m(k) := x`` → ``m := jsonb_set(coalesce(m, '{}'), ARRAY[k::text], to_jsonb(x))``;
        ``m(k)`` → ``(m ->> k::text)::<element>``; FIRST/LAST/NEXT/PRIOR walk the
        keys in binary order (COLLATE "C") as Oracle's default NLS_SORT does;
        EXISTS, COUNT and DELETE map to jsonb operators."""
        V = re.escape(v)
        elem = self._elem_pg(info)
        keys = f"jsonb_object_keys(coalesce({v}, '{{}}'::jsonb)) __k"
        c = 'COLLATE "C"'
        subs = [
            (rf"(?i)\b{V}\.FIRST\b(?!\s*\()", lambda m: f"(SELECT min(__k {c}) FROM {keys})"),
            (rf"(?i)\b{V}\.LAST\b(?!\s*\()", lambda m: f"(SELECT max(__k {c}) FROM {keys})"),
            (rf"(?i)\b{V}\.NEXT\s*\(([^()]*)\)",
             lambda m: f"(SELECT min(__k {c}) FROM {keys} WHERE __k {c} > ({m.group(1)})::text)"),
            (rf"(?i)\b{V}\.PRIOR\s*\(([^()]*)\)",
             lambda m: f"(SELECT max(__k {c}) FROM {keys} WHERE __k {c} < ({m.group(1)})::text)"),
            (rf"(?i)\b{V}\.EXISTS\s*\(([^()]*)\)", lambda m: f"coalesce({v} ? ({m.group(1)})::text, false)"),
            (rf"(?i)\b{V}\.COUNT\b(?!\s*\()", lambda m: f"(SELECT count(*) FROM {keys})"),
            (rf"(?i)\b{V}\.DELETE\s*\(([^()]*)\)\s*;",
             lambda m: f"{v} := coalesce({v}, '{{}}'::jsonb) - ({m.group(1)})::text;"),
            (rf"(?i)\b{V}\.DELETE\s*;", lambda m: f"{v} := '{{}}'::jsonb;"),
        ]
        for pat, repl in subs:
            src = re.sub(pat, repl, src)
        # element access: assignment first, then reads
        out, pos = [], 0
        for m in re.finditer(rf"(?<![\w.$#]){V}\s*\(", src, re.IGNORECASE):
            if m.start() < pos or self._in_string_or_comment(src, m.start()):
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            key = src[m.end():close].strip()
            asg = re.match(r"\s*:=\s*([^;]+);", src[close + 1:])
            out.append(src[pos:m.start()])
            if asg:
                out.append(f"{v} := jsonb_set(coalesce({v}, '{{}}'::jsonb), ARRAY[({key})::text], "
                           f"to_jsonb({asg.group(1).strip()}));")
                pos = close + 1 + asg.end()
            else:
                out.append(f"({v} ->> ({key})::text)::{elem}")
                pos = close + 1
        out.append(src[pos:])
        return "".join(out)

    @staticmethod
    def _mask_comments(src: str) -> tuple:
        """Replace every comment (outside string literals) with a placeholder
        that contains no SQL keyword or ';'. Returns (masked, comments)."""
        out, comments, i, n = [], [], 0, len(src)
        while i < n:
            c = src[i]
            if c == "'":
                j = i + 1
                while j < n and not (src[j] == "'" and not src.startswith("''", j)):
                    j += 2 if src.startswith("''", j) else 1
                out.append(src[i:j + 1])
                i = j + 1
                continue
            end = None
            if src.startswith("--", i):
                end = src.find("\n", i)
                end = n if end == -1 else end
            elif src.startswith("/*", i):
                end = src.find("*/", i + 2)
                end = n if end == -1 else end + 2
            if end is not None:
                comments.append(src[i:end])
                out.append(f"__dbm_cmt_{len(comments) - 1}__")
                i = end
                continue
            out.append(c)
            i += 1
        return "".join(out), comments

    @staticmethod
    def _unmask_comments(src: str, comments: list) -> str:
        return re.sub(r"__dbm_cmt_(\d+)__", lambda m: comments[int(m.group(1))], src)

    def _replace_elem(self, src: str, var: str) -> str:
        """``var(expr)`` → ``var[expr]`` (balanced); a following ``.field``
        becomes ``(var[expr]).field`` when read and ``var[expr].field`` when
        assigned to."""
        out, pos = [], 0
        for m in re.finditer(rf"(?<![\w.$#]){re.escape(var)}\s*\(", src, re.IGNORECASE):
            if m.start() < pos or self._in_string_or_comment(src, m.start()):
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            idx = src[m.end():close].strip()
            name = src[m.start():m.end() - 1].rstrip()
            field = re.match(r"\.([A-Za-z_][\w$#]*)", src[close + 1:])
            out.append(src[pos:m.start()])
            if field:
                assigned = re.match(r"\s*:=", src[close + 1 + field.end():])
                out.append(f"{name}[{idx}].{field.group(1)}" if assigned
                           else f"({name}[{idx}]).{field.group(1)}")
                pos = close + 1 + field.end()
            else:
                out.append(f"{name}[{idx}]")
                pos = close + 1
        out.append(src[pos:])
        return "".join(out)

    _SQL_WORD = re.compile(r"(?i)\b(SELECT|INSERT|UPDATE|DELETE|MERGE|WHERE|VALUES|SET|BEGIN|CALL|RETURNING|AND|OR)\b")

    def _dynamic_sql_binds(self, src: str, warnings: list[str]) -> str:
        """Dynamic SQL run with ``EXECUTE ... USING``.

        * ``EXECUTE s USING a RETURNING INTO v`` → ``EXECUTE s INTO v USING a``;
        * Oracle binds dynamic SQL by position: the n-th placeholder (``:1``,
          ``:name``) of the final text takes the n-th USING argument. A
          statement given as one literal is renumbered here (``$1, $2 ...``,
          ``RETURNING c INTO :n`` loses its ``INTO :n``); text assembled at run
          time (variables, CASE branches) goes through the compatibility
          pack's ``ora_sql_pos()``, which does the same to the final text.
        * ``OPEN c FOR <text> USING ...`` → ``OPEN c FOR EXECUTE ...``."""
        src = re.sub(r"(?is)\bEXECUTE\s+(?P<sql>[^;]+?)\s+USING\s+(?P<args>[^;]+?)\s+RETURN(?:ING)?\s+INTO\s+"
                     r"(?P<into>[^;]+?)\s*;",
                     lambda m: f"EXECUTE {m.group('sql')} INTO {m.group('into')} USING {m.group('args')};", src)
        # USING IN x, IN y: the IN mode is the only one PostgreSQL has.
        src = re.sub(r"(?i)\bUSING\s+[^;]*",
                     lambda m: re.sub(r"(?i)(\bUSING\s+|,\s*)IN\s+(?!OUT\b)", r"\1", m.group(0)), src)
        lit = r"'(?:[^']|'')*'"
        sql = rf"(?P<sql>(?:{lit}|(?!\bINTO\b|\bUSING\b)[^;'])+?)"
        # OPEN c FOR <dynamic text> USING ... (not a query written in place)
        src = re.sub(rf"(?is)(\bOPEN\s+[\w$#]+\s+FOR\s+)(?!EXECUTE\b|SELECT\b|WITH\b|\()(?={sql}\s+USING\b)",
                     r"\1EXECUTE ", src)

        def _renumber(body: str) -> str:
            body = re.sub(r"(?i)(\bRETURNING\b.*?)\s+INTO\s+:(?:\d+|[A-Za-z_][\w$#]*)(?:\s*,\s*:[\w$#]+)*",
                          r"\1", body)
            n = [0]

            def _ph(_m: re.Match) -> str:
                n[0] += 1
                return f"${n[0]}"
            masked = self._blank_literals(body)
            out, pos = [], 0
            for m in re.finditer(r"(?<![\w:]):(?:\d+|[A-Za-z_][\w$#]*)", masked):
                out += [body[pos:m.start()], _ph(m)]
                pos = m.end()
            return "".join(out) + body[pos:]

        def _exec(m: re.Match) -> str:
            text = m.group("sql").strip()
            if re.match(r"(?is)ora_sql_(?:pos|binds)\s*\(", text):
                return m.group(0)
            if re.fullmatch(lit, text):                    # one literal: renumber it now
                body = text[1:-1].replace("''", "'")
                return f"{m.group('head')}'{_renumber(body).replace(chr(39), chr(39) * 2)}'{m.group('tail')}"
            warnings.append("Dynamic SQL built at run time: its placeholders are renumbered $1, $2 ... "
                            "when it runs (ora_sql_pos), as Oracle binds them by position")
            return f"{m.group('head')}ora_sql_pos({text}){m.group('tail')}"
        return re.sub(rf"(?is)(?P<head>\bEXECUTE\s+){sql}(?P<tail>\s+(?:INTO\s+[^;]+?\s+)?USING\b[^;]*;)",
                      _exec, src)

    @staticmethod
    def _merge_clauses(src: str) -> str:
        """Oracle MERGE clause forms → PostgreSQL MERGE (15+) conditions:

        * ``WHEN MATCHED THEN UPDATE SET ... WHERE c1 DELETE WHERE c2`` →
          ``WHEN MATCHED AND c1 AND c2' THEN DELETE WHEN MATCHED AND c1 THEN
          UPDATE SET ...`` — Oracle tests DELETE WHERE on the row as updated,
          so a target column the UPDATE sets is replaced (in c2') by the
          value it is set to;
        * ``WHEN NOT MATCHED THEN INSERT ... VALUES (...) WHERE c`` →
          ``WHEN NOT MATCHED AND c THEN INSERT ...``."""
        def _stmt(sm: re.Match) -> str:
            alias = (sm.group("alias") or sm.group("table").split(".")[-1]).strip('"')

            def _matched(m: re.Match) -> str:
                sets, upd_where, del_where = m.group("sets"), m.group("uw"), m.group("dw")
                out = "WHEN MATCHED"
                cond_u = f" AND ({upd_where.strip()})" if upd_where else ""
                if del_where:
                    d = del_where.strip()
                    for item in PLSQLTranspiler._split_top_level(sets):
                        im = re.match(r"(?s)\s*(?:[A-Za-z_][\w$#]*\.)?([A-Za-z_][\w$#]*)\s*=\s*(.+)$", item)
                        if im:      # the target's column as updated: its new value
                            d = re.sub(rf"(?i)(?<![\w$#.])(?:{re.escape(alias)}\.)?{re.escape(im.group(1))}\b"
                                       rf"(?!\s*\()", f"({im.group(2).strip()})", d)
                    out = f"WHEN MATCHED{cond_u} AND ({d}) THEN DELETE\n    WHEN MATCHED"
                return f"{out}{cond_u} THEN UPDATE SET {sets.strip()}" + (m.group("tail") or "")
            return re.sub(r"(?is)\bWHEN\s+MATCHED\s+THEN\s+UPDATE\s+SET\s+(?P<sets>.+?)"
                          r"(?:\s+WHERE\s+(?P<uw>.+?))?(?:\s+DELETE\s+WHERE\s+(?P<dw>.+?))?"
                          r"(?P<tail>\s+WHEN\s+NOT\s+MATCHED\b|\s*;)", _matched, sm.group(0))
        src = re.sub(r"(?is)\bMERGE\s+INTO\s+(?P<table>[\w$#.\"]+)(?:\s+(?:AS\s+)?(?P<alias>(?!USING\b)"
                     r"[A-Za-z_][\w$#]*))?\b[^;]*;", _stmt, src)
        src = re.sub(r"(?is)\bWHEN\s+NOT\s+MATCHED\s+THEN\s+INSERT\s*(?P<cols>\([^()]*\))?\s*VALUES\s*"
                     r"(?P<vals>\((?:[^()]|\([^()]*\))*\))\s+WHERE\s+(?P<c>[^;]+?)\s*;",
                     lambda m: f"WHEN NOT MATCHED AND ({m.group('c')}) THEN INSERT {m.group('cols') or ''} "
                               f"VALUES {m.group('vals')};", src)
        return src

    @staticmethod
    def _merge_set_alias(src: str) -> str:
        """``MERGE INTO t x ... UPDATE SET x.col = ...`` → ``SET col = ...``:
        PostgreSQL's MERGE (15+) rejects a qualified target column."""
        def _stmt(m: re.Match) -> str:
            stmt, alias = m.group(0), m.group("alias")

            def _set(sm: re.Match) -> str:
                return re.sub(rf"(?i)(\bSET\s+|,)(\s*){re.escape(alias)}\.([A-Za-z_][\w$#]*)(\s*=)",
                              r"\1\2\3\4", sm.group(0))
            return re.sub(r"(?is)\bUPDATE\s+SET\b.*?(?=\bWHEN\b|\bDELETE\b|;|$)", _set, stmt)
        return re.sub(r"(?is)\bMERGE\s+INTO\s+[\w$#.\"]+\s+(?:AS\s+)?(?P<alias>(?!USING\b)[A-Za-z_][\w$#]*)\b[^;]*;",
                      _stmt, src)

    def _empty_string_args_to_null(self, src: str) -> str:
        """``COALESCE(x, '')`` → ``COALESCE(x, NULL)``: in Oracle '' IS NULL,
        so NVL(date_col, '') is just date_col — in PostgreSQL '' would be cast
        to the column's type and fail ("invalid input syntax for type
        timestamp")."""
        out, pos = [], 0
        # Runs before NVL is renamed, so both spellings are matched.
        for m in re.finditer(r"\b(COALESCE|NVL)\s*\(", src, re.IGNORECASE):
            if m.start() < pos or self._in_string_or_comment(src, m.start()):
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            args = self._split_top_level(src[m.end():close])
            a0 = args[0].strip().lower() if args else ""
            if "''" not in args or a0.endswith("::text") or re.match(r"(?:oracle_compat\.)?ora_str(?:_i)?\s*\(", a0):
                continue     # coalesce(ora_str_i(x), ''): a text '' is right (schema/null_concat.py)
            args = ["NULL" if a == "''" else a for a in args]
            out.append(src[pos:m.start()] + f"{m.group(1)}(" + ", ".join(args) + ")")
            pos = close + 1
        out.append(src[pos:])
        return "".join(out)

    def _convert_listagg(self, src: str, warnings: list[str]) -> str:
        """``LISTAGG(x, sep) WITHIN GROUP (ORDER BY y)`` →
        ``string_agg((x)::text, sep ORDER BY y)``. The analytic form
        (``... OVER (PARTITION BY ...)``) cannot carry an ORDER BY inside the
        aggregate in PostgreSQL; it is converted without it and flagged."""
        out, pos = [], 0
        for m in re.finditer(r"\bLISTAGG\s*\(", src, re.IGNORECASE):
            if m.start() < pos or self._in_string_or_comment(src, m.start()):
                continue
            close = self._match_paren(src, m.end() - 1)
            if close == -1:
                continue
            args = self._split_top_level(src[m.end():close])
            if not args:
                continue
            expr = args[0]
            sep = args[1] if len(args) > 1 else "''"
            end, order = close + 1, ""
            wg = re.match(r"\s*WITHIN\s+GROUP\s*\(", src[end:], re.IGNORECASE)
            if wg:
                wclose = self._match_paren(src, end + wg.end() - 1)
                if wclose == -1:
                    continue
                order = src[end + wg.end():wclose].strip()
                end = wclose + 1
            analytic = re.match(r"\s*OVER\s*\(", src[end:], re.IGNORECASE)
            if analytic and order:
                warnings.append("LISTAGG ... OVER (...) converted without its WITHIN GROUP ordering — "
                                "PostgreSQL window aggregates cannot take ORDER BY inside the call")
                order = ""
            inner = f"({expr})::text, {sep}" + (f" {order}" if order else "")
            out.append(src[pos:m.start()] + f"string_agg({inner})")
            pos = end
        out.append(src[pos:])
        return "".join(out)

    # ── Routine calls ─────────────────────────────────────────────────────────

    #: Words that start a PL/pgSQL statement followed by "(" and are not a call.
    _NOT_A_CALL = frozenset("""
        if elsif while for foreach return raise perform execute insert update
        delete select with values open fetch close call exit continue case when
        and or not in exists loop begin end declare null commit rollback
        savepoint get assert move merge lock truncate
    """.split())

    def _transform_calls(self, src: str, warnings: list[str]) -> str:
        """Bare procedure call ``proc(a, b);`` → ``PERFORM proc(a, b);``.
        Procedures convert to functions returning void, and PL/pgSQL rejects a
        function call as a statement ("syntax error at or near proc").
        ``TABLE(fn(args))`` in a FROM → ``fn(args)``: a set-returning function
        is already a table source in PostgreSQL."""
        src = re.sub(r"(?i)(\b(?:FROM|JOIN|IN)\s*\(?\s*|,\s*)TABLE\s*\(\s*([\w.$]+\s*\([^()]*\))\s*\)",
                     r"\1\2", src)
        # TABLE(fn) — Oracle calls a function without arguments with no "()".
        # (Collection variables were turned into unnest(...) by the
        # collections pass already.)
        src = re.sub(r"(?i)(\b(?:FROM|JOIN)\s+|,\s*)TABLE\s*\(\s*([A-Za-z_][\w$#.]*)\s*\)",
                     r"\1\2()", src)
        body = re.search(r"AS\s+\$\$", src, re.IGNORECASE)
        if not body:
            return src
        # A procedure that commits, called with no argument list: "p;"
        for proc in self.txn_procs:
            src = re.sub(rf"(?i)((?:;|\bBEGIN\b|\bTHEN\b|\bELSE\b|\bLOOP\b)\s*){re.escape(proc)}\s*;",
                         rf"\g<1>CALL {proc.lower()}();", src)
        out, i = [], body.end()
        out.append(src[:i])
        pat = re.compile(r"(?i)(?P<lead>(?:;|\bBEGIN\b|\bTHEN\b|\bELSE\b|\bLOOP\b)\s*)"
                         r"(?P<name>[A-Za-z_][\w$#]*(?:\.[A-Za-z_][\w$#]*)?)\s*\(")
        # Comments may sit between the previous statement and the call
        # ("x := 1; -- note\nproc(x);" used to stay a bare, invalid call): the
        # search runs on a copy with comments blanked to spaces (same length,
        # so positions match) — a comment-aware regex backtracked badly.
        scan = self._blank_comments(src)
        while True:
            m = pat.search(scan, i)
            if not m:
                out.append(src[i:])
                break
            name = m.group("name")
            close = self._match_paren(src, m.end() - 1)
            tail = re.match(r"\s*;", src[close + 1:]) if close != -1 else None
            if (name.split(".")[0].lower() in self._NOT_A_CALL or not tail
                    or self._in_string_or_comment(src, m.start("name"))):
                out.append(src[i:m.end()])
                i = m.end()
                continue
            verb = "CALL " if name.split(".")[-1].upper() in self.txn_procs else "PERFORM "
            out.append(src[i:m.start("name")] + verb)
            i = m.start("name")
        return "".join(out)

    @staticmethod
    def _blank_comments(src: str) -> str:
        """``src`` with every comment (outside string literals) replaced by
        spaces, newlines kept: same length, same positions."""
        out, i, n = list(src), 0, len(src)
        while i < n:
            if src[i] == "'":
                j = i + 1
                while j < n and not (src[j] == "'" and not src.startswith("''", j)):
                    j += 2 if src.startswith("''", j) else 1
                i = j + 1
                continue
            end = None
            if src.startswith("--", i):
                end = src.find("\n", i)
                end = n if end == -1 else end
            elif src.startswith("/*", i):
                end = src.find("*/", i + 2)
                end = n if end == -1 else end + 2
            if end is None:
                i += 1
                continue
            for k in range(i, end):
                if out[k] != "\n":
                    out[k] = " "
            i = end
        return "".join(out)

    @staticmethod
    def _in_string_or_comment(src: str, pos: int) -> bool:
        """True when ``pos`` sits inside a '...' literal or a comment."""
        line_start = src.rfind("\n", 0, pos) + 1
        if "--" in src[line_start:pos]:
            return True
        if src.rfind("/*", 0, pos) > src.rfind("*/", 0, pos):
            return True
        return src.count("'", 0, pos) % 2 == 1

    # ── Footer / END block ────────────────────────────────────────────────────

    @staticmethod
    def _strip_trailing_comments(src: str) -> str:
        """Drop comments after the routine's final END. Oracle keeps whatever
        follows END in the source (test calls in a /* ... */ block are
        common); the footer then appended ';' after the comment — "*/;" was a
        syntax error in 21 SCOTT routines."""
        src = src.rstrip()
        while True:
            if src.endswith("*/"):
                start = src.rfind("/*")
                if start == -1:
                    return src
                src = src[:start].rstrip()
                continue
            last_nl = src.rfind("\n")
            if src[last_nl + 1:].lstrip().startswith("--"):
                src = src[:last_nl].rstrip() if last_nl != -1 else ""
                continue
            return src

    def _transform_footer(
        self, src: str, obj_type: str, obj_name: str,
        warnings: list[str], state: dict,
    ) -> str:
        # END <routine_name>; → END;   (PL/pgSQL does not name the END)
        if obj_name:
            src = re.sub(
                rf"\bEND\s+{re.escape(obj_name)}\s*;",
                "END;",
                src, flags=re.IGNORECASE,
            )

        # Close the body only when the header actually opened one. Emitting a
        # closing $$ against no opener is worse than leaving the object alone:
        # it turns a convertible object into an unparseable one.
        if state.get("opened_dollar") and src.count("$$") % 2 == 1:
            src = self._strip_trailing_comments(src)
            if not src.endswith(";"):
                src += ";"
            src += "\n$$;"

        # Packages: convert PACKAGE BODY to individual CREATE FUNCTION statements
        if obj_type == "package":
            warnings.append(
                "Package body detected — each procedure/function must become a "
                "separate CREATE FUNCTION in PostgreSQL. Manual review required."
            )

        return src

    # ── Type helper ───────────────────────────────────────────────────────────

    #: Oracle scalar type → PostgreSQL equivalent.
    TYPE_MAP = {
        "NUMBER": "NUMERIC",
        "VARCHAR2": "VARCHAR",
        "NVARCHAR2": "VARCHAR",
        "VARCHAR": "VARCHAR",
        "CHAR": "CHAR",
        "NCHAR": "CHAR",
        "CLOB": "TEXT",
        "NCLOB": "TEXT",
        "LONG": "TEXT",
        "BLOB": "BYTEA",
        "RAW": "BYTEA",
        "LONG RAW": "BYTEA",
        "DATE": "TIMESTAMP",          # Oracle DATE carries a time component
        "TIMESTAMP": "TIMESTAMP",
        "XMLTYPE": "XML",
        "ROWID": "TID", "UROWID": "TID",
        "BOOLEAN": "BOOLEAN",
        "INTEGER": "INTEGER",
        "INT": "INTEGER",
        "SMALLINT": "SMALLINT",
        "PLS_INTEGER": "INTEGER",
        "BINARY_INTEGER": "INTEGER",
        "SIMPLE_INTEGER": "INTEGER",
        "FLOAT": "DOUBLE PRECISION",
        "BINARY_FLOAT": "REAL",
        "BINARY_DOUBLE": "DOUBLE PRECISION",
        "DECIMAL": "NUMERIC",
        "NUMERIC": "NUMERIC",
        # Oracle's built-in collection types, which turn up as the RETURN type
        # of a PIPELINED function. "SETOF sys.odcivarchar2list" is not a
        # PostgreSQL type at all, so the element type is what has to be emitted.
        "ODCIVARCHAR2LIST": "TEXT",
        "ODCINUMBERLIST": "NUMERIC",
        "ODCIDATELIST": "TIMESTAMP",
    }

    #: Types whose precision/length is meaningful and must be carried across.
    _SIZED = {"VARCHAR", "CHAR", "NUMERIC"}

    @classmethod
    def _map_type(cls, oracle_type: str) -> str:
        """Map a type reference, preserving any precision/length modifier."""
        if not oracle_type or not oracle_type.strip():
            return "void"
        text = oracle_type.strip().rstrip(";").strip()

        # Anything with an attribute (%TYPE, %ROWTYPE) or a qualified name is
        # left alone — rewriting it would lose the reference it depends on.
        if "%" in text:
            return text

        # ...except Oracle's own SYS-qualified built-ins, where the schema
        # qualifier is noise and the name does have a PostgreSQL counterpart.
        if text.upper().startswith("SYS."):
            text = text[4:]

        m = re.match(r"^(?P<base>[A-Za-z_][\w ]*?)\s*"
                     r"(?P<size>\(\s*\d+(?:\s*,\s*\d+)?\s*\))?$", text)
        if not m:
            return text

        base = re.sub(r"\s+", " ", m.group("base").strip()).upper()
        pg = cls.TYPE_MAP.get(base)
        if pg is None:
            return text

        size = (m.group("size") or "").replace(" ", "")
        if size and pg in cls._SIZED:
            return f"{pg}{size}"
        return pg


# ── Batch transpiler ──────────────────────────────────────────────────────────

class BatchTranspiler:
    """Transpile a file containing multiple PL/SQL objects."""

    OBJECT_SPLIT = re.compile(
        r"(?=CREATE\s+(?:OR\s+REPLACE\s+)?(?:PROCEDURE|FUNCTION|PACKAGE|TRIGGER)\s+)",
        re.IGNORECASE,
    )

    def __init__(self):
        self._t = PLSQLTranspiler()

    def transpile_file(self, source: str) -> list[TranspileResult]:
        objects = [s.strip() for s in self.OBJECT_SPLIT.split(source) if s.strip()]
        if not objects:
            objects = [source]
        results = []
        for obj in objects:
            result = self._t.transpile(obj)
            results.append(result)
            if result.warnings:
                for w in result.warnings:
                    logger.warning(f"[{result.object_name or 'block'}] {w}")
        return results

    def transpile_file_to_string(self, source: str) -> str:
        results = self.transpile_file(source)
        parts = []
        for r in results:
            parts.append(f"-- === {r.object_type.upper()} {r.object_name} ===")
            parts.append(r.converted)
            for w in r.warnings:
                parts.append(f"-- WARNING: {w}")
            parts.append("")
        return "\n".join(parts)


#: Words that start an expression a ::numeric cast must not be glued onto.
_DIV_STOP = {"CASE", "SELECT", "WITH", "NOT", "EXISTS", "ANY", "ALL", "SOME",
             "PRIOR", "INTERVAL", "DATE", "TIMESTAMP", "DISTINCT", "ARRAY"}


#: SYS_CONTEXT('USERENV', attr) → PostgreSQL. The application-info entries
#: read what DBMS_APPLICATION_INFO / DBMS_SESSION set (schema/dbms_map.py).
USERENV_SQL = {
    "SESSION_USER": "session_user::text",
    "CURRENT_USER": "current_user::text",
    "CURRENT_SCHEMA": "current_schema()::text",
    "SESSION_SCHEMA": "current_schema()::text",
    "PROXY_USER": "NULL::text",
    "AUTHENTICATED_IDENTITY": "session_user::text",
    "DB_NAME": "current_database()::text",
    "INSTANCE_NAME": "current_database()::text",
    "SERVICE_NAME": "current_database()::text",
    "CON_NAME": "current_database()::text",
    "IP_ADDRESS": "host(inet_client_addr())",
    "SERVER_HOST": "host(inet_server_addr())",
    "SESSIONID": "pg_backend_pid()::text",
    "SID": "pg_backend_pid()::text",
    "CLIENT_IDENTIFIER": "current_setting('dbmigrate.client_identifier', true)",
    "CLIENT_INFO": "current_setting('dbmigrate.client_info', true)",
    "MODULE": "current_setting('application_name')",
    "ACTION": "current_setting('dbmigrate.action', true)",
    "LANG": "current_setting('lc_messages')",
    "LANGUAGE": "current_setting('lc_messages')",
    "NLS_DATE_FORMAT": "current_setting('DateStyle')",
    "ISDBA": "(SELECT CASE WHEN rolsuper THEN 'TRUE' ELSE 'FALSE' END FROM pg_roles WHERE rolname = current_user)",
    "CLOUD_SERVICE": "NULL::text",
}


def sys_context_sql(namespace: str, attribute: str) -> str:
    """SYS_CONTEXT(namespace, attribute) as a PostgreSQL text expression.

    USERENV attributes map to the matching session function. An application
    context (set by DBMS_SESSION.SET_CONTEXT, converted to
    set_config('ns.attr', v, false)) is read with current_setting('ns.attr',
    true); NULLIF makes a cleared value ('') NULL, as it is in Oracle."""
    ns = namespace.strip()
    attr = attribute.strip()
    lit = re.fullmatch(r"'([^']*)'", ns), re.fullmatch(r"'([^']*)'", attr)
    if lit[0] and lit[1]:
        n, a = lit[0].group(1).upper(), lit[1].group(1).upper()
        if n == "USERENV":
            return USERENV_SQL.get(a, f"NULL::text /* USERENV {a}: no PostgreSQL equivalent */")
        return f"NULLIF(current_setting('{n.lower()}.{a.lower()}', true), '')"
    return f"NULLIF(current_setting(lower({ns}) || '.' || lower({attr}), true), '')"


_PIPE_NUMBER = re.compile(r"(?i)^(NUMBER|NUMERIC|INTEGER|INT|PLS_INTEGER|BINARY_INTEGER|SIMPLE_INTEGER|"
                          r"NATURAL|POSITIVE|FLOAT|DOUBLE|REAL|SMALLINT|BIGINT|DECIMAL|DEC|BINARY_DOUBLE|"
                          r"BINARY_FLOAT)\b")
_PIPE_TIME = re.compile(r"(?i)^(DATE|TIMESTAMP)\b")
_PIPE_BYTES = re.compile(r"(?i)^(RAW|LONG\s+RAW|BYTEA|BLOB)\b")


def _mask_literals(src: str):
    """Replace string literals and comments with \x00n\x00 placeholders, so
    package rewrites never change text inside quotes (a log message that
    mentions DBMS_AQ.NO_WAIT, dynamic SQL). Returns (masked, parts)."""
    out, parts, i, n = [], [], 0, len(src)
    while i < n:
        if src[i] == "'":
            j = i + 1
            while j < n:
                if src[j] == "'" and src[j + 1:j + 2] == "'":
                    j += 2
                elif src[j] == "'":
                    break
                else:
                    j += 1
            end = j + 1
        elif src.startswith("--", i):
            j = src.find("\n", i)
            end = n if j == -1 else j
        elif src.startswith("/*", i):
            j = src.find("*/", i + 2)
            end = n if j == -1 else j + 2
        else:
            out.append(src[i])
            i += 1
            continue
        out.append(f"\x00{len(parts)}\x00")
        parts.append(src[i:end])
        i = end
    return "".join(out), parts


def _unmask_literals(src: str, parts: list) -> str:
    return re.sub(r"\x00(\d+)\x00", lambda m: parts[int(m.group(1))], src)


def convert_dbms_pipe(src: str) -> str:
    if not re.search(r"(?i)\bDBMS_PIPE\s*\.", src):
        return src
    masked, parts = _mask_literals(src)
    return _unmask_literals(_convert_dbms_pipe(masked), parts)


def _convert_dbms_pipe(src: str) -> str:
    """DBMS_PIPE calls in the form orafce and the compatibility pack share.

    The package keeps its name (dbms_pipe.pack_message, send_message,
    receive_message, purge, ... exist with Oracle's signatures). What
    differs: UNPACK_MESSAGE(v) is an OUT-parameter procedure in Oracle and a
    typed function in PostgreSQL, chosen from v's declared type; members
    called without parentheses get them."""
    if not re.search(r"(?i)\bDBMS_PIPE\s*\.", src):
        return src

    def var_type(name: str) -> str:
        m = re.search(rf"(?i)(?:^|[;\s(,])" + re.escape(name) + r"\s+(?:CONSTANT\s+)?([A-Za-z_][\w ]*)", src)
        decl = (m.group(1) if m else "").strip()
        if _PIPE_NUMBER.match(decl):
            return "number"
        if _PIPE_TIME.match(decl):
            return "timestamp"
        if _PIPE_BYTES.match(decl):
            return "bytea"
        return "text"

    src = re.sub(
        r"(?i)(?:\bPERFORM\s+)?\bDBMS_PIPE\s*\.\s*UNPACK_MESSAGE\s*\(\s*([A-Za-z_][\w$#.]*)\s*\)\s*;",
        lambda m: f"{m.group(1)} := dbms_pipe.unpack_message_{var_type(m.group(1))}();", src)
    src = re.sub(r"(?i)(?:\bPERFORM\s+)?\bDBMS_PIPE\s*\.\s*RESET_BUFFER\s*(?:\(\s*\))?\s*;",
                 "PERFORM dbms_pipe.reset_buffer();", src)
    src = re.sub(r"(?i)\bDBMS_PIPE\s*\.\s*(NEXT_ITEM_TYPE|UNIQUE_SESSION_NAME)\b(?!\s*\()",
                 lambda m: f"dbms_pipe.{m.group(1).lower()}()", src)
    src = re.sub(r"(?i)\bDBMS_PIPE\s*\.\s*(\w+)", lambda m: f"dbms_pipe.{m.group(1).lower()}", src)
    # Timeouts and sizes are NUMBER in Oracle; PostgreSQL (orafce and the
    # compatibility pack) takes integer and will not narrow numeric itself.
    from schema.dbms_map import _match_paren, _split_args
    for fn in ("send_message", "receive_message", "create_pipe"):
        for m in reversed(list(re.finditer(rf"\bdbms_pipe\.{fn}\s*\(", src))):
            close = _match_paren(src, m.end() - 1)
            if close == -1:
                continue
            args = _split_args(src[m.end():close])
            limit = 2 if fn == "create_pipe" else 3
            fixed = [a.strip() if i == 0 or i >= limit or "=>" in a or re.fullmatch(r"\s*\d+\s*", a)
                     else f"({a.strip()})::integer" for i, a in enumerate(args)]
            src = src[:m.end()] + ", ".join(fixed) + src[close:]
    return src


#: DBMS_AQ / DBMS_AQADM constants (Oracle's values; the compatibility pack
#: reads the same numbers).
AQ_CONSTANTS = {
    "BROWSE": 1, "LOCKED": 2, "REMOVE": 3, "REMOVE_NODATA": 4,
    "FIRST_MESSAGE": 1, "NEXT_TRANSACTION": 2, "NEXT_MESSAGE": 3,
    "FIRST_MESSAGE_MULTI_GROUP": 4, "NEXT_MESSAGE_MULTI_GROUP": 5,
    "IMMEDIATE": 1, "ON_COMMIT": 2, "FOREVER": -1, "NO_WAIT": 0, "NO_DELAY": 0, "NEVER": -1,
    "READY": 0, "WAITING": 1, "PROCESSED": 2, "EXPIRED": 3,
    "PERSISTENT": 1, "BUFFERED": 2, "PERSISTENT_OR_BUFFERED": 3,
    "NORMAL_QUEUE": 0, "EXCEPTION_QUEUE": 1, "NON_PERSISTENT_QUEUE": 2,
}
_AQ_SCALAR = re.compile(r"(?i)^(VARCHAR2?|NVARCHAR2|CHAR|NCHAR|TEXT|CLOB|NCLOB|RAW|BLOB|BYTEA|NUMBER|NUMERIC|"
                        r"INTEGER|INT|DATE|TIMESTAMP|LONG)\b")


def _declared_type(src: str, name: str) -> str:
    m = re.search(rf"(?i)(?:^|[;\s(,]){re.escape(name)}\s+(?:CONSTANT\s+)?([A-Za-z_][\w$#.% ]*)", src)
    return (m.group(1) if m else "").strip()


def convert_dbms_aq_alert(src: str, warnings: list) -> str:
    if not re.search(r"(?i)\b(?:DBMS_AQ|DBMS_AQADM|DBMS_ALERT)\s*\.|\bAQ\$_", src):
        return src
    masked, parts = _mask_literals(src)
    return _unmask_literals(_convert_dbms_aq_alert(masked, warnings), parts)


def _convert_dbms_aq_alert(src: str, warnings: list) -> str:
    """DBMS_AQ / DBMS_AQADM / DBMS_ALERT calls in the form the compatibility
    pack (or orafce, for DBMS_ALERT) provides.

    The procedures with OUT parameters become assignments:
      DBMS_AQ.ENQUEUE(q, eo, mp, payload, msgid) -> msgid := dbms_aq.enqueue(q, eo, mp, payload)
      DBMS_AQ.DEQUEUE(q, do, mp, payload, msgid) -> a block that assigns mp, payload, msgid
                                                    from dbms_aq.dequeue(q, do)
      DBMS_ALERT.WAITONE(n, msg, st, t)          -> SELECT message, status INTO msg, st FROM ...
      DBMS_ALERT.WAITANY(n, msg, st, t)          -> SELECT name, message, status INTO n, msg, st FROM ...
    Constants become their numbers, SYS.AQ$_AGENT(name, ...) the name and
    SYS.AQ$_RECIPIENT_LIST_T(...) a text[]."""
    if not re.search(r"(?i)\b(?:DBMS_AQ|DBMS_AQADM|DBMS_ALERT)\s*\.|\bAQ\$_", src):
        return src
    from schema.dbms_map import _args, _match_paren, _split_args

    def calls(name: str):
        pat = re.compile(rf"(?i)(\bPERFORM\s+)?\b{name}\s*\(")
        for m in reversed(list(pat.finditer(src))):
            close = _match_paren(src, m.end() - 1)
            if close != -1:
                yield m, close, _split_args(src[m.end():close])

    # agents and recipient lists
    for m, close, raw in calls(r"(?:(?:SYS|DBMS_AQ)\s*\.\s*)?AQ\$_RECIPIENT_LIST_T"):
        src = src[:m.start()] + "ARRAY[" + ", ".join(a.strip() for a in raw) + "]::text[]" + src[close + 1:]
    for m, close, raw in calls(r"(?:(?:SYS|DBMS_AQ)\s*\.\s*)?AQ\$_AGENT"):
        a = _args(raw, ["name", "address", "protocol"])
        src = src[:m.start()] + (a.get("name") or "NULL") + src[close + 1:]
    src = re.sub(r"(?i)\b(?:SYS|DBMS_AQ)\s*\.\s*AQ\$_RECIPIENT_LIST_T\b", "text[]", src)
    src = re.sub(r"(?i)\b(?:(?:SYS|DBMS_AQ)\s*\.\s*)?AQ\$_AGENT\b", "text", src)
    # constants
    src = re.sub(r"(?i)\bDBMS_AQ(?:ADM)?\s*\.\s*(\w+)\b(?!\s*\()",
                 lambda m: str(AQ_CONSTANTS[m.group(1).upper()]) if m.group(1).upper() in AQ_CONSTANTS
                 else m.group(0), src)

    for m, close, raw in calls(r"DBMS_AQ\s*\.\s*ENQUEUE"):
        a = _args(raw, ["queue_name", "enqueue_options", "message_properties", "payload", "msgid"])
        if not {"queue_name", "enqueue_options", "message_properties", "payload", "msgid"} <= a.keys():
            continue
        end = close + 1 + (len(src[close + 1:]) - len(src[close + 1:].lstrip()))
        end = end + 1 if src[end:end + 1] == ";" else end
        src = (src[:m.start()] + f"{a['msgid']} := dbms_aq.enqueue({a['queue_name']}, {a['enqueue_options']}, "
               f"{a['message_properties']}, {a['payload']});" + src[end:])
    for m, close, raw in calls(r"DBMS_AQ\s*\.\s*DEQUEUE"):
        a = _args(raw, ["queue_name", "dequeue_options", "message_properties", "payload", "msgid"])
        if not {"queue_name", "dequeue_options", "message_properties", "payload", "msgid"} <= a.keys():
            continue
        payload = a["payload"]
        typ = _declared_type(src, payload.split(".")[0])
        take = (f"_aq.payload #>> '{{}}'" if _AQ_SCALAR.match(typ)
                else f"jsonb_populate_record({payload}, _aq.payload)")
        end = close + 1 + (len(src[close + 1:]) - len(src[close + 1:].lstrip()))
        end = end + 1 if src[end:end + 1] == ";" else end
        src = (src[:m.start()] + "DECLARE _aq dbms_aq.dequeue_result_t; BEGIN "
               f"_aq := dbms_aq.dequeue({a['queue_name']}, {a['dequeue_options']}); "
               f"{a['message_properties']} := _aq.message_properties; {payload} := {take}; "
               f"{a['msgid']} := _aq.msgid; END;" + src[end:])

    for m, close, raw in calls(r"DBMS_ALERT\s*\.\s*WAITONE"):
        a = _args(raw, ["name", "message", "status", "timeout"])
        if not {"name", "message", "status"} <= a.keys():
            continue
        t = f", ({a['timeout']})::double precision" if "timeout" in a else ""
        end = close + 1 + (len(src[close + 1:]) - len(src[close + 1:].lstrip()))
        end = end + 1 if src[end:end + 1] == ";" else end
        src = (src[:m.start()] + f"SELECT w.message, w.status INTO {a['message']}, {a['status']} "
               f"FROM dbms_alert.waitone({a['name']}{t}) w;" + src[end:])
    for m, close, raw in calls(r"DBMS_ALERT\s*\.\s*WAITANY"):
        a = _args(raw, ["name", "message", "status", "timeout"])
        if not {"name", "message", "status"} <= a.keys():
            continue
        t = f"({a['timeout']})::double precision" if "timeout" in a else ""
        end = close + 1 + (len(src[close + 1:]) - len(src[close + 1:].lstrip()))
        end = end + 1 if src[end:end + 1] == ";" else end
        src = (src[:m.start()] + f"SELECT w.name, w.message, w.status INTO {a['name']}, {a['message']}, "
               f"{a['status']} FROM dbms_alert.waitany({t}) w;" + src[end:])
    src = re.sub(r"(?i)(?:\bPERFORM\s+)?\bDBMS_ALERT\s*\.\s*REMOVEALL\s*(?:\(\s*\))?\s*;",
                 "PERFORM dbms_alert.removeall();", src)
    if re.search(r"(?i)\bDBMS_AQ\s*\.\s*LISTEN\b", src):
        warnings.append("DBMS_AQ.LISTEN: not converted - dequeue each queue with a wait, or LISTEN "
                        "(pg_notify) in the application")
    src = re.sub(r"(?i)\b(DBMS_AQ|DBMS_AQADM|DBMS_ALERT)\s*\.\s*(\w+)",
                 lambda m: f"{m.group(1).lower()}.{m.group(2).lower()}", src)
    return src


#: How ``/`` is converted: "oracle" (default) writes ora_div(a, b), Oracle's
#: exact quotient (catalog SEM-20); "native" casts the divisor to numeric
#: (PostgreSQL's division, about 16-20 digits, ~10x faster). A migration sets
#: it with set_division_mode() (CLI --native-division, desktop option); the
#: DBMIGRATE_DIVISION environment variable sets the default.
_DIVISION = {"mode": "native" if os.environ.get("DBMIGRATE_DIVISION", "").lower() == "native" else "oracle"}


def set_division_mode(mode: str) -> None:
    if mode not in ("oracle", "native"):
        raise ValueError(f"division mode must be 'oracle' or 'native', not {mode!r}")
    _DIVISION["mode"] = mode


def division_mode() -> str:
    return _DIVISION["mode"]


def oracle_division(src: str, exact: Optional[bool] = None) -> str:
    """Make ``/`` divide like Oracle.

    Oracle's ``/`` on NUMBER always returns a fraction, rounded to the
    NUMBER's 38-40 significant digits. NUMBER(p,0) columns become
    INTEGER/BIGINT in PostgreSQL, where integer / integer truncates
    (``salary / 12`` lost the remainder), and numeric / numeric keeps only
    about 16-20 digits (``100/7`` = 14.2857142857142857 against Oracle's
    14.28571428571428571428571428571428571429).

    exact (the default, division_mode() "oracle"): ``a / b`` →
    ``ora_div(a, b)``, the compatibility pack's Oracle quotient; the dividend
    is found by scanning back over the multiplicative chain (``a * b / c`` →
    ``ora_div(a * b, c)``). Native, or where the dividend cannot be read
    confidently: the divisor is cast to numeric (``a / b::numeric``).
    Strings, quoted names and comments are left alone; a divisor that cannot
    be read confidently is too.
    """
    if exact is None:
        exact = division_mode() == "oracle"
    out, i, n = [], 0, len(src)
    while i < n:
        ch = src[i]
        if ch == "'":                                     # string literal
            j = i + 1
            while j < n:
                if src[j] == "'" and j + 1 < n and src[j + 1] == "'":
                    j += 2
                    continue
                if src[j] == "'":
                    break
                j += 1
            out.append(src[i:j + 1]); i = j + 1; continue
        if ch == '"':                                     # quoted identifier
            j = src.find('"', i + 1)
            j = n - 1 if j < 0 else j
            out.append(src[i:j + 1]); i = j + 1; continue
        if src.startswith("--", i):                       # line comment
            j = src.find("\n", i)
            j = n if j < 0 else j
            out.append(src[i:j]); i = j; continue
        if src.startswith("/*", i):                       # block comment
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out.append(src[i:j]); i = j; continue
        if src.startswith("$$", i) or (ch == "$" and re.match(r"\$\w*\$", src[i:])):
            m = re.match(r"\$\w*\$", src[i:])             # dollar-quote marker: copy
            out.append(m.group(0)); i += len(m.group(0)); continue
        if ch == "/" and not src.startswith("*/", i - 1 if i else i):
            end = _divisor_end(src, i + 1)
            if end is not None and exact:
                end = _with_postfix(src, end)             # b::numeric, b[1]
                res = "".join(out)
                start = _dividend_start(res, len(res))
                if start is not None:
                    left = res[start:].strip()
                    right = src[i + 1:end].strip()
                    out = [res[:start] + f"ora_div({_typed(left)}, {_typed(right)})"]
                    i = end
                    continue
            if end is not None:
                operand = src[i + 1:end]
                out.append("/" + operand)
                already_cast = src.startswith("::", end) or re.match(r"\s*::", src[end:])
                if not already_cast and not re.search(r"^\s*[+-]?\d+\.\d*", operand):
                    out.append("::numeric")
                i = end
                continue
        out.append(ch); i += 1
    return "".join(out)


def _divisor_end(src: str, i: int):
    """End index of the operand right of a ``/`` at ``i``, or None."""
    n = len(src)
    j = i
    while j < n and src[j] in " \t":
        j += 1
    if j >= n or src[j] in "\r\n;/*":
        return None
    if src[j] in "+-":
        j += 1
    m = re.match(r"\d+(?:\.\d*)?(?:[eE][+-]?\d+)?", src[j:])
    if m:
        return j + m.end()
    if src[j] == "(":
        depth, k = 0, j
        while k < n:
            if src[k] == "(":
                depth += 1
            elif src[k] == ")":
                depth -= 1
                if depth == 0:
                    return k + 1
            elif src[k] == "'":
                k = src.find("'", k + 1)
                if k < 0:
                    return None
            k += 1
        return None
    m = re.match(r':?[A-Za-z_][\w$#]*(?:\.(?:"[^"]+"|[A-Za-z_][\w$#]*))*', src[j:])
    if not m:
        m = re.match(r'"[^"]+"(?:\.(?:"[^"]+"|[A-Za-z_][\w$#]*))*', src[j:])
    if not m:
        return None
    word = m.group(0).lstrip(":").split(".")[0].upper()
    if word in _DIV_STOP:
        return None
    k = j + m.end()
    if k < n and src[k] == "(":                           # function call
        depth = 0
        while k < n:
            if src[k] == "(":
                depth += 1
            elif src[k] == ")":
                depth -= 1
                if depth == 0:
                    return k + 1
            elif src[k] == "'":
                k = src.find("'", k + 1)
                if k < 0:
                    return None
            k += 1
        return None
    return k


# Words that cannot end a dividend, or that precede "(" without being a
# function name (AND (a + b) / 2 divides only the parenthesised group).
_NOT_OPERAND = {
    "AND", "OR", "NOT", "IN", "IS", "WHEN", "THEN", "ELSE", "ELSIF", "IF", "RETURN", "SELECT", "WHERE",
    "ON", "BY", "HAVING", "EXISTS", "VALUES", "LIKE", "BETWEEN", "CASE", "AS", "INTO", "USING", "LOOP",
    "WHILE", "FROM", "SET", "UNION", "ALL", "ANY", "SOME", "DISTINCT", "BEGIN", "DECLARE", "EXCEPTION",
    "RAISE", "PERFORM", "EXECUTE", "OVER", "PARTITION", "ORDER", "GROUP", "JOIN", "WITH", "INTERVAL",
    "DATE", "TIMESTAMP", "ARRAY", "PRIOR", "ESCAPE", "DEFAULT", "CONSTANT", "OUT", "INOUT", "VARIADIC",
}
_WORD_CH = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$#.")


def _skip_ws_back(s: str, j: int) -> int:
    while j >= 0 and s[j] in " \t\r\n":
        j -= 1
    return j


def _match_back(s: str, j: int, open_ch: str, close_ch: str):
    """Index of the ``open_ch`` matching the ``close_ch`` at ``j`` (quotes skipped)."""
    depth, k = 0, j
    while k >= 0:
        c = s[k]
        if c == "'":
            k -= 1
            while k >= 0 and s[k] != "'":
                k -= 1
        elif c == close_ch:
            depth += 1
        elif c == open_ch:
            depth -= 1
            if depth == 0:
                return k
        k -= 1
    return None


def _primary_start(s: str, j: int):
    """Start of the primary expression that ends at ``s[j]``, or None."""
    if j < 0:
        return None
    c = s[j]
    if c == ")":
        p = _match_back(s, j, "(", ")")
        if p is None:
            return None
        q = _skip_ws_back(s, p - 1)
        w = q
        while w >= 0 and s[w] in _WORD_CH:
            w -= 1
        word = s[w + 1:q + 1]
        if word and not word[0].isdigit() and word.split(".")[-1].upper() not in _NOT_OPERAND:
            start = w + 1                                 # a call: name(...)
            if w >= 0 and s[w] == '"':                    # "Schema".fn(...)
                return None
        else:
            start = p
    elif c == "]":
        p = _match_back(s, j, "[", "]")
        if p is None:
            return None
        return _primary_start(s, _skip_ws_back(s, p - 1))
    elif c == "'":
        k = j - 1
        while k >= 0:
            if s[k] == "'":
                if k > 0 and s[k - 1] == "'":
                    k -= 2
                    continue
                break
            k -= 1
        if k < 0:
            return None
        start = k
    elif c == '"':
        k = s.rfind('"', 0, j)
        if k < 0:
            return None
        start = k
        if start > 0 and s[start - 1] == ".":
            return _primary_start(s, start - 2) if start >= 2 else None
    elif c in _WORD_CH:
        w = j
        while w >= 0 and s[w] in _WORD_CH:
            w -= 1
        word = s[w + 1:j + 1]
        if word.upper() == "END":                         # CASE ... END
            depth, k = 0, j
            for m in reversed(list(re.finditer(r"(?i)\b(CASE|END)\b", s[:j + 1]))):
                depth += 1 if m.group(1).upper() == "END" else -1
                if depth == 0:
                    k = m.start()
                    break
            else:
                return None
            start = k
        elif word.upper() in _NOT_OPERAND or word.startswith("."):
            return None
        else:
            start = w + 1
            if w >= 0 and s[w] == '"':                    # "Quoted".col
                return _primary_start(s, w)
            if w >= 0 and s[w] == ":" and (w == 0 or s[w - 1] != ":"):
                start = w                                 # :bind
    else:
        return None
    # a cast belongs to the primary before it: x::numeric, (a+b)::numeric(10,2)
    k = _skip_ws_back(s, start - 1)
    if k >= 1 and s[k] == ":" and s[k - 1] == ":":
        return _primary_start(s, _skip_ws_back(s, k - 2))
    return start


def _dividend_start(s: str, end: int):
    """Start of the dividend of a ``/`` placed at ``s[end]``: the
    multiplicative chain before it (a * b / c divides a * b), with a unary
    sign. None when it cannot be read confidently."""
    j = _skip_ws_back(s, end - 1)
    start = _primary_start(s, j)
    if start is None:
        return None
    while True:
        k = _skip_ws_back(s, start - 1)
        if k >= 0 and s[k] == "*" and (k == 0 or s[k - 1] not in "/*") and (k + 1 >= len(s) or s[k + 1] != "/"):
            prev = _primary_start(s, _skip_ws_back(s, k - 1))
            if prev is None:
                return None
            start = prev
            continue
        if k >= 0 and s[k] in "+-":                       # a unary sign belongs to the dividend
            p = _skip_ws_back(s, k - 1)
            if p < 0 or s[p] in "(,=<>*/+-|:" or re.search(r"(?i)\b(?:" + "|".join(_NOT_OPERAND) + r")$",
                                                             s[max(0, p - 12):p + 1]):
                start = k
        return start


def _with_postfix(s: str, end: int) -> int:
    """Extend a divisor over a following cast or subscript: b::numeric(10,2), b[i]."""
    while True:
        m = re.match(r"\s*::\s*[A-Za-z_][\w ]*?(?:\s*\([\d\s,]*\))?(?:\s*\[\])*(?=[^\w(]|$)", s[end:])
        if m:
            end += m.end()
            continue
        if end < len(s) and s[end] == "[":
            depth, k = 0, end
            while k < len(s):
                depth += (s[k] == "[") - (s[k] == "]")
                if depth == 0:
                    break
                k += 1
            if k < len(s):
                end = k + 1
                continue
        return end


def _typed(operand: str) -> str:
    """An untyped literal (a string or NULL) is ambiguous among ora_div's
    integer overloads; Oracle converts it to NUMBER, so it is cast to numeric."""
    if re.fullmatch(r"(?is)NULL|'(?:[^']|'')*'", operand.strip()):
        return f"{operand.strip()}::numeric"
    return operand
