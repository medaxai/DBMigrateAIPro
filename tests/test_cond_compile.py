"""PLS-09: Oracle conditional compilation is resolved at conversion time, as
Oracle resolves it at compile time: DBMS_DB_VERSION from the source's
version, $$PLSQL_UNIT / $$PLSQL_LINE, and PLSQL_CCFLAGS when known.
Anything that cannot be known is a blocker, not a guess."""

import os

import pytest

from schema.cond_compile import resolve
from schema.transpiler import PLSQLTranspiler

SRC = """PROCEDURE log_it (m VARCHAR2) IS BEGIN
  $IF DBMS_DB_VERSION.VER_LE_11_2 $THEN
    INSERT INTO log_t VALUES (m, 'old');
  $ELSIF DBMS_DB_VERSION.VERSION >= 12 AND $$debug IS NULL $THEN
    INSERT INTO log_t VALUES (m || ' @' || $$PLSQL_UNIT || ':' || $$PLSQL_LINE, 'new');
  $ELSE
    $ERROR 'unsupported ' || $$PLSQL_UNIT $END
  $END
END;"""


def conv(**kw):
    return PLSQLTranspiler(**kw).transpile(SRC)


def test_branch_for_the_source_version_is_kept():
    r = conv(oracle_version=(19, 0), ccflags={})
    assert not r.blockers and "$IF" not in r.converted
    assert "INSERT INTO log_t VALUES (m || ' @' || 'LOG_IT' || ':' || 5, 'new');" in r.converted
    assert "'old'" not in r.converted


def test_old_version_takes_the_first_branch_and_later_unknowns_do_not_matter():
    r = conv(oracle_version=(11, 2))           # $$debug is never evaluated: the first branch wins
    assert not r.blockers and "'old'" in r.converted and "'new'" not in r.converted


def test_unknown_flag_without_ccflags_is_a_blocker():
    r = conv(oracle_version=(19, 0))
    assert r.blockers and "$$debug" in r.blockers[0] and "$IF" in r.converted


def test_active_error_directive_is_a_blocker():
    r = conv(oracle_version=(19, 0), ccflags={"debug": 1})
    assert r.blockers and r.blockers[0].startswith("$ERROR directive is active")


def test_nested_and_three_valued_logic():
    src = ("$IF $$a $THEN A; $IF $$b = 2 $THEN B; $ELSE C; $END $ELSIF NOT $$a $THEN D; $ELSE E; $END")
    assert resolve(src, ccflags={"a": True, "b": 2})[0].split() == ["A;", "B;"]
    assert resolve(src, ccflags={"a": False})[0].split() == ["D;"]
    assert resolve(src, ccflags={})[0].split() == ["E;"]           # NULL: neither a nor NOT a


def test_directives_in_strings_and_comments_are_text():
    src = "x := '$IF'; -- $IF x $THEN\ny := $$PLSQL_UNIT;"
    out, _w, blockers = resolve(src, unit="P")
    assert not blockers and out == "x := '$IF'; -- $IF x $THEN\ny := 'P';"


def test_package_constant_condition_is_not_guessed():
    out, _w, blockers = resolve("$IF pkg.c_debug $THEN NULL; $END", ccflags={})
    assert blockers and "pkg.c_debug" in blockers[0]


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_resolved_routine_compiles_and_runs():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA dbm_pls09; SET LOCAL search_path TO dbm_pls09")
        cur.execute("CREATE TABLE log_t (m text, v text)")
        r = conv(oracle_version=(19, 0), ccflags={})
        cur.execute(r.converted)
        call = "CALL" if "CREATE OR REPLACE PROCEDURE" in r.converted else "SELECT"
        cur.execute(f"{call} log_it('hi')")
        cur.execute("SELECT m, v FROM log_t")
        assert cur.fetchall() == [("hi @LOG_IT:5", "new")]
    finally:
        conn.rollback()
        conn.close()


def test_ccflags_parsing():
    from schema.cond_compile import parse_ccflags
    assert parse_ccflags("debug:TRUE, level:2, tag:'a,b', off:NULL") == {
        "debug": True, "level": 2, "tag": "a,b", "off": None}
    assert parse_ccflags(None) == {}
