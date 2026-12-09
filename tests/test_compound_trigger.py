"""TRG-04: a compound trigger becomes one PostgreSQL trigger per timing point,
the shared declarations carried between them in transaction-local settings
and re-initialised before each statement (as Oracle does).

The live test mirrors ERAS's TRG_PS_TXN_COMPOUND: rows are counted and
amounts summed in AFTER EACH ROW, the result is written once in AFTER
STATEMENT. It checks the audit lines for several statements, including that
the state starts fresh for each statement and that a DELETE subtracts."""

import os
import re

import pytest

from schema.compound_trigger import convert_compound_trigger, parse_compound

ERAS_LIKE = """TRIGGER TRG_PS_TXN_COMPOUND
FOR INSERT OR UPDATE OR DELETE ON PS_TXN
COMPOUND TRIGGER

  TYPE t_touched IS TABLE OF NUMBER INDEX BY PLS_INTEGER;
  g_touched   t_touched;
  g_rowcount  PLS_INTEGER := 0;
  g_net       NUMBER(16,2) := 0;

  BEFORE STATEMENT IS
  BEGIN
    g_touched.DELETE;
    g_rowcount := 0;
    g_net      := 0;
  END BEFORE STATEMENT;

  AFTER EACH ROW IS
  BEGIN
    g_rowcount := g_rowcount + 1;
    IF INSERTING OR UPDATING THEN
      g_touched(g_rowcount) := :NEW.ACCOUNT_ID;
      g_net := g_net + NVL(:NEW.AMOUNT, 0);
    ELSE
      g_touched(g_rowcount) := :OLD.ACCOUNT_ID;
      g_net := g_net - NVL(:OLD.AMOUNT, 0);
    END IF;
  END AFTER EACH ROW;

  AFTER STATEMENT IS
    l_distinct PLS_INTEGER := 0;
  BEGIN
    IF g_touched.COUNT > 0 THEN
      l_distinct := g_touched.COUNT;
    END IF;
    INSERT INTO audit_log (msg) VALUES ('rows=' || g_rowcount || ' touched=' || l_distinct ||
      ' net=' || TO_CHAR(g_net, 'FM999999990D00'));
  END AFTER STATEMENT;

END TRG_PS_TXN_COMPOUND;"""


def test_parse_finds_header_shared_section_and_points():
    name, events, table, when, shared, sections = parse_compound(ERAS_LIKE)
    assert (name, events, table, when) == ("TRG_PS_TXN_COMPOUND", "INSERT OR UPDATE OR DELETE", "PS_TXN", "")
    assert "g_net" in shared and "BEFORE STATEMENT" not in shared
    assert set(sections) == {("BEFORE", "STATEMENT"), ("AFTER", "EACH ROW"), ("AFTER", "STATEMENT")}


def test_one_trigger_per_timing_point_with_state_carried():
    stmts, notes = convert_compound_trigger(ERAS_LIKE, "s", "ps_txn")
    creates = [s for s in stmts if s.startswith("CREATE TRIGGER")]
    assert [re.search(r'"(\w+)"', c).group(1) for c in creates] == \
        ["TRG_PS_TXN_COMPOUND_BS", "TRG_PS_TXN_COMPOUND_AR", "TRG_PS_TXN_COMPOUND_AS"]
    assert "BEFORE INSERT OR UPDATE OR DELETE" in creates[0] and "FOR EACH STATEMENT" in creates[0]
    assert "FOR EACH ROW" in creates[1] and "FOR EACH STATEMENT" in creates[2]
    fns = [s for s in stmts if s.startswith("CREATE OR REPLACE FUNCTION")]
    assert "current_setting" not in fns[0]                  # the init trigger does not load
    assert all("current_setting('dbm_ctrg.trg_ps_txn_compound__g_net', true)" in f for f in fns[1:])
    assert all("set_config('dbm_ctrg.trg_ps_txn_compound__g_touched'" in f for f in fns)
    assert "NEW.ACCOUNT_ID" in fns[1] and ":NEW" not in fns[1]
    assert "split into 3 triggers" in notes[0]


def test_without_a_before_statement_section_an_init_trigger_still_resets_state():
    src = ERAS_LIKE.replace("""  BEFORE STATEMENT IS
  BEGIN
    g_touched.DELETE;
    g_rowcount := 0;
    g_net      := 0;
  END BEFORE STATEMENT;
""", "")
    stmts, _ = convert_compound_trigger(src, "s", "ps_txn")
    assert any('"TRG_PS_TXN_COMPOUND_BS" BEFORE' in s for s in stmts)
    init = next(s for s in stmts if "compound_bs" in s and s.startswith("CREATE OR REPLACE FUNCTION"))
    assert "g_rowcount  INTEGER := 0;" in init and "set_config" in init


def test_before_row_and_after_row_together_are_flagged():
    src = ERAS_LIKE.replace("  AFTER STATEMENT IS", """  BEFORE EACH ROW IS
  BEGIN
    :NEW.AMOUNT := NVL(:NEW.AMOUNT, 0);
  END BEFORE EACH ROW;

  AFTER STATEMENT IS""")
    stmts, notes = convert_compound_trigger(src, "s", "ps_txn")
    br = next(s for s in stmts if "compound_br" in s and s.startswith("CREATE OR REPLACE FUNCTION"))
    assert "NEW.AMOUNT := COALESCE(NEW.AMOUNT, 0);" in br and "RETURN COALESCE(NEW, OLD);" in br
    assert any("end of the statement" in n for n in notes)


def test_bare_return_leaves_the_section_but_still_saves_state():
    src = ERAS_LIKE.replace("    g_rowcount := g_rowcount + 1;",
                            "    IF :NEW.AMOUNT = 0 THEN RETURN; END IF;\n    g_rowcount := g_rowcount + 1;")
    stmts, _ = convert_compound_trigger(src, "s", "ps_txn")
    ar = next(s for s in stmts if "compound_ar" in s and s.startswith("CREATE OR REPLACE FUNCTION"))
    assert "EXIT __ctrg;" in ar and ar.index("END __ctrg;") < ar.index("set_config")


def test_shared_procedures_are_not_guessed():
    src = ERAS_LIKE.replace("  g_net       NUMBER(16,2) := 0;",
                            "  g_net       NUMBER(16,2) := 0;\n  PROCEDURE flush IS BEGIN NULL; END;")
    stmts, notes = convert_compound_trigger(src, "s", "ps_txn")
    assert stmts is None and "procedures" in notes[0]


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_state_is_per_statement_and_matches_oracle():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    from tests.live_compat import install_compat
    compat = install_compat(conn)          # as a migration installs it
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_trg04")
        cur.execute(f"SET LOCAL search_path TO dbm_trg04, {compat}")
        cur.execute("CREATE TABLE ps_txn (id int, account_id numeric, amount numeric(16,2))")
        cur.execute("CREATE TABLE audit_log (n serial, msg text)")
        stmts, _ = convert_compound_trigger(ERAS_LIKE, "dbm_trg04", "ps_txn")
        for s in stmts:
            cur.execute(s)
        cur.execute("INSERT INTO ps_txn VALUES (1, 100, 10.50), (2, 100, 4.25), (3, 200, NULL)")
        cur.execute("UPDATE ps_txn SET amount = 1 WHERE id = 3")
        cur.execute("DELETE FROM ps_txn WHERE account_id = 100")
        cur.execute("INSERT INTO ps_txn SELECT 9, 1, 1 WHERE false")      # no rows: still one line
        cur.execute("SELECT msg FROM audit_log ORDER BY n")
        assert [r[0] for r in cur.fetchall()] == [
            "rows=3 touched=3 net=14.75",       # NULL amount counts as 0 (NVL)
            "rows=1 touched=1 net=1.00",        # fresh state: not rows=4
            "rows=2 touched=2 net=-14.75",      # DELETE subtracts OLD.amount
            "rows=0 touched=0 net=0.00",        # statement triggers fire with no rows, as in Oracle
        ]
    finally:
        conn.rollback()
        conn.close()
