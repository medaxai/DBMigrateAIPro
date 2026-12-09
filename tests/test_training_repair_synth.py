"""Synthetic repair examples: a known-good routine, one real converter mistake
put back, kept only when the sandbox proves the original compiles and the
broken copy does not."""
import json
import os

import pytest

from ai.training import repair_synth as rs

FN = ("CREATE OR REPLACE FUNCTION scott.f_rep(p_id numeric)\n RETURNS SETOF record\n"
      " LANGUAGE plpgsql\n SET search_path = \"scott\", oracle_compat, public\nAS $function$\n"
      "DECLARE v VARCHAR(10); n NUMERIC := 0;\nBEGIN\n"
      "  PERFORM log_it(p_id);\n"
      "  IF p_id > 0 THEN n := 1; ELSIF p_id < 0 THEN n := 2; END IF;\n"
      "  IF NOT FOUND THEN RAISE EXCEPTION 'no rows'; END IF;\n"
      "  RETURN QUERY SELECT a.x FROM t a, u b WHERE a.id = b.id;\n"
      "END;\n$function$")

_M = {m.name: m for m in rs.MUTATIONS}


@pytest.mark.parametrize("name,expect", [
    ("bare_call", "  log_it(p_id);"),
    ("raise_application_error", "RAISE_APPLICATION_ERROR(-20001, 'no rows');"),
    ("sql_notfound", "IF SQL%NOTFOUND THEN"),
    ("else_if", "ELSE IF p_id < 0"),
    ("returns_return", ") RETURN SETOF record"),
    ("varchar2", "v VARCHAR2(10)"),
    ("number_type", "n NUMBER :="),
    ("return_query", "RETURN SELECT a.x"),
    ("end_name", "END f_rep;\n$function$"),
    ("is_header", "IS $function$"),
    ("outer_join_plus", "a.id = b.id(+);"),
])
def test_each_mutation_puts_back_one_oracle_mistake(name, expect):
    broken = _M[name].apply(FN)
    assert broken is not None and broken != FN
    assert expect in broken


def test_missing_end_if_drops_only_the_last_one():
    broken = _M["missing_end_if"].apply(FN)
    assert broken.count("END IF;") == FN.count("END IF;") - 1


def test_mutations_leave_the_tools_own_search_path_line_alone():
    sql = FN.replace("  PERFORM log_it(p_id);\n",
                     "  PERFORM set_config('search_path', 'scott', true);\n")
    assert _M["bare_call"].apply(sql) is None


def test_body_mutations_never_touch_the_header():
    header = FN.split("$function$")[0]
    for m in rs.MUTATIONS:
        if m.name in ("returns_return", "is_header"):
            continue
        broken = m.apply(FN)
        if broken:
            assert broken.split("$function$")[0] == header, m.name


def _pair(sql=FN, name="F_REP"):
    return {"schema": "scott", "name": name, "oracle": "FUNCTION F_REP ... END;",
            "postgres": sql, "verdict": "applied", "error": None}


def test_example_is_the_repair_agents_prompt_answered_with_the_original():
    from ai.repair_agent import SYSTEM_PROMPT, parse_answer, validate_sql
    seen = []

    def sandbox(sql):
        seen.append(sql)
        return None if sql == FN else 'syntax error at or near "IS"'
    stats = {}
    ex = rs.repair_examples([_pair()], sandbox, per_object=2, stats=stats)
    assert len(ex) == 2 and stats["kept"] == 2 and seen[0] == FN     # original checked first
    for e in ex:
        assert e.source == "synthetic_repair" and e.group == "obj:scott.F_REP"
        sysm, user, ans = (m["content"] for m in e.messages)
        assert sysm == SYSTEM_PROMPT
        assert "--- POSTGRESQL ERROR ---\nsyntax error at or near \"IS\"" in user
        answer = parse_answer(ans)
        assert answer["sql"] == FN and answer["explanation"] and answer["evidence"] == []
        assert validate_sql(answer["sql"], "F_REP") is None
    # rarer mistakes first: none of the near-universal ones while others apply
    assert not {e.meta["mutation"] for e in ex} & rs._COMMON


def test_kept_only_when_original_compiles_and_break_fails():
    stats = {}
    assert rs.repair_examples([_pair()], lambda sql: "boom", stats=stats) == []
    assert stats["original_failed"] == 1
    stats = {}
    assert rs.repair_examples([_pair()], lambda sql: None, stats=stats) == []
    assert stats["compiled_anyway"] == 2


def test_only_single_routines_qualify_and_long_ones_are_dropped():
    trigger = FN + ";\nCREATE TRIGGER t AFTER INSERT ON x FOR EACH ROW EXECUTE FUNCTION f_rep()"
    assert rs.repair_examples([_pair(trigger)], lambda s: None if s == trigger else "e") == []
    stats = {}
    assert rs.repair_examples([_pair()], lambda s: None if s == FN else "e",
                              max_chars=500, stats=stats) == []
    assert stats["too_long"] == 2


@pytest.mark.skipif(not os.environ.get("DBMIGRATE_PG_TEST_DSN"), reason="needs DBMIGRATE_PG_TEST_DSN")
def test_live_breaks_are_rejected_by_postgresql_and_originals_compile(tmp_path):
    from ai.training import data_v2 as d
    good = ("CREATE OR REPLACE FUNCTION zz_rep(p numeric) RETURNS numeric LANGUAGE plpgsql AS $$\n"
            "DECLARE v VARCHAR(10); n NUMERIC := 0;\nBEGIN\n"
            "  IF p > 0 THEN n := 1; ELSIF p < 0 THEN n := 2; END IF;\n"
            "  RETURN n;\nEND;\n$$")
    check = d.pg_sandbox_from_env(tmp_path / "no_projects")
    try:
        assert check(good) is None
        rejected = {m.name for m in rs.MUTATIONS if m.apply(good) and check(m.apply(good))}
        assert {"returns_return", "varchar2", "number_type", "else_if", "missing_end_if",
                "end_name", "is_header"} <= rejected
        ex = rs.repair_examples([_pair(good, "ZZ_REP")], check, per_object=3)
        assert len(ex) == 3
        assert all(json.loads(e.messages[-1]["content"])["sql"] == good for e in ex)
    finally:
        check.close()
