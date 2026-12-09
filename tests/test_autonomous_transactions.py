"""PRAGMA AUTONOMOUS_TRANSACTION → body in a second session through dblink.

PostgreSQL has no autonomous transactions. The converter emits ``<name>_atx``
(the body) and a wrapper ``<name>`` with the original signature that runs the
body over dblink, so its COMMIT survives a rollback in the caller — Oracle's
behaviour. Verified live on PostgreSQL 17 (procedure, function with a return
value, procedure with an OUT parameter); the live test below re-runs that
wherever DBMIGRATE_PG_TEST_DSN points at a server with dblink.
"""
import os
import re

import pytest
from loguru import logger

from schema.conversion_verifier import ConversionVerifier
from schema.package_converter import PackageConverter
from schema.transpiler import PLSQLTranspiler

logger.remove()

PROC = """CREATE OR REPLACE PROCEDURE log_error(p_msg VARCHAR2, p_code NUMBER DEFAULT 0) IS
  PRAGMA AUTONOMOUS_TRANSACTION;
BEGIN
  INSERT INTO error_log(msg, code, at) VALUES (p_msg, p_code, SYSDATE);
  COMMIT;
END log_error;"""

FUNC = """CREATE OR REPLACE FUNCTION next_ticket(p_prefix VARCHAR2) RETURN VARCHAR2 IS
  PRAGMA AUTONOMOUS_TRANSACTION;
  v NUMBER;
BEGIN
  UPDATE ticket_counter SET n = n + 1 RETURNING n INTO v;
  COMMIT;
  RETURN p_prefix || v;
END;"""

OUTP = """CREATE OR REPLACE PROCEDURE audit_and_count(p_msg IN VARCHAR2, p_total OUT NUMBER) IS
  PRAGMA AUTONOMOUS_TRANSACTION;
BEGIN
  INSERT INTO error_log(msg, code, at) VALUES (p_msg, -1, SYSDATE);
  SELECT COUNT(*) INTO p_total FROM error_log;
  COMMIT;
END;"""


def _conv(src):
    return PLSQLTranspiler().transpile(src).converted


def test_procedure_becomes_atx_procedure_plus_wrapper():
    out = _conv(PROC)
    assert "CREATE EXTENSION IF NOT EXISTS dblink" in out
    assert re.search(r"CREATE OR REPLACE PROCEDURE log_error_atx\(", out)
    assert "COMMIT;" in out.split("log_error_atx(")[1]          # kept in the body
    wrapper = out.split("CREATE OR REPLACE FUNCTION log_error(")[1]
    assert "RETURNS void" in wrapper
    assert "dbm_atx_open()" in wrapper and "dblink_disconnect(_c)" in wrapper
    assert "CALL log_error_atx(%L::VARCHAR, %L::NUMERIC)" in wrapper
    assert "PRAGMA AUTONOMOUS_TRANSACTION;" not in out


def test_function_keeps_its_return_value_and_drops_commit():
    out = _conv(FUNC)
    body = out.split("CREATE OR REPLACE FUNCTION next_ticket_atx(")[1].split("$$;")[0]
    assert not re.search(r"(?m)^\s*COMMIT\s*;", body)               # second session commits
    wrapper = out.split("CREATE OR REPLACE FUNCTION next_ticket(")[1]
    assert "RETURNS VARCHAR" in wrapper and "RETURN _result;" in wrapper
    assert "SELECT next_ticket_atx(%L::VARCHAR)" in wrapper


def test_out_parameter_is_passed_back():
    out = _conv(OUTP)
    wrapper = out.split("CREATE OR REPLACE FUNCTION audit_and_count(")[1]
    assert "CALL audit_and_count_atx(%L::VARCHAR, NULL::NUMERIC)" in wrapper
    assert "SELECT p_total_r INTO p_total" in wrapper


def test_package_routine_gets_prefixed_schema_qualified_names():
    spec = "CREATE OR REPLACE PACKAGE pkg_log AS\n  PROCEDURE log_msg(p_msg VARCHAR2);\nEND pkg_log;"
    body = ("CREATE OR REPLACE PACKAGE BODY pkg_log AS\n  PROCEDURE log_msg(p_msg VARCHAR2) IS\n"
            "    PRAGMA AUTONOMOUS_TRANSACTION;\n  BEGIN\n    INSERT INTO error_log(msg) VALUES (p_msg);\n"
            "    COMMIT;\n  END log_msg;\nEND pkg_log;")
    sql = PackageConverter().convert("PKG_LOG", spec, body, "app").pg_sql
    assert "CREATE OR REPLACE PROCEDURE app.pkg_log__log_msg_atx(" in sql
    assert "CREATE OR REPLACE FUNCTION app.pkg_log__log_msg(" in sql
    assert "CALL app.pkg_log__log_msg_atx(%L::VARCHAR)" in sql
    assert "app.dbm_atx_open()" in sql


def test_verifier_no_longer_calls_it_unsupported():
    findings = {f.rule_id: f.severity.value
                for f in ConversionVerifier().verify(PROC, _conv(PROC), "log_error").findings}
    assert "SEM013" not in findings and findings.get("SEM013A") == "low"
    assert "STR002" not in findings and "SEM017" not in findings


TRG = """TRIGGER trg_audit AFTER INSERT OR UPDATE ON emp FOR EACH ROW
DECLARE
  PRAGMA AUTONOMOUS_TRANSACTION;
  v_note VARCHAR2(100);
BEGIN
  v_note := :NEW.name || ' 100% paid ' || :NEW.sal;
  IF INSERTING THEN
    INSERT INTO audit_log(msg, op, at) VALUES (v_note, 'I', SYSDATE);
  ELSE
    INSERT INTO audit_log(msg, op, at) VALUES (:OLD.name || '->' || :NEW.name, 'U', SYSDATE);
  END IF;
  COMMIT;
END;"""


def test_autonomous_trigger_runs_its_body_over_dblink():
    from schema.trigger_converter import convert_oracle_trigger
    stmts = convert_oracle_trigger(TRG, "app", "emp")
    fn = stmts[-3]
    assert any("CREATE EXTENSION IF NOT EXISTS dblink" in s for s in stmts)
    assert any('FUNCTION "app".dbm_atx_open()' in s for s in stmts)
    assert '"app".dbm_atx_open()' in fn and "dblink_disconnect(_c)" in fn
    assert "PRAGMA" not in fn and "COMMIT" not in fn
    assert "100%% paid" in fn                                # literal % escaped for format()
    assert "(%1$L::%2$s)" in fn and "NEW.name, pg_typeof(NEW.name)" in fn
    assert "TG_OP, pg_typeof(TG_OP)" in fn


def test_autonomous_trigger_assigning_new_stays_in_the_caller():
    from schema.trigger_converter import convert_oracle_trigger
    src = ("TRIGGER trg_b BEFORE INSERT ON emp FOR EACH ROW\nDECLARE\n  PRAGMA AUTONOMOUS_TRANSACTION;\n"
           "BEGIN\n  :NEW.name := UPPER(:NEW.name);\n  COMMIT;\nEND;")
    stmts = convert_oracle_trigger(src, "app", "emp")
    assert len(stmts) == 3 and "dblink" not in stmts[0]
    assert "PRAGMA" not in stmts[0] and "COMMIT" not in stmts[0]


def test_plain_routine_is_unchanged():
    out = _conv("CREATE OR REPLACE PROCEDURE p(x NUMBER) IS BEGIN NULL; END;")
    assert "dblink" not in out and "_atx" not in out


# ── live: the log row survives the caller's ROLLBACK ─────────────────────────

def _live_conn():
    dsn = os.environ.get("DBMIGRATE_PG_TEST_DSN")
    if not dsn:
        pytest.skip("DBMIGRATE_PG_TEST_DSN not set")
    psycopg = pytest.importorskip("psycopg")
    try:
        return psycopg.connect(dsn), dsn
    except Exception as exc:                       # misconfigured local DSN
        pytest.skip(f"test PostgreSQL unreachable: {exc}")


def test_live_autonomous_commit_survives_caller_rollback():
    conn, dsn = _live_conn()
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'dblink'")
    if not cur.fetchone():
        pytest.skip("dblink not available on the test server")
    from tests.live_compat import install_compat
    compat = install_compat(conn)
    cur.execute("DROP SCHEMA IF EXISTS atx_t CASCADE; CREATE SCHEMA atx_t")
    try:
        cur.execute(f"SET search_path TO atx_t, {compat}, public")
        cur.execute("CREATE TABLE error_log (msg text, code numeric, at timestamp)")
        cur.execute("CREATE TABLE ticket_counter (n numeric); INSERT INTO ticket_counter VALUES (0)")
        for src in (PROC, FUNC, OUTP):
            cur.execute(_conv(src))
        conn.autocommit = False
        cur.execute("SELECT set_config('dbmigrate.atx_conn', %s, true)", (dsn,))
        cur.execute("SELECT log_error('disk full', 42)")
        cur.execute("SELECT next_ticket('T-')")
        assert cur.fetchone()[0] == "T-1"
        cur.execute("SELECT * FROM audit_and_count('out call')")
        assert int(cur.fetchone()[0]) >= 2
        cur.execute("INSERT INTO error_log VALUES ('caller row', 0, now())")
        conn.rollback()
        cur.execute("SELECT msg FROM atx_t.error_log ORDER BY msg")
        msgs = [r[0] for r in cur.fetchall()]
        assert "disk full" in msgs and "out call" in msgs and "caller row" not in msgs
        cur.execute("SELECT n FROM atx_t.ticket_counter")
        assert int(cur.fetchone()[0]) == 1
    finally:
        conn.rollback()
        conn.autocommit = True
        cur.execute("DROP SCHEMA IF EXISTS atx_t CASCADE")
        conn.close()
