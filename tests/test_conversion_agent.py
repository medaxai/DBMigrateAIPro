"""Conversion agent: every object ends converted, auto-fixed, AI-repaired
(sandbox-proven) or needs-developer with cited guidance - never silently."""
import json

import pytest

from ai.conversion_agent import (
    ORACLE_BOOKS, RULE_MANUAL_SECTIONS, RULE_REFERENCES, STATUSES, ConversionAgent,
    manual_sections, normalize_source,
)

CLEAN = ("CREATE OR REPLACE FUNCTION add_one(p NUMBER) RETURN NUMBER IS\n"
         "BEGIN\n  RETURN p + 1;\nEND;\n/\n")
EMPTY_STRING = ("CREATE OR REPLACE FUNCTION is_blank(p VARCHAR2) RETURN NUMBER IS\n"
                "BEGIN\n  IF p = '' THEN RETURN 1; END IF;\n  RETURN 0;\nEND;\n/\n")


def test_every_rule_has_references_and_every_pinned_section_exists():
    from schema.conversion_verifier import ALL_PATTERN_RULES
    ids = {r.rule_id for r in ALL_PATTERN_RULES} | {"SEM017"}       # SEM017 is structural
    assert ids <= set(RULE_REFERENCES)
    assert all(book in ORACLE_BOOKS for book, *_ in RULE_REFERENCES.values())
    sections = manual_sections()
    assert len(sections) > 1000
    assert [s for s in RULE_MANUAL_SECTIONS.values() if s not in sections] == []


def test_clean_object_is_converted_with_no_blocking_guidance():
    rep = ConversionAgent().convert(CLEAN)
    o = rep.outcomes[0]
    assert o.status == "converted" and not o.blocking and rep.accounted


def test_behaviour_change_needs_a_developer_with_both_documentations():
    o = ConversionAgent().convert(EMPTY_STRING).outcomes[0]
    assert o.status == "needs_developer"
    g = next(g for g in o.blocking if g.rule_id == "SEM001")
    kinds = {r.kind for r in g.references}
    assert kinds == {"oracle", "postgresql"}
    pg = next(r for r in g.references if r.kind == "postgresql")
    assert "9.2. Comparison Functions and Operators" in pg.title and pg.excerpt
    assert "(p. " in pg.locator                                  # section and page cited
    ora = next(r for r in g.references if r.kind == "oracle")
    assert ora.url.startswith("https://docs.oracle.com/") and not ora.excerpt   # linked, not copied


def test_manual_excerpts_can_be_switched_off():
    o = ConversionAgent(manual_excerpts=False).convert(EMPTY_STRING).outcomes[0]
    pg = [r for g in o.guidance for r in g.references if r.kind == "postgresql"]
    assert pg and all(not r.excerpt for r in pg)


def test_dictionary_form_source_gets_its_create_header():
    src = "TRIGGER trg_x\n  BEFORE INSERT ON t\n  FOR EACH ROW\nBEGIN\n  :NEW.a := 1;\nEND;"
    assert normalize_source(src).startswith("CREATE OR REPLACE TRIGGER trg_x")
    assert normalize_source("-- note\nPACKAGE BODY p AS END;").count("CREATE OR REPLACE") == 1
    assert normalize_source(CLEAN) == CLEAN
    o = ConversionAgent().convert(src).outcomes[0]
    assert ":NEW" not in o.postgres and "RETURNS trigger" in o.postgres.replace("TRIGGER", "trigger")


def test_compile_error_from_the_sandbox_blocks_and_is_reported():
    calls = []

    def sandbox(sql):
        calls.append(sql)
        return 'syntax error at or near "RETURN"'
    o = ConversionAgent(sandbox=sandbox).convert(CLEAN).outcomes[0]
    assert calls and o.status == "needs_developer"
    assert o.guidance[0].rule_id == "PG-COMPILE" and "syntax error" in o.compile_error


def _provider(sql):
    from ai.providers.mock_provider import MockProvider, text_response
    return MockProvider([text_response(json.dumps({"sql": sql, "explanation": "fixed",
                                                   "evidence": []}))] * 4)


def test_ai_repair_is_accepted_only_when_the_sandbox_proves_it():
    fixed = ("CREATE OR REPLACE FUNCTION add_one(p numeric) RETURNS numeric "
             "LANGUAGE plpgsql AS $$ BEGIN RETURN p + 1; END $$")
    state = {"n": 0}

    def sandbox(sql):
        state["n"] += 1
        return None if sql == fixed else "function body is invalid"
    o = ConversionAgent(sandbox=sandbox, provider=_provider(fixed)).convert(CLEAN).outcomes[0]
    assert o.status == "ai_repaired" and o.postgres == fixed and not o.compile_error
    assert any("review it" in s for s in o.steps)


def test_ai_repair_without_a_sandbox_is_never_attempted():
    provider = _provider("CREATE OR REPLACE FUNCTION is_blank(p text) RETURNS numeric "
                         "LANGUAGE plpgsql AS $$ BEGIN RETURN 0; END $$")
    o = ConversionAgent(provider=provider).convert(EMPTY_STRING).outcomes[0]
    assert o.status == "needs_developer" and provider.call_count == 0


def test_ai_repair_that_still_fails_leaves_guidance():
    bad = ("CREATE OR REPLACE FUNCTION add_one(p numeric) RETURNS numeric "
           "LANGUAGE plpgsql AS $$ BEGIN RETURN q; END $$")
    o = ConversionAgent(sandbox=lambda s: "column q does not exist",
                        provider=_provider(bad)).convert(CLEAN).outcomes[0]
    assert o.status == "needs_developer" and o.guidance
    assert any(s.startswith("AI repair: unrepaired") for s in o.steps)


def test_report_accounts_for_every_object_and_renders():
    rep = ConversionAgent().convert(CLEAN + EMPTY_STRING)
    assert len(rep.outcomes) == 2 and rep.accounted
    assert sum(rep.counts().values()) == 2 and set(rep.counts()) == set(STATUSES)
    text = rep.render()
    assert "all accounted for" in text and "[MUST FIX] SEM001" in text and "See:" in text
    d = rep.to_dict()
    assert d["total"] == 2 and d["accounted_for"] is True
    assert d["objects"][1]["guidance"][0]["references"]


def test_one_failing_object_does_not_hide_the_others(monkeypatch):
    agent = ConversionAgent()
    real = agent.convert_object

    def flaky(result):
        if result.object_name.lower() == "add_one":
            raise RuntimeError("boom")
        return real(result)
    monkeypatch.setattr(agent, "convert_object", flaky)
    rep = agent.convert(CLEAN + EMPTY_STRING)
    assert [o.status for o in rep.outcomes] == ["needs_developer", "needs_developer"]
    assert rep.outcomes[0].guidance[0].rule_id == "AGENT-ERROR"


def test_cli_reports_and_exits_by_outcome(tmp_path, monkeypatch):
    from click.testing import CliRunner
    import main
    monkeypatch.delenv("DBMIGRATE_PG_TEST_DSN", raising=False)
    f = tmp_path / "x.sql"
    f.write_text(CLEAN, encoding="utf-8")
    res = CliRunner().invoke(main.cli, ["ai-convert", "-i", str(f), "--format", "json"])
    assert res.exit_code == 0, res.output
    body = res.output[res.output.index("{"):]
    assert json.loads(body)["counts"]["converted"] == 1
    f.write_text(EMPTY_STRING, encoding="utf-8")
    assert CliRunner().invoke(main.cli, ["ai-convert", "-i", str(f)]).exit_code == 1
    res = CliRunner().invoke(main.cli, ["ai-convert", "-i", str(f), "--sandbox"])
    assert res.exit_code != 0 and "DBMIGRATE_PG_TEST_DSN" in res.output
