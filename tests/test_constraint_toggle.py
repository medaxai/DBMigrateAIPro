"""SEM-13: EXECUTE IMMEDIATE 'ALTER TABLE t DISABLE / ENABLE CONSTRAINT c'.

PostgreSQL cannot disable a constraint. The converter calls
oracle_compat.ora_disable_constraint (saves the definition, drops it) and
ora_enable_constraint (adds it back from the saved definition: validated,
so a violating row fails ENABLE as in Oracle; NOVALIDATE -> NOT VALID).

The live test is SCOTT's PC_CONTRACT_REGULAR pattern: a foreign key switched
off while an employee code is changed in the parent and the child table."""

import os

import pytest

from schema.transpiler import PLSQLTranspiler


def conv(src):
    return PLSQLTranspiler().transpile(src)


def test_literal_disable_and_enable():
    r = conv("""PROCEDURE p IS BEGIN
  execute immediate 'alter table ha_emp_inst disable constraint FK_EMP_CODE';
  execute immediate 'ALTER TABLE ha_emp_inst ENABLE NOVALIDATE CONSTRAINT "FK_EMP_CODE"';
  EXECUTE IMMEDIATE 'alter table ha_emp_inst enable constraint fk_emp_code';
END;""")
    out = r.converted
    assert "PERFORM ora_disable_constraint('ha_emp_inst', 'FK_EMP_CODE');" in out
    assert "PERFORM ora_enable_constraint('ha_emp_inst', 'FK_EMP_CODE', false);" in out
    assert "PERFORM ora_enable_constraint('ha_emp_inst', 'fk_emp_code', true);" in out
    assert "alter table" not in out.lower()
    assert any("DISABLE/ENABLE CONSTRAINT" in w for w in r.warnings)


def test_concatenated_form():
    out = conv("""PROCEDURE p (t VARCHAR2, c VARCHAR2) IS BEGIN
  EXECUTE IMMEDIATE 'ALTER TABLE ' || t || ' DISABLE CONSTRAINT ' || c;
END;""").converted
    assert "PERFORM ora_disable_constraint(t, c);" in out


def test_cascade_is_left_with_a_warning():
    r = conv("""PROCEDURE p IS BEGIN
  EXECUTE IMMEDIATE 'ALTER TABLE dept DISABLE CONSTRAINT dept_pk CASCADE';
END;""")
    assert "ora_disable_constraint" not in r.converted
    assert any("CASCADE" in w for w in r.warnings)


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_key_change_with_the_foreign_key_switched_off():
    psycopg2 = pytest.importorskip("psycopg2")
    from schema.compat_pack import install, with_search_path
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_sem13")
        assert install(cur) == []
        cur.execute("SET LOCAL search_path TO dbm_sem13, oracle_compat")   # as converted routines have
        cur.execute("CREATE TABLE ha_emp (code varchar(10) PRIMARY KEY)")
        cur.execute("CREATE TABLE ha_emp_inst (id int, code varchar(10) "
                    "CONSTRAINT fk_emp_code REFERENCES ha_emp (code))")
        cur.execute("INSERT INTO ha_emp VALUES ('C1'); INSERT INTO ha_emp_inst VALUES (1, 'C1')")
        r = conv("""PROCEDURE change_code (oldcode IN VARCHAR2, newcode IN VARCHAR2) IS BEGIN
  execute immediate 'alter table ha_emp_inst disable constraint FK_EMP_CODE';
  update ha_emp_inst set code = newcode where code = oldcode;
  update ha_emp set code = newcode where code = oldcode;
  execute immediate 'alter table ha_emp_inst enable constraint FK_EMP_CODE';
END;""")
        cur.execute(with_search_path(r.converted, "dbm_sem13"))
        cur.execute("SELECT change_code('C1', 'R1')")        # child first: only works with the FK off
        cur.execute("SELECT code FROM ha_emp_inst UNION ALL SELECT code FROM ha_emp")
        assert [x[0] for x in cur.fetchall()] == ["R1", "R1"]
        cur.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'fk_emp_code'")
        assert "REFERENCES ha_emp(code)" in cur.fetchone()[0]            # back, same definition
        cur.execute("SELECT count(*) FROM oracle_compat.disabled_constraints "
                    "WHERE relid = 'dbm_sem13.ha_emp_inst'::regclass")
        assert cur.fetchone()[0] == 0
        # ENABLE validates, as in Oracle: an orphan row makes it fail
        cur.execute("SAVEPOINT s")
        cur.execute("SELECT ora_disable_constraint('ha_emp_inst', 'FK_EMP_CODE')")
        cur.execute("INSERT INTO ha_emp_inst VALUES (2, 'ORPHAN')")
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cur.execute("SELECT ora_enable_constraint('ha_emp_inst', 'FK_EMP_CODE', true)")
        cur.execute("ROLLBACK TO SAVEPOINT s")
        # NOVALIDATE keeps the orphan and checks only new rows
        cur.execute("SELECT ora_disable_constraint('ha_emp_inst', 'FK_EMP_CODE')")
        cur.execute("INSERT INTO ha_emp_inst VALUES (2, 'ORPHAN')")
        cur.execute("SELECT ora_enable_constraint('ha_emp_inst', 'FK_EMP_CODE', false)")
        cur.execute("SELECT convalidated FROM pg_constraint WHERE conname = 'fk_emp_code'")
        assert cur.fetchone()[0] is False
        # disabling twice / enabling twice are no-ops, as in Oracle
        cur.execute("SELECT ora_enable_constraint('ha_emp_inst', 'FK_EMP_CODE', true)")
    finally:
        conn.rollback()
        conn.close()
