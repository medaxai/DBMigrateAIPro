"""Converter fixes found by converting the BANKCORE test schema, batch 2 —
each test pins one fix (outputs as text; the compatibility pack's run-time
behaviour is in test_bankcore_compat_live.py)."""

import re

import pytest

from connectors.base import ColumnMeta, FullTableMeta, IndexMeta
from schema.local_subprograms import hoist
from schema.metadata_migrator import MetadataMigrator
from schema.model_match import convert_match_recognize, convert_model
from schema.package_converter import PackageConverter
from schema.savepoints import wrap_handler_savepoints
from schema.transpiler import PLSQLTranspiler
from schema.trigger_converter import convert_oracle_trigger
from schema.type_converter import build_catalog, convert_oracle_types
from schema.type_repair import repair


def conv(src, t=None):
    return (t or PLSQLTranspiler()).transpile(src).converted


def q(sql, t=None):
    return (t or PLSQLTranspiler()).convert_query(sql).converted


# ── package state ───────────────────────────────────────────────────────────

SPEC = "PACKAGE p AS c_lcy CONSTANT CHAR(3) := 'INR'; g_mode BOOLEAN := FALSE; FUNCTION f RETURN NUMBER; END p;"
BODY = """PACKAGE BODY p AS
  TYPE t_map IS TABLE OF VARCHAR2(200) INDEX BY PLS_INTEGER;
  g_msgs t_map;
  g_seq PLS_INTEGER := 0;
  g_id NUMBER;
  FUNCTION f RETURN NUMBER IS
  BEGIN
    g_seq := g_seq + 1;
    SELECT 7 INTO g_id FROM dual;
    RETURN g_seq + length(c_lcy) + length(g_msgs(-20101));
  END f;
BEGIN
  g_msgs(-20101) := 'Insufficient funds';
END p;"""


def test_package_body_state_constants_and_init_block():
    r = PackageConverter().convert("P", SPEC, BODY, target_schema="s")
    names = [n for n, _ in r.routines]
    assert "c_lcy (CONSTANT)" in names and "PKG_INIT" in names
    f = dict(r.routines)["F"]
    assert "set_config('p.g_seq'" in f and "current_setting('p.g_seq', true)" in f
    assert "PERFORM set_config('p.g_id', (7)::text, false);" in f
    assert "s.p__c_lcy()" in f
    # the collection global: a local copy, loaded first
    assert "g_msgs := COALESCE(NULLIF(current_setting('p.g_msgs', true), ''), NULL)::P__T_MAP;" in f
    # Oracle's initialization section runs once per session, before anything
    assert re.search(r"current_setting\('p.__init', true\) IS DISTINCT FROM '1' THEN .*PERFORM s\._p__pkg_init\(\)", f)
    init = dict(r.routines)["PKG_INIT"]
    assert "PERFORM set_config('p.g_msgs', g_msgs::text, false)" in init


def test_cross_package_types_constants_and_variables():
    specs = {"PKG_C": "PACKAGE pkg_c AS c_lim CONSTANT NUMBER := 10; g_flag BOOLEAN := TRUE; "
                      "TYPE t_ids IS TABLE OF NUMBER; END pkg_c;"}
    t = PLSQLTranspiler()
    t.package_state = PackageConverter.state_by_package(specs)
    out = conv("PROCEDURE x IS BEGIN IF pkg_c.g_flag AND 1 < pkg_c.c_lim THEN pkg_c.g_flag := FALSE; END IF; END;", t)
    assert "pkg_c__c_lim()" in out
    assert "COALESCE(NULLIF(current_setting('pkg_c.g_flag', true), ''), 'TRUE')::BOOLEAN" in out
    assert "PERFORM set_config('pkg_c.g_flag', (FALSE)::text, false);" in out
    types = PackageConverter.types_by_package(specs)
    r = PackageConverter().convert("Q", "PACKAGE q AS PROCEDURE r; END q;",
                                   "PACKAGE BODY q AS PROCEDURE r IS v pkg_c.t_ids; BEGIN NULL; END r; END q;",
                                   target_schema="s", package_types=types)
    assert any("pkg_c__t_ids" in ddl.lower() for n, ddl in r.routines if n.endswith("(TYPE)"))


def test_spec_routines_with_deeply_nested_defaults_stay_public():
    spec = "PACKAGE p AS PROCEDURE e (d DATE DEFAULT LAST_DAY(ADD_MONTHS(TRUNC(SYSDATE), -1))); END p;"
    r = PackageConverter().convert("P", spec, "PACKAGE BODY p AS PROCEDURE e (d DATE DEFAULT "
                                   "LAST_DAY(ADD_MONTHS(TRUNC(SYSDATE), -1))) IS BEGIN NULL; END e; END p;",
                                   target_schema="s")
    e = dict(r.routines)["E"]
    assert "FUNCTION s.p__e(" in e and "_p__e" not in e


def test_local_subprogram_is_hoisted_with_the_variable_it_writes():
    src = """FUNCTION render (p_id NUMBER) RETURN CLOB IS
  l_out CLOB;
  PROCEDURE add_line (p_text VARCHAR2) IS
  BEGIN
    l_out := l_out || p_text || CHR(10);
  END add_line;
BEGIN
  add_line('a');
  RETURN l_out;
END render;"""
    outer, new = hoist(src, "render")
    assert "l_out := render__add_line('a', l_out);" in outer and "PROCEDURE add_line" not in outer
    assert new[0][0] == "render__add_line"
    assert new[0][1].startswith("FUNCTION render__add_line (p_text VARCHAR2, l_out CLOB) RETURN CLOB IS")


# ── dynamic PL/SQL, binds, SQLCODE ──────────────────────────────────────────

def test_fixed_dynamic_block_is_inlined_with_its_binds():
    out = conv("PROCEDURE p (m NUMBER) IS n NUMBER; BEGIN "
               "EXECUTE IMMEDIATE 'BEGIN :x := 0; ' || 'FOR i IN 1 .. :y LOOP :x := :x + 1; END LOOP; END;' "
               "USING OUT n, IN m; END;")
    assert "EXECUTE" not in out and "n := 0;" in out and "FOR i IN 1 .. m LOOP" in out


def test_run_time_block_goes_through_ora_exec_block():
    out = conv("PROCEDURE p (b VARCHAR2) IS BEGIN EXECUTE IMMEDIATE 'BEGIN ' || b || ' END;'; END;")
    # a NULL piece is '' as in Oracle (concat); the || shape stays for the block rewrite
    assert "PERFORM ora_exec_block('BEGIN ' || concat(b) || ' END;');" in out


def test_run_time_sql_is_renumbered_when_it_runs():
    out = conv("PROCEDURE p (a NUMBER) IS s VARCHAR2(100) := 'x = :a'; c SYS_REFCURSOR; BEGIN "
               "OPEN c FOR s USING a; EXECUTE IMMEDIATE 'DELETE t WHERE a = :1 AND b = :b' USING a, a; END;")
    assert "OPEN c FOR EXECUTE ora_sql_pos(s) USING a;" in out
    assert "'DELETE t WHERE a = $1 AND b = $2'" in out


def test_sqlcode_is_oracles_number_in_and_out_of_handlers():
    out = conv("PROCEDURE log_it IS n NUMBER := SQLCODE; m VARCHAR2(200) := SQLERRM; BEGIN NULL; END;")
    assert "ora_sqlcode()" in out and "ora_sqlerrm()" in out
    out = conv("PROCEDURE p IS BEGIN NULL; EXCEPTION WHEN OTHERS THEN IF SQLCODE = -24381 THEN NULL; END IF; "
               "log_it(SQLCODE); END;")
    assert "ora_sqlcode(SQLSTATE) = -24381" in out and "PERFORM ora_set_error(SQLSTATE, SQLERRM);" in out


def test_handler_name_lists_are_mapped_name_by_name():
    out = conv("PROCEDURE p IS BEGIN NULL; EXCEPTION WHEN VALUE_ERROR OR INVALID_NUMBER THEN NULL; "
               "WHEN NO_DATA_NEEDED THEN NULL; END;")
    assert "WHEN invalid_text_representation OR numeric_value_out_of_range OR string_data_right_truncation THEN" in out
    assert "WHEN SQLSTATE 'U6548' THEN" in out


def test_savepoint_in_mid_block_with_rollback_in_handler_becomes_a_sub_block():
    src = """BEGIN
  x := 1;
  SAVEPOINT sp;
  INSERT INTO t VALUES (1);
EXCEPTION
  WHEN DUP_VAL_ON_INDEX THEN
    ROLLBACK TO sp;
    log_it;
    RAISE;
END;"""
    out = wrap_handler_savepoints(src, [])
    assert "SAVEPOINT" not in out and "ROLLBACK TO" not in out
    assert re.search(r"x := 1;\s*BEGIN\s+INSERT INTO t VALUES \(1\);\s*EXCEPTION\s+WHEN DUP_VAL_ON_INDEX THEN", out)


# ── collections, cursors, DML ───────────────────────────────────────────────

def test_fetch_bulk_collect_with_limit():
    out = conv("PROCEDURE p IS TYPE t IS TABLE OF NUMBER; v t; CURSOR c IS SELECT 1 FROM dual; BEGIN OPEN c; "
               "LOOP FETCH c BULK COLLECT INTO v LIMIT 500; EXIT WHEN v.COUNT = 0; END LOOP; END;")
    assert "LOOP FETCH c INTO __bc_v; EXIT WHEN NOT FOUND; v := v || __bc_v; EXIT WHEN cardinality(v) >= (500);" in out
    assert "__bc_v NUMERIC;" in out


def test_delete_with_rownum_cap_uses_a_ctid_subquery():
    out = conv("PROCEDURE p IS BEGIN DELETE FROM log_t WHERE ts < SYSDATE AND ROWNUM <= 1000; END;")
    assert ("DELETE FROM log_t WHERE (tableoid, ctid) IN (SELECT tableoid, ctid FROM log_t WHERE ts < "
            in out) and "LIMIT 1000);" in out


def test_table_of_a_collection_names_its_element_column_value():
    t = PLSQLTranspiler(type_catalog=build_catalog({"TAGS_T": {"TYPE": "TYPE tags_t AS TABLE OF VARCHAR2(40)"}}))
    out = conv("PROCEDURE p IS BEGIN INSERT INTO x SELECT t.column_value FROM TABLE(tags_t('A', 'B')) t; END;", t)
    assert "FROM unnest(ARRAY['A', 'B']::tags_t) AS t(column_value)" in out


def test_multiset_operators_and_member_of():
    t = PLSQLTranspiler(type_catalog=build_catalog({"TAGS_T": {"TYPE": "TYPE tags_t AS TABLE OF VARCHAR2(40)"}}))
    out = conv("PROCEDURE p IS a tags_t; b tags_t; c tags_t; BEGIN c := a MULTISET UNION DISTINCT b; "
               "c := a MULTISET INTERSECT b; IF 'X' MEMBER OF c AND a SUBMULTISET OF c AND c IS NOT EMPTY "
               "THEN c := SET(c); END IF; END;", t)
    assert "ora_multiset_union(a, b, true)" in out and "ora_multiset_intersect(a, b, false)" in out
    assert "coalesce('X' = ANY(c), false)" in out and "ora_submultiset(a, c)" in out
    assert "coalesce(cardinality(c), 0) > 0" in out and "c := ora_set(c);" in out


def test_cursor_expression_and_cursor_rowcount():
    out = conv("PROCEDURE p IS c SYS_REFCURSOR; x NUMBER; BEGIN OPEN c FOR SELECT d.id, "
               "CURSOR(SELECT e.n FROM emp e WHERE e.dept = d.id) FROM dept d; FETCH c INTO x; "
               "IF c%ROWCOUNT > 1 THEN NULL; END IF; END;")
    assert "ora_open_cursor('SELECT e.n FROM emp e WHERE e.dept = ' || quote_nullable(d.id) || '')" in out
    assert "__rc_c := 0;" in out and "IF FOUND THEN __rc_c := __rc_c + 1; END IF;" in out and "__rc_c > 1" in out


def test_isopen_is_a_portal_check():
    out = conv("PROCEDURE p IS CURSOR c IS SELECT 1 FROM dual; BEGIN IF c%ISOPEN THEN CLOSE c; END IF; END;")
    assert "(c IS NOT NULL AND EXISTS (SELECT 1 FROM pg_cursors WHERE name = c::text))" in out


def test_merge_update_delete_where_and_insert_where():
    out = conv("PROCEDURE p IS BEGIN MERGE INTO t x USING s ON (x.id = s.id) "
               "WHEN MATCHED THEN UPDATE SET x.v = s.v DELETE WHERE x.v IS NULL "
               "WHEN NOT MATCHED THEN INSERT (id, v) VALUES (s.id, s.v) WHERE s.v IS NOT NULL; END;")
    assert "WHEN MATCHED AND ((s.v) IS NULL) THEN DELETE" in out
    assert "WHEN MATCHED THEN UPDATE SET v = s.v" in out
    assert "WHEN NOT MATCHED AND (s.v IS NOT NULL) THEN INSERT" in out


def test_json_object_types_become_jsonb():
    out = conv("FUNCTION f (p CLOB) RETURN CLOB IS o JSON_OBJECT_T := JSON_OBJECT_T.parse(p); "
               "a JSON_ARRAY_T := JSON_ARRAY_T(); BEGIN o.put('k', 1); a.append(o); "
               "IF o.has('k') THEN RETURN o.get_string('k') || a.to_clob(); END IF; RETURN NULL; END;")
    assert "o := coalesce(o, '{}'::jsonb) || jsonb_build_object('k', 1);" in out
    assert "a := coalesce(a, '[]'::jsonb) || jsonb_build_array(o);" in out
    assert "(o ? 'k')" in out and "(o ->> 'k')" in out and "(a::text)" in out


def test_record_with_type_anchored_fields_is_a_composite_type():
    t = PLSQLTranspiler()
    t.column_resolver = lambda tab, col: {"ID": "NUMERIC(18,0)", "NAME": "VARCHAR(400)"}.get(col.upper())
    out = conv("FUNCTION f RETURN NUMBER IS TYPE r_t IS RECORD (id sanction.id%TYPE, name sanction.name%TYPE); "
               "v r_t; BEGIN RETURN 1; END;", t)
    assert "CREATE TYPE f_r_t AS (id NUMERIC(18,0), name VARCHAR(400))" in out


def test_parameters_after_a_default_get_default_null():
    out = conv("PROCEDURE p (a NUMBER DEFAULT 1, b NUMBER) IS BEGIN NULL; END;")
    assert "a NUMERIC DEFAULT 1, b NUMERIC DEFAULT NULL" in out


def test_interval_leading_precision_and_rowid_type():
    out = conv("PROCEDURE p IS d INTERVAL DAY(5) TO SECOND(6); TYPE t IS TABLE OF ROWID; v t; BEGIN NULL; END;")
    assert "INTERVAL DAY TO SECOND(6)" in out and "TID[]" in out.upper()


def test_bfile_and_object_references():
    out = conv("PROCEDURE p (n VARCHAR2) IS f BFILE; b BLOB; BEGIN f := BFILENAME('DIR', n); "
               "IF DBMS_LOB.FILEEXISTS(f) = 1 THEN DBMS_LOB.FILEOPEN(f, DBMS_LOB.FILE_READONLY); "
               "DBMS_LOB.LOADBLOBFROMFILE(b, f, DBMS_LOB.GETLENGTH(f), 1, 1); DBMS_LOB.FILECLOSE(f); END IF; END;")
    assert "f := (upper('DIR') || '|' || n);" in out and "utl_file.bfile_exists(f) = 1" in out
    assert "b := coalesce(b, ''::bytea) || substring(utl_file.bfile_read(f) from (1) for (utl_file.bfile_length(f)));" in out
    out = conv("PROCEDURE p IS r REF party_t; v party_t; BEGIN SELECT REF(x) INTO r FROM reg x; "
               "v := DEREF(r); IF v IS OF (person_t) THEN v := TREAT(v AS person_t); END IF; END;")
    assert "r party_t;" in out and "SELECT x.* INTO STRICT r FROM reg x" in out
    assert "(pg_typeof(v) = 'person_t'::regtype)" in out
    assert "jsonb_populate_record(NULL::person_t, to_jsonb(v))" in out


def test_oracle_packages_emulated_at_run_time():
    out = conv("PROCEDURE p (s VARCHAR2) IS c INTEGER := DBMS_SQL.OPEN_CURSOR; n INTEGER; d DBMS_SQL.DESC_TAB2; "
               "v VARCHAR2(100); f UTL_FILE.FILE_TYPE; BEGIN DBMS_SQL.PARSE(c, s, DBMS_SQL.NATIVE); "
               "DBMS_SQL.DESCRIBE_COLUMNS2(c, n, d); DBMS_SQL.COLUMN_VALUE(c, 1, v); "
               "f := UTL_FILE.FOPEN('D', 'x.txt', 'r'); UTL_FILE.GET_LINE(f, v); "
               "EXCEPTION WHEN UTL_FILE.INVALID_PATH THEN NULL; END;")
    assert "dbms_sql.open_cursor()" in out and "DBMS_SQL.PARSE(c, s, 1)" in out
    assert "SELECT col_cnt, desc_t INTO n, d FROM dbms_sql.describe_columns2(c)" in out
    assert "v := dbms_sql.column_value(c, 1, v)" in out and "v := utl_file.get_line(f)" in out
    assert "WHEN SQLSTATE 'UF001' THEN" in out


def test_dbms_crypto_encrypt_maps_to_pgcrypto():
    out = conv("FUNCTION f (p VARCHAR2) RETURN RAW IS BEGIN RETURN DBMS_CRYPTO.ENCRYPT(src => "
               "UTL_I18N.STRING_TO_RAW(p, 'AL32UTF8'), typ => DBMS_CRYPTO.ENCRYPT_AES256 + "
               "DBMS_CRYPTO.CHAIN_CBC + DBMS_CRYPTO.PAD_PKCS5, key => k); END;")
    assert "encrypt(convert_to(p, 'UTF8'), k, 'aes-cbc/pad:pkcs')" in out


def test_odci_aggregate_and_external_call_specs():
    r = PLSQLTranspiler().transpile("FUNCTION dc (p VARCHAR2) RETURN VARCHAR2 PARALLEL_ENABLE AGGREGATE USING dc_t;")
    assert "CREATE AGGREGATE dc(VARCHAR) (SFUNC = dc__sfunc, STYPE = dc_t, FINALFUNC = dc__ffunc" in r.converted
    r = PLSQLTranspiler().transpile("FUNCTION m (p VARCHAR2) RETURN VARCHAR2 AS LANGUAGE JAVA "
                                    "NAME 'Bank.mod97(java.lang.String) return java.lang.String';")
    assert not r.success and "PL/Java" in r.blockers[0] and "RAISE EXCEPTION" in r.converted


# ── triggers ────────────────────────────────────────────────────────────────

def test_trigger_referencing_aliases_statement_level_and_literals():
    src = """TRIGGER g BEFORE UPDATE ON acct REFERENCING NEW AS n OLD AS o FOR EACH ROW
WHEN (o.status <> n.status)
DECLARE ok BOOLEAN; c PLS_INTEGER;
BEGIN
  IF :n.status = 'X' THEN RAISE_APPLICATION_ERROR(-20001, 'before deleting it'); END IF;
END;"""
    fn, _drop, create = convert_oracle_trigger(src, "s", "acct")
    assert "NEW.status = 'X'" in fn and "'before deleting it'" in fn and "c INTEGER;" in fn
    assert "WHEN (OLD.status <> NEW.status)" in create
    stmt = convert_oracle_trigger("TRIGGER h BEFORE INSERT ON gl BEGIN NULL; END;", "s", "gl")
    assert "FOR EACH STATEMENT" in stmt[-1] and "RETURN NULL;" in stmt[0]


def test_ddl_trigger_becomes_an_event_trigger():
    out = convert_oracle_trigger("""TRIGGER audit_ddl AFTER DDL ON SCHEMA
BEGIN
  INSERT INTO log_t VALUES (ORA_SYSEVENT, ORA_DICT_OBJ_NAME, ORA_DICT_OBJ_TYPE);
END;""", "bank", "SCHEMA")
    assert "RETURNS event_trigger" in out[0]
    assert "FROM pg_event_trigger_ddl_commands() WHERE schema_name = 'bank'" in out[0]
    assert "split_part(tg_tag, ' ', 1)" in out[0] and "upper(__ddl.object_type)" in out[0]
    assert any(s.startswith('CREATE EVENT TRIGGER "audit_ddl_ddl_command_end" ON ddl_command_end') for s in out)


# ── views ───────────────────────────────────────────────────────────────────

def test_view_sql_json_xml_and_analytics():
    out = q("SELECT j.a FROM t, JSON_TABLE(t.doc, '$' COLUMNS (a VARCHAR2(20) PATH '$.a', n NUMBER PATH '$.n')) j")
    assert "JSON_TABLE((t.doc)::jsonb, '$'" in out and "a VARCHAR(20) PATH" in out and "n NUMERIC PATH" in out
    out = q("SELECT x.v FROM m, XMLTABLE(XMLNAMESPACES(DEFAULT 'urn:x'), '/Doc/Row' PASSING m.x "
            "COLUMNS v VARCHAR2(10) PATH 'A/@c') x")
    assert "XMLNAMESPACES('urn:x' AS dflt)" in out and "'/dflt:Doc/dflt:Row'" in out and "'dflt:A/@c'" in out
    out = q("SELECT RATIO_TO_REPORT(a) OVER (PARTITION BY k) r, SUM(b) KEEP (DENSE_RANK LAST ORDER BY d) s FROM t GROUP BY k")
    assert "((a) / NULLIF(SUM(a) OVER (PARTITION BY k), 0))" in out
    assert "ora_keep_sum((b)::numeric, ora_sortkey(d), true)" in out


def test_view_recursive_with_search_cycle_and_prior():
    out = q("WITH tr (id, p, path) AS (SELECT id, p, CAST(code AS VARCHAR2(4000)) FROM g WHERE p IS NULL "
            "UNION ALL SELECT g.id, g.p, t.path || g.code FROM g JOIN tr t ON g.p = t.id) "
            "SEARCH DEPTH FIRST BY id SET ord CYCLE id SET cyc TO 'Y' DEFAULT 'N' SELECT id, ord FROM tr")
    assert out.startswith("WITH RECURSIVE tr") and "CAST(code AS TEXT)" in out
    assert "SET __search_ord" in out and "USING __cycle_path" in out
    assert "row_number() OVER (ORDER BY __search_ord) AS ord" in out
    out = q("SELECT e.id, PRIOR e.name AS boss, LEVEL lv FROM emp e START WITH e.mgr IS NULL "
            "CONNECT BY PRIOR e.id = e.mgr")
    assert "NULL::text AS __prior1" in out and "(__hier.name)::text" in out and "e.__prior1 AS boss" in out


def test_view_quoting_read_only_methods_collections_and_loopback_link():
    t = PLSQLTranspiler(type_catalog=build_catalog({
        "MONEY_T": {"TYPE": "TYPE money_t AS OBJECT (amt NUMBER, MEMBER FUNCTION to_text RETURN VARCHAR2)",
                    "TYPE BODY": "x"}}))
    t.loopback_links = {"DR"}
    out = q('SELECT "LOAN_KIND", "ORDER", a.bal.to_text() AS b FROM acct@dr a, TABLE(a.tags) g '
            "WHERE g.column_value = 'X' WITH READ ONLY", t)
    assert "loan_kind" in out and '"order"' in out and "money_t__to_text(a.bal)" in out
    assert "FROM acct a" in out and "unnest(a.tags) AS g(column_value)" in out and "READ ONLY" not in out


def test_match_recognize_and_model_become_recursive_ctes():
    w = []
    out = convert_match_recognize(
        "SELECT * FROM (SELECT acc, d, amt FROM t) MATCH_RECOGNIZE (PARTITION BY acc ORDER BY d "
        "MEASURES FIRST(d) AS f, COUNT(*) AS n ONE ROW PER MATCH PATTERN (v{3,}) "
        "DEFINE v AS amt > 9000 AND d - FIRST(d) <= 7)", w)
    assert "WITH RECURSIVE __mr_src" in out and "ora_sub(r.d, s.d) <= 7" in out
    assert "WHERE w.__len >= 3" in out and "MATCH_RECOGNIZE" not in out
    out = convert_model(
        "SELECT a, y, b FROM (SELECT a, 0 AS y, p AS b, r FROM t) MODEL PARTITION BY (a) DIMENSION BY (y) "
        "MEASURES (b, r) RULES ITERATE (3) (b[ITERATION_NUMBER + 1] = b[ITERATION_NUMBER] * (1 + r[0]), "
        "r[ITERATION_NUMBER + 1] = r[0])", w)
    assert "WITH RECURSIVE __model_src" in out and "r.b * (1 + (SELECT b.r FROM __model_src b" in out
    assert "+ 3" in out and "MODEL" not in out.replace("__model", "")


def test_date_minus_date_is_days():
    out, notes = repair("SELECT TRUNC(SYSDATE) - ls.due_date AS d FROM loan_schedule ls",
                        {"loan_schedule": {"due_date": "timestamp without time zone"}})
    assert "ora_days_between(TRUNC(SYSDATE), ls.due_date)" in out and notes


# ── tables, types, indexes ──────────────────────────────────────────────────

def test_subtype_inherits_supertype_attributes():
    srcs = {"P_T": {"TYPE": "TYPE p_t AS OBJECT (ref_no VARCHAR2(30)) NOT FINAL"},
            "I_T": {"TYPE": "TYPE i_t UNDER p_t (birth DATE)"}}
    ddl = {n: st for n, st, _ in convert_oracle_types(srcs, "s")}
    assert "CREATE TYPE \"s\".i_t AS (ref_no VARCHAR(30), birth TIMESTAMP)" in ddl["I_T"][0]


def _mm():
    m = MetadataMigrator(None, None, "oracle", "postgres")
    m._pg_major = lambda: 17
    m._pg_version = lambda: 170000
    return m


def test_partial_unique_index_idiom_and_udt_columns():
    meta = FullTableMeta(schema="S", name="ACC", row_count=0, size_bytes=0,
                         columns=[ColumnMeta("ID", "NUMBER"), ColumnMeta("BAL", "MONEY_T", udt="MONEY_T"),
                                  ColumnMeta("LINK", "PARTY_T", udt="REF PARTY_T")],
                         indexes=[IndexMeta("UX", ["SYS_NC1$", "SYS_NC2$"], is_unique=True,
                                            expressions=['CASE  WHEN "OPEN"=\'Y\' THEN "ID" END ',
                                                         'CASE  WHEN "OPEN"=\'Y\' THEN "D" END '])])
    m = _mm()
    out = m.collect_all_sql(meta, "s", "acc")
    assert 'CREATE UNIQUE INDEX IF NOT EXISTS "idx_acc_ux" ON "s"."acc" ("id", "d") WHERE ("open"=\'Y\');' \
        in out["indexes"]
    ddl = m._build_create_table(meta, "s", "acc", None) if False else None
    assert m._udt_column_type(meta.columns[1], "s") == '"s".money_t'
    assert m._udt_column_type(meta.columns[2], "s") == '"s".party_t'


def test_generated_column_and_index_functions_are_immutable():
    assert MetadataMigrator._immutable("TO_CHAR(posting_date,'YYYY-MM')") == \
        "oracle_compat.ora_to_char_i(posting_date,'YYYY-MM')"
