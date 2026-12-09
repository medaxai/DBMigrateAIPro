"""Code that converts, compiles, and then fails when it runs (found by
ai-convert on BANKCORE, 2026-12-08). Expected values measured on Oracle 19c.

PL/pgSQL resolves calls, cursors and transaction rules only at run time, so
a migration reports these objects as applied.
"""

import os
import uuid

import pytest

from schema.transpiler import PLSQLTranspiler
from schema.txn_blocks import commit_outside_handlers, fix_transaction_control, protected_txn


def conv(src, resolver=None):
    t = PLSQLTranspiler()
    if resolver is not None:
        t.column_resolver = resolver
    return t.transpile(src).converted


# ── conversion ───────────────────────────────────────────────────────────────

def test_db_version_used_as_a_value():
    out = conv("FUNCTION f RETURN VARCHAR2 IS BEGIN IF DBMS_DB_VERSION.VER_LE_12_2 THEN RETURN 'old'; END IF; "
               "RETURN 'Oracle ' || DBMS_DB_VERSION.VERSION || '.' || DBMS_DB_VERSION.RELEASE; END;")
    assert "DBMS_DB_VERSION" not in out.upper() and "IF FALSE THEN" in out and "ora_str(19)" in out


def test_select_into_inside_a_cursor_loop_keeps_strict():
    out = conv("PROCEDURE p IS v NUMBER; BEGIN FOR r IN (SELECT id FROM t) LOOP "
               "SELECT a INTO v FROM u WHERE u.id = r.id; END LOOP; END;")
    assert "SELECT a INTO STRICT v FROM u" in out


def test_dbms_lob_calls():
    out = conv("PROCEDURE p(l CLOB, b BLOB) IS c CLOB; a INTEGER := 4; o INTEGER := 1; buf VARCHAR2(10); "
               "d INTEGER := 1; s INTEGER := 1; x INTEGER := DBMS_LOB.DEFAULT_LANG_CTX; w INTEGER; n INTEGER; BEGIN "
               "DBMS_LOB.READ(l, a, o, buf); n := DBMS_LOB.INSTR(l, 'x', o, 2); "
               "DBMS_LOB.CONVERTTOCLOB(c, b, DBMS_LOB.LOBMAXSIZE, d, s, DBMS_LOB.DEFAULT_CSID, x, w); END;")
    assert "DBMS_LOB" not in out.upper() and "oracle_instr(l, 'x', o, 2)" in out
    assert "RAISE no_data_found" in out and "convert_from(" in out


def test_session_context_and_call_stack():
    out = conv("PROCEDURE p IS BEGIN DBMS_SESSION.CLEAR_ALL_CONTEXT('BANK_CTX'); "
               "DBMS_OUTPUT.PUT_LINE(UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(1))); END;")
    assert "DBMS_SESSION" not in out.upper() and "ora_call_stack_subprogram(1)" in out
    assert "ora_clear_all_context('BANK_CTX')" in out


def test_rowid_becomes_the_primary_key():
    def resolver(table, column):
        return None
    resolver.primary_key = lambda t: ("stmt_id", "bigint") if t.upper() == "ZZ_STMT" else None
    out = conv("PROCEDURE p IS TYPE t_ids IS TABLE OF ROWID; l t_ids; "
               "CURSOR c IS SELECT s.ROWID FROM zz_stmt s; BEGIN OPEN c; FETCH c BULK COLLECT INTO l; "
               "FORALL i IN 1 .. l.COUNT UPDATE zz_stmt SET x = 1 WHERE ROWID = l(i); END;", resolver)
    assert "ctid" not in out and "TID" not in out.upper().replace("STMT_ID", "")
    assert "SELECT s.stmt_id FROM zz_stmt s" in out and "WHERE stmt_id = l[i]" in out


def test_rowid_without_a_key_stays_ctid():
    out = conv("PROCEDURE p IS BEGIN DELETE FROM t WHERE ROWID IN (SELECT ROWID FROM t WHERE a = 1); END;")
    assert "ctid" in out


PROC_TXN = """CREATE OR REPLACE PROCEDURE step(p NUMBER) LANGUAGE plpgsql AS $$
BEGIN
  INSERT INTO s VALUES (p, 'RUNNING');
  COMMIT;
  CALL work(p);
  UPDATE s SET status = 'DONE' WHERE id = p;
  COMMIT;
EXCEPTION WHEN OTHERS THEN
  ROLLBACK;
  UPDATE s SET status = 'FAILED', note = SQLERRM WHERE id = p;
  COMMIT;
  RAISE;
END;
$$;"""


def test_commit_moves_out_of_the_protected_block():
    notes = []
    out = commit_outside_handlers(PROC_TXN, notes)
    assert not protected_txn(out[out.find("$$"):])                 # nothing left inside a subtransaction
    assert "note = __tx_msg" in out and "RAISE EXCEPTION USING ERRCODE = __tx_state" in out
    assert "not protected: the procedures it CALLs commit" in out   # CALL work(p) can not be under a handler
    assert len(notes) == 2


def test_commit_next_to_a_block_is_left_alone_and_not_flagged():
    from schema.conversion_verifier import ConversionVerifier
    sql = ("CREATE OR REPLACE PROCEDURE p() LANGUAGE plpgsql AS $$ BEGIN\n"
           "  BEGIN INSERT INTO t VALUES (1); EXCEPTION WHEN OTHERS THEN NULL; END;\n  COMMIT;\nEND; $$;")
    assert commit_outside_handlers(sql) == sql
    assert "SEM017" not in {f.rule_id for f in ConversionVerifier().verify("", sql).findings}
    inside = sql.replace("NULL; END;\n  COMMIT;", "COMMIT; END;")
    assert "SEM017" in {f.rule_id for f in ConversionVerifier().verify("", inside).findings}


def test_autonomous_function_rollback_in_handler_is_a_no_op():
    sql = ("CREATE OR REPLACE FUNCTION f_atx() RETURNS boolean LANGUAGE plpgsql AS $$ BEGIN\n"
           "  UPDATE t SET a = 1; RETURN true;\nEXCEPTION WHEN no_data_found THEN ROLLBACK; RETURN false;\nEND; $$;")
    out = fix_transaction_control(sql)
    assert "ROLLBACK;" not in out and "NULL;  -- ROLLBACK" in out


def test_verifier_quiet_on_single_statement_ctid_idiom():
    from schema.conversion_verifier import ConversionVerifier
    sql = "DELETE FROM t WHERE (tableoid, ctid) IN (SELECT tableoid, ctid FROM t WHERE a < 1 LIMIT 10);"
    assert "SEM006" not in {f.rule_id for f in ConversionVerifier().verify("", sql).findings}
    assert "SEM006" in {f.rule_id for f in ConversionVerifier().verify("", "UPDATE t SET a = 1 WHERE ctid = v;").findings}


# ── on PostgreSQL (live) ─────────────────────────────────────────────────────

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")
live = pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")


@pytest.fixture
def pg():
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.live_compat import install_compat
    c = psycopg2.connect(DSN)
    compat = install_compat(c)
    cur = c.cursor()
    cur.execute(f"SET search_path TO public, {compat}")
    yield cur
    c.rollback()
    c.close()


@pytest.fixture
def schema():
    """A committed scratch schema, for procedures that COMMIT."""
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.live_compat import install_compat
    c = psycopg2.connect(DSN)
    install_compat(c)
    c.autocommit = True
    name = f"zz_rt_{uuid.uuid4().hex[:8]}"
    cur = c.cursor()
    cur.execute(f'CREATE SCHEMA "{name}"')
    cur.execute(f'SET search_path TO "{name}", oracle_compat, public')
    yield name, cur
    cur.execute(f'DROP SCHEMA "{name}" CASCADE')
    c.close()


# (s1, s2, EDIT_DISTANCE, EDIT_DISTANCE_SIMILARITY, JARO_WINKLER, JARO_WINKLER_SIMILARITY) on Oracle 19c
UTL_MATCH = [
    ("MARTHA", "MARHTA", 2, 67, 0.9611111111111111, 96), ("DWAYNE", "DUANE", 2, 67, 0.84, 84),
    ("DIXON", "DICKSONX", 4, 50, 0.8133333333333332, 81), ("JOHN SMITH", "JON SMYTH", 2, 80, 0.9170370370370371, 91),
    ("abc", "abc", 0, 100, 1.0, 100), ("abc", "", -1, 0, 0.0, 0), (None, "abc", -1, 0, 0.0, 0),
    ("a", "b", 1, 0, 0.0, 0), ("CRATE", "TRACE", 2, 60, 0.7333333333333334, 73),
    ("hello world", "world hello", 8, 28, 0.5030303030303029, 50), ("AL", "ALI", 1, 67, 0.9111111111111111, 91),
    ("Ünïcödé", "Unicode", 8, 28, 0.5670995670995671, 56), ("ABXYZ", "ABQRS", 3, 40, 0.6799999999999999, 68),
    ("PREFIXAAAA", "PREFIXBBBB", 4, 60, 0.8400000000000001, 84), ("ABC", "CBA", 2, 34, 0.5555555555555555, 55),
    ("AA", "A", 1, 50, 0.85, 85),
]


@live
def test_utl_match_matches_oracle(pg):
    for a, b, ed, eds, jw, jws in UTL_MATCH:
        pg.execute("SELECT utl_match_edit_distance(%s, %s), utl_match_edit_distance_similarity(%s, %s), "
                   "utl_match_jaro_winkler(%s, %s), utl_match_jaro_winkler_similarity(%s, %s)", (a, b) * 4)
        r = pg.fetchone()
        assert (r[0], r[1], r[3]) == (ed, eds, jws) and abs(r[2] - jw) < 1e-12, (a, b, r)


@live
def test_call_stack_names_like_oracle(pg):
    pg.execute("CREATE FUNCTION pg_temp.zz_cs_p() RETURNS text LANGUAGE plpgsql AS $$ BEGIN "
               "RETURN ora_call_stack_subprogram(1) || '|' || ora_call_stack_depth(); END $$")
    pg.execute("CREATE FUNCTION pg_temp.zz_cs_pkg__p() RETURNS text LANGUAGE plpgsql AS $$ BEGIN "
               "RETURN ora_call_stack_subprogram(1) || '|' || ora_call_stack_subprogram(2); END $$")
    pg.execute("SELECT pg_temp.zz_cs_p(), pg_temp.zz_cs_pkg__p()")
    assert pg.fetchone() == ("ZZ_CS_P|2", "ZZ_CS_PKG.P|__anonymous_block")      # Oracle 19c


@live
def test_lob_read_and_converttoclob_like_oracle(pg):
    src = ("FUNCTION zz_lob RETURN VARCHAR2 IS l CLOB := 'abcdefghij'; amt INTEGER := 4; off INTEGER := 1; "
           "buf VARCHAR2(10); res VARCHAR2(200); b BLOB := UTL_RAW.CAST_TO_RAW('héllo wörld'); c CLOB; "
           "d INTEGER := 1; s INTEGER := 1; ctx INTEGER := DBMS_LOB.DEFAULT_LANG_CTX; w INTEGER; BEGIN "
           "LOOP BEGIN DBMS_LOB.READ(l, amt, off, buf); EXCEPTION WHEN NO_DATA_FOUND THEN res := res || '|NDF'; EXIT; END; "
           "res := res || '|' || buf || ':' || amt; off := off + amt; END LOOP; "
           "DBMS_LOB.CONVERTTOCLOB(c, b, DBMS_LOB.LOBMAXSIZE, d, s, DBMS_LOB.DEFAULT_CSID, ctx, w); "
           "RETURN res || '#' || c || '|' || d || '|' || s || '|' || w; END;")
    pg.execute(conv(src))
    pg.execute("SELECT zz_lob()")
    assert pg.fetchone()[0] == "|abcd:4|efgh:4|ij:2|NDF#héllo wörld|12|14|0"       # Oracle 19c


@live
def test_clear_all_context(pg):
    pg.execute(conv("PROCEDURE zz_ctx IS BEGIN DBMS_SESSION.SET_CONTEXT('BANK_CTX', 'A', '1'); "
                    "DBMS_SESSION.SET_CONTEXT('BANK_CTX', 'B', '2'); DBMS_SESSION.CLEAR_ALL_CONTEXT('BANK_CTX'); END;"))
    pg.execute("SELECT zz_ctx(); SELECT current_setting('bank_ctx.a', true), current_setting('bank_ctx.b', true)")
    assert pg.fetchone() == ("", "")


@live
def test_parallel_execute_runs_every_chunk(pg):
    from schema.compat_packages import install_dbms_parallel_execute
    assert install_dbms_parallel_execute(pg) == []
    pg.execute("CREATE TEMP TABLE zz_acc AS SELECT g::numeric AS account_id, 0 AS v FROM generate_series(1, 25) g")
    pg.execute(conv(
        "PROCEDURE zz_par IS l_task VARCHAR2(30) := 'ZZ_T'; s NUMBER; BEGIN "
        "DBMS_PARALLEL_EXECUTE.CREATE_TASK(l_task); "
        "DBMS_PARALLEL_EXECUTE.CREATE_CHUNKS_BY_NUMBER_COL(l_task, USER, 'ZZ_ACC', 'ACCOUNT_ID', 10); "
        "DBMS_PARALLEL_EXECUTE.RUN_TASK(l_task, 'UPDATE zz_acc SET v = 1 WHERE account_id BETWEEN :start_id AND :end_id', "
        "DBMS_SQL.NATIVE, parallel_level => 4); "
        "IF DBMS_PARALLEL_EXECUTE.TASK_STATUS(l_task) <> DBMS_PARALLEL_EXECUTE.FINISHED THEN RAISE PROGRAM_ERROR; END IF; "
        "DBMS_PARALLEL_EXECUTE.DROP_TASK(l_task); END;"))
    pg.execute("SELECT zz_par()")
    pg.execute("SELECT count(*) FROM zz_acc WHERE v = 1")
    assert pg.fetchone()[0] == 25


@live
def test_commit_in_handler_block_behaves_as_oracle(schema):
    """Measured on Oracle 19c: run 1 ends DONE; run 2 commits RUNNING, rolls
    the work back, commits FAILED with SQLCODE -1476 and re-raises."""
    from schema.compat_pack import with_search_path
    name, cur = schema
    cur.execute("CREATE TABLE zz_step (id numeric, status varchar(10), note varchar(200)); CREATE TABLE zz_work (v numeric)")
    src = ("CREATE OR REPLACE PROCEDURE zz_step_run (p_id NUMBER, p_div NUMBER) IS l_msg VARCHAR2(200); BEGIN "
           "INSERT INTO zz_step VALUES (p_id, 'RUNNING', NULL); COMMIT; "
           "INSERT INTO zz_work VALUES (100 / p_div); UPDATE zz_step SET status = 'DONE' WHERE id = p_id; COMMIT; "
           "EXCEPTION WHEN ZERO_DIVIDE THEN ROLLBACK; l_msg := SQLCODE; "
           "UPDATE zz_step SET status = 'FAILED', note = l_msg WHERE id = p_id; COMMIT; RAISE; END;")
    cur.execute(with_search_path(fix_transaction_control(conv(src)), name))
    cur.execute("CALL zz_step_run(1, 4)")
    with pytest.raises(Exception) as e:
        cur.execute("CALL zz_step_run(2, 0)")
    assert e.value.pgcode == "22012"
    cur.execute("SELECT id::int, status, note FROM zz_step ORDER BY id")
    assert cur.fetchall() == [(1, "DONE", None), (2, "FAILED", "-1476")]
    cur.execute("SELECT v FROM zz_work")
    assert [r[0] for r in cur.fetchall()] == [25]


@live
def test_cursor_fetched_across_commit_behaves_as_oracle(schema):
    """PKG_ARCHIVE's pattern; Oracle 19c archives rows 3,5,6,8,9,11,12,14."""
    from schema.compat_pack import with_search_path
    from schema.package_types import pg_column_resolver
    name, cur = schema
    cur.execute("CREATE TABLE zz_acct (acct_id numeric PRIMARY KEY, status varchar(10)); "
                "CREATE TABLE zz_stmt (stmt_id numeric PRIMARY KEY, acct_id numeric, body varchar(50), "
                "age numeric, archived char(1) DEFAULT 'N')")
    cur.execute("INSERT INTO zz_acct VALUES (1, 'CLOSED'), (2, 'OPEN'), (3, 'CLOSED')")
    cur.execute("INSERT INTO zz_stmt (stmt_id, acct_id, body, age) "
                "SELECT i, 1 + i % 3, 'text ' || i, 5 + i FROM generate_series(1, 14) i")
    src = ("CREATE OR REPLACE PROCEDURE zz_archive (p_min_age NUMBER) IS TYPE t_ids IS TABLE OF ROWID; l_rowids t_ids; "
           "CURSOR c_old IS SELECT s.ROWID FROM zz_stmt s JOIN zz_acct a ON a.acct_id = s.acct_id "
           "WHERE a.status = 'CLOSED' AND s.age >= p_min_age; BEGIN OPEN c_old; LOOP "
           "FETCH c_old BULK COLLECT INTO l_rowids LIMIT 3; EXIT WHEN l_rowids.COUNT = 0; "
           "FORALL i IN 1 .. l_rowids.COUNT UPDATE zz_stmt SET body = NULL, archived = 'Y' WHERE ROWID = l_rowids(i); "
           "COMMIT; END LOOP; CLOSE c_old; END;")
    out = with_search_path(fix_transaction_control(conv(src, pg_column_resolver(cur, name))), name)
    assert "WITH HOLD" in out and "ctid" not in out
    cur.execute(out)
    cur.execute("CALL zz_archive(8)")
    cur.execute("SELECT stmt_id::int FROM zz_stmt WHERE archived = 'Y' ORDER BY 1")
    assert [r[0] for r in cur.fetchall()] == [3, 5, 6, 8, 9, 11, 12, 14]


@pytest.mark.parametrize("expr", ['"BANKCORE"."SEQ_EOD_STEP"."NEXTVAL"', "seq_eod_step.NEXTVAL"])
def test_sequence_default_is_kept(expr):
    """DEFAULT seq.NEXTVAL was dropped: inserts relying on it failed (NOT NULL)."""
    from schema.metadata_migrator import MetadataMigrator
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.tgt_db = "postgres"
    assert m._translate_default(expr, "bankcore", "eod_step") == \
        "nextval('\"bankcore\".\"seq_eod_step\"'::text::regclass)"


def test_bulk_collect_of_whole_rows_selects_the_row():
    out = conv("PROCEDURE p IS TYPE tt IS TABLE OF loan_account%ROWTYPE; l tt; BEGIN "
               "SELECT * BULK COLLECT INTO l FROM loan_account WHERE principal_outstanding > 0; END;")
    assert "l := ARRAY(SELECT loan_account FROM loan_account WHERE principal_outstanding > 0);" in out


# ── error stack read by a logging routine (PKG_ERRORS.LOG_ERROR) ─────────────

def test_format_error_stack_outside_a_handler_reads_the_recorded_error():
    """Before the routine's first handler SQLERRM is not available in PL/pgSQL;
    FORMAT_ERROR_STACK / _BACKTRACE were turned into a bare SQLERRM there."""
    out = conv("PROCEDURE log_it IS BEGIN INSERT INTO t (s, b) VALUES "
               "(DBMS_UTILITY.FORMAT_ERROR_STACK, DBMS_UTILITY.FORMAT_ERROR_BACKTRACE); END;")
    assert "VALUES (ora_error_stack(), ora_error_stack())" in out
    assert "SQLERRM" not in out


def test_format_error_stack_inside_a_handler_adds_oracles_newline():
    out = conv("PROCEDURE p IS m VARCHAR2(4000); BEGIN NULL; EXCEPTION WHEN OTHERS THEN "
               "m := DBMS_UTILITY.FORMAT_ERROR_STACK; END;")
    assert "m := (SQLERRM || chr(10));" in out.replace("CHR(", "chr(")


def test_autonomous_session_receives_the_callers_error():
    ddl = "\n".join(PLSQLTranspiler.ATX_SUPPORT_DDL)
    assert "SET ora.sqlstate TO %L" in ddl and "SET ora.sqlerrm TO %L" in ddl


@live
def test_logging_routine_called_from_a_handler_sees_the_error(schema):
    """Measured on Oracle 19c: a routine called from a WHEN OTHERS handler
    reads the caller's error -- SQLCODE -20101, FORMAT_ERROR_STACK = the
    message + newline; with no error the stack is NULL."""
    from schema.compat_pack import with_search_path
    name, cur = schema
    cur.execute("CREATE TABLE zz_log (code numeric, msg varchar(4000), stack varchar(4000))")
    for src in (
        "CREATE OR REPLACE PROCEDURE zz_log_it IS l_code NUMBER := SQLCODE; "
        "l_msg VARCHAR2(4000) := SUBSTR(SQLERRM, 1, 4000); BEGIN "
        "INSERT INTO zz_log VALUES (l_code, l_msg, DBMS_UTILITY.FORMAT_ERROR_STACK); END;",
        "CREATE OR REPLACE PROCEDURE zz_fail IS BEGIN "
        "RAISE_APPLICATION_ERROR(-20101, 'Insufficient funds'); "
        "EXCEPTION WHEN OTHERS THEN zz_log_it(); END;",
    ):
        cur.execute(with_search_path(fix_transaction_control(conv(src)), name))
    cur.execute("SELECT zz_fail()")
    cur.execute("SELECT code::int, msg, stack FROM zz_log")
    assert cur.fetchall() == [(-20101, "Insufficient funds", "Insufficient funds\n")]
    cur.execute("SELECT oracle_compat.ora_set_error(NULL, NULL), oracle_compat.ora_error_stack()")
    assert cur.fetchone()[1] is None


def test_named_handler_that_calls_out_records_the_error():
    out = conv("PROCEDURE p IS BEGIN NULL;\nEXCEPTION\n  WHEN NO_DATA_FOUND OR ZERO_DIVIDE THEN\n"
               "    BEGIN NULL; EXCEPTION WHEN OTHERS THEN NULL; END;\n    log_it('p');\nEND;")
    assert out.count("ora_set_error(SQLSTATE, SQLERRM)") == 1
    assert "division_by_zero THEN PERFORM ora_set_error(SQLSTATE, SQLERRM);" in out
    # CASE WHEN ... THEN f(...) is an expression, not a handler
    out = conv("FUNCTION f(a NUMBER) RETURN NUMBER IS BEGIN RETURN CASE WHEN a > 0 THEN abs(a) END; END;")
    assert "ora_set_error" not in out


def test_recorded_error_keeps_rollback_to_savepoint_first_and_ignores_values():
    """BANKCORE RUN_STANDING_INSTRUCTIONS: the savepoint rewrite needs ROLLBACK TO
    right after THEN; an INSERT's VALUES (...) line is not a call."""
    src = ("PROCEDURE p IS BEGIN SAVEPOINT s1; UPDATE t SET a = 1;\nEXCEPTION\n"
           "  WHEN ZERO_DIVIDE THEN\n    ROLLBACK TO s1;\n    INSERT INTO log_t (a)\n    VALUES (1);\nEND;")
    out = conv(src)
    assert "ora_set_error" not in out
    out = conv(src.replace("VALUES (1);", "VALUES (1);\n    log_it('p');"))
    assert "ora_set_error(SQLSTATE, SQLERRM)" in out
    assert "ROLLBACK TO" not in out and "SAVEPOINT" not in out     # savepoint rewrite still applied


def test_goto_loop_conversion_unaffected():
    """FN_RETRY_LOCK: GOTO back to a label becomes LOOP ... END LOOP around the
    whole rest of the body (a shared class attribute was overwritten once)."""
    out = conv("FUNCTION f(p NUMBER) RETURN BOOLEAN IS n PLS_INTEGER := 0; d NUMBER; BEGIN\n"
               "  <<again>>\n  n := n + 1;\n  BEGIN SELECT 1 INTO d FROM dual; RETURN TRUE;\n"
               "  EXCEPTION WHEN TOO_MANY_ROWS THEN\n    IF n < 3 THEN log_it(n); GOTO again; END IF;\n"
               "  END;\n  RETURN FALSE;\nEND;")
    assert out.index("RETURN FALSE") < out.index("END LOOP again")


# ── PKG_ERRORS.RAISE_ERROR / ERROR_TEXT (measured on Oracle 19c) ─────────────

def test_raise_application_error_with_a_variable_code_keeps_it():
    out = conv("PROCEDURE p(c PLS_INTEGER) IS BEGIN RAISE_APPLICATION_ERROR(c, 'x', TRUE); END;")
    assert "USING ERRCODE = ora_app_errcode(c)" in out


def test_exists_on_an_integer_keyed_table_with_negative_keys():
    out = conv("FUNCTION f(k PLS_INTEGER) RETURN VARCHAR2 IS TYPE t IS TABLE OF VARCHAR2(20) INDEX BY PLS_INTEGER; "
               "m t; BEGIN m(-20101) := 'a'; IF m.EXISTS(k) THEN RETURN m(k); END IF; RETURN 'none'; END;")
    assert "((m)[k] IS NOT NULL)" in out and "BETWEEN 1" not in out


@live
def test_raise_error_and_error_text_like_oracle(schema):
    """Oracle: raise_error(-20101, 'acct 42') → SQLCODE -20101, 'ORA-20101:
    Insufficient funds: acct 42'; error_text(-20105) = 'Journal entry is not
    balanced', error_text(1) = 'Application error 1'."""
    from schema.compat_pack import with_search_path
    name, cur = schema
    src = ("CREATE OR REPLACE FUNCTION txt(p PLS_INTEGER) RETURN VARCHAR2 IS "
           "TYPE t IS TABLE OF VARCHAR2(200) INDEX BY PLS_INTEGER; m t; BEGIN "
           "m(-20101) := 'Insufficient funds'; m(-20105) := 'Journal entry is not balanced'; "
           "IF m.EXISTS(p) THEN RETURN m(p); END IF; RETURN 'Application error ' || p; END;")
    cur.execute(with_search_path(conv(src), name))
    cur.execute(with_search_path(conv(
        "CREATE OR REPLACE PROCEDURE raise_error(p_code PLS_INTEGER, p_text VARCHAR2) IS BEGIN "
        "RAISE_APPLICATION_ERROR(p_code, txt(p_code) || CASE WHEN p_text IS NOT NULL THEN ': ' || p_text END, TRUE); "
        "END;"), name))
    cur.execute("SELECT txt(-20105), txt(1), txt(-20100)")
    assert cur.fetchone() == ("Journal entry is not balanced", "Application error 1", "Application error -20100")
    with pytest.raises(Exception) as e:
        cur.execute("SELECT raise_error(-20101, 'acct 42')")
    assert e.value.pgcode == "U0101" and "Insufficient funds: acct 42" in str(e.value)
    cur.execute("SELECT oracle_compat.ora_sqlcode('U0101')")
    assert cur.fetchone()[0] == -20101
