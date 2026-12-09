"""Oracle's NULL-tolerant || (catalog SEM-02): 'a' || NULL is 'a' in Oracle
and NULL in PostgreSQL. Every || chain of the Oracle source becomes concat()
(NULLIF(concat(...), '') when an empty result is possible), the IMMUTABLE
coalesce form where PostgreSQL needs one, and stays || where it is safe."""

import os

import pytest

from schema.metadata_migrator import MetadataMigrator
from schema.null_concat import null_tolerant_concat as nc
from schema.transpiler import PLSQLTranspiler


def conv(src):
    return PLSQLTranspiler().transpile(src).converted


def q(sql):
    return PLSQLTranspiler().convert_query(sql).converted


# ── the rewrite itself ──────────────────────────────────────────────────────

def test_column_and_literal():
    assert nc("v := first_name || ' ' || last_name;") == "v := concat(ora_str(first_name), ' ', ora_str(last_name));"


def test_null_literal_operand():
    assert nc("v := 'a' || NULL;") == "v := concat('a', NULL);"


def test_chain_without_literal_can_be_null():
    # Oracle: NULL || NULL is NULL (an empty string is NULL)
    assert nc("v := a || b;") == "v := NULLIF(concat(ora_str(a), ora_str(b)), '');"
    assert nc("v := '' || a;") == "v := NULLIF(concat('', ora_str(a)), '');"


def test_literal_only_chain_unchanged():
    assert nc("SELECT 'x' || 'y' FROM dual") == "SELECT 'x' || 'y' FROM dual"


def test_operands_end_at_keywords_and_operators():
    out = nc("SELECT e.ename || ' (' || e.job || ')' AS label FROM emp e WHERE e.ename || 'x' = 'KINGx'")
    assert out == "SELECT concat(ora_str(e.ename), ' (', ora_str(e.job), ')') AS label FROM emp e WHERE concat(ora_str(e.ename), 'x') = 'KINGx'"
    assert nc("IF v_msg || v_extra IS NULL THEN") == "IF NULLIF(concat(ora_str(v_msg), ora_str(v_extra)), '') IS NULL THEN"
    assert nc("f(p_text => 'k=' || v, p2 => 1);") == "f(p_text => concat('k=', ora_str(v)), p2 => 1);"


def test_nested_calls_and_case():
    assert nc("v := UPPER(a || b) || c;") == "v := NULLIF(concat(UPPER(NULLIF(concat(ora_str(a), ora_str(b)), '')), ora_str(c)), '');"
    assert nc("x := 'A' || CASE WHEN f THEN b || c ELSE 'z' END || 'B';") == \
        "x := concat('A', ora_str(CASE WHEN f THEN NULLIF(concat(ora_str(b), ora_str(c)), '') ELSE 'z' END), 'B');"


def test_literals_comments_and_binds():
    out = nc("v := 1; -- a || b\n w := 'it''s || ' || :new.name || '%'; /* x || y */")
    assert out == "v := 1; -- a || b\n w := concat('it''s || ', ora_str(:new.name), '%'); /* x || y */"


def test_dynamic_sql_keeps_its_shape():
    out = nc("EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM t WHERE 1=1' || v_filter INTO n;")
    assert out == "EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM t WHERE 1=1' || concat(v_filter) INTO n;"
    assert nc("OPEN c FOR 'SELECT * FROM ' || p_tab;") == "OPEN c FOR 'SELECT * FROM ' || concat(p_tab);"


def test_conditional_compilation_markers_end_operands():
    src = "$IF x $THEN v := 'a' || b; $ELSE v := c || 'd'; $END"
    assert nc(src) == "$IF x $THEN v := concat('a', ora_str(b)); $ELSE v := concat(ora_str(c), 'd'); $END"


def test_immutable_style():
    assert nc("first || ' ' || last", style="coalesce") == \
        "(coalesce(oracle_compat.ora_str_i(first), '') || ' ' || coalesce(oracle_compat.ora_str_i(last), ''))"
    assert nc("a || b", style="coalesce") == "NULLIF(coalesce(oracle_compat.ora_str_i(a), '') || coalesce(oracle_compat.ora_str_i(b), ''), '')"


# ── where the converter applies it ──────────────────────────────────────────

def test_routine_body():
    out = conv("PROCEDURE p (a VARCHAR2) IS v VARCHAR2(100); BEGIN v := 'Hello ' || a; "
               "DBMS_OUTPUT.PUT_LINE('Total: ' || TO_CHAR(2) || ' rows'); END;")
    assert "v := concat('Hello ', ora_str(a));" in out
    assert "concat('Total: ', TO_CHAR(2)::text, ' rows')" in out or "concat('Total: ', TO_CHAR(2), ' rows')" in out


def test_view():
    out = q("SELECT c.first_name || ' ' || c.last_name AS full_name FROM customer c")
    assert "concat(ora_str(c.first_name), ' ', ora_str(c.last_name)) AS full_name" in out


def test_converter_own_array_and_jsonb_concat_untouched():
    # collections: the converter writes t := t || __bc_t / coalesce(..) || ARRAY[..]
    out = conv("PROCEDURE p IS TYPE t_ids IS TABLE OF NUMBER; ids t_ids := t_ids(); BEGIN "
               "ids.EXTEND; ids(ids.LAST) := 5; END;")
    assert "concat(" not in out and "||" in out


def test_generated_column_uses_the_immutable_form():
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.src_db, m.tgt_db = "oracle", "postgres"
    m._tgt_name = lambda n: n.lower()

    class Col:
        name, data_type, length, precision, scale = "FULL_NAME", "VARCHAR2", 200, None, None
    sql = m._virtual_column_sql('"s"."t"', Col, '"FIRST_NAME"||\' \'||"LAST_NAME"')
    assert "coalesce(oracle_compat.ora_str_i(first_name), '') || ' ' || coalesce(oracle_compat.ora_str_i(last_name), '')" in sql
    assert "concat(" not in sql


def test_index_expression_and_check_use_the_immutable_form():
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.src_db, m.tgt_db = "oracle", "postgres"
    m._tgt_name = lambda n: n.lower()
    assert "coalesce(oracle_compat.ora_str_i(\"a\"), '')" in m._index_expr('UPPER("A"||"B")')
    assert "coalesce(oracle_compat.ora_str_i(code), '')" in m._translate_condition("code || 'X' <> 'X'")


# ── behaviour on PostgreSQL (live) ──────────────────────────────────────────

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_results_match_oracle_on_postgres():
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.live_compat import install_compat
    with psycopg2.connect(DSN) as c:
        compat = install_compat(c)
        cur = c.cursor()
        cur.execute(f"SET search_path TO public, {compat}")
        # Oracle 19c's result for a := 'x', b := NULL, n := NULL, amt NUMBER(10,2) := 1.50,
        # half := 0.5, i := 7, ch CHAR(3) := 'a'
        cases = {
            "a || b": "x", "b || n": None, "'[' || b || ']'": "[]", "a || '-' || 5": "x-5",
            "'x' || amt": "x1.5", "'x' || half": "x.5", "'x' || -half": "x-.5", "'x' || amt / 0.6": "x2.5",
            "'x' || i": "x7", "ch || 'b'": "a  b",
        }
        row = ("SELECT 'x'::text a, NULL::text b, NULL::text n, 1.50::numeric(10,2) amt, "
               "0.5::numeric half, 7 i, 'a'::char(3) ch")
        for expr, want in cases.items():
            for style in ("concat", "coalesce"):
                if style == "coalesce" and expr == "ch || 'b'":
                    continue     # IMMUTABLE form writes CHAR as ::text (as before); see SEM-21
                sql = f"SELECT {nc(expr, style=style)} FROM ({row}) t"
                cur.execute(sql)
                assert cur.fetchone()[0] == want, (expr, style, sql)
