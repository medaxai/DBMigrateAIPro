"""Oracle compatibility pack, search_path wiring, transaction-control
procedures and Oracle name resolution (found by code_bench.py --smoke)."""
from schema.compat_pack import COMPAT_SCHEMA, statements, with_search_path
from schema.transpiler import PLSQLTranspiler


def test_pack_lives_in_its_own_schema_and_is_rerunnable():
    st = statements(COMPAT_SCHEMA)
    assert len(st) > 50
    assert all(f'"{COMPAT_SCHEMA}".' in s for s in st)
    ops = [s for s in st if "CREATE OPERATOR" in s]
    assert ops and all("duplicate_function" in s for s in ops)


def test_comparison_operators_take_text_never_varchar():
    """A varchar operand made PostgreSQL pick the pack's operator for an
    ordinary varchar_col = 'OPEN' and cast 'OPEN' to a number."""
    ops = [s for s in statements(COMPAT_SCHEMA) if "CREATE OPERATOR" in s and "boolean" not in s]
    assert not any("varchar" in s for s in ops)


def test_function_gets_search_path_clause():
    sql = "CREATE OR REPLACE FUNCTION f()\n  RETURNS void\n  LANGUAGE plpgsql\nAS $$\nBEGIN NULL; END;\n$$;"
    out = with_search_path(sql, "tgt")
    assert '  SET search_path = "tgt", oracle_compat, public\nAS $$' in out
    assert with_search_path(out, "tgt") == out


def test_committing_procedure_sets_search_path_in_its_body():
    """PostgreSQL forbids a SET clause on a procedure that commits."""
    sql = ("CREATE OR REPLACE PROCEDURE p()\n  LANGUAGE plpgsql\nAS $$\nBEGIN\n"
           "  UPDATE t SET a = 1;\n  COMMIT;\n  UPDATE t SET a = 2;\nEND;\n$$;")
    out = with_search_path(sql, "tgt")
    assert "SET search_path =" not in out
    setter = "PERFORM set_config('search_path', '\"tgt\", oracle_compat, public', true);"
    assert out.count(setter) == 2                   # at BEGIN and after COMMIT
    assert f"COMMIT; {setter}" in out


def test_procedure_with_commit_becomes_procedure_and_is_called():
    procs = {"P_COMMIT": "PROCEDURE p_commit IS BEGIN UPDATE t SET a = 1; COMMIT; END;",
             "P_OUTER": "PROCEDURE p_outer IS BEGIN p_commit; END;",
             "P_PLAIN": "PROCEDURE p_plain IS BEGIN NULL; END;"}
    txn = PLSQLTranspiler.txn_procedures(procs)
    assert txn == {"P_COMMIT", "P_OUTER"}          # the caller must be a procedure too
    tp = PLSQLTranspiler(txn_procedures=txn)
    assert "CREATE OR REPLACE PROCEDURE p_commit()" in tp.transpile(procs["P_COMMIT"]).converted
    outer = tp.transpile(procs["P_OUTER"]).converted
    assert "CREATE OR REPLACE PROCEDURE p_outer()" in outer and "CALL p_commit();" in outer
    assert "CREATE OR REPLACE FUNCTION p_plain()" in tp.transpile(procs["P_PLAIN"]).converted


def test_autonomous_transaction_is_not_turned_into_a_committing_procedure():
    src = "PROCEDURE log_it IS PRAGMA AUTONOMOUS_TRANSACTION; BEGIN INSERT INTO l VALUES (1); COMMIT; END;"
    assert not PLSQLTranspiler.has_txn_control(src)
    assert "CREATE OR REPLACE FUNCTION log_it()" in PLSQLTranspiler().transpile(src).converted


def test_routines_resolve_names_like_oracle():
    out = PLSQLTranspiler().transpile("PROCEDURE p (id IN NUMBER) IS BEGIN DELETE FROM t WHERE id = id; END;")
    assert "AS $$\n#variable_conflict use_column" in out.converted


def test_months_between_uses_the_exact_helper():
    out = PLSQLTranspiler().transpile(
        "FUNCTION f (a DATE, b DATE) RETURN NUMBER IS BEGIN RETURN MONTHS_BETWEEN(a, b); END;").converted
    assert "oracle_months_between(a, b)" in out


def test_pack_follows_source_nls_date_format():
    from schema.compat_pack import pg_date_format
    assert pg_date_format("DD-MON-RR") == "DD-MON-YY"
    assert pg_date_format("DD-MON-RR HH.MI.SSXFF AM") == "DD-MON-YY HH.MI.SS.US AM"
    st = "\n".join(statements(COMPAT_SCHEMA, "DD/MM/RRRR"))
    assert "SELECT 'DD/MM/YYYY'::text" in st and "ora_to_date" in st
    assert "CREATE AGGREGATE" in st                 # sum(text) is installed


def test_empty_string_in_nvl_is_null():
    out = PLSQLTranspiler().transpile(
        "PROCEDURE p IS d DATE; BEGIN SELECT NVL(MAX(hired), '') INTO d FROM emp; END;").converted
    assert "COALESCE(MAX(hired), NULL)" in out


def test_end_loop_with_unknown_label_is_dropped_and_does_not_commit():
    src = "PROCEDURE p IS CURSOR c IS SELECT 1 x FROM dual; BEGIN\nFOR a IN c LOOP NULL; end loop\ncommit;\nEND;"
    assert not PLSQLTranspiler.has_txn_control(src)  # Oracle reads "commit" as a loop label
    out = PLSQLTranspiler().transpile(src).converted
    assert "END LOOP;" in out and "commit" not in out.lower().split("end loop;")[1].split("end;")[0]
    assert "CREATE OR REPLACE FUNCTION p()" in out


def test_commented_out_select_does_not_capture_bulk_collect():
    from schema.type_converter import build_catalog
    cat = build_catalog({"T_N": {"TYPE": "TYPE T_N AS TABLE OF NUMBER"}})
    src = ("FUNCTION f RETURN T_N AS v T_N; BEGIN\n /*SELECT old_col FROM x*/\n"
           " SELECT id BULK COLLECT INTO v FROM emp; RETURN v; END;")
    out = PLSQLTranspiler(type_catalog=cat).transpile(src).converted
    assert "v := ARRAY(SELECT id FROM emp);" in out and "/*SELECT old_col FROM x*/" in out


def test_declare_inserted_even_when_a_comment_says_declare():
    out = PLSQLTranspiler().transpile(
        "PROCEDURE p IS\n  -- Declare a counter\n  n NUMBER;\nBEGIN n := 1; END;").converted
    assert "\nDECLARE" in out
