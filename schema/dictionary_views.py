"""
Oracle data dictionary views over PostgreSQL's catalogs  (catalog DICT-01).

Converted code queries USER_OBJECTS, USER_TABLES, USER_TAB_COLUMNS, ALL_*,
DBA_* ... to find out what exists (drop-if-exists helpers, generic auditing,
dynamic SQL built from column lists). PostgreSQL has none of them, so the
routine fails with 'relation "user_objects" does not exist'. These views live
in the compatibility schema, which every converted routine has on its
search_path, and answer the same questions from pg_catalog:

* names are upper case, as Oracle stores unquoted identifiers, so
  ``WHERE table_name = 'EMP'`` and ``= UPPER(p_tab)`` work unchanged and the
  names can be put back into dynamic SQL (PostgreSQL folds them to lower);
* USER_* is the current schema (the converted routine's own schema, first on
  its search_path), ALL_* / DBA_* every user schema, with OWNER;
* type names and codes are Oracle's (VARCHAR2, NUMBER, DATE; 'P', 'R', 'U',
  'C'; 'ENABLED' / 'DISABLED' — a constraint disabled through
  ora_disable_constraint is listed as DISABLED, as in Oracle).

Limits: CREATED / LAST_DDL_TIME are NULL (PostgreSQL does not record them);
a plain ``timestamp`` column is reported as DATE, which is how the converter
maps Oracle DATE; USER_SOURCE shows the PostgreSQL source of a routine.
"""

from __future__ import annotations

import re
from typing import List

#: Schemas that are not user schemas (filtered from ALL_* / DBA_*).
#: (the Oracle package schemas the compatibility pack creates on demand are
#: matched by pattern)
_SYSTEM = ("n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast', {c}) "
           "AND n.nspname !~ '^dbms_(pipe|alert|aq|aqadm)$' AND n.nspname NOT LIKE 'pg\\_temp\\_%' "
           "AND n.nspname NOT LIKE 'pg\\_toast\\_temp\\_%'")

# Each view is defined once with an OWNER column over every user schema
# (ALL_x); USER_x is ALL_x restricted to the current schema without OWNER, as
# in Oracle; DBA_x is ALL_x.
_ALL_VIEWS = {
    "objects": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(c.relname)::varchar AS object_name,
       NULL::varchar AS subobject_name, c.oid::bigint::numeric AS object_id, c.relfilenode::bigint::numeric AS data_object_id,
       (CASE c.relkind WHEN 'r' THEN 'TABLE' WHEN 'p' THEN 'TABLE' WHEN 'v' THEN 'VIEW'
          WHEN 'm' THEN 'MATERIALIZED VIEW' WHEN 'i' THEN 'INDEX' WHEN 'I' THEN 'INDEX'
          WHEN 'S' THEN 'SEQUENCE' WHEN 'f' THEN 'TABLE' END)::varchar AS object_type,
       NULL::timestamp AS created, NULL::timestamp AS last_ddl_time, NULL::varchar AS timestamp,
       'VALID'::varchar AS status, (CASE WHEN c.relpersistence = 't' THEN 'Y' ELSE 'N' END)::varchar AS temporary,
       'N'::varchar AS generated, 'N'::varchar AS secondary
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p', 'v', 'm', 'i', 'I', 'S', 'f') AND {sys}
UNION ALL
SELECT upper(n.nspname), upper(p.proname), NULL, p.oid::bigint::numeric, NULL,
       CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END,
       NULL, NULL, NULL, 'VALID', 'N', 'N', 'N'
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE p.prokind IN ('f', 'p') AND {sys}
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
   AND p.prorettype <> 'trigger'::regtype
UNION ALL
SELECT upper(n.nspname), upper(t.tgname), NULL, t.oid::bigint::numeric, NULL, 'TRIGGER',
       NULL, NULL, NULL, CASE WHEN t.tgenabled = 'D' THEN 'INVALID' ELSE 'VALID' END, 'N', 'N', 'N'
  FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE NOT t.tgisinternal AND {sys}
UNION ALL
SELECT upper(n.nspname), upper(t.typname), NULL, t.oid::bigint::numeric, NULL, 'TYPE',
       NULL, NULL, NULL, 'VALID', 'N', 'N', 'N'
  FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
 WHERE (t.typtype IN ('e', 'd', 'r', 'm') OR (t.typtype = 'c' AND EXISTS
         (SELECT 1 FROM pg_class c WHERE c.oid = t.typrelid AND c.relkind = 'c')))
   AND {sys}
""", "object_name"),
    "tables": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(c.relname)::varchar AS table_name,
       ts.spcname::varchar AS tablespace_name, 'VALID'::varchar AS status,
       nullif(c.reltuples, -1)::numeric AS num_rows, c.relpages::numeric AS blocks,
       (SELECT greatest(s.last_analyze, s.last_autoanalyze) FROM pg_stat_all_tables s
         WHERE s.relid = c.oid)::timestamp AS last_analyzed,
       (CASE WHEN c.relkind = 'p' THEN 'YES' ELSE 'NO' END)::varchar AS partitioned,
       NULL::varchar AS iot_type,
       (CASE WHEN c.relpersistence = 't' THEN 'Y' ELSE 'N' END)::varchar AS temporary,
       (CASE WHEN c.relpersistence = 'u' THEN 'NO' ELSE 'YES' END)::varchar AS logging,
       'N'::varchar AS nested, 'N'::varchar AS dropped
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_tablespace ts ON ts.oid = c.reltablespace
 WHERE c.relkind IN ('r', 'p', 'f') AND NOT c.relispartition AND {sys}
""", "table_name"),
    "tab_columns": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(c.relname)::varchar AS table_name,
       upper(a.attname)::varchar AS column_name,
       {c}.ora_dict_type(a.atttypid, a.atttypmod)::varchar AS data_type,
       {c}.ora_dict_length(a.atttypid, a.atttypmod)::numeric AS data_length,
       (CASE WHEN a.atttypid = 'numeric'::regtype AND a.atttypmod > 0
             THEN ((a.atttypmod - 4) >> 16) & 65535
             WHEN a.atttypid IN ('int2'::regtype, 'int4'::regtype, 'int8'::regtype)
             THEN CASE a.atttypid WHEN 'int2'::regtype THEN 5 WHEN 'int4'::regtype THEN 10 ELSE 19 END
        END)::numeric AS data_precision,
       (CASE WHEN a.atttypid = 'numeric'::regtype AND a.atttypmod > 0 THEN (a.atttypmod - 4) & 65535
             WHEN a.atttypid IN ('int2'::regtype, 'int4'::regtype, 'int8'::regtype) THEN 0
             WHEN a.atttypid = 'timestamp'::regtype AND a.atttypmod >= 0 THEN a.atttypmod
             WHEN a.atttypid = 'timestamptz'::regtype THEN CASE WHEN a.atttypmod >= 0 THEN a.atttypmod ELSE 6 END
        END)::numeric AS data_scale,
       (CASE WHEN a.attnotnull THEN 'N' ELSE 'Y' END)::varchar AS nullable,
       a.attnum::numeric AS column_id,
       pg_get_expr(ad.adbin, ad.adrelid)::text AS data_default,
       (CASE WHEN a.atttypid IN ('varchar'::regtype, 'bpchar'::regtype) AND a.atttypmod > 4
             THEN a.atttypmod - 4 ELSE 0 END)::numeric AS char_length,
       (CASE WHEN a.atttypid IN ('varchar'::regtype, 'bpchar'::regtype) THEN 'C' END)::varchar AS char_used
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
 WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND NOT c.relispartition AND {sys}
""", "table_name, column_id"),
    "constraints": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(k.conname)::varchar AS constraint_name,
       (CASE k.contype WHEN 'p' THEN 'P' WHEN 'u' THEN 'U' WHEN 'f' THEN 'R' WHEN 'c' THEN 'C'
          WHEN 'n' THEN 'C' WHEN 'x' THEN 'C' END)::varchar AS constraint_type,
       upper(c.relname)::varchar AS table_name,
       (CASE k.contype WHEN 'c' THEN substring(pg_get_constraintdef(k.oid) FROM '^CHECK \\((.*)\\)')
          WHEN 'n' THEN (SELECT '"' || upper(a.attname) || '" IS NOT NULL' FROM pg_attribute a
                          WHERE a.attrelid = k.conrelid AND a.attnum = k.conkey[1]) END)::text AS search_condition,
       upper(rn.nspname)::varchar AS r_owner, upper(rk.conname)::varchar AS r_constraint_name,
       (CASE WHEN k.contype = 'f' THEN CASE k.confdeltype WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL'
          ELSE 'NO ACTION' END END)::varchar AS delete_rule,
       'ENABLED'::varchar AS status,
       (CASE WHEN k.condeferrable THEN 'DEFERRABLE' ELSE 'NOT DEFERRABLE' END)::varchar AS deferrable,
       (CASE WHEN k.condeferred THEN 'DEFERRED' ELSE 'IMMEDIATE' END)::varchar AS deferred,
       (CASE WHEN k.convalidated THEN 'VALIDATED' ELSE 'NOT VALIDATED' END)::varchar AS validated,
       (CASE WHEN k.contype IN ('p', 'u') THEN upper(ic.relname) END)::varchar AS index_name
  FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_constraint rk ON k.contype = 'f' AND rk.conrelid = k.confrelid
       AND rk.contype IN ('p', 'u') AND rk.conkey = k.confkey
  LEFT JOIN pg_namespace rn ON rn.oid = rk.connamespace
  LEFT JOIN pg_class ic ON ic.oid = k.conindid
 WHERE NOT c.relispartition AND {sys}
UNION ALL
SELECT upper(n.nspname), upper(d.conname),
       CASE WHEN d.condef ~* '^PRIMARY KEY' THEN 'P' WHEN d.condef ~* '^UNIQUE' THEN 'U'
            WHEN d.condef ~* '^FOREIGN KEY' THEN 'R' ELSE 'C' END,
       upper(c.relname), substring(d.condef FROM '^CHECK \\((.*)\\)'), NULL, NULL, NULL,
       'DISABLED', 'NOT DEFERRABLE', 'IMMEDIATE', 'NOT VALIDATED', NULL
  FROM {c}.disabled_constraints d JOIN pg_class c ON c.oid = d.relid
  JOIN pg_namespace n ON n.oid = c.relnamespace
""", "table_name, constraint_name"),
    "cons_columns": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(k.conname)::varchar AS constraint_name,
       upper(c.relname)::varchar AS table_name, upper(a.attname)::varchar AS column_name,
       (CASE WHEN k.contype IN ('p', 'u', 'f') THEN u.pos END)::numeric AS position
  FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
  JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL unnest(k.conkey) WITH ORDINALITY AS u(attnum, pos)
  JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = u.attnum
 WHERE NOT c.relispartition AND {sys}
""", "table_name, constraint_name, position"),
    "indexes": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(ic.relname)::varchar AS index_name,
       (CASE WHEN am.amname = 'btree' THEN
          CASE WHEN i.indexprs IS NULL THEN 'NORMAL' ELSE 'FUNCTION-BASED NORMAL' END
          ELSE upper(am.amname) END)::varchar AS index_type,
       upper(n.nspname)::varchar AS table_owner, upper(c.relname)::varchar AS table_name,
       'TABLE'::varchar AS table_type,
       (CASE WHEN i.indisunique THEN 'UNIQUE' ELSE 'NONUNIQUE' END)::varchar AS uniqueness,
       ts.spcname::varchar AS tablespace_name,
       (CASE WHEN i.indisvalid THEN 'VALID' ELSE 'UNUSABLE' END)::varchar AS status,
       nullif(ic.reltuples, -1)::numeric AS num_rows, 'N'::varchar AS temporary,
       (CASE WHEN ic.relkind = 'I' THEN 'YES' ELSE 'NO' END)::varchar AS partitioned
  FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid
  JOIN pg_class c ON c.oid = i.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  JOIN pg_am am ON am.oid = ic.relam
  LEFT JOIN pg_tablespace ts ON ts.oid = ic.reltablespace
 WHERE NOT ic.relispartition AND {sys}
""", "table_name, index_name"),
    "ind_columns": ("""
SELECT upper(n.nspname)::varchar AS index_owner, upper(ic.relname)::varchar AS index_name,
       upper(n.nspname)::varchar AS table_owner, upper(c.relname)::varchar AS table_name,
       coalesce(upper(a.attname), pg_get_indexdef(i.indexrelid, u.pos::int, true))::varchar AS column_name,
       u.pos::numeric AS column_position,
       (CASE WHEN (i.indoption[u.pos - 1] & 1) = 1 THEN 'DESC' ELSE 'ASC' END)::varchar AS descend
  FROM pg_index i JOIN pg_class ic ON ic.oid = i.indexrelid
  JOIN pg_class c ON c.oid = i.indrelid JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL unnest(i.indkey[0:i.indnkeyatts - 1]) WITH ORDINALITY AS u(attnum, pos)
  LEFT JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = u.attnum AND u.attnum > 0
 WHERE NOT ic.relispartition AND {sys}
""", "table_name, index_name, column_position"),
    "sequences": ("""
SELECT upper(s.schemaname)::varchar AS sequence_owner, upper(s.sequencename)::varchar AS sequence_name,
       s.min_value::numeric AS min_value, s.max_value::numeric AS max_value,
       s.increment_by::numeric AS increment_by,
       (CASE WHEN s.cycle THEN 'Y' ELSE 'N' END)::varchar AS cycle_flag, 'N'::varchar AS order_flag,
       s.cache_size::numeric AS cache_size,
       coalesce(s.last_value + s.increment_by, s.start_value)::numeric AS last_number
  FROM pg_sequences s JOIN pg_namespace n ON n.nspname = s.schemaname
 WHERE {sys}
""", "sequence_name"),
    "views": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(c.relname)::varchar AS view_name,
       length(pg_get_viewdef(c.oid))::numeric AS text_length, pg_get_viewdef(c.oid)::text AS text,
       'N'::varchar AS read_only
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'v' AND {sys}
""", "view_name"),
    "triggers": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(t.tgname)::varchar AS trigger_name,
       ((CASE WHEN t.tgtype & 2 = 2 THEN 'BEFORE' WHEN t.tgtype & 64 = 64 THEN 'INSTEAD OF' ELSE 'AFTER' END)
        || (CASE WHEN t.tgtype & 1 = 1 THEN ' EACH ROW' ELSE ' STATEMENT' END))::varchar AS trigger_type,
       array_to_string(array_remove(ARRAY[
          CASE WHEN t.tgtype & 4 = 4 THEN 'INSERT' END, CASE WHEN t.tgtype & 16 = 16 THEN 'UPDATE' END,
          CASE WHEN t.tgtype & 8 = 8 THEN 'DELETE' END, CASE WHEN t.tgtype & 32 = 32 THEN 'TRUNCATE' END],
          NULL), ' OR ')::varchar AS triggering_event,
       upper(n.nspname)::varchar AS table_owner, 'TABLE'::varchar AS base_object_type,
       upper(c.relname)::varchar AS table_name,
       (CASE WHEN t.tgenabled = 'D' THEN 'DISABLED' ELSE 'ENABLED' END)::varchar AS status,
       pg_get_triggerdef(t.oid)::text AS description
  FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE NOT t.tgisinternal AND {sys}
""", "table_name, trigger_name"),
    "procedures": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(p.proname)::varchar AS object_name,
       NULL::varchar AS procedure_name, p.oid::bigint::numeric AS object_id,
       (CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END)::varchar AS object_type,
       (CASE WHEN p.proretset THEN 'YES' ELSE 'NO' END)::varchar AS pipelined,
       (CASE WHEN p.provolatile = 'i' THEN 'YES' ELSE 'NO' END)::varchar AS deterministic,
       (CASE WHEN p.prosecdef THEN 'DEFINER' ELSE 'CURRENT_USER' END)::varchar AS authid
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE p.prokind IN ('f', 'p') AND p.prorettype <> 'trigger'::regtype AND {sys}
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
""", "object_name"),
    "source": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(p.proname)::varchar AS name,
       (CASE p.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END)::varchar AS type,
       l.line::numeric AS line, (l.text || chr(10))::text AS text
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  CROSS JOIN LATERAL regexp_split_to_table(p.prosrc, '\\n') WITH ORDINALITY AS l(text, line)
 WHERE p.prokind IN ('f', 'p') AND p.prolang NOT IN (SELECT oid FROM pg_language WHERE lanname IN ('internal', 'c')) AND {sys}
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
""", "name, type, line"),
    "tab_comments": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(c.relname)::varchar AS table_name,
       (CASE WHEN c.relkind = 'v' THEN 'VIEW' ELSE 'TABLE' END)::varchar AS table_type,
       obj_description(c.oid, 'pg_class')::text AS comments
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND NOT c.relispartition AND {sys}
""", "table_name"),
    "col_comments": ("""
SELECT upper(n.nspname)::varchar AS owner, upper(c.relname)::varchar AS table_name,
       upper(a.attname)::varchar AS column_name, col_description(c.oid, a.attnum)::text AS comments
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
   AND NOT c.relispartition AND {sys}
""", "table_name, column_name"),
}

#: The owner column of ALL_x when it is not OWNER.
_FIRST_COL = {"ind_columns": "index_owner", "sequences": "sequence_owner"}
#: USER_x views that keep OWNER in Oracle; every other USER_x drops it.
_KEEP_OWNER = {"constraints", "cons_columns"}

_TYPE_FUNCS = r"""
CREATE OR REPLACE FUNCTION {c}.ora_dict_type(t oid, m int) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE t
    WHEN 'numeric'::regtype THEN 'NUMBER' WHEN 'int2'::regtype THEN 'NUMBER'
    WHEN 'int4'::regtype THEN 'NUMBER' WHEN 'int8'::regtype THEN 'NUMBER'
    WHEN 'varchar'::regtype THEN 'VARCHAR2' WHEN 'bpchar'::regtype THEN 'CHAR'
    WHEN 'text'::regtype THEN 'CLOB' WHEN 'bytea'::regtype THEN 'BLOB'
    WHEN 'float8'::regtype THEN 'BINARY_DOUBLE' WHEN 'float4'::regtype THEN 'BINARY_FLOAT'
    WHEN 'timestamp'::regtype THEN CASE WHEN m < 0 THEN 'DATE' ELSE 'TIMESTAMP(' || m || ')' END
    WHEN 'timestamptz'::regtype THEN 'TIMESTAMP(' || CASE WHEN m < 0 THEN 6 ELSE m END || ') WITH TIME ZONE'
    WHEN 'date'::regtype THEN 'DATE'
    WHEN 'interval'::regtype THEN 'INTERVAL DAY(2) TO SECOND(6)'
    WHEN 'bool'::regtype THEN 'BOOLEAN' WHEN 'xml'::regtype THEN 'XMLTYPE'
    WHEN 'json'::regtype THEN 'JSON' WHEN 'jsonb'::regtype THEN 'JSON'
    ELSE upper(format_type(t, m)) END $f$;
CREATE OR REPLACE FUNCTION {c}.ora_dict_length(t oid, m int) RETURNS int
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE
    WHEN t IN ('varchar'::regtype, 'bpchar'::regtype) THEN CASE WHEN m > 4 THEN m - 4 ELSE 4000 END
    WHEN t IN ('numeric'::regtype, 'int2'::regtype, 'int4'::regtype, 'int8'::regtype) THEN 22
    WHEN t = 'timestamp'::regtype THEN CASE WHEN m < 0 THEN 7 ELSE 11 END
    WHEN t = 'timestamptz'::regtype THEN 13 WHEN t = 'date'::regtype THEN 7
    WHEN t = 'float8'::regtype THEN 8 WHEN t = 'float4'::regtype THEN 4
    WHEN t IN ('text'::regtype, 'bytea'::regtype, 'xml'::regtype, 'jsonb'::regtype, 'json'::regtype) THEN 4000
    ELSE NULL END $f$;
"""

#: Oracle names that are synonyms of another view.
_ALIASES = {"tab_cols": "tab_columns"}


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def view_names() -> List[str]:
    """Every dictionary view created (lower case)."""
    out = []
    for v in list(_ALL_VIEWS) + list(_ALIASES):
        out += [f"user_{v}", f"all_{v}", f"dba_{v}"]
    return out


def statements(compat_schema: str) -> List[str]:
    """CREATE statements for the views in ``compat_schema``, in order."""
    c = f'"{compat_schema}"'
    sys = _SYSTEM.format(c=f"'{compat_schema}'")
    out = [s.strip() for s in _TYPE_FUNCS.format(c=c).split("$f$;") if s.strip()]
    out = [s + "$f$" for s in out]
    for name, (body, _order) in _ALL_VIEWS.items():
        sql = body.format(c=c, sys=sys).strip()
        out.append(f"CREATE OR REPLACE VIEW {c}.all_{name} AS\n{sql}")
        out.append(f"CREATE OR REPLACE VIEW {c}.dba_{name} AS SELECT * FROM {c}.all_{name}")
        owner = _FIRST_COL.get(name, "owner")
        where = f"WHERE {owner} = upper(current_schema())"
        if name in _KEEP_OWNER:
            out.append(f"CREATE OR REPLACE VIEW {c}.user_{name} AS SELECT * FROM {c}.all_{name} {where}")
        else:                               # every column but the owner, built from the catalog
            out.append(
                "DO $v$ BEGIN EXECUTE format('CREATE OR REPLACE VIEW %s.user_%s AS SELECT %s FROM %s.all_%s "
                f"%s', '{c}', '{name}', (SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum) "
                f"FROM pg_attribute WHERE attrelid = '{c}.all_{name}'::regclass AND attnum > 1 "
                f"AND NOT attisdropped), '{c}', '{name}', {_lit(where)}); END $v$")
    for alias, target in _ALIASES.items():
        for p in ("user", "all", "dba"):
            out.append(f"CREATE OR REPLACE VIEW {c}.{p}_{alias} AS SELECT * FROM {c}.{p}_{target}")
    return out


_DICT = r"(?:USER|ALL|DBA)_(?:OBJECTS|TABLES|TAB_COLUMNS|TAB_COLS|CONSTRAINTS|CONS_COLUMNS|INDEXES|IND_COLUMNS|" \
        r"SEQUENCES|VIEWS|TRIGGERS|PROCEDURES|SOURCE|TAB_COMMENTS|COL_COMMENTS)"
_DICT_RE = re.compile(rf"(?i)\b(?:\"?SYS\"?\s*\.\s*)?({_DICT})\b(?!\s*\.)")
_SYS_RE = re.compile(rf"(?i)\"?\bSYS\"?\s*\.\s*(?={_DICT}\b)")


def rewrite_dictionary_refs(src: str, warnings: List[str]) -> str:
    """Point Oracle dictionary views at the compatibility versions: drop a
    ``SYS.`` prefix, and in a statement that reads one, Oracle's USER (the
    schema name, upper case) becomes ``upper(current_schema())`` —
    PostgreSQL's USER is the login role in lower case, so ``owner = USER``
    would silently match nothing."""
    if not _DICT_RE.search(src):
        return src
    src = _SYS_RE.sub("", src)
    out, pos = [], 0
    for m in re.finditer(r"[^;]*;|[^;]+$", src):
        stmt = m.group(0)
        if _DICT_RE.search(stmt):
            new = re.sub(r"(?i)(?<![\w.$#'])USER\b(?![\w$#]|\s*[.(])", "upper(current_schema())", stmt)
            if new != stmt:
                warnings.append("Oracle USER in a data dictionary query now means the current schema "
                                "(upper(current_schema())), as the dictionary views report owners")
            stmt = new
        out.append(stmt)
    return "".join(out)
