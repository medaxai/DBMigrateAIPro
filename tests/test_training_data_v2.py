"""Training data v2: every example verified, in the runtime prompt format,
split by group, and never drawn from excluded code or the eval fixtures."""
import json
from types import SimpleNamespace

import pytest

from ai.training import data_v2 as d


def test_grounded_prompt_is_exactly_what_the_local_model_sees():
    from ai.local.dbmigrateai import DBMigrateAIProvider
    from ai.providers.base import ProviderMessage
    from ai.training.dataset_builder import SYSTEM_PROMPT

    passages = [("Oracle→PostgreSQL: NVL", "NVL converts to COALESCE."),
                ("Oracle→PostgreSQL: DECODE", "DECODE converts to CASE.")]

    class _Grounded:
        def context_block(self, q):
            from ai.copilot.kb import KnowledgeBase
            return KnowledgeBase.format_context([SimpleNamespace(title=t, text=x)
                                                 for t, x in passages])
    p = DBMigrateAIProvider(model_path="nope.gguf")
    p._grounded_answerer = _Grounded()
    runtime = p._ground_system(SYSTEM_PROMPT, [ProviderMessage(role="user", text="q")])
    assert d.grounded_system(passages) == runtime


def test_catalog_examples_cite_and_include_declines():
    ex = d.catalog_examples()
    grounded = [e for e in ex if e.source == "catalog_grounded"]
    declines = [e for e in ex if e.source == "decline"]
    assert len(grounded) > 100 and declines
    e = grounded[0]
    assert "From the knowledge base" in e.messages[-1]["content"]
    assert e.messages[0]["content"].count("[Oracle→PostgreSQL:") == 2   # answer + distractor
    assert "nothing on this" in declines[0].messages[-1]["content"]


def test_every_cdc_target_passes_the_agents_own_validator():
    from ai.cdc_diagnostics import validate_answer
    ex = d.cdc_examples(n=120)
    assert len(ex) == 120
    confs = set()
    for e in ex:
        target = json.loads(e.messages[-1]["content"])
        facts = {line.split("]")[0][1:] for line in e.messages[1]["content"].splitlines()
                 if line.startswith("[")}
        assert validate_answer(target, facts) is None
        confs.add(target["confidence"])
    assert confs == {"high", "medium", "low"}


def test_cdc_prompt_never_carries_the_row_value_in_a_log_line():
    ex = d.cdc_examples(n=300)
    dup = [e for e in ex if "duplicate key" in e.messages[1]["content"]]
    assert dup and all("1042" not in e.messages[1]["content"] for e in dup)


def test_heldout_is_stable_and_by_group():
    assert d.is_heldout("obj:scott.f") == d.is_heldout("obj:scott.f")
    groups = [f"g{i}" for i in range(2000)]
    share = sum(d.is_heldout(g) for g in groups) / len(groups)
    assert 0.16 < share < 0.24


def _project(tmp_path, name, schema, src="oracle", tgt="postgres"):
    run = tmp_path / name
    (run / "03_code_objects" / "original" / "functions").mkdir(parents=True)
    (run / "03_code_objects" / "converted" / "functions").mkdir(parents=True)
    (run / "project.json").write_text(json.dumps(
        {"source_schema": schema, "source_db_type": src, "target_db_type": tgt}))
    (run / "03_code_objects" / "original" / "functions" / "F1.sql").write_text(
        "FUNCTION F1 RETURN NUMBER IS BEGIN RETURN NVL(NULL, 1); END;")
    (run / "03_code_objects" / "converted" / "functions" / "F1.pg.sql").write_text(
        "CREATE OR REPLACE FUNCTION f1() RETURNS numeric LANGUAGE plpgsql AS $$ BEGIN "
        "RETURN COALESCE(NULL, 1); END $$;")
    return run


def test_owned_pairs_skip_excluded_schemas_and_other_routes(tmp_path):
    _project(tmp_path, "scott_2026-01-01", "scott")
    _project(tmp_path, "scott_2026-02-01", "scott")          # newest run wins
    _project(tmp_path, "eras_2026-01-01", "eras")
    _project(tmp_path, "x_2026-01-01", "x", tgt="oracle")
    pairs = d.owned_code_pairs(tmp_path)
    assert [(p["schema"], p["name"]) for p in pairs] == [("scott", "F1")]


def test_sandbox_splits_verified_pairs_from_repair_tasks(tmp_path):
    pairs = [{"schema": "s", "kind": "functions", "name": "OK", "oracle": "FUNCTION OK ...",
              "postgres": "CREATE ... good"},
             {"schema": "s", "kind": "functions", "name": "BAD", "oracle": "FUNCTION BAD ...",
              "postgres": "CREATE ... bad"}]
    examples, tasks = d.sandbox_examples(pairs, lambda sql: "syntax error" if "bad" in sql else None)
    assert [e.source for e in examples] == ["verified_conversion"]
    assert examples[0].messages[-1]["content"] == "CREATE ... good"
    assert len(tasks) == 1 and tasks[0]["error"] == "syntax error"
    assert "POSTGRESQL ERROR" in tasks[0]["prompt"] and "answer" not in tasks[0]


def test_assemble_drops_fixture_code_and_duplicates(monkeypatch):
    fixture = "CREATE OR REPLACE PROCEDURE secret_eval_case IS BEGIN NULL; END;"
    monkeypatch.setattr(d, "_fixture_texts", lambda: [fixture])
    msg = lambda u, a: [{"role": "user", "content": u}, {"role": "assistant", "content": a}]  # noqa: E731
    ex = [d.Example(msg("q1", "a"), "s", "g1"), d.Example(msg("q1", "a"), "s", "g2"),
          d.Example(msg("review " + fixture, "a"), "s", "g3")]
    r = d.assemble(ex)
    assert r["dropped"] == {"duplicate": 1, "fixture": 1}
    assert len(r["train"]) + len(r["heldout"]) == 1


def test_build_writes_sets_and_manifest(tmp_path):
    projects = tmp_path / "projects"
    _project(projects, "scott_2026-01-01", "scott")
    m = d.build(tmp_path / "out", sandbox=lambda sql: None, projects_dir=projects)
    assert m["sandbox"] is True and m["owned_code_pairs"] == 1 and m["excluded_schemas"] == ["eras"]
    train = [json.loads(x) for x in (tmp_path / "out" / "train.jsonl").read_text(
        encoding="utf-8").splitlines()]
    held = [json.loads(x) for x in (tmp_path / "out" / "heldout.jsonl").read_text(
        encoding="utf-8").splitlines()]
    assert m["counts"]["train_total"] == len(train) and m["counts"]["heldout_total"] == len(held)
    assert {r["group"] for r in train}.isdisjoint({r["group"] for r in held})
    from ai.training.finetune import to_prompt_completion
    for r in train + held:
        to_prompt_completion(r)


def test_dependency_gaps_are_not_repair_tasks():
    """A routine that fails only because a table or Oracle TYPE is absent
    cannot be fixed by editing it, so it must not become a repair task."""
    errors = {"GAP_T": 'type "type_stor_issue_table" does not exist',
              "GAP_R": 'relation "emp" does not exist',
              "GAP_S": 'schema "scott" does not exist',
              "REAL": 'syntax error at or near "IS"',
              "FN": "function nvl2(integer, integer, integer) does not exist"}
    pairs = [{"schema": "s", "kind": "functions", "name": n, "oracle": "FUNCTION " + n,
              "postgres": n} for n in errors]
    gaps: list = []
    examples, tasks = d.sandbox_examples(pairs, lambda sql: errors[sql], gaps=gaps)
    assert examples == []
    assert sorted(t["name"] for t in tasks) == ["FN", "REAL"]      # real code faults stay
    assert sorted(g["name"] for g in gaps) == ["GAP_R", "GAP_S", "GAP_T"]


def test_build_reports_dependency_gaps(tmp_path):
    projects = tmp_path / "projects"
    _project(projects, "scott_2026-01-01", "scott")
    m = d.build(tmp_path / "out", sandbox=lambda sql: 'relation "emp" does not exist',
                projects_dir=projects)
    assert m["repair_tasks"] == 0 and m["dependency_gaps"] == 1
    assert m["dependency_gap_examples"] == ['relation "emp" does not exist']


def test_run_target_schema_prefers_target(tmp_path):
    run = tmp_path / "r"
    run.mkdir()
    (run / "project.json").write_text(json.dumps({"source_schema": "SCOTT", "target_schema": "App"}))
    assert d.run_target_schema(run) == "app"
    (run / "project.json").write_text(json.dumps({"source_schema": "SCOTT"}))
    assert d.run_target_schema(run) == "scott"


@pytest.mark.skipif(not __import__("os").environ.get("DBMIGRATE_PG_TEST_DSN"),
                    reason="needs DBMIGRATE_PG_TEST_DSN")
def test_live_sandbox_compiles_against_the_runs_tables(tmp_path):
    """Live: a routine that reads a run's table compiles once the run's
    tables are loaded (FK order resolved by retry passes)."""
    projects = tmp_path / "projects"
    run = _project(projects, "zz_train_2026-01-01", "zz_train")
    tables = run / "02_schema_ddl" / "tables"
    tables.mkdir(parents=True)
    # alphabetical order puts the child first: only a retry pass can load it
    (tables / "a_child.sql").write_text(
        'CREATE TABLE "zz_train"."a_child" (id int, parent_id int '
        'REFERENCES "zz_train"."b_parent"(id));')
    (tables / "b_parent.sql").write_text('CREATE TABLE "zz_train"."b_parent" (id int PRIMARY KEY);')
    reads = ("CREATE OR REPLACE FUNCTION zz_count() RETURNS bigint LANGUAGE plpgsql AS $$ "
             "DECLARE r a_child%ROWTYPE; BEGIN RETURN (SELECT count(*) FROM a_child); END $$;")
    check = d.pg_sandbox_from_env(projects)
    try:
        assert check(reads) is None
        gap = check(reads.replace("a_child", "no_such_table"))
        assert gap is not None and d.is_dependency_gap(gap)
    finally:
        check.close()


def _bench(tmp_path, schema="SCOTT"):
    objs = [
        {"name": "T_TAB", "type": "TYPE", "status": "applied", "error": "",
         "source": "TYPE T_TAB AS TABLE OF NUMBER", "stmts": ["CREATE DOMAIN t_tab AS numeric[]"]},
        {"name": "F_OK", "type": "FUNCTION", "status": "applied", "error": "",
         "source": "FUNCTION F_OK RETURN NUMBER IS BEGIN RETURN 1; END;",
         "stmts": ["CREATE FUNCTION f_ok() RETURNS numeric AS $$ BEGIN RETURN 1; END $$ LANGUAGE plpgsql;"]},
        {"name": "P_BAD", "type": "PROCEDURE", "status": "failed",
         "error": 'syntax error at or near "IS"', "source": "PROCEDURE P_BAD IS BEGIN NULL; END;",
         "stmts": ["CREATE PROCEDURE p_bad() IS"]},
        {"name": "TRG_GAP", "type": "TRIGGER", "status": "failed",
         "error": 'relation "scott.t" does not exist', "source": "TRIGGER TRG_GAP ...",
         "stmts": ["CREATE TRIGGER trg_gap ..."]},
        {"name": "F_INV", "type": "FUNCTION", "status": "invalid in oracle", "error": "x",
         "source": "FUNCTION F_INV ...", "stmts": ["CREATE FUNCTION f_inv() ..."]},
        {"name": "PKG.R", "type": "PACKAGE ROUTINE", "status": "applied", "error": "",
         "stmts": ["CREATE FUNCTION pkg__r() ..."]},
        {"name": "V", "type": "VIEW", "status": "applied", "error": None, "stmts": ["CREATE VIEW v"]},
    ]
    f = tmp_path / f"bench_{schema}.json"
    f.write_text(json.dumps({"summary": {"schema": schema}, "objects": objs}), encoding="utf-8")
    return f


def test_bench_pairs_carry_the_compile_verdict(tmp_path):
    pairs = d.bench_code_pairs(_bench(tmp_path))
    assert [(p["name"], p["kind"], p["verdict"]) for p in pairs] == [
        ("T_TAB", "types", "applied"), ("F_OK", "functions", "applied"),
        ("P_BAD", "procedures", "failed"), ("TRG_GAP", "triggers", "failed")]
    assert pairs[0]["postgres"] == "CREATE DOMAIN t_tab AS numeric[];" and pairs[0]["error"] is None
    assert d.bench_code_pairs(_bench(tmp_path, "ERAS")) == []          # excluded schema


def test_bench_pairs_are_not_recompiled_and_split_by_verdict(tmp_path):
    def never(sql):
        raise AssertionError("a bench pair must not be compiled again")
    gaps: list = []
    examples, tasks = d.sandbox_examples(d.bench_code_pairs(_bench(tmp_path)), never, gaps=gaps)
    assert sorted(e.group for e in examples) == ["obj:scott.F_OK", "obj:scott.T_TAB"]
    assert [t["name"] for t in tasks] == ["P_BAD"]
    assert [g["name"] for g in gaps] == ["TRG_GAP"]


def test_bench_replaces_that_schemas_project_folder(tmp_path):
    projects = tmp_path / "projects"
    _project(projects, "scott_2026-01-01", "scott")                      # stale F1 pair
    _project(projects, "demo_2026-01-01", "demo")
    m = d.build(tmp_path / "out", sandbox=None, projects_dir=projects,
                bench_files=[_bench(tmp_path)])
    assert m["pair_sources"] == {"demo": "project folder", "scott": "code_bench"}
    assert m["owned_code_pairs"] == 5 and m["repair_tasks"] == 1 and m["dependency_gaps"] == 1
    rows = [json.loads(x) for name in ("train", "heldout") for x in
            (tmp_path / "out" / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()]
    assert not any(r["group"] == "obj:scott.F1" for r in rows)
    assert sum(r["source"] == "verified_conversion" for r in rows) == 2
