"""JOIN-06: SYS_CONNECT_BY_PATH / CONNECT_BY_ROOT / CONNECT_BY_ISLEAF in a
CONNECT BY query become columns carried by the recursive CTE.

The live test runs the converted routine on PostgreSQL and checks every row
against what Oracle returns for the same tree (Oracle semantics: the path
starts with the separator, a NULL value adds an empty segment, the root
value is copied down, leaves are rows with no children)."""

import os
import re

import pytest

from schema.transpiler import PLSQLTranspiler

QUERY = """FUNCTION org_paths RETURN VARCHAR2 IS s VARCHAR2(4000) := '>'; BEGIN
  FOR x IN (SELECT e.name, LEVEL lvl, SYS_CONNECT_BY_PATH(name, '/') path,
                   CONNECT_BY_ROOT e.name top, CONNECT_BY_ISLEAF leaf
              FROM emp e START WITH e.mgr IS NULL
            CONNECT BY PRIOR e.id = e.mgr ORDER SIBLINGS BY name) LOOP
    s := s || x.path || '|' || x.top || '|' || x.leaf || '|' || x.lvl || ';';
  END LOOP;
  RETURN s;
END;"""


def _convert(src):
    return PLSQLTranspiler().transpile(src)


def test_pseudo_functions_become_carried_columns():
    r = _convert(QUERY)
    out = r.converted
    assert "SYS_CONNECT_BY_PATH" not in out and "CONNECT_BY_ROOT" not in out
    assert "CONNECT_BY_ISLEAF" not in out and "CONNECT BY" not in out
    # anchor starts the path, the recursive arm appends; NULL-safe via concat()
    assert "concat('/', e.name) AS __sys_path1" in out
    assert "__hier.__sys_path1 || concat('/', e.name)" in out
    assert "e.name AS __root1" in out and "__hier.__root1" in out
    assert "e.__root1 top" in out
    assert "WHERE __child.mgr = e.id) THEN 0 ELSE 1 END) leaf" in out
    assert any("SYS_CONNECT_BY_PATH" in w for w in r.warnings)


def test_bare_columns_in_the_path_expression_are_qualified():
    src = """PROCEDURE p IS BEGIN
  FOR x IN (SELECT SYS_CONNECT_BY_PATH(ename || ':' || TO_CHAR(id), '>') p FROM emp
            START WITH mgr IS NULL CONNECT BY PRIOR id = mgr) LOOP NULL; END LOOP;
END;"""
    out = _convert(src).converted
    # in the recursive arm both emp and __hier have these columns: must be qualified
    # (Oracle's NULL-tolerant || inside is concat: schema/null_concat.py)
    assert "concat('>', concat(ora_str(emp.ename), ':', TO_CHAR(emp.id)))" in out, out


def test_connect_by_root_in_parentheses_and_repeated():
    src = """PROCEDURE p IS BEGIN
  FOR x IN (SELECT CONNECT_BY_ROOT(name) a, CONNECT_BY_ROOT name b FROM emp
            START WITH mgr IS NULL CONNECT BY PRIOR id = mgr) LOOP NULL; END LOOP;
END;"""
    out = _convert(src).converted
    assert out.count("AS __root1") == 1 and "__root2" not in out
    assert "emp.__root1 a, emp.__root1 b" in out


def test_iscycle_is_reported_not_guessed():
    src = """PROCEDURE p IS BEGIN
  FOR x IN (SELECT name, CONNECT_BY_ISCYCLE c FROM emp START WITH mgr IS NULL
            CONNECT BY NOCYCLE PRIOR id = mgr) LOOP NULL; END LOOP;
END;"""
    assert any("CONNECT_BY_ISCYCLE" in w for w in _convert(src).warnings)


def test_loop_record_declaration_does_not_swallow_a_same_line_begin():
    """Regression: 'IS s VARCHAR2(10); BEGIN' on one line. The added
    'x RECORD;  -- implicit ...' comment swallowed the rest of the line,
    BEGIN included, so the routine did not compile."""
    src = "FUNCTION f RETURN NUMBER IS n NUMBER := 0; BEGIN FOR x IN (SELECT 1 a FROM dual) LOOP n := n + x.a; END LOOP; RETURN n; END;"
    out = _convert(src).converted
    line = next(l for l in out.splitlines() if "implicit in Oracle's cursor FOR loop" in l)
    assert line.rstrip().endswith("cursor FOR loop")
    assert re.search(r"(?m)^\s*n NUMERIC := 0;", out) and re.search(r"(?m)^\s*BEGIN\b|; BEGIN\b", out)


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_results_match_oracle():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    from tests.live_compat import install_compat
    compat = install_compat(conn)          # as a migration installs it
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_join06")
        cur.execute(f"SET LOCAL search_path TO dbm_join06, {compat}")
        cur.execute("CREATE TABLE emp (id int PRIMARY KEY, name varchar(20), mgr int)")
        cur.execute("INSERT INTO emp VALUES (1,'KING',NULL),(2,'JONES',1),(3,'SCOTT',2),"
                    "(4,'BLAKE',1),(5,NULL,4),(6,'SMITH',NULL)")
        cur.execute(_convert(QUERY).converted)
        cur.execute("SELECT org_paths()")
        got = cur.fetchone()[0]
        # Oracle: depth-first, siblings ordered by name; NULL name -> empty segment
        want = (">/KING|KING|0|1;/KING/BLAKE|KING|0|2;/KING/BLAKE/|KING|1|3;"
                "/KING/JONES|KING|0|2;/KING/JONES/SCOTT|KING|1|3;/SMITH|SMITH|1|1;")
        assert got == want
    finally:
        conn.rollback()
        conn.close()
