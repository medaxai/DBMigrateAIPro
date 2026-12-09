"""Web sweep 2026-12-04 (catalog SEM-17..21, PERF-01, APP-01..03).

Each behaviour difference was measured on Oracle 19c and PostgreSQL 17
before it was fixed or listed:

* Oracle DATE truncates fractional seconds; timestamp(0) rounds them
  (23:59:59.7 became the next day) and CURRENT_TIMESTAMP kept microseconds.
* TO_CHAR(0.5) is '.5' and TO_CHAR(1.50) is '1.5' in Oracle.
* Oracle's BINARY sort differs from a language-locale database.
* A loaded table had no planner statistics.
"""

import os

import pytest

from core.collation_check import collation_warning
from schema.ora_date import cast_as_date, sysdate
from schema.transpiler import PLSQLTranspiler


def conv(src):
    return PLSQLTranspiler().transpile(src).converted


# ── DATE: whole seconds, truncated ──────────────────────────────────────────

def test_cast_as_date_truncates():
    assert cast_as_date("CAST(ts AS DATE)") == "date_trunc('second', CAST(ts AS TIMESTAMP))"
    assert cast_as_date("x := CAST(TO_TIMESTAMP('a)b', 'f') AS date) + 1") == \
        "x := date_trunc('second', CAST(TO_TIMESTAMP('a)b', 'f') AS TIMESTAMP)) + 1"
    # nested, and a CAST to another type left alone
    assert cast_as_date("CAST(CAST(t AS DATE) AS VARCHAR2(20))") == \
        "CAST(date_trunc('second', CAST(t AS TIMESTAMP)) AS VARCHAR2(20))"
    assert cast_as_date("CAST(x AS NUMBER)") == "CAST(x AS NUMBER)"


def test_sysdate_forms():
    out = conv("PROCEDURE p IS d DATE; BEGIN d := SYSDATE; INSERT INTO t (d) VALUES (SYSDATE); "
               "EXECUTE IMMEDIATE 'UPDATE t SET d = SYSDATE'; END;")
    assert "d := date_trunc('second', clock_timestamp()::timestamp);" in out
    assert "VALUES (date_trunc('second', LOCALTIMESTAMP))" in out
    # inside dynamic SQL the replacement's quotes are doubled
    assert "'UPDATE t SET d = date_trunc(''second'', LOCALTIMESTAMP)'" in out
    assert "::timestamp(0)" not in out


def test_sysdate_helper_in_literals():
    assert sysdate("'a SYSDATE b'") == "'a date_trunc(''second'', LOCALTIMESTAMP) b'"


def test_cast_keeps_literals_inside_it():
    """Regression: the CAST type-mapping pass rebuilt the expression from a
    copy with string literals blanked, so CAST(SUBSTR('abc',1,2) AS VARCHAR2)
    became CAST(SUBSTR(     ,1,2) AS VARCHAR)."""
    out = conv("PROCEDURE p IS v VARCHAR2(9); BEGIN v := CAST(SUBSTR('abc',1,2) AS VARCHAR2); END;")
    assert "CAST(SUBSTR('abc',1,2) AS VARCHAR)" in out


def test_column_default_and_trigger_body():
    from schema.metadata_migrator import MetadataMigrator
    from schema.trigger_converter import convert_oracle_trigger
    m = MetadataMigrator.__new__(MetadataMigrator)
    assert m._translate_default("SYSDATE") == "date_trunc('second', LOCALTIMESTAMP)"
    assert m._translate_default("TRUNC(SYSDATE)") == "TRUNC(date_trunc('second', LOCALTIMESTAMP))"
    fn = convert_oracle_trigger(
        "TRIGGER trg BEFORE INSERT ON t FOR EACH ROW BEGIN :new.created := SYSDATE; END;", "s", "t")[0]
    # an assignment reads the moving clock, as PL/SQL's SYSDATE does
    assert "NEW.created := date_trunc('second', clock_timestamp()::timestamp);" in fn


# ── collation ───────────────────────────────────────────────────────────────

def test_collation_warning():
    assert collation_warning("BINARY", "C") is None
    assert collation_warning("BINARY", "C.UTF-8") is None
    w = collation_warning("BINARY", "en_US.UTF-8")
    assert w and "en_US.UTF-8" in w and "LOCALE 'C'" in w and 'COLLATE "C"' in w
    assert collation_warning("BINARY", "ICU und-x-icu")
    assert collation_warning("GERMAN", "C") and "linguistically" in collation_warning("GERMAN", "C")
    assert collation_warning("GERMAN", "de_DE.UTF-8") is None


# ── planner statistics after the load ───────────────────────────────────────

_CFG = dict(host='h', port=5432, database='d', username='u', password='p')


class _FakeTarget:
    executed = []

    def __init__(self, cfg):
        pass

    def connect(self):
        pass

    def disconnect(self):
        pass

    def execute(self, sql, params=None):
        if '"' not in sql:              # the unquoted form fails, as for a mixed-case name
            raise RuntimeError("relation does not exist")
        _FakeTarget.executed.append(sql)


def test_analyze_after_load_falls_back_to_quoted_name():
    from core.engine import FlashMigrationEngine
    from types import SimpleNamespace
    eng = FlashMigrationEngine.__new__(FlashMigrationEngine)
    eng.stats = SimpleNamespace(steps_done=[])
    cfg = SimpleNamespace(target_connector_cls=_FakeTarget, target_config=_CFG, target_schema="s",
                          target_table="Mixed", job_id="j")
    _FakeTarget.executed = []
    eng._analyze_target(cfg)
    assert _FakeTarget.executed == ['ANALYZE "s"."Mixed"'] and "analyze" in eng.stats.steps_done


def test_analyze_failure_never_fails_the_migration():
    from core.engine import FlashMigrationEngine
    from types import SimpleNamespace

    class Broken(_FakeTarget):
        def connect(self):
            raise RuntimeError("down")
    eng = FlashMigrationEngine.__new__(FlashMigrationEngine)
    eng.stats = SimpleNamespace(steps_done=[])
    eng._analyze_target(SimpleNamespace(target_connector_cls=Broken, target_config=_CFG,
                                        target_schema="s", target_table="t", job_id="j"))
    assert "analyze" not in eng.stats.steps_done


# ── on PostgreSQL (live) ────────────────────────────────────────────────────

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_results_match_oracle_on_postgres():
    """Oracle's values (measured on 19c) from the converted expressions."""
    psycopg2 = pytest.importorskip("psycopg2")
    from schema.compat_pack import statements
    with psycopg2.connect(DSN) as c, c.cursor() as cur:
        cur.execute("CREATE SCHEMA zz_sweep_1204")
        for st in statements("zz_sweep_1204"):
            cur.execute(st)
        cur.execute("SET LOCAL search_path TO zz_sweep_1204, public")
        cases = {
            "to_char(1.50::numeric(10,2))": "1.5",
            "to_char(0.5::numeric)": ".5",
            "to_char(-0.5::numeric)": "-.5",
            "to_char(10::numeric/4)": "2.5",
            "length(0.5::numeric)": 2,
            cast_as_date("CAST(TIMESTAMP '2026-01-01 23:59:59.7' AS DATE)") + "::text": "2026-01-01 23:59:59",
        }
        for expr, want in cases.items():
            cur.execute(f"SELECT {expr}")
            assert cur.fetchone()[0] == want, expr
        c.rollback()
