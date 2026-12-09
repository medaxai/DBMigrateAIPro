"""FN-16: Oracle GREATEST / LEAST return NULL when any argument is NULL;
PostgreSQL's built-ins ignore NULLs. Converted code calls the compatibility
pack's ora_greatest / ora_least, which keep Oracle's rule."""

import os

import pytest

from schema.transpiler import PLSQLTranspiler
from schema.trigger_converter import translate_trigger_body


def test_routines_views_and_triggers_use_the_null_safe_versions():
    out = PLSQLTranspiler().transpile(
        "FUNCTION f (a NUMBER, b NUMBER) RETURN NUMBER IS BEGIN RETURN GREATEST(a, b) - least(a, 0); END;"
    ).converted
    assert "ora_greatest(a, b)" in out and "ora_least(a, 0)" in out
    assert "ora_greatest(" in PLSQLTranspiler().convert_query("SELECT GREATEST(sal, comm) FROM emp").converted
    assert "ora_least(:x" not in translate_trigger_body("BEGIN :NEW.x := LEAST(:NEW.x, 10); END;")
    assert "NEW.x := ora_least(NEW.x, 10)" in translate_trigger_body("BEGIN :NEW.x := LEAST(:NEW.x, 10); END;")


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
@pytest.mark.parametrize("expr, want", [
    ("ora_greatest(1, NULL)", None),                    # Oracle: NULL (PostgreSQL GREATEST: 1)
    ("ora_least(NULL::int, 4)", None),
    ("ora_greatest(1, 5, 3)", 5),
    ("ora_least(2.5, 1, 7)", 1),
    ("ora_greatest('b'::text, 'a')", "b"),
    ("ora_least(date '2026-01-02', date '2026-01-01')::text", "2026-01-01"),
])
def test_live_matches_oracle(expr, want):
    psycopg2 = pytest.importorskip("psycopg2")
    from schema.compat_pack import install
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        assert install(cur) == []
        cur.execute("SET LOCAL search_path TO oracle_compat, public")
        cur.execute(f"SELECT {expr}")
        assert cur.fetchone()[0] == want
    finally:
        conn.rollback()
        conn.close()
