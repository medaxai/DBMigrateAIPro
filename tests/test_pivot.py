"""SQL-11: PIVOT -> aggregates with FILTER grouped by the source's other
columns; UNPIVOT -> CROSS JOIN LATERAL (VALUES ...).

The live tests run the converted SQL on PostgreSQL and compare with the
result Oracle gives for the same data (implicit GROUP BY, COUNT of no rows
= 0, SUM of no rows = NULL, EXCLUDE NULLS by default)."""

import os

import pytest

from schema.pivot import convert_pivots, select_list_names
from schema.transpiler import PLSQLTranspiler


def conv(sql):
    w = []
    return convert_pivots(sql, w), w


def test_pivot_groups_by_the_other_source_columns():
    out, w = conv("SELECT * FROM (SELECT dept, job, sal FROM emp) "
                  "PIVOT (SUM(sal) FOR job IN ('CLERK' AS clerk, 'MANAGER' mgr)) ORDER BY dept;")
    assert out == ("SELECT * FROM (SELECT dept, SUM(sal) FILTER (WHERE job = 'CLERK') AS clerk, "
                   "SUM(sal) FILTER (WHERE job = 'MANAGER') AS mgr "
                   "FROM (SELECT dept, job, sal FROM emp) __pv GROUP BY dept) __pivot ORDER BY dept;")
    assert "PIVOT rewritten" in w[0]


def test_pivot_column_names_follow_oracle():
    out, _ = conv("SELECT * FROM (SELECT dept, job, sal FROM emp) "
                  "PIVOT (SUM(sal) AS s, COUNT(*) AS n FOR job IN ('CLERK' c, 'MANAGER')) p;")
    assert "AS c_s" in out and "AS c_n" in out
    assert "AS \"'MANAGER'_S\"" in out and "AS \"'MANAGER'_N\"" in out
    assert out.endswith(") p;")
    out, _ = conv("SELECT * FROM (SELECT e.dept, e.sal FROM emp e) PIVOT (MAX(sal) FOR dept IN (10, 20));")
    assert 'AS "10"' in out and "GROUP BY" not in out          # nothing left to group by


def test_pivot_over_a_bare_table_is_explained_not_guessed():
    src = "SELECT * FROM emp PIVOT (SUM(sal) FOR dept IN (10, 20));"
    out, w = conv(src)
    assert out == src and "groups by every column" in w[0] and len(w) == 1


def test_pivot_xml_is_reported():
    src = "SELECT * FROM (SELECT a, b FROM t) PIVOT XML (SUM(a) FOR b IN (ANY));"
    out, w = conv(src)
    assert out == src and "PIVOT XML" in w[0]


def test_unpivot_default_excludes_nulls_and_labels_upper_case():
    out, w = conv("SELECT id, qtr, amt FROM sales UNPIVOT (amt FOR qtr IN (q1 AS 'Q1', q2 AS 'Q2', q3));")
    assert "(VALUES ('Q1', __s.q1), ('Q2', __s.q2), ('Q3', __s.q3)) AS __u(qtr, amt)" in out
    assert "WHERE __u.amt IS NOT NULL" in out and "__s.*" in out


def test_unpivot_include_nulls_and_known_column_list():
    out, _ = conv("SELECT * FROM (SELECT id, region, q1, q2 FROM sales) "
                  "UNPIVOT INCLUDE NULLS (amt FOR qtr IN (q1, q2)) u WHERE id > 0;")
    assert out.startswith("SELECT * FROM (SELECT __s.id, __s.region, __u.qtr, __u.amt FROM")
    assert "IS NOT NULL" not in out and out.endswith(") u WHERE id > 0;")


def test_unpivot_star_over_a_table_is_explained():
    src = "SELECT * FROM sales UNPIVOT (amt FOR qtr IN (q1, q2));"
    out, w = conv(src)
    assert out == src and "SELECT *" in w[0]


def test_select_list_names():
    assert select_list_names("SELECT a, t.b, c + 1 AS d, e f FROM x") == ["a", "b", "d", "f"]
    assert select_list_names("SELECT a, t.* FROM x") is None
    assert select_list_names("SELECT a || b FROM x") is None


def test_inside_plsql():
    r = PLSQLTranspiler().transpile("""PROCEDURE p IS BEGIN
  FOR r IN (SELECT * FROM (SELECT dept, job, sal FROM emp) PIVOT (SUM(sal) FOR job IN ('CLERK' c)))
  LOOP NULL; END LOOP;
END;""")
    assert "PIVOT" not in r.converted and "FILTER (WHERE job = 'CLERK') AS c" in r.converted


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.fixture
def cur():
    if not DSN:
        pytest.skip("DBMIGRATE_PG_TEST_DSN not set")
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    c = conn.cursor()
    c.execute("CREATE SCHEMA IF NOT EXISTS dbm_sql11")
    c.execute("SET LOCAL search_path TO dbm_sql11")
    c.execute("CREATE TABLE emp (id int, dept int, job text, sal numeric)")
    c.execute("INSERT INTO emp VALUES (1,10,'CLERK',100),(2,10,'CLERK',150),(3,10,'MANAGER',900),"
              "(4,20,'CLERK',120),(5,30,'ANALYST',700)")
    c.execute("CREATE TABLE sales (id int, region text, q1 numeric, q2 numeric)")
    c.execute("INSERT INTO sales VALUES (1,'N',10,NULL),(2,'S',NULL,NULL)")
    try:
        yield c
    finally:
        conn.rollback()
        conn.close()


def test_live_pivot_matches_oracle(cur):
    out, _ = conv("SELECT * FROM (SELECT dept, job, sal FROM emp) "
                  "PIVOT (SUM(sal) AS s, COUNT(*) AS n FOR job IN ('CLERK' c, 'MANAGER' m)) ORDER BY dept")
    cur.execute(out)
    assert [d[0] for d in cur.description] == ["dept", "c_s", "c_n", "m_s", "m_n"]
    # Oracle: dept 30 has no CLERK/MANAGER rows -> SUM NULL, COUNT 0
    assert cur.fetchall() == [(10, 250, 2, 900, 1), (20, 120, 1, None, 0), (30, None, 0, None, 0)]


def test_live_unpivot_matches_oracle(cur):
    out, _ = conv("SELECT id, qtr, amt FROM sales UNPIVOT (amt FOR qtr IN (q1, q2)) ORDER BY id, qtr")
    cur.execute(out)
    assert cur.fetchall() == [(1, "Q1", 10)]               # EXCLUDE NULLS: the NULL cells drop
    out, _ = conv("SELECT * FROM (SELECT id, region, q1, q2 FROM sales) "
                  "UNPIVOT INCLUDE NULLS (amt FOR qtr IN (q1, q2)) ORDER BY id, qtr")
    cur.execute(out)
    assert [d[0] for d in cur.description] == ["id", "region", "qtr", "amt"]
    assert cur.fetchall() == [(1, "N", "Q1", 10), (1, "N", "Q2", None),
                              (2, "S", "Q1", None), (2, "S", "Q2", None)]
