"""DBMS-06: DBMS_SQL cursors become PL/pgSQL dynamic SQL (EXECUTE ... USING,
OPEN ... FOR EXECUTE + FETCH), placeholders bound by name at run time.
Converted only for the exact OPEN/PARSE/BIND/DEFINE/EXECUTE/FETCH/CLOSE
shapes; anything else is left as written with a warning."""

import os

import pytest

from schema import compat_pack
from schema.transpiler import PLSQLTranspiler

DEL = """PROCEDURE del_rows (t VARCHAR2, k NUMBER, n OUT NUMBER) IS c INTEGER; BEGIN
  c := DBMS_SQL.OPEN_CURSOR;
  DBMS_SQL.PARSE(c, 'DELETE FROM ' || t || ' WHERE id > :k AND tag <> '':k''', DBMS_SQL.NATIVE);
  DBMS_SQL.BIND_VARIABLE(c, ':k', k);
  n := DBMS_SQL.EXECUTE(c);
  DBMS_SQL.CLOSE_CURSOR(c);
EXCEPTION WHEN OTHERS THEN
  IF DBMS_SQL.IS_OPEN(c) THEN DBMS_SQL.CLOSE_CURSOR(c); END IF;
  RAISE;
END;"""

NAMES = """FUNCTION names_of (t VARCHAR2, lo NUMBER) RETURN VARCHAR2 IS
  c INTEGER := DBMS_SQL.OPEN_CURSOR; r INTEGER; v_id NUMBER; v_nm VARCHAR2(30); acc VARCHAR2(4000) := '-';
BEGIN
  DBMS_SQL.PARSE(c, 'SELECT id, tag FROM ' || t || ' WHERE id >= :lo AND id::text <> ''x'' ORDER BY id', DBMS_SQL.NATIVE);
  DBMS_SQL.BIND_VARIABLE(c, 'lo', lo);
  DBMS_SQL.DEFINE_COLUMN(c, 1, v_id);
  DBMS_SQL.DEFINE_COLUMN(c, 2, v_nm, 30);
  r := DBMS_SQL.EXECUTE(c);
  LOOP
    EXIT WHEN DBMS_SQL.FETCH_ROWS(c) = 0;
    DBMS_SQL.COLUMN_VALUE(c, 1, v_id);
    DBMS_SQL.COLUMN_VALUE(c, 2, v_nm);
    acc := acc || v_id || '=' || v_nm || ',';
  END LOOP;
  DBMS_SQL.CLOSE_CURSOR(c);
  RETURN acc;
END;"""

LOOP_BIND = """PROCEDURE add_rows (n NUMBER) IS c INTEGER; r INTEGER; BEGIN
  c := DBMS_SQL.OPEN_CURSOR;
  DBMS_SQL.PARSE(c, 'INSERT INTO t_dsql (id, tag) VALUES (:i, :g)', DBMS_SQL.NATIVE);
  FOR i IN 1 .. n LOOP
    DBMS_SQL.BIND_VARIABLE(c, ':i', 100 + i);
    DBMS_SQL.BIND_VARIABLE(c, ':g', 'L' || i);
    r := DBMS_SQL.EXECUTE(c);
  END LOOP;
  DBMS_SQL.CLOSE_CURSOR(c);
END;"""

DDL = """PROCEDURE mk (nm VARCHAR2) IS c INTEGER; r INTEGER; BEGIN
  c := DBMS_SQL.OPEN_CURSOR;
  DBMS_SQL.PARSE(c, 'CREATE TABLE ' || nm || ' (x INT)', DBMS_SQL.NATIVE);
  r := DBMS_SQL.EXECUTE(c);
  DBMS_SQL.CLOSE_CURSOR(c);
END;"""


def conv(src):
    return PLSQLTranspiler().transpile(src)


def test_dml_sequence_becomes_execute_using():
    r = conv(DEL)
    assert "DBMS_SQL." not in r.converted
    assert "EXECUTE ora_sql_binds(__dsql_c, ARRAY['k']::text[]) USING k;" in r.converted
    assert "GET DIAGNOSTICS n = ROW_COUNT;" in r.converted and "IF (c IS NOT NULL) THEN" in r.converted


def test_query_sequence_becomes_open_for_execute_and_fetch():
    out = conv(NAMES).converted
    assert "OPEN __dcur_c FOR EXECUTE ora_sql_binds(__dsql_c, ARRAY['lo']::text[]) USING lo;" in out
    assert "FETCH __dcur_c INTO v_id, v_nm; EXIT WHEN NOT FOUND;" in out
    assert "COLUMN_VALUE" not in out and "__dcur_c REFCURSOR;" in out


def test_while_and_if_fetch_forms():
    src = NAMES.replace("LOOP\n    EXIT WHEN DBMS_SQL.FETCH_ROWS(c) = 0;", "WHILE DBMS_SQL.FETCH_ROWS(c) > 0 LOOP")
    assert "LOOP FETCH __dcur_c INTO v_id, v_nm; EXIT WHEN NOT FOUND;" in conv(src).converted
    src = NAMES.replace("LOOP\n    EXIT WHEN DBMS_SQL.FETCH_ROWS(c) = 0;", "IF DBMS_SQL.FETCH_ROWS(c) > 0 THEN") \
               .replace("END LOOP;", "END IF;")
    assert "FETCH __dcur_c INTO v_id, v_nm; IF FOUND THEN" in conv(src).converted


def test_bind_in_a_branch_the_execute_does_not_share_is_not_guessed():
    src = DEL.replace("DBMS_SQL.BIND_VARIABLE(c, ':k', k);", "IF k > 0 THEN DBMS_SQL.BIND_VARIABLE(c, ':k', k); END IF;")
    r = conv(src)
    assert "DBMS_SQL.PARSE" in r.converted and any("DBMS_SQL not converted" in w for w in r.warnings)


def test_value_changed_after_bind_is_not_guessed():
    src = DEL.replace("n := DBMS_SQL.EXECUTE(c);", "k := k + 1; n := DBMS_SQL.EXECUTE(c);")
    r = conv(src)
    assert any("changes before EXECUTE" in w for w in r.warnings)


def test_describe_columns_is_not_guessed():
    r = conv("PROCEDURE p IS c INTEGER; n INTEGER; d DBMS_SQL.DESC_TAB; BEGIN c := DBMS_SQL.OPEN_CURSOR; "
             "DBMS_SQL.PARSE(c, 'SELECT 1 FROM dual', DBMS_SQL.NATIVE); DBMS_SQL.DESCRIBE_COLUMNS(c, n, d); END;")
    assert any("DESCRIBE_COLUMNS" in w for w in r.warnings)


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.fixture
def pg():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    cur = conn.cursor()
    cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_dsql_cp")
    assert compat_pack.install(cur, "dbm_dsql_cp") == []
    cur.execute("CREATE SCHEMA dbm_dsql; SET LOCAL search_path TO dbm_dsql, dbm_dsql_cp, public")
    cur.execute("CREATE TABLE t_dsql (id numeric, tag text); "
                "INSERT INTO t_dsql SELECT g, 'n' || g FROM generate_series(1, 5) g; "
                "INSERT INTO t_dsql VALUES (9, ':k')")
    try:
        yield cur
    finally:
        conn.rollback()
        conn.close()


def _create(cur, src):
    sql = compat_pack.with_search_path(conv(src).converted, "dbm_dsql").replace("oracle_compat", "dbm_dsql_cp")
    cur.execute(sql)
    return "CALL" if "CREATE OR REPLACE PROCEDURE" in sql else "SELECT"


live = pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")


@live
def test_live_delete_with_bind_counts_rows_and_skips_quoted_placeholder(pg):
    _create(pg, DEL)
    pg.execute("SELECT del_rows('t_dsql', 3)")
    assert pg.fetchone()[0] == 2                          # ids 4, 5 — the ':k' row is kept by its tag
    pg.execute("SELECT count(*) FROM t_dsql")
    assert pg.fetchone()[0] == 4


@live
def test_live_query_fetch_loop(pg):
    _create(pg, NAMES)
    pg.execute("SELECT names_of('t_dsql', 4)")
    assert pg.fetchone()[0] == "-4=n4,5=n5,9=:k,"


@live
def test_live_rebinding_inside_a_loop(pg):
    call = _create(pg, LOOP_BIND)
    pg.execute(f"{call} add_rows(3)")
    pg.execute("SELECT id, tag FROM t_dsql WHERE id > 100 ORDER BY id")
    assert [(int(a), b) for a, b in pg.fetchall()] == [(101, "L1"), (102, "L2"), (103, "L3")]


@live
def test_live_ddl_runs_once_at_parse(pg):
    call = _create(pg, DDL)
    pg.execute(f"{call} mk('t_made')")                    # a second CREATE would fail: it ran once
    pg.execute("SELECT to_regclass('dbm_dsql.t_made') IS NOT NULL")
    assert pg.fetchone()[0]


@live
def test_live_binds_function(pg):
    pg.execute("SELECT ora_sql_binds('a = :x AND b = '':x'' AND c = :Y::int /* :x */ -- :y', ARRAY['x','y'])")
    assert pg.fetchone()[0] == "a = $1 AND b = ':x' AND c = $2::int /* :x */ -- :y"
