"""Tests for the PL/SQL → PL/pgSQL transpiler."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from schema.transpiler import PLSQLTranspiler, BatchTranspiler, TranspileResult


def _t() -> PLSQLTranspiler:
    return PLSQLTranspiler()


# ── Object detection ───────────────────────────────────────────────────────────

def test_detect_procedure():
    src = "CREATE OR REPLACE PROCEDURE my_proc IS BEGIN NULL; END;"
    t = _t()
    result = t.transpile(src)
    assert result.object_type == "procedure"
    assert result.object_name == "MY_PROC"


def test_detect_function():
    src = "CREATE OR REPLACE FUNCTION get_salary(emp_id NUMBER) RETURN NUMBER IS BEGIN RETURN 0; END;"
    t = _t()
    result = t.transpile(src)
    assert result.object_type == "function"
    assert result.object_name == "GET_SALARY"


def test_detect_package():
    src = "CREATE OR REPLACE PACKAGE BODY hr_pkg IS BEGIN NULL; END hr_pkg;"
    t = _t()
    result = t.transpile(src)
    assert result.object_type == "package"


# ── Type conversions ───────────────────────────────────────────────────────────

def test_number_to_numeric():
    src = "CREATE OR REPLACE PROCEDURE p IS v NUMBER(10,2); BEGIN NULL; END;"
    result = _t().transpile(src)
    assert "NUMERIC" in result.converted
    assert "NUMBER" not in result.converted.upper().replace("NUMERIC", "")


def test_varchar2_to_varchar():
    src = "CREATE OR REPLACE PROCEDURE p IS v VARCHAR2(100); BEGIN NULL; END;"
    result = _t().transpile(src)
    assert "VARCHAR" in result.converted
    assert "VARCHAR2" not in result.converted.upper()


def test_clob_to_text():
    src = "CREATE OR REPLACE PROCEDURE p IS v CLOB; BEGIN NULL; END;"
    result = _t().transpile(src)
    assert "TEXT" in result.converted


def test_date_to_timestamp():
    src = "CREATE OR REPLACE PROCEDURE p IS d DATE; BEGIN NULL; END;"
    result = _t().transpile(src)
    assert "TIMESTAMP" in result.converted


# ── Built-in function conversions ──────────────────────────────────────────────

def test_nvl_to_coalesce():
    src = "CREATE OR REPLACE PROCEDURE p IS x NUMBER; BEGIN x := NVL(x, 0); END;"
    result = _t().transpile(src)
    assert "COALESCE" in result.converted


def test_sysdate_to_current_timestamp():
    # whole seconds, truncated as Oracle's DATE (schema/ora_date.py)
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN INSERT INTO t VALUES (SYSDATE); END;"
    result = _t().transpile(src)
    assert "date_trunc('second', LOCALTIMESTAMP)" in result.converted
    assert "SYSDATE" not in result.converted.upper()


def test_dbms_output_to_raise_notice():
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN DBMS_OUTPUT.PUT_LINE('hello'); END;"
    result = _t().transpile(src)
    assert "RAISE NOTICE" in result.converted


def test_execute_immediate():
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN EXECUTE IMMEDIATE 'DROP TABLE t'; END;"
    result = _t().transpile(src)
    assert "EXECUTE IMMEDIATE" not in result.converted.upper()
    assert "EXECUTE" in result.converted


# ── Exception handling ─────────────────────────────────────────────────────────

def test_raise_application_error():
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN RAISE_APPLICATION_ERROR(-20001, 'bad'); END;"
    result = _t().transpile(src)
    assert "RAISE EXCEPTION" in result.converted
    assert "RAISE_APPLICATION_ERROR" not in result.converted.upper()


def test_dup_val_on_index_mapped():
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; EXCEPTION WHEN DUP_VAL_ON_INDEX THEN NULL; END;"
    result = _t().transpile(src)
    assert "unique_violation" in result.converted


# ── Cursor attributes ──────────────────────────────────────────────────────────

def test_cursor_notfound():
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN IF c%NOTFOUND THEN NULL; END IF; END;"
    result = _t().transpile(src)
    assert "NOT FOUND" in result.converted


# ── Sequence conversion ────────────────────────────────────────────────────────

def test_sequence_nextval():
    src = "CREATE OR REPLACE PROCEDURE p IS v NUMBER; BEGIN v := emp_seq.NEXTVAL; END;"
    result = _t().transpile(src)
    assert "nextval" in result.converted.lower()


# ── Warnings generated ────────────────────────────────────────────────────────

def test_goto_generates_warning():
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN GOTO done; <<done>> NULL; END;"
    result = _t().transpile(src)
    assert any("GOTO" in w for w in result.warnings)


def test_autonomous_transaction_warning():
    src = "CREATE OR REPLACE PROCEDURE p IS PRAGMA AUTONOMOUS_TRANSACTION; BEGIN NULL; END;"
    result = _t().transpile(src)
    assert any("AUTONOMOUS" in w.upper() for w in result.warnings)


def test_package_body_warning():
    src = "CREATE OR REPLACE PACKAGE BODY pkg IS PROCEDURE p IS BEGIN NULL; END; END pkg;"
    result = _t().transpile(src)
    assert any("Package" in w or "package" in w for w in result.warnings)


# ── Batch transpiler ──────────────────────────────────────────────────────────

def test_batch_transpiler_splits_objects():
    src = """
CREATE OR REPLACE PROCEDURE proc1 IS BEGIN NULL; END;
CREATE OR REPLACE FUNCTION func1 RETURN NUMBER IS BEGIN RETURN 1; END;
"""
    bt = BatchTranspiler()
    results = bt.transpile_file(src)
    assert len(results) == 2
    types = {r.object_type for r in results}
    assert "procedure" in types
    assert "function" in types


def test_batch_transpiler_to_string():
    src = "CREATE OR REPLACE PROCEDURE p IS BEGIN DBMS_OUTPUT.PUT_LINE('x'); END;"
    bt = BatchTranspiler()
    out = bt.transpile_file_to_string(src)
    assert "PROCEDURE" in out.upper()
    assert "RAISE NOTICE" in out


# ── Result properties ─────────────────────────────────────────────────────────

def test_result_success_property():
    result = TranspileResult(original="x", converted="SELECT 1")
    assert result.success is True


def test_result_empty_not_success():
    result = TranspileResult(original="x", converted="   ")
    assert result.success is False


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")


def test_sqlplus_terminator_is_not_carried_into_the_body():
    # Every Oracle script ends objects with a lone "/" line (a SQL*Plus
    # command). It used to land inside the dollar-quoted body as "/;".
    src = ("CREATE OR REPLACE FUNCTION f(p NUMBER) RETURN NUMBER IS BEGIN RETURN p; END;\n/\n"
           "CREATE OR REPLACE PROCEDURE q IS BEGIN NULL; END;\n  /  \n/\n")
    results = BatchTranspiler().transpile_file(src)
    assert [r.object_name.upper() for r in results] == ["F", "Q"]
    for r in results:
        assert "/;" not in r.converted and not r.converted.rstrip().endswith("/")
        assert r.converted.rstrip().endswith("$$;")
    # a "/" that is division (operands on both sides) is kept as division
    body = PLSQLTranspiler().transpile(
        "CREATE OR REPLACE FUNCTION h(a NUMBER) RETURN NUMBER IS BEGIN RETURN a\n/ 2; END;").converted
    assert "ora_div(a, 2)" in body
