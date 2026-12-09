"""SQL-10: Oracle synonyms. A synonym for a table / view becomes a view of
the same name that can be written through; a sequence / routine / package
synonym is replaced in converted code by the object it names."""

import os

import pytest

from schema.synonyms import Synonym, apply, code_map, rewrite_code, view_sql
from schema.transpiler import PLSQLTranspiler

SYNS = [
    Synonym("APP", "ORD", "APP", "ORDERS", kind="TABLE"),
    Synonym("PUBLIC", "EMP_V", "APP", "V_EMP", kind="VIEW"),
    Synonym("APP", "R_ORD", "APP", "ORDERS", db_link="HQ.WORLD", kind="TABLE"),
    Synonym("APP", "ORD_SEQ", "APP", "ORDERS_SEQ", kind="SEQUENCE"),
    Synonym("APP", "CALC", "APP", "CALC_TOTAL", kind="FUNCTION"),
    Synonym("APP", "AUD", "APP", "PKG_AUDIT", kind="PACKAGE"),
    Synonym("PUBLIC", "AUD", "APP", "PKG_OTHER", kind="PACKAGE"),
    Synonym("APP", "GONE", "APP", "NOPE", problem="APP.NOPE does not exist"),
]


def test_views_for_table_synonyms():
    assert view_sql(SYNS[0], "APP", "app") == (
        'CREATE OR REPLACE VIEW "app"."ord" WITH (security_invoker = true) AS SELECT * FROM "app"."orders"')
    assert view_sql(SYNS[1], "APP", "app").startswith('CREATE OR REPLACE VIEW "public"."emp_v"')
    assert 'FROM "hq"."orders"' in view_sql(SYNS[2], "APP", "app")         # the db-link schema
    assert view_sql(SYNS[3], "APP", "app") is None


def test_code_map_private_wins_over_public():
    m = code_map(SYNS)
    assert m["AUD"] == ("PACKAGE", "PKG_AUDIT") and m["ORD_SEQ"] == ("SEQUENCE", "ORDERS_SEQ")
    assert "ORD" not in m and "GONE" not in m


def test_code_references_are_rewritten():
    w = []
    src = ("PROCEDURE p IS ord_seq_x NUMBER; BEGIN INSERT INTO ord VALUES (ord_seq.NEXTVAL, calc(1)); "
           "aud.log_it('x'); x := 'ord_seq.NEXTVAL calc(1)'; END;")
    out = rewrite_code(src, code_map(SYNS), w)
    assert "ORDERS_SEQ.NEXTVAL" in out and "CALC_TOTAL(1)" in out and "PKG_AUDIT.log_it" in out
    assert "INSERT INTO ord VALUES" in out                    # tables are left to the view
    assert "'ord_seq.NEXTVAL calc(1)'" in out                 # strings untouched
    assert w


def test_a_local_variable_with_the_synonyms_name_is_left_alone():
    out = rewrite_code("PROCEDURE p IS\n  calc NUMBER;\nBEGIN calc := 1; END;", code_map(SYNS), [])
    assert "CALC_TOTAL" not in out


def test_transpiler_uses_the_map():
    out = PLSQLTranspiler(synonyms=code_map(SYNS)).transpile(
        "PROCEDURE p IS n NUMBER; BEGIN n := ord_seq.NEXTVAL; END;").converted
    assert "nextval('orders_seq')" in out.lower()


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_write_through_the_synonym_view_fires_the_tables_trigger():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA app; SET LOCAL search_path TO app, public")
        cur.execute("""CREATE TABLE orders (id int PRIMARY KEY, amt numeric, stamped boolean DEFAULT false);
                       CREATE FUNCTION stamp() RETURNS trigger LANGUAGE plpgsql AS
                         $$ BEGIN NEW.stamped := true; RETURN NEW; END $$;
                       CREATE TRIGGER t_stamp BEFORE INSERT ON orders FOR EACH ROW EXECUTE FUNCTION stamp()""")
        res = {n: st for n, st, _ in apply(cur, SYNS[:1] + SYNS[3:4] + SYNS[7:], "APP", "app")}
        assert res == {"ORD": "applied", "ORD_SEQ": "in code", "GONE": "not converted"}
        cur.execute("INSERT INTO ord (id, amt) VALUES (1, 10)")
        cur.execute("UPDATE ord SET amt = amt + 5 WHERE id = 1")
        cur.execute("SELECT id, amt, stamped FROM orders")
        assert [(a, int(b), c) for a, b, c in cur.fetchall()] == [(1, 15, True)]
        cur.execute("DELETE FROM ord")
        cur.execute("SELECT count(*) FROM orders")
        assert cur.fetchone()[0] == 0
    finally:
        conn.rollback()
        conn.close()


ORA = os.environ.get("DBMIGRATE_ORACLE_ERAS_CONN")      # saved connection to the ERAS sample schema


@pytest.mark.skipif(not ORA, reason="DBMIGRATE_ORACLE_ERAS_CONN not set")
def test_live_reads_eras_synonyms():
    from schema.synonyms import read_synonyms
    from scripts.code_bench import _connect
    ora = _connect(ORA, "oracle")
    try:
        got = {(s.name, s.target, s.kind) for s in read_synonyms(ora, "ERAS") if s.owner == "ERAS"}
        assert {("ORD", "ORDERS", "TABLE"), ("USR", "USERS", "TABLE")} <= got
    finally:
        ora.disconnect()
