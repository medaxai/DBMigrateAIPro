"""DDL-04: Oracle global temporary tables.

The migrated table is an empty UNLOGGED template; a converted routine that
uses it starts with ora_gtt_ensure(...), which creates the session's own
temporary copy; each session then sees only its own rows, with Oracle's ON
COMMIT DELETE / PRESERVE ROWS."""

import os

import pytest

from connectors.base import ColumnMeta, FullTableMeta
from schema import compat_pack
from schema.gtt import add_gtt_ensure, referenced
from schema.transpiler import PLSQLTranspiler

FILL = """PROCEDURE fill_report (n NUMBER) IS BEGIN
  INSERT INTO tmp_report (id, label) VALUES (n, 'x');
  INSERT INTO perm_log VALUES (n);
END;"""

COUNT = """FUNCTION report_rows RETURN NUMBER IS c NUMBER; BEGIN
  SELECT COUNT(*) INTO c FROM tmp_report;
  RETURN c;
END;"""


def conv(src, schema="s", gtts=None):
    return compat_pack.with_search_path(PLSQLTranspiler().transpile(src).converted, schema,
                                        gtts if gtts is not None else {"TMP_REPORT": True})


def test_routine_using_a_gtt_creates_its_copy_first():
    out = conv(FILL)
    body = out[out.index("$$"):]
    assert body.index("PERFORM ora_gtt_ensure('tmp_report');") < body.index("INSERT INTO tmp_report")


def test_routine_not_using_a_gtt_is_unchanged():
    assert "ora_gtt_ensure" not in conv("PROCEDURE p IS BEGIN INSERT INTO perm_log VALUES (1); END;")


def test_dynamic_sql_and_qualified_names_count_comments_do_not():
    assert referenced("EXECUTE 'DELETE FROM tmp_report'; x := s.tmp_report2.c;", ["TMP_REPORT"]) == ["tmp_report"]
    assert referenced("-- tmp_report\nNULL;", ["TMP_REPORT"]) == []


def test_committing_procedure_sets_search_path_before_ensuring():
    src = "PROCEDURE p IS BEGIN INSERT INTO tmp_report VALUES (1, 'a'); COMMIT; ROLLBACK; END;"
    t = PLSQLTranspiler(txn_procedures={"P"})
    out = compat_pack.with_search_path(t.transpile(src).converted, "s", {"TMP_REPORT": False})
    assert out.index("set_config('search_path'") < out.index("ora_gtt_ensure")
    # after a ROLLBACK the copy is made again (the rollback undid its creation)
    after = out[out.index("ROLLBACK;"):]
    assert "ora_gtt_ensure('tmp_report')" in after
    assert add_gtt_ensure(out, ["TMP_REPORT"]) == out          # idempotent


def test_migrator_creates_an_unlogged_template():
    from schema.metadata_migrator import MetadataMigrator
    from core.type_mapper import TypeMapper
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.src_db, m.tgt_db = "oracle", "postgres"
    meta = FullTableMeta(schema="S", name="TMP_REPORT", row_count=0, size_bytes=0,
                         columns=[ColumnMeta("ID", "NUMBER", precision=10, scale=0)], temporary=True)
    ddl = m._build_create_table(meta, "s", "tmp_report", TypeMapper("oracle", "postgres"))
    assert ddl.startswith('CREATE UNLOGGED TABLE IF NOT EXISTS "s"."tmp_report"')


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")
live = pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")


@pytest.fixture
def two_sessions():
    psycopg2 = pytest.importorskip("psycopg2")
    setup = psycopg2.connect(DSN)
    cur = setup.cursor()
    cur.execute("DROP SCHEMA IF EXISTS dbm_gtt CASCADE; CREATE SCHEMA dbm_gtt")
    cur.execute("CREATE SCHEMA IF NOT EXISTS dbm_gtt_cp")
    assert compat_pack.install(cur, "dbm_gtt_cp") == []
    cur.execute("""CREATE UNLOGGED TABLE dbm_gtt.tmp_report (id numeric PRIMARY KEY, label varchar(10) DEFAULT 'd');
                   CREATE UNLOGGED TABLE dbm_gtt.tmp_keep (id numeric);
                   CREATE TABLE dbm_gtt.perm_log (id numeric)""")
    cur.execute("SELECT dbm_gtt_cp.ora_gtt_register('dbm_gtt.tmp_report', true)")
    cur.execute("SELECT dbm_gtt_cp.ora_gtt_register('dbm_gtt.tmp_keep', false)")
    gtts = {"TMP_REPORT": True, "TMP_KEEP": False}
    cur.execute("SET search_path TO dbm_gtt")
    for src in (FILL, COUNT, "PROCEDURE keep_one (n NUMBER) IS BEGIN INSERT INTO tmp_keep VALUES (n); END;",
                "FUNCTION keep_rows RETURN NUMBER IS c NUMBER; BEGIN SELECT COUNT(*) INTO c FROM tmp_keep; RETURN c; END;"):
        cur.execute(conv(src, "dbm_gtt", gtts).replace("oracle_compat", "dbm_gtt_cp"))
    setup.commit()
    a, b = psycopg2.connect(DSN), psycopg2.connect(DSN)
    try:
        yield a.cursor(), b.cursor(), a, b
    finally:
        for c in (a, b):
            c.rollback()
            c.close()
        cur.execute("DROP SCHEMA dbm_gtt CASCADE")
        setup.commit()
        setup.close()


def _one(cur, q):
    cur.execute(q)
    return cur.fetchone()[0]


def _call(cur, name, arg=""):
    cur.execute(f"SELECT dbm_gtt.{name}({arg})")
    return cur.fetchone()[0]


@live
def test_live_each_session_sees_only_its_rows(two_sessions):
    a, b, ca, cb = two_sessions
    _call(a, "fill_report", 1)
    _call(a, "fill_report", 2)
    _call(b, "fill_report", 7)
    assert _call(a, "report_rows") == 2 and _call(b, "report_rows") == 1
    assert _one(a, "SELECT count(*) FROM dbm_gtt.tmp_report") == 0     # the template stays empty
    assert _one(a, "SELECT label FROM tmp_report WHERE id = 1") == "x"


@live
def test_live_on_commit_delete_and_preserve_rows(two_sessions):
    a, _b, ca, _cb = two_sessions
    _call(a, "fill_report", 1)
    _call(a, "keep_one", 1)
    ca.commit()
    assert _call(a, "report_rows") == 0          # ON COMMIT DELETE ROWS (Oracle's default)
    assert _call(a, "keep_rows") == 1            # ON COMMIT PRESERVE ROWS


@live
def test_live_copy_is_made_again_after_a_rollback(two_sessions):
    a, _b, ca, _cb = two_sessions
    _call(a, "fill_report", 1)
    ca.rollback()                                # also undoes the copy's creation
    assert _call(a, "report_rows") == 0
    _call(a, "fill_report", 3)
    assert _call(a, "report_rows") == 1


@live
def test_live_writing_to_the_template_directly_is_refused(two_sessions):
    psycopg2 = pytest.importorskip("psycopg2")
    a, _b, ca, _cb = two_sessions
    with pytest.raises(psycopg2.Error, match="global temporary table dbm_gtt.tmp_report"):
        a.execute("INSERT INTO dbm_gtt.tmp_report VALUES (1)")
