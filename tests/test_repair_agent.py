"""AI repair agent: structured answers, validation before the sandbox,
feedback of sandbox errors, never applying anything itself."""
import json

from ai.providers.mock_provider import MockProvider, text_response
from ai.repair_agent import RepairAgent, build_prompt, parse_answer, retrieval_query, validate_sql

GOOD = "CREATE OR REPLACE FUNCTION s.f(p numeric)\n RETURNS numeric LANGUAGE plpgsql AS $$ BEGIN RETURN p + 1; END $$"
BAD = "CREATE OR REPLACE FUNCTION s.f(p numeric)\n RETURNS numeric LANGUAGE plpgsql AS $$ BEGIN RETURN q; END $$"


def _answer(sql, why="fixed", ev=("E1",)):
    return text_response(json.dumps({"sql": sql, "explanation": why, "evidence": list(ev)}))


class _KB:
    def query(self, text, k=6):
        class H:
            title, text = "Oracle→PostgreSQL: NVL", "NVL converts to coalesce"
        self.asked = text
        return [H()]


def test_retrieval_query_combines_error_and_constructs():
    q = retrieval_query("BEGIN v := NVL(a, 0); SELECT x BULK COLLECT INTO t FROM y; END;",
                        "column \"q\" does not exist\nLINE 3")
    assert q.startswith('column "q" does not exist') and "NVL" in q and "BULK COLLECT" in q


def test_parse_answer_accepts_a_fenced_json_block():
    assert parse_answer('Here:\n```json\n{"sql": "x", "explanation": "y"}\n```')["sql"] == "x"


def test_validation_rejects_other_objects_and_destructive_sql():
    assert validate_sql(GOOD, "f") is None
    assert "not g" in validate_sql(GOOD, "g")
    assert "DROP" in validate_sql(GOOD.replace("RETURN p + 1", "DROP TABLE t; RETURN 1"), "f")
    assert "more than one statement" in validate_sql(GOOD + "; DELETE FROM t", "f")
    assert validate_sql("DELETE FROM t", "f").startswith("not a CREATE")
    # a literal mentioning DROP is not code
    assert validate_sql(GOOD.replace("RETURN p + 1", "RAISE NOTICE 'DROP me'; RETURN 1"), "f") is None


def test_sandbox_error_is_fed_back_and_second_answer_accepted():
    provider = MockProvider([_answer(BAD), _answer(GOOD, "use the parameter")])
    seen = []

    def sandbox(sql):
        seen.append(sql)
        return 'column "q" does not exist' if "RETURN q" in sql else None
    kb = _KB()
    r = RepairAgent(provider, kb).repair("f", "FUNCTION f ...", BAD, "orig error", sandbox)
    assert r.status == "repaired" and r.sql == GOOD and len(r.attempts) == 2
    assert 'column "q" does not exist' in provider.calls[1].messages[-1].text   # fed back
    assert r.evidence and r.evidence[0].id == "E1"


def test_unsafe_answer_never_reaches_the_sandbox():
    provider = MockProvider([_answer(GOOD.replace("RETURN p + 1", "DROP TABLE x; RETURN 1"))])
    called = []
    r = RepairAgent(provider, max_attempts=1).repair("f", "", "", "err", lambda s: called.append(s))
    assert r.status == "rejected" and not called


def test_model_may_decline():
    provider = MockProvider([_answer("", "needs a design decision: autonomous transaction")])
    r = RepairAgent(provider).repair("f", "", "", "err", lambda s: None)
    assert r.status == "unrepaired" and "autonomous" in r.explanation and len(r.attempts) == 1


def test_prompt_marks_evidence_as_reference_and_includes_history():
    from ai.repair_agent import Attempt, Evidence
    p = build_prompt("f", "ORA", "PG", "ERR", [Evidence("E1", "t", "x")], [Attempt("SQL1", "", [], "boom")])
    assert "[E1] t" in p and "Previous attempt 1 failed in the sandbox:\nboom" in p
