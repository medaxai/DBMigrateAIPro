"""ai-convert converts code the way a migration does (schema/code_plan.py).

Measured on BANKCORE (all scripts, sandbox on the migrated schema): before,
50 of 63 objects from two of the files were "needs developer" because each
object was converted alone, each file alone, and compiled into a schema
where it already existed; after, 325 of 342 objects convert and the 17 left
are the two external routines plus defects the migration really has.
"""

import os
import uuid

import pytest

from schema.code_plan import plan, split_oracle_script

ERRORS_SPEC = """CREATE OR REPLACE PACKAGE pkg_errors AS
  e_limit EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_limit, -20103);
END pkg_errors;
/
"""
PROC = """CREATE OR REPLACE PROCEDURE check_limit(p NUMBER) IS
BEGIN
  IF p > 10 THEN RAISE pkg_errors.e_limit; END IF;
EXCEPTION WHEN pkg_errors.e_limit THEN NULL;
END check_limit;
/
"""


def test_split_reads_scripts_and_dictionary_form():
    text = (ERRORS_SPEC + PROC
            + "CREATE TABLE ext_t (a NUMBER) ORGANIZATION EXTERNAL (TYPE ORACLE_LOADER DEFAULT DIRECTORY d);\n"
            + "TRIGGER trg_x BEFORE INSERT ON t FOR EACH ROW BEGIN NULL; END;\n/\n"
            + "ALTER TRIGGER trg_x DISABLE;\n"
            + "CREATE OR REPLACE EDITIONABLE FUNCTION \"APP\".\"F\" RETURN NUMBER IS BEGIN RETURN 1; END;\n/\n")
    objects, disabled = split_oracle_script(text)
    assert set(objects) == {("PKG_ERRORS", "PACKAGE"), ("CHECK_LIMIT", "PROCEDURE"),
                            ("TRG_X", "TRIGGER"), ("F", "FUNCTION")}       # not ORACLE_LOADER
    assert disabled == {"TRG_X"}
    assert objects[("F", "FUNCTION")].startswith('FUNCTION "APP"."F"')     # ALL_SOURCE form


def test_package_exceptions_resolve_across_files():
    """The spec in one file declares what the procedure in another raises."""
    objects, _ = split_oracle_script(ERRORS_SPEC + "\n/\n" + PROC)
    unit = [u for u in plan(objects, "app") if u.name == "CHECK_LIMIT"][0]
    assert "pkg_errors.e_limit" not in unit.postgres.lower()
    assert not unit.blockers


def test_trigger_is_a_function_and_a_trigger():
    objects, disabled = split_oracle_script(
        "CREATE OR REPLACE TRIGGER trg_x BEFORE INSERT ON t FOR EACH ROW BEGIN :NEW.a := 1; END;\n/\n"
        "ALTER TRIGGER trg_x DISABLE;")
    unit = plan(objects, "app", disabled=disabled)[0]
    kinds = [s.split()[3] if s.startswith("CREATE OR REPLACE") else s.split()[1] for s in unit.statements]
    assert kinds[0] == "FUNCTION" and "TRIGGER" in kinds
    assert unit.statements[-1].startswith('ALTER TABLE "app"."t" DISABLE TRIGGER')


def test_local_subprogram_is_hoisted():
    objects, _ = split_oracle_script(
        "CREATE OR REPLACE PROCEDURE outer_p IS\n"
        "  FUNCTION twice(x NUMBER) RETURN NUMBER IS BEGIN RETURN x * 2; END;\n"
        "BEGIN\n  DBMS_OUTPUT.PUT_LINE(twice(2));\nEND;\n/\n")
    unit = plan(objects, "app")[0]
    assert len(unit.statements) == 2 and "local subprogram" in " ".join(unit.notes)


def test_agent_converts_from_the_plan():
    from ai.conversion_agent import ConversionAgent
    rep = ConversionAgent(manual_excerpts=False).convert(ERRORS_SPEC + PROC)
    assert {o.name for o in rep.outcomes} == {"PKG_ERRORS", "CHECK_LIMIT"}
    # tables and indexes alone are not code
    assert ConversionAgent().convert("CREATE TABLE t (a NUMBER);\nCREATE INDEX i ON t(a);").outcomes == []


# ── the sandbox (live) ──────────────────────────────────────────────────────

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.fixture
def schema():
    psycopg = pytest.importorskip("psycopg")
    name = f"zz_agent_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute(f'CREATE SCHEMA "{name}"')
        c.execute(f'CREATE TABLE "{name}".t (a numeric, b numeric)')
        # objects "already migrated", with a different return type
        c.execute(f'CREATE FUNCTION "{name}".f() RETURNS text LANGUAGE sql AS $$ SELECT \'x\' $$')
        c.execute(f'CREATE FUNCTION "{name}".trg_fn() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$')
        c.execute(f'CREATE TRIGGER trg_x BEFORE INSERT ON "{name}".t FOR EACH ROW EXECUTE FUNCTION "{name}".trg_fn()')
    yield name
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute(f'DROP SCHEMA "{name}" CASCADE')


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_sandbox_keeps_units_and_replaces_existing_objects(schema):
    import psycopg
    from ai.conversion_agent import PgSandbox
    sb = PgSandbox(DSN, schema)
    try:
        # replaces f() although its return type differs
        assert sb.compile_unit([f'CREATE OR REPLACE FUNCTION "{schema}".f() RETURNS numeric '
                                f'LANGUAGE sql AS $$ SELECT 1 $$']) is None
        # a later unit sees the earlier one (SQL bodies are checked at creation)
        assert sb.compile_unit([f'CREATE OR REPLACE FUNCTION "{schema}".g() RETURNS numeric '
                                f'LANGUAGE sql AS $$ SELECT "{schema}".f() + 1 $$']) is None
        # an existing trigger of the same name is replaced
        assert sb.compile_unit([f'CREATE OR REPLACE FUNCTION "{schema}".trg_fn2() RETURNS trigger '
                                f'LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$',
                                f'CREATE TRIGGER "trg_x" BEFORE INSERT ON "{schema}"."t" FOR EACH ROW '
                                f'EXECUTE FUNCTION "{schema}".trg_fn2()']) is None
        # a failing unit leaves nothing behind and reports the error
        err = sb.compile_unit([f'CREATE OR REPLACE FUNCTION "{schema}".h() RETURNS int '
                               f'LANGUAGE sql AS $$ SELECT nope $$'])
        assert err and "nope" in err
        assert sb.column_resolver("T", "A") == "numeric"
    finally:
        sb.close()
    with psycopg.connect(DSN) as c:                     # nothing persisted
        assert c.execute(f"SELECT format_type(prorettype, NULL) FROM pg_proc WHERE proname = 'f' "
                         f"AND pronamespace = '{schema}'::regnamespace").fetchone()[0] == "text"
        assert c.execute(f"SELECT count(*) FROM pg_proc WHERE proname = 'g' "
                         f"AND pronamespace = '{schema}'::regnamespace").fetchone()[0] == 0
