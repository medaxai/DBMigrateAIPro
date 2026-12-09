"""DICT-01: Oracle data dictionary views (USER_* / ALL_* / DBA_*) in the
compatibility pack, answering from pg_catalog with Oracle's names and codes.

Found running SCOTT: DROP_IFEXISTS reads USER_OBJECTS and failed with
'relation "user_objects" does not exist'."""

import os

import pytest

from schema import compat_pack
from schema.dictionary_views import rewrite_dictionary_refs, statements, view_names
from schema.transpiler import PLSQLTranspiler


def test_every_view_has_user_all_and_dba_forms():
    names = view_names()
    for v in ("objects", "tables", "tab_columns", "tab_cols", "constraints", "cons_columns",
              "indexes", "ind_columns", "sequences", "views", "triggers", "source"):
        assert {f"user_{v}", f"all_{v}", f"dba_{v}"} <= set(names)
    sql = "\n".join(statements("oracle_compat"))
    assert 'CREATE OR REPLACE VIEW "oracle_compat".all_objects' in sql
    assert "upper(current_schema())" in sql


def test_pack_installs_the_views():
    assert any("all_tab_columns" in s for s in compat_pack.statements("oracle_compat"))


def test_sys_prefix_dropped_and_user_means_the_schema():
    w = []
    out = rewrite_dictionary_refs("SELECT COUNT(*) INTO n FROM SYS.ALL_TABLES WHERE OWNER = USER;", w)
    assert out == "SELECT COUNT(*) INTO n FROM ALL_TABLES WHERE OWNER = upper(current_schema());"
    assert w


def test_user_outside_dictionary_queries_is_left_alone():
    w = []
    src = "u := USER; SELECT 1 INTO n FROM user_objects WHERE object_name = 'X';"
    assert rewrite_dictionary_refs(src, w) == src and not w


def test_routine_reading_user_objects_converts():
    r = PLSQLTranspiler().transpile(
        "PROCEDURE p IS n NUMBER; BEGIN SELECT COUNT(*) INTO n FROM sys.user_objects "
        "WHERE object_type = 'TABLE'; END;")
    assert "FROM user_objects" in r.converted and "sys." not in r.converted


def test_view_reading_all_tab_columns_converts():
    r = PLSQLTranspiler().convert_query("SELECT table_name, column_name FROM SYS.ALL_TAB_COLUMNS WHERE owner = USER")
    assert "FROM ALL_TAB_COLUMNS WHERE owner = upper(current_schema())" in r.converted


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")

DROP_IFEXISTS = """PROCEDURE drop_ifexists (pv_type VARCHAR2, pv_table VARCHAR2) IS
  sql_text VARCHAR2(2000);
  CURSOR find_object (cv_type VARCHAR2, cv_table VARCHAR2) IS
    SELECT uo.object_name, uo.object_type FROM user_objects uo
     WHERE uo.object_name = UPPER(cv_table) AND uo.object_type = UPPER(cv_type);
BEGIN
  FOR i IN find_object(pv_type, pv_table) LOOP
    sql_text := 'DROP ' || i.object_type || ' ' || i.object_name;
    EXECUTE IMMEDIATE sql_text;
  END LOOP;
END;"""


@pytest.fixture
def pg():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    cur = conn.cursor()
    cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_dict_cp")
    assert compat_pack.install(cur, "dbm_dict_cp") == []
    cur.execute("CREATE SCHEMA dbm_dict01; SET LOCAL search_path TO dbm_dict01, dbm_dict_cp, public")
    cur.execute("""CREATE TABLE dept (deptno numeric(2) PRIMARY KEY, dname varchar(14) NOT NULL,
                     created timestamp, ts timestamp(3));
                   CREATE TABLE emp (empno int PRIMARY KEY, deptno numeric(2) REFERENCES dept,
                     sal numeric(7,2) CHECK (sal > 0));
                   CREATE INDEX emp_d ON emp (deptno DESC); CREATE SEQUENCE emp_seq;
                   CREATE VIEW v_emp AS SELECT * FROM emp""")
    try:
        yield cur
    finally:
        conn.rollback()
        conn.close()


def _rows(cur, q):
    cur.execute(q)
    return cur.fetchall()


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_views_answer_like_oracle(pg):
    assert _rows(pg, "SELECT object_name, object_type FROM user_objects WHERE object_type IN "
                     "('TABLE','VIEW','SEQUENCE') ORDER BY 1") == [
        ("DEPT", "TABLE"), ("EMP", "TABLE"), ("EMP_SEQ", "SEQUENCE"), ("V_EMP", "VIEW")]
    cols = _rows(pg, "SELECT column_name, data_type, data_length, data_precision, data_scale, nullable "
                     "FROM user_tab_columns WHERE table_name = 'DEPT' ORDER BY column_id")
    assert [tuple(None if x is None else (int(x) if not isinstance(x, str) else x) for x in r) for r in cols] == [
        ("DEPTNO", "NUMBER", 22, 2, 0, "N"), ("DNAME", "VARCHAR2", 14, None, None, "N"),
        ("CREATED", "DATE", 7, None, None, "Y"), ("TS", "TIMESTAMP(3)", 11, None, 3, "Y")]
    assert ("EMP_DEPTNO_FKEY", "R", "DEPT_PKEY") in _rows(
        pg, "SELECT constraint_name, constraint_type, r_constraint_name FROM user_constraints")
    assert _rows(pg, "SELECT column_name, descend FROM user_ind_columns WHERE index_name = 'EMP_D'") == [
        ("DEPTNO", "DESC")]
    # USER_x has no OWNER column (except USER_CONSTRAINTS / USER_CONS_COLUMNS, as in Oracle)
    pg.execute("SELECT * FROM user_tables LIMIT 0")
    assert pg.description[0].name == "table_name"
    pg.execute("SELECT * FROM user_constraints LIMIT 0")
    assert pg.description[0].name == "owner"
    assert _rows(pg, "SELECT count(*) FROM all_tables WHERE owner = 'DBM_DICT01'") == [(2,)]


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_disabled_constraint_is_listed_as_disabled(pg):
    pg.execute("SELECT ora_disable_constraint('emp', 'emp_sal_check')")
    assert _rows(pg, "SELECT status FROM user_constraints WHERE constraint_name = 'EMP_SAL_CHECK'") == [
        ("DISABLED",)]


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_drop_ifexists_routine(pg):
    sql = compat_pack.with_search_path(PLSQLTranspiler().transpile(DROP_IFEXISTS).converted, "dbm_dict01")
    pg.execute(sql.replace("oracle_compat", "dbm_dict_cp"))
    call = "CALL" if "CREATE OR REPLACE PROCEDURE" in sql else "SELECT"
    pg.execute(f"{call} drop_ifexists('view', 'v_emp')")
    pg.execute(f"{call} drop_ifexists('sequence', 'no_such')")      # nothing found: no error
    assert _rows(pg, "SELECT object_name FROM user_objects WHERE object_type IN ('VIEW','SEQUENCE')") == [
        ("EMP_SEQ",)]
