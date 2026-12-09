"""Oracle types/collections, (+) joins, CONNECT BY idioms and the statement
fixes found by the SCOTT code bench (scripts/code_bench.py)."""
from schema.outer_join import rewrite_outer_joins
from schema.transpiler import PLSQLTranspiler
from schema.type_converter import build_catalog, convert_oracle_types, parse_type

OBJ = 'TYPE "T_EMP_OBJ" AS OBJECT (id NUMBER(10) NULL, name VARCHAR2(130 byte) NOT NULL, hired DATE)'
TAB = 'TYPE "T_EMP_TAB" AS TABLE OF T_EMP_OBJ;'
SRCS = {"T_EMP_OBJ": {"TYPE": OBJ}, "T_EMP_TAB": {"TYPE": TAB}}


# ── type_converter ───────────────────────────────────────────────────────────

def test_parse_object_and_collection():
    o, t = parse_type(OBJ), parse_type(TAB)
    assert o.kind == "object" and [a for a, _ in o.attrs] == ["id", "name", "hired"]
    assert t.kind == "collection" and t.elem == "T_EMP_OBJ"
    assert parse_type("TYPE v AS VARRAY(10) OF VARCHAR2(20)").elem == "VARCHAR2(20)"


def test_types_created_in_dependency_order_and_rerunnable():
    out = list(convert_oracle_types({"T_EMP_TAB": {"TYPE": TAB}, "T_EMP_OBJ": {"TYPE": OBJ}}, "s"))
    assert [n for n, _, _ in out] == ["T_EMP_OBJ", "T_EMP_TAB"]
    obj_ddl, tab_ddl = out[0][1][0], out[1][1][0]
    assert 'CREATE TYPE "s".t_emp_obj AS (id NUMERIC(10), name VARCHAR(130), hired TIMESTAMP)' in obj_ddl
    assert 'CREATE DOMAIN "s".t_emp_tab AS t_emp_obj[]' in tab_ddl
    assert "duplicate_object" in obj_ddl            # a re-run keeps the type


def test_type_with_methods_is_created_and_flagged():
    src = {"T": {"TYPE": "TYPE T AS OBJECT (a NUMBER, MEMBER FUNCTION f RETURN NUMBER)",
                 "TYPE BODY": "TYPE BODY T AS ... END;"}}
    (name, ddl, note), (mname, mddl, mnote) = convert_oracle_types(src, "s")
    assert ddl and "(a NUMERIC)" in ddl[0] and "methods" in note
    # the methods are a separate entry (COL-10); this body has none to convert
    assert mname == "T (METHODS)" and not mddl and "no methods recognised" in mnote


# ── collections in routines ──────────────────────────────────────────────────

REPORT_FN = """FUNCTION fn_emps (p IN VARCHAR2) RETURN T_EMP_TAB AS
  v T_EMP_TAB;
BEGIN
  v := T_EMP_TAB();
  SELECT T_EMP_OBJ(e.id, e.name, e.hired) BULK COLLECT INTO v FROM emp e WHERE e.dept = p;
  RETURN v;
END;"""


def _tp():
    return PLSQLTranspiler(type_catalog=build_catalog(SRCS))


def test_collection_returning_function_becomes_setof():
    out = _tp().transpile(REPORT_FN).converted
    assert "RETURNS SETOF t_emp_obj" in out
    assert "v := '{}'::t_emp_tab;" in out
    assert "v := ARRAY(SELECT ROW(e.id, e.name, e.hired)::t_emp_obj FROM emp e WHERE e.dept = p);" in out
    assert "RETURN QUERY SELECT * FROM unnest(v); RETURN;" in out
    assert "BULK COLLECT" not in out.upper()


def test_collection_methods_and_element_access():
    src = """PROCEDURE p AS
  v T_EMP_TAB;
  n NUMBER;
BEGIN
  v.EXTEND;
  v(1).name := 'x';
  n := v.COUNT;
  IF v.EXISTS(2) THEN n := v(2).id; END IF;
  FOR i IN v.FIRST .. v.LAST LOOP NULL; END LOOP;
  v.DELETE;
END;"""
    out = _tp().transpile(src).converted
    assert "v := coalesce(v, '{}') || NULL::t_emp_obj;" in out
    assert "v[1].name := 'x';" in out
    assert "n := coalesce(cardinality(v), 0);" in out
    assert "((2) BETWEEN 1 AND coalesce(cardinality(v), 0))" in out
    assert "n := (v[2]).id;" in out
    assert "FOR i IN array_lower(v, 1) .. array_upper(v, 1) LOOP" in out
    assert "v := '{}';" in out


def test_table_of_function_call_in_from():
    src = """PROCEDURE p AS BEGIN
  INSERT INTO t SELECT * FROM TABLE(fn_emps('A'));
END;"""
    out = _tp().transpile(src).converted
    assert "FROM fn_emps('A')" in out and "TABLE(" not in out.upper()


# ── (+) joins ────────────────────────────────────────────────────────────────

def test_outer_join_chain_constant_filter_and_nested_block():
    q = ("select a.x from emp a, dept b, loc c, (select id from t1 x, t2 y where x.id = y.id(+)) s "
         "where a.dept = b.id(+) and b.loc = c.id(+) and c.kind(+) = 'X' "
         "and a.sal between 1 and 5 and s.id = a.id;")
    out, _ = rewrite_outer_joins(q)
    assert "(+)" not in out
    assert "LEFT JOIN t2 y ON x.id = y.id" in out
    assert "CROSS JOIN (select id" in out
    assert "LEFT JOIN dept b ON a.dept = b.id" in out
    assert "LEFT JOIN loc c ON b.loc = c.id AND c.kind = 'X'" in out
    assert "WHERE a.sal between 1 AND 5" in out and "AND s.id = a.id" in out


def test_outer_join_unknown_alias_is_left_alone():
    q = "select 1 from a, b where a.id = zz.id(+);"
    out, w = rewrite_outer_joins(q)
    assert out == q and any("by hand" in x for x in w)


# ── CONNECT BY idioms ────────────────────────────────────────────────────────

def test_connect_by_string_split():
    src = """PROCEDURE p (s IN VARCHAR2) AS BEGIN
  FOR r IN (SELECT TRIM(REGEXP_SUBSTR(s, '[^,]+', 1, LEVEL)) tok FROM dual
            CONNECT BY REGEXP_SUBSTR(s, '[^,]+', 1, LEVEL) IS NOT NULL) LOOP
    NULL;
  END LOOP;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "CONNECT BY" not in out.upper()
    # from DUAL: the split itself is the row source
    assert "FROM regexp_matches(s, '[^,]+', 'g') AS __split(tok)" in out
    assert "TRIM(__split.tok[1])" in out


def test_connect_by_string_split_over_a_table_uses_lateral():
    src = """PROCEDURE p AS BEGIN
  FOR r IN (SELECT REGEXP_SUBSTR(t.codes, '[^,]+', 1, LEVEL) c FROM cert t
            CONNECT BY INSTR(t.codes, ',', 1, LEVEL - 1) > 0) LOOP NULL; END LOOP;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "FROM cert t, LATERAL regexp_matches(t.codes, '[^,]+', 'g') AS __split(tok)" in out


def test_connect_by_level_row_generator():
    src = """PROCEDURE p AS n NUMBER; BEGIN
  SELECT COUNT(*) INTO n FROM (SELECT LEVEL lv FROM DUAL CONNECT BY LEVEL <= 10);
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "generate_series(1, 10) AS __gen(level)" in out and "CONNECT BY" not in out.upper()


# ── statement fixes ──────────────────────────────────────────────────────────

def test_trailing_comment_after_end_does_not_get_a_semicolon():
    src = "PROCEDURE p AS BEGIN NULL; END;\n/*\nexec p;\n*/"
    out = PLSQLTranspiler().transpile(src).converted
    assert "*/;" not in out and out.rstrip().endswith("$$;")


def test_insert_after_cursor_loop_select_gets_no_strict():
    src = """PROCEDURE p AS BEGIN
  FOR r IN (SELECT a FROM t) LOOP
    INSERT INTO u (a) VALUES (r.a);
  END LOOP;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "INTO STRICT u" not in out and "INSERT INTO u" in out


def test_cursor_declaration_order_and_params():
    src = """PROCEDURE p AS
  CURSOR c1 IS SELECT a FROM t;
  CURSOR c2 (p_id IN NUMBER DEFAULT 1) IS SELECT a FROM t WHERE id = p_id;
BEGIN NULL; END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "c1 CURSOR IS SELECT a FROM t;" in out
    assert "c2 CURSOR (p_id NUMERIC) IS" in out


def test_bare_procedure_call_gets_perform():
    src = """PROCEDURE p AS BEGIN
  other_proc(1, 'a');
  IF 1 = 1 THEN pkg.run(2); END IF;
  x := f(3);
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "PERFORM other_proc(1, 'a');" in out
    assert "THEN PERFORM pkg.run(2);" in out
    assert "x := f(3);" in out


def test_db_link_becomes_schema_qualified_foreign_table():
    r = PLSQLTranspiler().transpile(
        "PROCEDURE p AS n NUMBER; BEGIN SELECT COUNT(*) INTO n FROM hr.emp@REMOTE_DB e; END;")
    assert "FROM remote_db.emp e" in r.converted and "@" not in r.converted
    assert any("IMPORT FOREIGN SCHEMA" in w for w in r.warnings)
