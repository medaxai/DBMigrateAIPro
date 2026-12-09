"""Oracle's division precision (catalog SEM-20).

An Oracle NUMBER holds 20 base-100 digits from the first non-zero pair, and
every quotient is rounded to that: 100/7 = 14.28571428571428571428571428571428571429.
PostgreSQL's numeric division keeps about 16-20 digits. a / b converts to
ora_div(a, b) (compatibility pack) unless a migration chooses native division.
The expected values below were measured on Oracle 19c (TO_CHAR(a/b, 'TM9')).
"""

import os

import pytest

from schema.transpiler import (PLSQLTranspiler, division_mode, oracle_division,
                               set_division_mode)


@pytest.fixture(autouse=True)
def _restore_mode():
    before = division_mode()
    yield
    set_division_mode(before)


def od(s):
    return oracle_division(s, exact=True)


# ── the rewrite ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("src,want", [
    ("x := a / b;", "x := ora_div(a, b);"),
    ("x := a * b / c;", "x := ora_div(a * b, c);"),          # same precedence, left to right
    ("x := a / b * c;", "x := ora_div(a, b) * c;"),
    ("x := a / b / c;", "x := ora_div(ora_div(a, b), c);"),
    ("x := a + b / c - d;", "x := a + ora_div(b, c) - d;"),
    ("x := a - b / c;", "x := a - ora_div(b, c);"),
    ("x := -a / b;", "x := ora_div(-a, b);"),
    ("x := a / -b;", "x := ora_div(a, -b);"),
    ("x := (a + b) / 2;", "x := ora_div((a + b), 2);"),
    ("x := ROUND(sal / 12, 2);", "x := ROUND(ora_div(sal, 12), 2);"),
    ("x := SUM(amt) / COUNT(*);", "x := ora_div(SUM(amt), COUNT(*));"),
    ("x := a::numeric / b::numeric(10,2);", "x := ora_div(a::numeric, b::numeric(10,2));"),
    ("x := arr[1] / 2;", "x := ora_div(arr[1], 2);"),
    ("x := :new.amt / 12;", "x := ora_div(:new.amt, 12);"),
    ('x := "Amount" / 2;', 'x := ora_div("Amount", 2);'),
    ("x := CASE WHEN f THEN 1 ELSE 2 END / 3;", "x := ora_div(CASE WHEN f THEN 1 ELSE 2 END, 3);"),
    ("IF a / b > 1 AND (c + d) / 2 < 5 THEN", "IF ora_div(a, b) > 1 AND ora_div((c + d), 2) < 5 THEN"),
    ("RETURN (a) / b;", "RETURN ora_div((a), b);"),
    ("SELECT a/b FROM t WHERE c/d > 0", "SELECT ora_div(a, b) FROM t WHERE ora_div(c, d) > 0"),
    # an untyped literal would be ambiguous among the integer overloads; Oracle reads it as NUMBER
    ("x := '10' / 4;", "x := ora_div('10'::numeric, 4);"),
])
def test_rewrite(src, want):
    assert od(src) == want


def test_strings_and_comments_untouched():
    src = "v := 'a/b' || c; -- a/b\n/* x / y */ y := 1;"
    assert od(src) == src


def test_native_mode_keeps_the_divisor_cast():
    assert oracle_division("x := a / b * c;", exact=False) == "x := a / b::numeric * c;"


def test_switch_drives_the_converter():
    src = "FUNCTION f(a NUMBER, b NUMBER) RETURN NUMBER IS BEGIN RETURN a / b; END;"
    set_division_mode("oracle")
    assert "RETURN ora_div(a, b);" in PLSQLTranspiler().transpile(src).converted
    set_division_mode("native")
    assert "RETURN a / b::numeric;" in PLSQLTranspiler().transpile(src).converted
    with pytest.raises(ValueError):
        set_division_mode("fast")


def test_cli_flag(tmp_path):
    from click.testing import CliRunner
    from main import cli
    f = tmp_path / "f.sql"
    f.write_text("CREATE OR REPLACE FUNCTION f(a NUMBER, b NUMBER) RETURN NUMBER IS BEGIN RETURN a / b; END;\n/\n")
    out = CliRunner().invoke(cli, ["--native-division", "transpile", "-i", str(f), "--no-warnings"]).output
    assert "a / b::numeric" in out and "ora_div" not in out


# ── on PostgreSQL (live) ────────────────────────────────────────────────────

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")

# (a, b, Oracle 19c's TO_CHAR(a/b, 'TM9'))
ORACLE = [
    ("1", "3", ".3333333333333333333333333333333333333333"),
    ("100", "7", "14.28571428571428571428571428571428571429"),
    ("2", "3", ".6666666666666666666666666666666666666667"),
    ("1", "7000000", ".0000001428571428571428571428571428571428571429"),
    ("123456789", "7", "17636684.14285714285714285714285714285714"),
    ("12345678901234567890", "3", "4115226300411522630"),
    ("1e30", "7", "142857142857142857142857142857.1428571429"),
    ("10", "4", "2.5"),
    ("-1", "3", "-.3333333333333333333333333333333333333333"),
    ("1", "-7", "-.1428571428571428571428571428571428571429"),
    ("1", "81", ".0123456790123456790123456790123456790123"),
    ("99999999999", "9999", "10001000.09990999099909990999099909990999"),
    ("7", "100000000000", ".00000000007"),
    ("0.000001", "3", ".0000003333333333333333333333333333333333333333"),
    ("355", "113", "3.14159292035398230088495575221238938053"),
    ("0", "5", "0"),
    ("1000", "7", "142.857142857142857142857142857142857143"),
    ("1.5", "0.6", "2.5"),
    ("99", "0.99", "100"),
]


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


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_quotients_match_oracle(pg):
    for a, b, want in ORACLE:
        pg.execute(f"SELECT ora_num_text(ora_div({a}::numeric, {b}::numeric))")
        assert pg.fetchone()[0] == want, (a, b)


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_types_resolve(pg):
    pg.execute("SELECT pg_typeof(ora_div(1, 3))::text, pg_typeof(ora_div(1::bigint, 3::smallint))::text, "
               "pg_typeof(ora_div(1.5::float8, 3))::text, ora_div(interval '1 day', 2)::text, "
               "ora_div(NULL::numeric, 3) IS NULL")
    assert pg.fetchone() == ("numeric", "numeric", "double precision", "12:00:00", True)
    with pytest.raises(Exception) as e:
        pg.execute("SELECT ora_div(1, 0)")
    assert getattr(e.value, "pgcode", None) == "22012"          # ORA-01476 through ora_sqlcode


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_products_display_as_oracle(pg):
    """Oracle rounds 100/7*7 to 100; PostgreSQL's exact product shows as 100 too."""
    for expr, want in [("ora_div(100, 7) * 7", "100"), ("ora_div(1, 3) * 3", ".9999999999999999999999999999999999999999"),
                       ("ora_div(2, 3) * 3", "2")]:
        pg.execute(f"SELECT ora_num_text({expr}), to_char({expr})")
        assert pg.fetchone() == (want, want), expr


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_converted_routine_returns_oracles_value(pg):
    set_division_mode("oracle")
    src = ("FUNCTION zz_div_share(total NUMBER, parts NUMBER) RETURN VARCHAR2 IS "
           "BEGIN RETURN 'share=' || total / parts; END;")
    pg.execute(PLSQLTranspiler().transpile(src).converted)
    pg.execute("SELECT zz_div_share(100, 7), zz_div_share(10, 4)")
    assert pg.fetchone() == ("share=14.28571428571428571428571428571428571429", "share=2.5")
