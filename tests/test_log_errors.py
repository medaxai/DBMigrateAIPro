"""SQL-15: DML error logging. Each failing row goes to the error table with
Oracle's ORA_ERR_* columns and the statement carries on; past REJECT LIMIT
(0 when omitted) the statement is undone and the row's own error raised."""

import os

import pytest

from schema import compat_pack
from schema.transpiler import PLSQLTranspiler


def conv(src):
    return PLSQLTranspiler().transpile(src)


def test_insert_select_becomes_a_row_loop():
    r = conv("PROCEDURE p IS BEGIN INSERT INTO emp (id, sal) SELECT id, sal FROM stage "
             "LOG ERRORS INTO err$_emp ('b7') REJECT LIMIT 10; END;")
    out = r.converted
    assert "REJECT LIMIT" not in out and "INTO STRICT" not in out
    assert "FOR __le_r IN SELECT * FROM (SELECT id, sal FROM stage) AS __le_q (id, sal) LOOP" in out
    assert "IF __le_n > 10 THEN" in out and "('b7')::text" in out


def test_default_table_name_and_limit_zero():
    out = conv("PROCEDURE p IS BEGIN DELETE FROM emp WHERE id < 5 LOG ERRORS; END;").converted
    assert "INSERT INTO ERR$emp" in out and "IF __le_n > 0 THEN" in out


def test_unlimited_has_no_limit_check():
    out = conv("PROCEDURE p IS BEGIN UPDATE emp SET sal = 0 LOG ERRORS INTO e REJECT LIMIT UNLIMITED; END;").converted
    assert "__le_n >" not in out and "WHEN SQLSTATE 'P0L01'" not in out


def test_returning_and_merge_are_reported():
    r = conv("PROCEDURE p IS n NUMBER; BEGIN DELETE FROM emp WHERE id = 1 RETURNING id INTO n "
             "LOG ERRORS INTO e; END;")
    assert any("LOG ERRORS not converted" in w for w in r.warnings)


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")

LOAD = """PROCEDURE load_emp (lim NUMBER) IS BEGIN
  INSERT INTO emp (id, name, sal)
    SELECT id, name, sal FROM stage ORDER BY id
    LOG ERRORS INTO err$_emp ('batch ' || lim) REJECT LIMIT 2;
END;"""

RAISE_ALL = """PROCEDURE raise_all IS BEGIN
  UPDATE emp SET sal = sal * 100 LOG ERRORS INTO err$_emp ('raise') REJECT LIMIT UNLIMITED;
  DELETE FROM emp WHERE id = 1 LOG ERRORS INTO err$_emp ('del') REJECT LIMIT UNLIMITED;
END;"""


@pytest.fixture
def pg():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    cur = conn.cursor()
    cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_le_cp")
    assert compat_pack.install(cur, "dbm_le_cp") == []
    cur.execute("CREATE SCHEMA dbm_le; SET LOCAL search_path TO dbm_le, dbm_le_cp, public")
    cur.execute("""CREATE TABLE emp (id int PRIMARY KEY, name varchar(5) NOT NULL, sal numeric(6,0) CHECK (sal >= 0));
                   CREATE TABLE child (emp_id int REFERENCES emp);
                   CREATE TABLE stage (id int, name text, sal numeric);
                   CREATE TABLE "err$_emp" ("ora_err_number$" numeric, "ora_err_mesg$" varchar(2000),
                     "ora_err_rowid$" text, "ora_err_optyp$" varchar(2), "ora_err_tag$" varchar(2000),
                     id varchar(4000), name varchar(4000), sal varchar(4000))""")
    for sql in (LOAD, RAISE_ALL):
        cur.execute(compat_pack.with_search_path(conv(sql).converted, "dbm_le").replace("oracle_compat", "dbm_le_cp"))
    try:
        yield cur
    finally:
        conn.rollback()
        conn.close()


def _rows(cur, q):
    cur.execute(q)
    return cur.fetchall()


live = pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")


@live
def test_live_within_the_limit(pg):
    pg.execute("INSERT INTO stage VALUES (1, 'ann', 10), (2, NULL, 20), (1, 'dup', 30), (4, 'carl', 40)")
    pg.execute("SELECT load_emp(1)")
    assert _rows(pg, "SELECT id, name FROM emp ORDER BY id") == [(1, "ann"), (4, "carl")]
    assert _rows(pg, 'SELECT "ora_err_number$"::int, "ora_err_optyp$", "ora_err_tag$", id, name, sal '
                     'FROM "err$_emp" ORDER BY "ora_err_number$"') == [
        (1, "I", "batch 1", "1", "dup", "30"),             # ORA-00001 unique constraint
        (1400, "I", "batch 1", "2", None, "20")]           # ORA-01400 cannot insert NULL


@live
def test_live_past_the_limit_undoes_the_statement_and_raises_the_rows_error(pg):
    psycopg2 = pytest.importorskip("psycopg2")
    pg.execute("INSERT INTO stage VALUES (1, 'ann', 10), (2, NULL, 20), (1, 'dup', 30), (3, 'bob', -5), "
               "(5, 'toolongname', 1)")
    pg.execute("SAVEPOINT caller")
    with pytest.raises(psycopg2.Error) as e:
        pg.execute("SELECT load_emp(2)")                       # 3rd bad row (CHECK) passes the limit of 2
    assert e.value.pgcode == "23514"
    pg.execute("ROLLBACK TO SAVEPOINT caller")
    assert _rows(pg, "SELECT count(*) FROM emp") == [(0,)]


@live
def test_live_update_and_delete_log_with_ctid(pg):
    pg.execute("INSERT INTO emp VALUES (1, 'a', 10), (2, 'b', 99999); INSERT INTO child VALUES (1)")
    pg.execute("SELECT raise_all()")
    assert _rows(pg, "SELECT id, sal::int FROM emp ORDER BY id") == [(1, 1000), (2, 99999)]   # 2 overflowed numeric(6,0)
    errs = _rows(pg, 'SELECT "ora_err_number$"::int, "ora_err_optyp$", "ora_err_tag$", id, '
                     '"ora_err_rowid$" IS NOT NULL FROM "err$_emp" ORDER BY "ora_err_optyp$"')
    assert errs == [(2292, "D", "del", "1", True), (1438, "U", "raise", "2", True)]
