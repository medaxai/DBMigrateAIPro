"""Views get the same rewrites as routines: hierarchical CONNECT BY (with
SYS_CONNECT_BY_PATH / CONNECT_BY_ROOT / CONNECT_BY_ISLEAF), PIVOT and UNPIVOT.

Before this, a view's text (which has no ';') never matched the
hierarchical rewrite, so every CONNECT BY view was left unconverted, and
PIVOT/UNPIVOT were not tried at all. The live test creates each view on
PostgreSQL and checks its rows against Oracle's result for the same data."""

import os

import pytest

from schema.transpiler import PLSQLTranspiler
from schema.view_converter import view_ddl

ORG = ("SELECT e.name, LEVEL lvl, SYS_CONNECT_BY_PATH(e.name, '/') path, CONNECT_BY_ROOT e.name top, "
       "CONNECT_BY_ISLEAF leaf FROM emp e START WITH e.mgr IS NULL CONNECT BY PRIOR e.id = e.mgr "
       "ORDER SIBLINGS BY e.name")
PIV = ("SELECT * FROM (SELECT dept, job, sal FROM emp) "
       "PIVOT (SUM(sal) FOR job IN ('CLERK' AS clerk, 'MANAGER' AS mgr))")
UNP = "SELECT id, qtr, amt FROM sales UNPIVOT (amt FOR qtr IN (q1 AS 'Q1', q2 AS 'Q2'))"


@pytest.mark.parametrize("text, gone", [
    ("SELECT name, LEVEL lvl FROM emp START WITH mgr IS NULL CONNECT BY PRIOR id = mgr", "CONNECT BY"),
    (ORG, "SYS_CONNECT_BY_PATH"), (PIV, "PIVOT ("), (UNP, "UNPIVOT"),
])
def test_view_text_is_rewritten(text, gone):
    r = PLSQLTranspiler().convert_query(text)
    assert gone not in r.converted
    assert not r.converted.rstrip().endswith(";")        # a view body takes no ';'
    assert not any("could not be rewritten" in w for w in r.warnings)


def test_view_with_a_trailing_semicolon_still_converts():
    r = PLSQLTranspiler().convert_query(
        "SELECT name FROM emp START WITH mgr IS NULL CONNECT BY PRIOR id = mgr;")
    assert "WITH RECURSIVE" in r.converted and not r.converted.rstrip().endswith(";")


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_views_match_oracle():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_views")
        cur.execute("SET LOCAL search_path TO dbm_views")
        cur.execute("CREATE TABLE emp (id int, name text, mgr int, dept int, job text, sal numeric)")
        cur.execute("INSERT INTO emp VALUES (1,'KING',NULL,10,'MANAGER',900),(2,'JONES',1,10,'CLERK',100),"
                    "(3,'SCOTT',2,20,'CLERK',120),(4,'BLAKE',1,10,'CLERK',150)")
        cur.execute("CREATE TABLE sales (id int, q1 numeric, q2 numeric)")
        cur.execute("INSERT INTO sales VALUES (1, 10, NULL), (2, 5, 7)")
        for name, text, cols in (("V_ORG", ORG, ["NAME", "LVL", "PATH", "TOP", "LEAF"]),
                                 ("V_PIV", PIV, ["DEPT", "CLERK", "MGR"]),
                                 ("V_UNP", UNP, ["ID", "QTR", "AMT"])):
            ddl, _ = view_ddl(name, text, cols, "dbm_views")
            cur.execute(ddl)
        cur.execute("SELECT * FROM v_org")
        assert cur.fetchall() == [("KING", 1, "/KING", "KING", 0), ("BLAKE", 2, "/KING/BLAKE", "KING", 1),
                                  ("JONES", 2, "/KING/JONES", "KING", 0),
                                  ("SCOTT", 3, "/KING/JONES/SCOTT", "KING", 1)]
        cur.execute("SELECT * FROM v_piv ORDER BY dept")
        assert cur.fetchall() == [(10, 250, 900), (20, 120, None)]
        cur.execute("SELECT * FROM v_unp ORDER BY id, qtr")
        assert cur.fetchall() == [(1, "Q1", 10), (2, "Q1", 5), (2, "Q2", 7)]
    finally:
        conn.rollback()
        conn.close()
