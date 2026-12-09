"""COL-10: object type methods become <type>__<method> functions; calls on
variables of the type are rewritten. A member procedure returns the changed
object (SELF is IN OUT in Oracle)."""

import os

import pytest

from schema import compat_pack
from schema.transpiler import PLSQLTranspiler
from schema.type_converter import build_catalog, convert_oracle_types

SPEC = """TYPE emp_t AS OBJECT (id NUMBER, sal NUMBER,
  MEMBER FUNCTION annual RETURN NUMBER,
  MEMBER FUNCTION plus (p NUMBER) RETURN NUMBER,
  MEMBER PROCEDURE raise_by (p NUMBER),
  STATIC FUNCTION make (i NUMBER, s NUMBER) RETURN emp_t,
  MAP MEMBER FUNCTION key RETURN NUMBER,
  CONSTRUCTOR FUNCTION emp_t (i NUMBER) RETURN SELF AS RESULT)"""

BODY = """TYPE BODY emp_t AS
  MEMBER FUNCTION annual RETURN NUMBER IS BEGIN RETURN sal * 12; END annual;
  MEMBER FUNCTION plus (p NUMBER) RETURN NUMBER IS BEGIN RETURN SELF.annual() + p; END plus;
  MEMBER PROCEDURE raise_by (p NUMBER) IS
  BEGIN
    IF p <= 0 THEN RETURN; END IF;
    sal := sal + p;
  END raise_by;
  STATIC FUNCTION make (i NUMBER, s NUMBER) RETURN emp_t IS BEGIN RETURN emp_t(i, s); END make;
  MAP MEMBER FUNCTION key RETURN NUMBER IS BEGIN RETURN id; END key;
  CONSTRUCTOR FUNCTION emp_t (i NUMBER) RETURN SELF AS RESULT IS BEGIN id := i; sal := 0; RETURN; END;
END;"""

TYPES = {"EMP_T": {"TYPE": SPEC, "TYPE BODY": BODY}}

USE = """FUNCTION pay_report (n NUMBER) RETURN VARCHAR2 IS
  e emp_t := emp_t.make(1, 100);
BEGIN
  e.raise_by(n);
  e.raise_by(-5);
  RETURN e.annual() || '/' || e.plus(1) || '/' || e.key;
END;"""


def converted():
    return {n: (st, note) for n, st, note in convert_oracle_types(TYPES, "dbm_col10")}


def test_methods_become_functions():
    out = converted()
    sql = "\n".join(out["EMP_T (METHODS)"][0])
    assert "FUNCTION emp_t__annual(SELF EMP_T)" in sql and "RETURN SELF.sal * 12;" in sql
    assert "FUNCTION emp_t__raise_by(SELF EMP_T, p NUMERIC)" in sql and "RETURNS EMP_T" in sql
    assert "RETURN SELF;" in sql and "SELF.sal := SELF.sal + p;" in sql
    assert "emp_t__make(i NUMERIC, s NUMERIC)" in sql and "END annual" not in sql
    note = out["EMP_T (METHODS)"][1]
    assert "constructor is not converted" in note and "MAP method" in note


def test_calls_are_rewritten():
    r = PLSQLTranspiler(type_catalog=build_catalog(TYPES)).transpile(USE)
    out = r.converted
    assert "emp_t__make(1, 100)" in out
    assert "e := emp_t__raise_by(e, n);" in out
    assert "emp_t__annual(e)" in out and "emp_t__plus(e, 1)" in out and "emp_t__key(e)" in out


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_methods_behave_like_oracle():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_col10_cp")
        assert compat_pack.install(cur, "dbm_col10_cp") == []
        cur.execute("CREATE SCHEMA dbm_col10; SET LOCAL search_path TO dbm_col10, dbm_col10_cp, public")
        for n, stmts, _ in convert_oracle_types(TYPES, "dbm_col10"):
            for s in stmts:
                cur.execute(s.replace("oracle_compat", "dbm_col10_cp"))
        use = PLSQLTranspiler(type_catalog=build_catalog(TYPES)).transpile(USE).converted
        cur.execute(compat_pack.with_search_path(use, "dbm_col10").replace("oracle_compat", "dbm_col10_cp"))
        cur.execute("SELECT pay_report(20)")
        # sal 100 -> 120 (raise_by(-5) returns early, unchanged): annual 1440, plus(1) 1441, key 1
        assert cur.fetchone()[0] == "1440/1441/1"
    finally:
        conn.rollback()
        conn.close()
