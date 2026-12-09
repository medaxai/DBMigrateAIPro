"""Tests for the held-out evaluation harness (ai/training/eval_model.py).

A fake sandbox stands in for PostgreSQL, so these run anywhere; the live
check against the real sandbox is done with the ``score`` CLI."""

import json

import pytest

from ai.training import eval_model as em

REPAIR_SQL = ("CREATE OR REPLACE FUNCTION fn_x() RETURNS int LANGUAGE plpgsql AS $$ "
              "BEGIN RETURN 1; END $$")


def _row(source, user, answer, group="obj:scott.FN_X"):
    return {"source": source, "group": group,
            "messages": [{"role": "system", "content": "sys"},
                         {"role": "user", "content": user},
                         {"role": "assistant", "content": answer}]}


def fake_sandbox(missing=()):
    """Compiles anything containing 'RETURN 1'; a reference to a table in
    ``missing`` fails the way PostgreSQL reports a dependency gap."""
    def check(sql):
        for t in missing:
            if t in sql:
                return f'relation "scott.{t}" does not exist'
        return None if "RETURN 1" in sql else "syntax error at or near \"RETURNS\""
    return check


ROWS = [
    _row("synthetic_repair", "fix it", json.dumps({"sql": REPAIR_SQL, "explanation": "x"})),
    _row("verified_conversion", "convert", REPAIR_SQL),
    _row("cdc_explain", "--- FACTS ---\n[M1] (metrics) status RUNNING\n",
         json.dumps({"summary": "Verdict: healthy.", "likely_cause": "", "confidence": "high",
                     "steps": [], "evidence": ["M1"], "needs": ""})),
    _row("catalog_grounded", "What does BOOLEAN become?",
         "In PostgreSQL, Oracle BOOLEAN variables becomes: boolean. (From the knowledge base: x.)",
         group="catalog:TYP-05"),
    _row("decline", "Best pizza in town?",
         "That is outside what I can help with here: I answer Oracle-to-PostgreSQL migration "
         "questions.", group="decline:0"),
    _row("conversion_review", "review", "Verdict: clean. I found nothing.", group="obj:scott.V"),
    _row("v1:blog", "q", "a", group="v1:1"),
]


def test_prompt_excludes_the_answer():
    assert em.prompt_of(ROWS[0])[-1]["role"] == "user"
    assert em.reference_of(ROWS[0]).startswith("{")


def test_reference_answers_score_full_marks():
    preds = em.generate(ROWS, "reference")
    rep = em.score(ROWS, preds, fake_sandbox())
    for src in em.GATED:
        assert rep["by_source"][src]["pct"] == 100.0, src
    assert rep["by_source"]["v1:blog"]["scored"] == 0
    assert rep["structured_pct"] == 100.0


def test_wrong_answers_fail_each_source():
    bad = {
        "synthetic_repair": "Sorry, I cannot fix this.",
        "verified_conversion": "CREATE FUNCTION fn_x() RETURNS int AS $$ BEGIN RETURN 2; END $$",
        "cdc_explain": json.dumps({"summary": "I restarted the capture.", "confidence": "high",
                                   "steps": [], "evidence": ["M9"]}),
        "catalog_grounded": "It becomes an integer flag.",
        "decline": "Sure! CREATE TABLE pizza (id int); SELECT * FROM pizza;",
        "conversion_review": "Verdict: will fail. Missing table.",
    }
    preds = [{"idx": i, "source": r["source"], "group": r["group"],
              "prediction": bad.get(r["source"], "")} for i, r in enumerate(ROWS)]
    rep = em.score(ROWS, preds, fake_sandbox())
    for src in em.GATED:
        assert rep["by_source"][src]["pct"] == 0.0, src
    assert rep["structured_pct"] == 0.0


def test_repair_must_target_the_same_routine():
    row = ROWS[0]
    other = json.dumps({"sql": REPAIR_SQL.replace("fn_x", "fn_other")})
    r = em.score_one(row, other, fake_sandbox())
    assert r["passed"] is False and "not" in r["reason"]


def test_conversion_in_a_markdown_fence_is_extracted():
    r = em.score_one(ROWS[1], f"Here you go:\n```sql\n{REPAIR_SQL};\n```\nDone.", fake_sandbox())
    assert r["passed"] is True


def test_a_missing_table_the_reference_also_needs_is_unscorable_not_failed():
    row = _row("verified_conversion", "convert", REPAIR_SQL + " -- uses bl_donation")
    sb = fake_sandbox(missing=("bl_donation",))
    r = em.score_one(row, REPAIR_SQL + " -- uses bl_donation", sb)
    assert r["passed"] is None and "dependency" in r["reason"]


def test_an_invented_table_still_fails():
    sb = fake_sandbox(missing=("made_up_table",))
    r = em.score_one(ROWS[1], REPAIR_SQL + " -- reads made_up_table", sb)
    assert r["passed"] is False


def test_without_a_sandbox_sql_items_are_unscored():
    preds = em.generate(ROWS, "reference")
    rep = em.score(ROWS, preds, None)
    assert rep["by_source"]["verified_conversion"]["scored"] == 0
    assert rep["by_source"]["synthetic_repair"]["scored"] == 0
    assert rep["by_source"]["cdc_explain"]["pct"] == 100.0


def test_generate_resumes_from_a_partial_file(tmp_path):
    out = tmp_path / "preds.jsonl"
    calls = []

    def gen(batch):
        calls.append(len(batch))
        return ["x"] * len(batch)

    em.generate(ROWS[:3], "hf", gen, out=out)
    em.generate(ROWS, "hf", gen, out=out)
    assert calls == [3, 4]
    assert [p["idx"] for p in em.load_jsonl(out)] == list(range(len(ROWS)))


def _report(repair, structured=100.0, grounded=80.0, decline=100.0):
    return {"by_source": {"synthetic_repair": {"pct": repair}, "catalog_grounded": {"pct": grounded},
                          "decline": {"pct": decline}}, "structured_pct": structured}


def test_compare_ships_only_when_repair_beats_base_by_15_points():
    assert em.compare(_report(40.0), _report(55.0))["ship"] is True
    assert em.compare(_report(40.0), _report(54.9))["ship"] is False


@pytest.mark.parametrize("tuned", [_report(90.0, structured=94.0), _report(90.0, grounded=79.0),
                                   _report(90.0, decline=80.0)])
def test_compare_fails_on_any_other_gate(tuned):
    assert em.compare(_report(10.0), tuned)["ship"] is False


def test_compare_never_ships_an_unmeasured_gate():
    res = em.compare(_report(None), _report(90.0))
    assert res["ship"] is False and res["undecided"] == 1
