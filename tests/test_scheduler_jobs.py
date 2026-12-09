"""DBMS-07: Oracle scheduler jobs that exist in the database become pg_cron
jobs. A calendar string becomes a cron expression only where cron gives the
same run times (checked against Oracle's own EVALUATE_CALENDAR_STRING when
an Oracle test connection is configured); anything else is reported."""

import os
from datetime import datetime, timedelta

import pytest

from schema.scheduler_jobs import NotExact, apply, calendar_to_cron, plan_jobs, script, statements

START = datetime(2026, 3, 17, 9, 33, 7)          # a Tuesday


@pytest.mark.parametrize("cal, cron", [
    ("FREQ=DAILY", "33 9 * * *"),                                  # time of day from the start date
    ("FREQ=DAILY;BYHOUR=2", "33 2 * * *"),
    ("FREQ=HOURLY;BYMINUTE=2;BYSECOND=3", "2 * * * *"),
    ("FREQ=HOURLY;INTERVAL=6", "33 3-23/6 * * *"),                 # anchored at the start hour
    ("FREQ=MINUTELY;INTERVAL=15", "3-59/15 * * * *"),
    ("FREQ=WEEKLY", "33 9 * * 2"),
    ("FREQ=WEEKLY;BYDAY=SUN;BYHOUR=13;BYMINUTE=1;BYSECOND=1", "1 13 * * 0"),
    ("FREQ=MONTHLY;BYMONTHDAY=5", "33 9 5 * *"),
    ("FREQ=MONTHLY;BYMONTHDAY=-1;BYHOUR=23;BYMINUTE=0", "0 23 $ * *"),
    ("FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=1;BYHOUR=0;BYMINUTE=0", "0 0 1 3-12/3 *"),
    ("FREQ=YEARLY;BYMONTH=JAN,JUL;BYMONTHDAY=1;BYHOUR=1;BYMINUTE=0", "0 1 1 1,7 *"),
    ("FREQ=SECONDLY;INTERVAL=30", "30 seconds"),
])
def test_calendar_to_cron(cal, cron):
    assert calendar_to_cron(cal, START)[0] == cron


@pytest.mark.parametrize("cal, why", [
    ("FREQ=MINUTELY;INTERVAL=7", "does not divide"),
    ("FREQ=DAILY;INTERVAL=2", "INTERVAL=2"),
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MON", "INTERVAL=2"),
    ("FREQ=MONTHLY;BYDAY=-1FRI", "occurrence"),
    ("FREQ=MONTHLY;BYMONTHDAY=13;BYDAY=FRI", "either"),
    ("FREQ=MONTHLY;BYSETPOS=1", "BYSETPOS"),
    ("SYSDATE + 1", "PL/SQL date expression"),
    ("", "runs once"),
])
def test_what_cron_cannot_express_is_reported(cal, why):
    with pytest.raises(NotExact, match=why):
        calendar_to_cron(cal, START)


def test_seconds_are_noted():
    assert any("second 0" in n for n in calendar_to_cron("FREQ=DAILY", START)[1])


def job(name, jt, action, cal="FREQ=DAILY;BYHOUR=2;BYMINUTE=0", enabled=True, **kw):
    d = dict(name=name, job_type=jt, action=action, calendar=cal, enabled=enabled, schedule_type="CALENDAR",
             schedule_name=None, n_args=0, start=START, tz="ASIA/CALCUTTA", end_date=None, style="REGULAR")
    d.update(kw)
    return d


def test_plans_for_each_job_shape():
    plans = {p.name: p for p in plan_jobs([
        job("A", "STORED_PROCEDURE", '"SCOTT"."PC_REF"'),
        job("B", "STORED_PROCEDURE", "PH_PHARMACY_STOCKING_PRC", enabled=False),
        job("C", "STORED_PROCEDURE", "PKG_OP.RUN_IT"),
        job("D", "PLSQL_BLOCK", "BEGIN UPDATE t SET n = n + 1; END;"),
        job("E", "EXECUTABLE", "/bin/backup.sh"),
        job("F", "STORED_PROCEDURE", "P", schedule_name="NIGHTLY", schedule_type="NAMED"),
        job("G", "STORED_PROCEDURE", "P", n_args=2),
    ], "tgt", "SCOTT", package_routines={"PKG_OP": {}})}
    assert plans["A"].routine == '"tgt".pc_ref' and plans["A"].schedule == "0 2 * * *" and not plans["A"].problem
    assert plans["B"].routine == '"tgt".ph_pharmacy_stocking_prc' and not plans["B"].enabled
    assert plans["C"].routine == '"tgt".pkg_op__run_it'
    assert plans["D"].routine == '"tgt".job_d' and "UPDATE t SET n = n + 1" in plans["D"].wrapper_sql
    assert "external scheduler" in plans["E"].problem
    assert "named schedule" in plans["F"].problem or "NAMED" in plans["F"].problem
    assert "argument" in plans["G"].problem
    assert plans["A"].tz == "Asia/Kolkata"


def test_statements_and_script():
    plans = plan_jobs([job("A", "STORED_PROCEDURE", "PC_REF"),
                       job("B", "STORED_PROCEDURE", "PC_OFF", enabled=False),
                       job("E", "EXECUTABLE", "/bin/x")], "tgt", "SCOTT")
    st = statements(plans, "appdb")
    assert st[0] == ("SELECT cron.schedule_in_database('scott_a', '0 2 * * *', 'CALL \"tgt\".pc_ref()', 'appdb')")
    assert st[1].startswith("SELECT cron.alter_job(cron.schedule_in_database('scott_b'") and \
        st[1].endswith("active := false)")
    sc = script(plans, "appdb")
    assert "-- NOT CONVERTED E" in sc and "(disabled in Oracle)" in sc and "cron.timezone" in sc


DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_live_apply_without_pg_cron_writes_a_script_and_compiles_block_routines():
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        cur = conn.cursor()
        cur.execute("CREATE SCHEMA dbm_jobs; SET LOCAL search_path TO dbm_jobs")
        cur.execute("CREATE TABLE t (n int); INSERT INTO t VALUES (0)")
        cur.execute("CREATE FUNCTION pc_ref() RETURNS void LANGUAGE sql AS 'SELECT 1'")
        plans = plan_jobs([job("A", "STORED_PROCEDURE", "PC_REF"),
                           job("D", "PLSQL_BLOCK", "BEGIN UPDATE t SET n = n + 1; END;"),
                           job("E", "EXECUTABLE", "/bin/x")], "dbm_jobs", "SCOTT")
        res = {n: (st, m) for n, st, m in apply(cur, plans, "dbm_jobs")}
        cur.execute("SELECT to_regclass('cron.job') IS NOT NULL")
        if not cur.fetchone()[0]:
            assert res["A"][0] == "script" and res["D"][0] == "script"
        assert res["E"][0] == "not converted"
        # the block's routine exists and does the job's work; a function is SELECTed
        sc = script(plans, "dbm", cur)
        assert "'SELECT \"dbm_jobs\".pc_ref()'" in sc
        call = "CALL" if "'CALL \"dbm_jobs\".job_d()'" in sc else "SELECT"
        cur.execute(f"{call} dbm_jobs.job_d()")
        cur.execute("SELECT n FROM t")
        assert cur.fetchone()[0] == 1
    finally:
        conn.rollback()
        conn.close()


def _cron_next(expr, after, k):
    mi, hr, dom, mon, dow = expr.split()

    def ok(f, v, lo, hi, t):
        if f == "*":
            return True
        for part in f.split(","):
            if "/" in part:
                rng, st = part.split("/")
                a, b = rng.split("-")
                if int(a) <= v <= int(b) and (v - int(a)) % int(st) == 0:
                    return True
            elif part == "$":
                if (t + timedelta(days=1)).day == 1:
                    return True
            elif int(part) == v:
                return True
        return False
    t, out = after.replace(second=0) + timedelta(minutes=1), []
    while len(out) < k and t < after + timedelta(days=2600):
        if (ok(mi, t.minute, 0, 59, t) and ok(hr, t.hour, 0, 23, t) and ok(dom, t.day, 1, 31, t)
                and ok(mon, t.month, 1, 12, t) and ok(dow, (t.weekday() + 1) % 7, 0, 6, t)):
            out.append(t)
        t += timedelta(minutes=1)
    return out


ORA = os.environ.get("DBMIGRATE_ORACLE_TEST_CONN")       # a saved Oracle connection name


@pytest.mark.skipif(not ORA, reason="DBMIGRATE_ORACLE_TEST_CONN not set")
@pytest.mark.parametrize("cal", [
    "FREQ=MINUTELY", "FREQ=HOURLY;BYMINUTE=2;BYSECOND=3", "FREQ=DAILY", "FREQ=HOURLY;INTERVAL=6",
    "FREQ=MINUTELY;INTERVAL=15", "FREQ=WEEKLY;BYDAY=MON,WED,FRI;BYHOUR=7;BYMINUTE=30",
    "FREQ=MONTHLY;BYMONTHDAY=5", "FREQ=MONTHLY;BYMONTHDAY=-1;BYHOUR=23;BYMINUTE=0",
    "FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=1;BYHOUR=0;BYMINUTE=0", "FREQ=MONTHLY;BYMONTHDAY=31;BYHOUR=1;BYMINUTE=0",
    "FREQ=YEARLY;BYMONTH=JAN,JUL;BYMONTHDAY=1;BYHOUR=1;BYMINUTE=0",
])
def test_live_run_times_match_oracle(cal):
    from scripts.code_bench import _connect
    ora = _connect(ORA, "oracle")
    try:
        cur = ora._conn.cursor()
        expr = calendar_to_cron(cal, START)[0]
        after, oracle = datetime(2026, 11, 29, 10, 0, 30), []
        a = after
        for _ in range(6):
            o = cur.var(str)
            cur.execute("DECLARE v TIMESTAMP WITH TIME ZONE; BEGIN DBMS_SCHEDULER.EVALUATE_CALENDAR_STRING(:c, "
                        "TO_TIMESTAMP_TZ(:s, 'YYYY-MM-DD HH24:MI:SS TZR'), TO_TIMESTAMP_TZ(:a, 'YYYY-MM-DD HH24:MI:SS TZR'), "
                        "v); :o := TO_CHAR(v, 'YYYY-MM-DD HH24:MI:SS'); END;",
                        c=cal, s=START.strftime("%Y-%m-%d %H:%M:%S UTC"), a=a.strftime("%Y-%m-%d %H:%M:%S UTC"), o=o)
            a = datetime.strptime(o.getvalue(), "%Y-%m-%d %H:%M:%S")
            oracle.append(a.replace(second=0))
        assert _cron_next(expr, after, 6) == oracle
    finally:
        ora.disconnect()


@pytest.mark.skipif(not ORA, reason="DBMIGRATE_ORACLE_TEST_CONN not set")
def test_live_reads_and_plans_the_schemas_jobs():
    from schema.scheduler_jobs import read_oracle_jobs
    from scripts.code_bench import _connect
    ora = _connect(ORA, "oracle")
    try:
        jobs = read_oracle_jobs(ora, os.environ.get("DBMIGRATE_ORACLE_TEST_SCHEMA", "SCOTT"))
        plans = plan_jobs(jobs, "tgt", "SCOTT")
        assert len(plans) == len(jobs)
        assert all(p.schedule or p.problem for p in plans)
    finally:
        ora.disconnect()
