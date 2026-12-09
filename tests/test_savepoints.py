"""TXN-03: SAVEPOINT / ROLLBACK TO inside routines.

Normal-flow forms become a sub-block that raises a private SQLSTATE to undo
its database work; execution continues after it and variables keep their
values (as after Oracle's ROLLBACK TO). Converted only when nothing in the
region runs after the rollback; otherwise a warning, not a guess.

Also a regression: a ROLLBACK TO inside IF ... THEN was taken for an
exception handler and silently dropped together with its SAVEPOINT."""

import os

import pytest

from schema.transpiler import PLSQLTranspiler

COND = """PROCEDURE raise_pay (lim NUMBER) IS n NUMBER; BEGIN
  INSERT INTO log_t VALUES (1);
  SAVEPOINT before_raise;
  UPDATE emp SET sal = sal * 2;
  SELECT SUM(sal) INTO n FROM emp;
  IF n > lim THEN
    ROLLBACK TO SAVEPOINT before_raise;
  ELSE
    INSERT INTO log_t VALUES (2);
  END IF;
  INSERT INTO log_t VALUES (3);
END;"""


def conv(src):
    return PLSQLTranspiler().transpile(src)


def test_unconditional_rollback_to():
    r = conv("PROCEDURE p IS BEGIN SAVEPOINT a; UPDATE emp SET sal = sal; ROLLBACK TO a; END;")
    assert "RAISE EXCEPTION USING ERRCODE = 'P0S01'" in r.converted
    assert "EXCEPTION WHEN SQLSTATE 'P0S01' THEN NULL;" in r.converted
    assert "SAVEPOINT" not in r.converted.replace("savepoint a'", "").replace("TO a\n", "")


def test_conditional_rollback_at_the_end_of_an_if_branch():
    out = conv(COND).converted
    block = out[out.index("INSERT INTO log_t VALUES (1);"):out.index("INSERT INTO log_t VALUES (3);")]
    assert "BEGIN" in block and "RAISE EXCEPTION USING ERRCODE = 'P0S01'" in block
    assert block.index("END IF;") < block.index("EXCEPTION WHEN SQLSTATE 'P0S01'")


def test_work_after_the_rollback_is_not_guessed():
    src = "PROCEDURE p IS BEGIN SAVEPOINT a; UPDATE emp SET sal = 1; IF 1=1 THEN ROLLBACK TO a; UPDATE emp SET sal = 2; END IF; END;"
    r = conv(src)
    assert "ROLLBACK TO a" in r.converted          # left as is (it fails loudly, not silently)
    assert any("not converted" in w for w in r.warnings)


def test_rollback_in_an_if_is_not_mistaken_for_a_handler():
    r = conv("PROCEDURE p IS BEGIN SAVEPOINT a; UPDATE emp SET sal = 1; IF 1=1 THEN ROLLBACK TO a; UPDATE emp SET sal = 2; END IF; END;")
    assert not any("around an exception handler dropped" in w for w in r.warnings)


def test_exception_handler_form_still_dropped():
    r = conv("""PROCEDURE p IS BEGIN
  BEGIN SAVEPOINT s; UPDATE emp SET sal = 0;
  EXCEPTION WHEN DUP_VAL_ON_INDEX THEN NULL; WHEN OTHERS THEN ROLLBACK TO s; END;
END;""")
    assert "SAVEPOINT" not in r.converted and "ROLLBACK" not in r.converted


def test_a_commit_inside_the_region_is_not_converted():
    r = conv("PROCEDURE p IS BEGIN SAVEPOINT a; UPDATE emp SET sal = 1; COMMIT; ROLLBACK TO a; END;")
    assert "P0S01" not in r.converted


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
@pytest.mark.parametrize("lim, sal, log", [
    (10 ** 6, [200, 400], [1, 2, 3]),     # under the limit: raise kept, ELSE ran
    (1, [100, 200], [1, 3]),              # over: the UPDATE is undone, work after the block runs
])
def test_live_rollback_to_matches_oracle(lim, sal, log):
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_txn03")
        cur.execute("SET LOCAL search_path TO dbm_txn03")
        cur.execute("CREATE TABLE emp (id int, sal numeric); INSERT INTO emp VALUES (1, 100), (2, 200)")
        cur.execute("CREATE TABLE log_t (step int)")
        r = conv(COND)
        cur.execute(r.converted)
        call = "CALL" if "CREATE OR REPLACE PROCEDURE" in r.converted else "SELECT"
        cur.execute(f"{call} raise_pay({lim})")
        cur.execute("SELECT sal FROM emp ORDER BY id")
        assert [int(x[0]) for x in cur.fetchall()] == sal
        cur.execute("SELECT step FROM log_t ORDER BY step")
        assert [x[0] for x in cur.fetchall()] == log
    finally:
        conn.rollback()
        conn.close()
