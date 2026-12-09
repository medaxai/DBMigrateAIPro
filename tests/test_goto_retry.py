"""Backward GOTO (the retry idiom) becomes a labelled LOOP with CONTINUE.

Found by compiling the conversion corpus against a real PostgreSQL:
goto_label.sql passed GOTO through, and PL/pgSQL has no GOTO. Only the
shapes where the rewrite is provably the same control flow are converted;
everything else must stay a blocker.

The live test runs the converted procedure and checks it retries exactly
three times, as Oracle does. Set DBMIGRATE_PG_TEST_DSN to run it.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from schema.transpiler import PLSQLTranspiler

T = PLSQLTranspiler()
CORPUS = Path(__file__).parent / "fixtures" / "conversion_corpus"
DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN", "")

RETRY = (CORPUS / "goto_label.sql").read_text(encoding="utf-8")


def test_retry_goto_becomes_labelled_loop():
    r = T.transpile(RETRY)
    c = r.converted
    assert "GOTO" not in c.upper()
    assert "<<retry>>\n  LOOP" in c
    assert "CONTINUE retry;" in c
    assert "EXIT retry;" in c and "END LOOP retry;" in c
    # the loop closes before the procedure body's END, not after it
    assert c.index("END LOOP retry;") < c.rindex("END;")
    assert not r.blockers and r.success


def test_retry_loop_ends_before_the_blocks_exception_section():
    src = """CREATE OR REPLACE PROCEDURE p IS
  n PLS_INTEGER := 0;
BEGIN
  <<again>>
  n := n + 1;
  IF n < 3 THEN GOTO again; END IF;
EXCEPTION
  WHEN OTHERS THEN NULL;
END p;"""
    c = T.transpile(src).converted
    assert c.index("END LOOP again;") < c.index("EXCEPTION")
    assert "CONTINUE again;" in c


def test_goto_inside_a_string_or_comment_is_not_a_jump():
    src = """CREATE OR REPLACE PROCEDURE p IS
  s VARCHAR2(30);
BEGIN
  <<top>>
  s := 'GOTO top;';  -- GOTO top; in a comment
  NULL;
END p;"""
    r = T.transpile(src)
    assert "LOOP" not in r.converted.upper().replace("END LOOP", "")


def test_unlabelled_exit_in_span_keeps_goto_a_blocker():
    # Wrapping in a new loop would capture this EXIT, changing which loop
    # it leaves, so the rewrite must not happen.
    src = """CREATE OR REPLACE PROCEDURE p IS
  n PLS_INTEGER := 0;
BEGIN
  FOR i IN 1..5 LOOP
    <<again>>
    n := n + 1;
    EXIT WHEN n > 10;
    IF n < 3 THEN GOTO again; END IF;
  END LOOP;
END p;"""
    r = T.transpile(src)
    assert "GOTO again" in r.converted
    assert r.blockers and not r.success


def test_goto_back_into_an_outer_block_stays_a_blocker():
    # The GOTO lies after the label's block has ended (label in an inner
    # block, jump from outside it) — no loop can express that.
    src = """CREATE OR REPLACE PROCEDURE p IS
BEGIN
  BEGIN
    <<inner>>
    NULL;
  END;
  GOTO inner;
END p;"""
    r = T.transpile(src)
    assert r.blockers and not r.success


def test_forward_goto_is_still_a_blocker():
    r = T.transpile("CREATE OR REPLACE PROCEDURE q AS BEGIN GOTO done; NULL; <<done>> NULL; END q;")
    assert r.blockers and not r.success


def test_labelled_loop_is_left_alone():
    src = """CREATE OR REPLACE PROCEDURE p IS
BEGIN
  <<outer>>
  FOR i IN 1..3 LOOP
    NULL;
  END LOOP outer;
END p;"""
    c = T.transpile(src).converted
    assert c.upper().count("LOOP") == 2  # FOR ... LOOP and END LOOP only


@pytest.mark.skipif(not DSN, reason="set DBMIGRATE_PG_TEST_DSN to run live tests")
def test_converted_retry_runs_three_times_then_raises_live():
    psycopg2 = pytest.importorskip("psycopg2")
    src = RETRY.replace(
        "v_attempts := v_attempts + 1;",
        "v_attempts := v_attempts + 1; RAISE NOTICE 'attempt %', v_attempts;")
    converted = T.transpile(src).converted
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_goto_test; "
                    "SET LOCAL search_path = dbm_goto_test")
        cur.execute("CREATE TABLE payments (payment_id numeric, "
                    "status text CHECK (status <> 'PAID')); "
                    "INSERT INTO payments VALUES (1, 'NEW')")
        cur.execute(converted)
        with pytest.raises(psycopg2.Error, match="Payment retry exhausted"):
            cur.execute("SELECT retry_payment(1)")
        attempts = [n for n in conn.notices if "attempt" in n]
        assert len(attempts) == 3
    finally:
        conn.rollback()
        conn.close()
