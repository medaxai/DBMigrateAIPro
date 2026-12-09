"""SQL-14: INSERT ALL / INSERT FIRST -> one statement of data-modifying CTEs.

The live test runs both forms on PostgreSQL and checks which rows land in
which table against Oracle's rules: INSERT ALL tries every WHEN; INSERT
FIRST stops at the first true one; a NULL (unknown) condition is not true;
ELSE runs when no WHEN is true; the source query runs once."""

import os

import pytest

from schema.multi_insert import convert_multi_insert
from schema.transpiler import PLSQLTranspiler


def conv(sql):
    w = []
    return convert_multi_insert(sql, w), w


def test_unconditional_insert_all_from_dual():
    out, w = conv("INSERT ALL INTO dept (id) VALUES (1) INTO dept (id) VALUES (2) SELECT * FROM DUAL;")
    assert out == ("WITH __src AS (SELECT 1 AS __dual),\n"
                   "       __ins1 AS (INSERT INTO dept (id) SELECT 1 FROM __src)\n"
                   "  INSERT INTO dept (id) SELECT 2 FROM __src;")
    assert w and "INSERT ALL" in w[0]


def test_into_without_values_inserts_the_subquery_columns():
    out, _ = conv("INSERT ALL INTO a INTO b (x, y) SELECT id, name FROM emp;")
    assert "INSERT INTO a SELECT * FROM __src" in out
    assert "INSERT INTO b (x, y) SELECT * FROM __src;" in out


def test_insert_first_excludes_earlier_branches_null_safely():
    out, _ = conv("""INSERT FIRST
  WHEN sal > 3000 THEN INTO hi VALUES (id)
  WHEN sal > 1000 THEN INTO mid VALUES (id)
  ELSE INTO lo VALUES (id)
SELECT id, sal FROM emp;""")
    assert "INSERT INTO hi SELECT id FROM __src WHERE (sal > 3000))" in out
    assert "INSERT INTO mid SELECT id FROM __src WHERE (sal > 3000) IS NOT TRUE AND (sal > 1000))" in out
    assert "INSERT INTO lo SELECT id FROM __src WHERE (sal > 3000) IS NOT TRUE AND (sal > 1000) IS NOT TRUE;" in out


def test_insert_all_conditions_are_independent():
    out, _ = conv("""INSERT ALL WHEN sal > 3000 THEN INTO hi VALUES (id)
  WHEN sal > 1000 THEN INTO mid VALUES (id) SELECT id, sal FROM emp;""")
    assert "INSERT INTO mid SELECT id FROM __src WHERE (sal > 1000);" in out


def test_several_intos_in_one_branch_and_subqueries_in_parentheses():
    out, _ = conv("""INSERT ALL
  WHEN EXISTS (SELECT 1 FROM vip v WHERE v.id = s.id) THEN INTO a VALUES (id) INTO b VALUES (id, 'x''y')
  SELECT s.id FROM emp s;""")
    assert "__src AS (SELECT s.id FROM emp s)" in out
    assert out.count("WHERE (EXISTS (SELECT 1 FROM vip v WHERE v.id = s.id))") == 2
    assert "SELECT id, 'x''y' FROM __src" in out


def test_unrecognised_form_is_left_with_a_warning():
    src = "INSERT ALL WHEN CASE WHEN a THEN 1 END = 1 THEN INTO t VALUES (1) SELECT 1 a FROM DUAL;"
    out, w = conv(src)
    assert out == src and "not recognised" in w[0]


def test_rowcount_after_it_is_flagged():
    r = PLSQLTranspiler().transpile("""PROCEDURE p IS n NUMBER; BEGIN
  INSERT ALL INTO a VALUES (id) INTO b VALUES (id) SELECT id FROM emp;
  n := SQL%ROWCOUNT;
END;""")
    assert "INSERT ALL" not in r.converted
    assert any("counts only its last" in w for w in r.warnings)


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
@pytest.mark.parametrize("kind, want", [
    # INSERT ALL: 5000 goes to hi AND mid; NULL sal -> only ELSE
    ("ALL", {"hi": [1], "mid": [1, 2], "lo": [3, 4]}),
    # INSERT FIRST: 5000 stops at hi
    ("FIRST", {"hi": [1], "mid": [2], "lo": [3, 4]}),
])
def test_live_rows_land_where_oracle_puts_them(kind, want):
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_sql14")
        cur.execute("SET LOCAL search_path TO dbm_sql14")
        cur.execute("CREATE TABLE emp (id int, sal numeric)")
        cur.execute("INSERT INTO emp VALUES (1, 5000), (2, 2000), (3, 500), (4, NULL)")
        for t in ("hi", "mid", "lo"):
            cur.execute(f"CREATE TABLE {t} (id int)")
        cur.execute("CREATE TABLE runs (n int)")
        r = PLSQLTranspiler().transpile(f"""PROCEDURE load_bands IS BEGIN
  INSERT {kind}
    WHEN sal > 3000 THEN INTO hi VALUES (id)
    WHEN sal > 1000 THEN INTO mid VALUES (id)
    ELSE INTO lo VALUES (id)
  SELECT id, sal FROM emp;
END;""")
        cur.execute(r.converted)
        cur.execute("SELECT load_bands()")
        got = {}
        for t in ("hi", "mid", "lo"):
            cur.execute(f"SELECT id FROM {t} ORDER BY id")
            got[t] = [x[0] for x in cur.fetchall()]
        assert got == want
    finally:
        conn.rollback()
        conn.close()
