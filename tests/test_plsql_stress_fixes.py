"""Converter fixes found by running the stress corpus (demo/plsql_stress)
against a real PostgreSQL: each test is one defect PostgreSQL rejected."""

from __future__ import annotations

from schema.package_calls import package_routines, rewrite_package_calls
from schema.package_converter import PackageConverter
from schema.transpiler import PLSQLTranspiler
from schema.trigger_converter import convert_oracle_trigger

T = PLSQLTranspiler()


def _builtins(s):
    return T._transform_builtins(s, [])


def test_nvl2_with_nested_calls_keeps_its_parentheses():
    out = _builtins("NVL2(b, LEAST(GREATEST(ROUND(b / 10000), 0), 30), 15)")
    # ora_div(b, 10000): Oracle divides NUMBER exactly; with b a BIGINT column
    # PostgreSQL would truncate first (ROUND(15000 / 10000) = 1, Oracle gives 2).
    # GREATEST/LEAST become the NULL-propagating compatibility versions (FN-16).
    assert out == ("CASE WHEN b IS NOT NULL THEN ora_least(ora_greatest(ROUND(ora_div(b, 10000)), 0), 30) "
                   "ELSE 15 END")


def test_nested_nvl2_and_date_functions():
    assert _builtins("NVL2(a, NVL2(b, f(1,2), 3), 4)") == (
        "CASE WHEN a IS NOT NULL THEN CASE WHEN b IS NOT NULL THEN f(1,2) ELSE 3 END ELSE 4 END")
    assert "INTERVAL '1 month'" in _builtins("ADD_MONTHS(f(d, 2), -1)")


def test_raise_application_error_message_built_from_calls():
    src = ("BEGIN RAISE_APPLICATION_ERROR(-20001, 'x ' || TO_CHAR(d, 'HH24:MI:SS.FF6') "
           "|| SQLERRM); END;")
    out = T._transform_exceptions(src, [])
    # The application code travels as a SQLSTATE (U0001 for -20001), so a
    # handler for an exception mapped to that code still matches.
    assert ("RAISE EXCEPTION '%', 'x ' || TO_CHAR(d, 'HH24:MI:SS.FF6') || ora_sqlerrm() "
            "USING ERRCODE = 'U0001';") in out


def test_updating_column_becomes_a_value_change_test():
    stmts = convert_oracle_trigger(
        "CREATE OR REPLACE TRIGGER t BEFORE UPDATE ON acct FOR EACH ROW BEGIN "
        "IF UPDATING('BALANCE') AND :NEW.BALANCE < 0 THEN NULL; END IF; END;", "s", "acct")
    body = " ".join(stmts)
    assert "TG_OP = 'UPDATE'(" not in body
    assert "(TG_OP = 'UPDATE' AND NEW.balance IS DISTINCT FROM OLD.balance)" in body


PROC = """CREATE OR REPLACE PROCEDURE p (p_root IN NUMBER, p_n OUT PLS_INTEGER) AS
BEGIN
  p_n := 0;
  <<outer_scan>>
  FOR acct IN (
    SELECT ACCOUNT_ID FROM PS_ACCOUNT
     START WITH ACCOUNT_ID = p_root
   CONNECT BY PRIOR ACCOUNT_ID = PARENT_ID
  ) LOOP
    IF acct.ACCOUNT_ID < 0 THEN
      GOTO next_account;
    END IF;
    UPDATE PS_ACCOUNT SET STATUS = 'X' WHERE ACCOUNT_ID = acct.ACCOUNT_ID;
    p_n := p_n + SQL%ROWCOUNT;
    <<next_account>>
    NULL;
  END LOOP outer_scan;
END p;"""


def test_cursor_loop_connect_by_goto_and_rowcount():
    r = T.transpile(PROC)
    c = r.converted
    assert "WITH RECURSIVE" in c and "CONNECT BY" not in c.upper()
    assert ") LOOP" in c
    assert "CONTINUE outer_scan;" in c and "GOTO" not in c.upper()
    assert "acct RECORD;" in c
    assert "GET DIAGNOSTICS __row_count = ROW_COUNT;" in c and "__row_count INTEGER;" in c
    assert not r.blockers and r.success
    assert not any(w.startswith("GOTO is not supported") for w in r.warnings)


def test_unstructured_goto_is_a_blocker_not_a_conversion():
    r = T.transpile("CREATE OR REPLACE PROCEDURE q AS BEGIN GOTO done; NULL; <<done>> NULL; END q;")
    assert r.blockers and not r.success


SPEC = """CREATE OR REPLACE PACKAGE PKG AS
  g_count   PLS_INTEGER := 0;
  g_actor   VARCHAR2(60);
  c_max     CONSTANT NUMBER := 5;
  e_bad     EXCEPTION;
  TYPE t_row IS RECORD (depth NUMBER);
  PROCEDURE audit_now (p_tbl IN VARCHAR2, p_out OUT PLS_INTEGER);
  FUNCTION total (p_id IN NUMBER) RETURN NUMBER;
END PKG;"""


def test_package_variables_are_exactly_the_variables():
    assert PackageConverter.package_variables(SPEC) == [
        ("g_count", "PLS_INTEGER", "0"), ("g_actor", "VARCHAR2", "NULL")]


def test_package_state_becomes_session_settings():
    out = PackageConverter._rewrite_state("  g_count := g_count + 1;\n  x := g_actor;",
                                          "pkg", [("g_count", "INTEGER", "0"),
                                                  ("g_actor", "VARCHAR", "NULL")])
    assert "PERFORM set_config('pkg.g_count', (COALESCE(NULLIF(current_setting('pkg.g_count', true), ''), '0')::INTEGER + 1)::text, false);" in out
    assert "NULLIF(current_setting('pkg.g_actor', true), '')::VARCHAR" in out


def test_calls_into_a_package_use_the_flattened_names():
    # A procedure that does not commit is converted to a function returning
    # void, so it is PERFORMed — CALL on a function fails at run time.
    routines = package_routines(SPEC)
    assert routines == {"AUDIT_NOW": "VOID", "TOTAL": "FUNCTION"}
    out = rewrite_package_calls(
        "  PKG.audit_now('T', n);\n  x := PKG.total(1) + 1;\n  PKG.total(2);\n  PKG.unknown(3);\n  PKG.audit_now;",
        {"PKG": routines}, "s")
    assert "  PERFORM s.pkg__audit_now('T', n);" in out
    assert "x := s.pkg__total(1) + 1;" in out
    assert "  PERFORM s.pkg__total(2);" in out
    assert "PKG.unknown(3)" in out          # not guessed
    assert "  PERFORM s.pkg__audit_now();" in out    # was "(();"


def test_committing_package_procedure_is_called():
    body = ("PACKAGE BODY PKG AS PROCEDURE audit_now (a IN VARCHAR2, b IN NUMBER) IS BEGIN "
            "INSERT INTO t VALUES (a, b); COMMIT; END audit_now; END PKG;")
    routines = package_routines(SPEC, body)
    assert routines["AUDIT_NOW"] == "PROCEDURE"
    assert "  CALL s.pkg__audit_now('T', 1);" in rewrite_package_calls(
        "  PKG.audit_now('T', 1);", {"PKG": routines}, "s")


def test_overloads_are_reported_not_dropped():
    body = """CREATE OR REPLACE PACKAGE BODY PKG AS
  FUNCTION total (p_id IN NUMBER) RETURN NUMBER IS BEGIN RETURN 1; END total;
  FUNCTION total (p_name IN VARCHAR2) RETURN NUMBER IS BEGIN RETURN 2; END total;
  PROCEDURE audit_now (p_tbl IN VARCHAR2, p_out OUT PLS_INTEGER) IS BEGIN NULL; END audit_now;
END PKG;"""
    r = PackageConverter().convert("PKG", SPEC, body, target_schema="s")
    # Every version is converted: PostgreSQL overloads by argument types.
    assert r.overloaded == []
    names = [n for n, _ in r.routines]
    assert "TOTAL" in names and "TOTAL #2" in names and "AUDIT_NOW" in names
    texts = [t for n, t in r.routines if n.startswith("TOTAL")]
    assert any("pkg__total(p_id NUMERIC)" in t for t in texts)
    assert any("pkg__total(p_name VARCHAR)" in t for t in texts)


def test_overloads_with_the_same_postgresql_types_are_reported():
    body = """CREATE OR REPLACE PACKAGE BODY PKG AS
  FUNCTION total (p IN DATE) RETURN NUMBER IS BEGIN RETURN 1; END total;
  FUNCTION total (p IN TIMESTAMP) RETURN NUMBER IS BEGIN RETURN 2; END total;
END PKG;"""
    r = PackageConverter().convert("PKG", SPEC, body, target_schema="s")
    assert r.overloaded == ["TOTAL #2"]          # DATE and TIMESTAMP both map to timestamp
    assert [n for n, _ in r.routines if not n.endswith(("(TYPE)", "(CONSTANT)"))] == ["TOTAL"]
