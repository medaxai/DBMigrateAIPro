"""Oracle built-in packages → PostgreSQL: the catalog and the conversions.
(The end-to-end compile-and-run check against PostgreSQL is in the PR.)"""

from __future__ import annotations

import pytest

from schema.dbms_map import (AUTO, CATALOG, EXTENSION, REDESIGN, classify_calls,
                             convert_dbms_calls, find_mapping)
from schema.transpiler import PLSQLTranspiler


def _conv(body):
    w = []
    out, ext = convert_dbms_calls(body, w)
    return out, ext, w


@pytest.mark.parametrize("src,expected", [
    ("DBMS_LOCK.SLEEP(2);", "PERFORM pg_sleep(2);"),
    ("x := DBMS_RANDOM.VALUE;", "x := random();"),
    ("x := DBMS_RANDOM.VALUE(1, 10);", "x := ((1) + random() * ((10) - (1)));"),
    ("n := DBMS_LOB.GETLENGTH(c);", "n := pg_catalog.length(c);"),
    ("s := DBMS_LOB.SUBSTR(c, 5, 7);", "s := substr(c, 7, 5);"),
    ("s := DBMS_LOB.SUBSTR(c, 5);", "s := substr(c, 1, 5);"),
    ("p := DBMS_LOB.INSTR(c, 'x');", "p := position('x' IN c);"),
    ("DBMS_LOB.APPEND(c, ' more');", "c := c || ' more';"),
    ("DBMS_APPLICATION_INFO.SET_MODULE('m', 'a');",
     "PERFORM set_config('application_name', 'm', false);"),
    ("q := DBMS_ASSERT.ENQUOTE_NAME(t);", "q := quote_ident(t);"),
    ("t0 := DBMS_UTILITY.GET_TIME;", "t0 := (extract(epoch FROM clock_timestamp()) * 100)::bigint;"),
    ("m := DBMS_UTILITY.FORMAT_ERROR_STACK;", "m := SQLERRM;"),
    ("r := UTL_RAW.CAST_TO_RAW('a');", "r := convert_to('a', 'UTF8');"),
    ("DBMS_ALERT.SIGNAL('evt', 'go');", "PERFORM dbms_alert.signal('evt', 'go'); PERFORM pg_notify('evt', 'go');"),
])
def test_auto_conversions(src, expected):
    out, _ext, _w = _conv(src)
    assert out == expected


def test_named_arguments_are_understood():
    out, _e, _w = _conv("DBMS_STATS.GATHER_TABLE_STATS(ownname => 'HR', tabname => 'EMP', cascade => TRUE);")
    assert out == "EXECUTE format('ANALYZE %I.%I', lower('HR'), lower('EMP'));"


def test_extension_backed_conversions_name_the_extension():
    out, ext, w = _conv("h := DBMS_CRYPTO.HASH(r, DBMS_CRYPTO.HASH_SH256); d := UTL_MATCH.EDIT_DISTANCE(a, b);")
    # UTL_MATCH as Oracle computes it (bytes, -1 for ''): compat pack, not levenshtein
    assert out == "h := digest(r, 'sha256'); d := utl_match_edit_distance(a, b);"
    assert ext == ["fuzzystrmatch", "pgcrypto"]
    assert any("CREATE EXTENSION IF NOT EXISTS pgcrypto" in x for x in w)


def test_redesign_calls_stay_and_say_what_to_do():
    src = "x := DBMS_METADATA.GET_DDL('TABLE', 'T'); DBMS_FLASHBACK.ENABLE_AT_TIME(t);"
    out, _e, w = _conv(src)
    assert out == src
    assert any(x.startswith("DBMS_METADATA.GET_DDL: use pg_get_functiondef") for x in w)
    assert any(x.startswith("DBMS_FLASHBACK.ENABLE_AT_TIME") for x in w)


def test_packages_emulated_at_run_time_are_not_flagged():
    # DBMS_SQL / UTL_FILE / UTL_SMTP / UTL_HTTP / DBMS_XMLGEN: compat_packages.py
    src = "c := DBMS_SQL.OPEN_CURSOR; UTL_FILE.PUT_LINE(f, 'x'); UTL_SMTP.QUIT(c);"
    _out, _e, w = _conv(src)
    assert not any(x.startswith(("DBMS_SQL", "UTL_FILE", "UTL_SMTP")) for x in w)


def test_unsupported_argument_shape_is_left_and_warned():
    src = "DBMS_LOB.APPEND(a);"
    out, _e, w = _conv(src)
    assert out == src and any("DBMS_LOB.APPEND: argument form not converted" in x for x in w)
    # COMPARE with an amount and offsets compares those ranges only
    assert _conv("p := DBMS_LOB.COMPARE(a, b, 10, 1, 3);")[0] == (
        "p := (CASE WHEN substr(a, (1)::int, (10)::int) = substr(b, (3)::int, (10)::int) THEN 0 "
        "WHEN substr(a, (1)::int, (10)::int) < substr(b, (3)::int, (10)::int) THEN -1 ELSE 1 END);")
    # INSTR with an offset and occurrence is converted (oracle_instr)
    assert _conv("p := DBMS_LOB.INSTR(c, 'x', 5, 2);")[0] == "p := oracle_instr(c, 'x', 5, 2);"


def test_unknown_member_is_reported():
    _o, _e, w = _conv("DBMS_FOO.BAR(1);")
    assert any("DBMS_FOO.BAR: no PostgreSQL mapping known" in x for x in w)


def test_placeholders_do_not_retrigger():
    out, _e, w = _conv("DBMS_OUTPUT.ENABLE(1000); DBMS_LOB.CREATETEMPORARY(c, TRUE);")
    assert out.count("NULL /*") == 2 and "DBMS_" not in out and w == []


def test_lob_calls_survive_the_builtin_rewrites():
    """INSTR/SUBSTR builtins run after: they must not touch DBMS_LOB calls."""
    r = PLSQLTranspiler().transpile(
        "CREATE OR REPLACE FUNCTION f(c CLOB) RETURN NUMBER IS BEGIN "
        "RETURN DBMS_LOB.INSTR(c, 'x') + DBMS_LOB.GETLENGTH(c); END f;")
    assert "position('x' IN c)" in r.converted and "DBMS_LOB" not in r.converted


def test_raw_length_and_long_raw_types():
    r = PLSQLTranspiler().transpile(
        "CREATE OR REPLACE PROCEDURE p IS v RAW(64); w LONG RAW; BEGIN NULL; END p;")
    assert "v BYTEA;" in r.converted and "w BYTEA;" in r.converted
    assert "TEXT BYTEA" not in r.converted


def test_catalog_entries_are_well_formed_and_findable():
    assert {m.strategy for m in CATALOG} == {AUTO, EXTENSION, REDESIGN}
    for m in CATALOG:
        assert m.package and m.member and m.postgres
        if m.strategy == EXTENSION:
            assert m.extension
    assert find_mapping("dbms_lob", "substr").strategy == AUTO
    assert find_mapping("DBMS_SQL", "PARSE").strategy == REDESIGN      # whole-package entry
    assert find_mapping("DBMS_SCHEDULER", "CREATE_JOB").extension == "pg_cron"


def test_assessment_uses_the_catalog():
    from schema.assessor import _classify_complexity
    auto_only = "BEGIN DBMS_OUTPUT.PUT_LINE('x'); DBMS_LOCK.SLEEP(1); END;"
    cx, auto, *_rest, warns = _classify_complexity(auto_only, 10)
    assert cx == "SIMPLE" and auto is True                    # was COMPLEX
    assert any("converted automatically" in w for w in warns)
    redesign = "BEGIN c := DBMS_SQL.OPEN_CURSOR; END;"
    cx, auto, *_rest, warns = _classify_complexity(redesign, 10)
    assert cx == "COMPLEX" and auto is False
    assert any("DBMS_SQL.OPEN_CURSOR" in w for w in warns)


def test_classify_calls_lists_each_member_once():
    calls = classify_calls("DBMS_LOB.SUBSTR(a,1); dbms_lob.substr(b,2); UTL_RAW.LENGTH(r)")
    assert [(p, m) for p, m, _ in calls] == [("DBMS_LOB", "SUBSTR"), ("UTL_RAW", "LENGTH")]
