"""
Oracle scheduler jobs that exist in the database -> pg_cron  (catalog DBMS-07).

The jobs are read from ALL_SCHEDULER_JOBS (the migration's source of truth,
not code that created them), and each becomes one pg_cron job:

* the calendar string (FREQ=...;BY...) becomes a cron expression where cron
  can express it exactly. Fields Oracle leaves out come from the job's start
  date, as Oracle takes them. What cron cannot express (BYSETPOS, BYWEEKNO,
  INTERVAL that does not divide its cycle, day-of-month AND weekday — cron ORs
  them, Oracle ANDs them, ...) is reported, never approximated;
* a STORED_PROCEDURE job calls the converted routine (CALL for a procedure,
  SELECT for a function, as it was converted); a PLSQL_BLOCK job's block is
  converted into a routine ``job_<name>`` that the cron job calls;
* a disabled job is created inactive;
* the schedule is in the job's own time zone: pg_cron uses cron.timezone
  (GMT unless set), which is checked and reported when it differs.

Without pg_cron on the target, the same statements are written as a script to
run in pg_cron's database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

_DOW = {"SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6}
_KNOWN = {"FREQ", "INTERVAL", "BYMONTH", "BYMONTHDAY", "BYDAY", "BYHOUR", "BYMINUTE", "BYSECOND"}
_MON = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}


class NotExact(Exception):
    pass


def _ints(v: str, lo: int, hi: int, what: str) -> List[int]:
    out = []
    for p in v.split(","):
        p = p.strip()
        if not re.fullmatch(r"\d+", p) or not lo <= int(p) <= hi:
            raise NotExact(f"{what}={v}")
        out.append(int(p))
    return out


def _list(xs: List[int]) -> str:
    return ",".join(str(x) for x in sorted(set(xs)))


def _step(n: int, cycle: int, start: int, unit: str, base: int = 0) -> str:
    """cron for every n-th value of a field anchored at ``start``."""
    if n == 1:
        return "*"
    if cycle % n:
        raise NotExact(f"INTERVAL={n} does not divide the {cycle} {unit}s of its cycle")
    first = base + (start - base) % n
    return f"{first}-{base + cycle - 1}/{n}"


def calendar_to_cron(calendar: str, start: datetime) -> Tuple[str, List[str]]:
    """(pg_cron schedule, notes). Raises NotExact with the reason when cron
    cannot express the calendar exactly."""
    cal = (calendar or "").strip().rstrip(";")
    if not cal:
        raise NotExact("a job without a repeat interval runs once (pg_cron schedules only repeat)")
    if not re.match(r"(?i)\s*FREQ\s*=", cal):
        raise NotExact(f"a PL/SQL date expression ({cal}) — express it as a calendar string")
    parts: Dict[str, str] = {}
    for item in cal.split(";"):
        if not item.strip():
            continue
        if "=" not in item:
            raise NotExact(f"cannot read '{item}'")
        k, v = item.split("=", 1)
        k = k.strip().upper()
        if k not in _KNOWN:
            raise NotExact(f"{k} has no cron equivalent")
        parts[k] = v.strip().upper()
    freq = parts.get("FREQ")
    n = int(parts.get("INTERVAL", "1")) if re.fullmatch(r"\d+", parts.get("INTERVAL", "1")) else 0
    if n < 1:
        raise NotExact(f"INTERVAL={parts.get('INTERVAL')}")
    notes: List[str] = []

    if freq == "SECONDLY":
        if len(parts) > 2 or not (n < 60 and 60 % n == 0):
            raise NotExact("FREQ=SECONDLY with BY-rules or an INTERVAL that does not divide 60")
        notes.append(f"every {n} seconds counted from when pg_cron starts, not from the job's start date")
        return f"{n} seconds", notes

    order = ["YEARLY", "MONTHLY", "WEEKLY", "DAILY", "HOURLY", "MINUTELY"]
    if freq not in order:
        raise NotExact(f"FREQ={freq}")
    level = order.index(freq)
    if n > 1 and freq in ("YEARLY", "WEEKLY", "DAILY"):
        raise NotExact(f"FREQ={freq};INTERVAL={n} (every n-th {freq.lower()[:-2] if freq != 'DAILY' else 'day'} "
                       f"counted from the start date has no cron form)")
    if n > 1 and freq == "MONTHLY" and "BYMONTH" in parts:
        raise NotExact(f"FREQ=MONTHLY;INTERVAL={n} with BYMONTH")

    sec = _ints(parts["BYSECOND"], 0, 59, "BYSECOND") if "BYSECOND" in parts else [start.second]
    if sec != [0]:
        if len(sec) > 1:
            raise NotExact("several BYSECOND values (cron runs once a minute)")
        notes.append(f"runs at second 0 of the minute (Oracle: second {sec[0]}); cron has no seconds")

    def field_(key, lo, hi, own_level, start_val, cycle, unit, base=0):
        if key in parts:
            vals = _ints(parts[key], lo, hi, key)
            if level == own_level and n > 1:
                raise NotExact(f"INTERVAL={n} together with {key}")
            return _list(vals)
        if level == own_level:
            return _step(n, cycle, start_val, unit, base)
        if level > own_level:                 # finer than the frequency: every value
            return "*"
        return str(start_val)                 # coarser: fixed, from the start date

    minute = field_("BYMINUTE", 0, 59, 5, start.minute, 60, "minute")
    hour = field_("BYHOUR", 0, 23, 4, start.hour, 24, "hour")
    month, dom, dow = "*", "*", "*"

    if "BYMONTH" in parts:
        month = _list([_MON[x] if x in _MON else _ints(x, 1, 12, "BYMONTH")[0] for x in parts["BYMONTH"].split(",")])
    elif freq == "YEARLY":
        if n > 1:
            raise NotExact(f"FREQ=YEARLY;INTERVAL={n}")
        month = str(start.month)
    elif freq == "MONTHLY":
        month = _step(n, 12, start.month, "month", base=1)

    if "BYDAY" in parts:
        days = []
        for d in parts["BYDAY"].split(","):
            d = d.strip()
            if d not in _DOW:
                raise NotExact(f"BYDAY={d} (an occurrence within the month/year)")
            days.append(_DOW[d])
        dow = _list(days)
    if "BYMONTHDAY" in parts:
        vals = []
        for d in parts["BYMONTHDAY"].split(","):
            if d.strip() == "-1":
                vals.append("$")
            else:
                vals.extend(str(x) for x in _ints(d, 1, 31, "BYMONTHDAY"))
        dom = ",".join(vals)
        if "$" in vals and len(vals) > 1:
            raise NotExact("the last day together with other days of the month")
        if any(v != "$" and int(v) > 28 for v in vals):
            notes.append("in a month without that day Oracle skips it; cron skips it too")
    if dom != "*" and dow != "*":
        raise NotExact("BYMONTHDAY with BYDAY: Oracle runs on days matching both, cron on days matching either")
    if "BYDAY" not in parts and "BYMONTHDAY" not in parts:
        if freq == "WEEKLY":
            if n > 1:
                raise NotExact(f"FREQ=WEEKLY;INTERVAL={n}")
            dow = str((start.weekday() + 1) % 7)
        elif freq in ("MONTHLY", "YEARLY"):
            dom = str(start.day)
            if start.day > 28:
                notes.append(f"months without day {start.day} are skipped, as in Oracle")
    if freq == "DAILY" and n > 1:
        raise NotExact(f"FREQ=DAILY;INTERVAL={n} (every n days across month ends)")
    return f"{minute} {hour} {dom} {month} {dow}", notes


@dataclass
class JobPlan:
    owner: str
    name: str
    job_type: str
    action: str
    calendar: str
    enabled: bool
    tz: str = ""
    schedule: str = ""
    routine: str = ""                 # what the cron job calls (schema-qualified, lower case)
    wrapper_sql: str = ""             # PLSQL_BLOCK: the routine holding the converted block
    notes: List[str] = field(default_factory=list)
    problem: str = ""                 # why it is not converted (empty = converted)

    @property
    def cron_name(self) -> str:
        return f"{self.owner}_{self.name}".lower()


def read_oracle_jobs(oracle_conn, schema: str) -> List[dict]:
    rows = oracle_conn.fetchall(
        "SELECT job_name, job_type, job_action, repeat_interval, enabled, schedule_type, schedule_name, "
        "number_of_arguments, TO_CHAR(start_date, 'YYYY-MM-DD HH24:MI:SS'), "
        "TO_CHAR(start_date, 'TZR'), TO_CHAR(end_date, 'YYYY-MM-DD HH24:MI:SS TZR'), job_style "
        "FROM all_scheduler_jobs WHERE owner = UPPER(:s) ORDER BY job_name", {"s": schema})
    jobs = []
    for r in rows:
        jobs.append(dict(name=r[0], job_type=(r[1] or "").upper(), action=r[2] or "", calendar=r[3] or "",
                         enabled=str(r[4]).upper() == "TRUE", schedule_type=(r[5] or "").upper(),
                         schedule_name=r[6], n_args=int(r[7] or 0),
                         start=datetime.strptime(r[8], "%Y-%m-%d %H:%M:%S") if r[8] else datetime(2000, 1, 1),
                         tz=r[9] or "", end_date=r[10], style=(r[11] or "").upper()))
    try:
        for job, what, interval, broken in oracle_conn.fetchall(
                "SELECT job, what, interval, broken FROM all_jobs WHERE schema_user = UPPER(:s)", {"s": schema}):
            jobs.append(dict(name=f"JOB_{job}", job_type="PLSQL_BLOCK", action=what or "",
                             calendar=interval or "", enabled=str(broken).upper() != "Y", schedule_type="DBMS_JOB",
                             schedule_name=None, n_args=0, start=datetime(2000, 1, 1), tz="", end_date=None,
                             style=""))
    except Exception:
        pass
    return jobs


_TZ_ALIAS = {"ASIA/CALCUTTA": "Asia/Kolkata"}


def plan_jobs(jobs: List[dict], target_schema: str, schema: str, transpiler=None,
              package_routines: Optional[dict] = None) -> List[JobPlan]:
    from schema.transpiler import PLSQLTranspiler
    tp = transpiler or PLSQLTranspiler()
    plans = []
    for j in jobs:
        p = JobPlan(owner=schema.lower(), name=j["name"], job_type=j["job_type"], action=j["action"],
                    calendar=j["calendar"], enabled=j["enabled"],
                    tz=_TZ_ALIAS.get(j["tz"].upper(), j["tz"]) if re.match(r"[A-Za-z]", j["tz"] or "") else j["tz"])
        plans.append(p)
        try:
            if j["schedule_type"] == "DBMS_JOB":
                raise NotExact(f"DBMS_JOB interval '{j['calendar']}' is a PL/SQL date expression")
            if j["schedule_name"] or j["schedule_type"] not in ("CALENDAR", ""):
                raise NotExact(f"schedule type {j['schedule_type'] or 'named schedule'} "
                               f"({j['schedule_name'] or ''}) — events, windows and named schedules have no "
                               f"pg_cron equivalent")
            if j["style"] and j["style"] not in ("REGULAR",):
                raise NotExact(f"job style {j['style']}")
            p.schedule, p.notes = calendar_to_cron(j["calendar"], j["start"])
            if j["end_date"]:
                p.notes.append(f"Oracle stops it at {j['end_date']}; pg_cron jobs do not end — unschedule it then")
            if j["n_args"]:
                raise NotExact(f"{j['n_args']} job argument(s) are set with SET_JOB_ARGUMENT_VALUE; "
                               f"put them in the call by hand")
            if p.job_type == "STORED_PROCEDURE":
                name = [x.strip('"') for x in re.split(r"\.(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", p.action.strip())]
                if len(name) == 3 or (len(name) == 2 and package_routines and name[0].upper() in package_routines):
                    pkg, proc = name[-2], name[-1]
                    p.routine = f'"{target_schema}".{pkg.lower()}__{proc.lower()}'
                elif len(name) == 2 and name[0].upper() == schema.upper():
                    p.routine = f'"{target_schema}".{name[1].lower()}'
                elif len(name) == 1:
                    p.routine = f'"{target_schema}".{name[0].lower()}'
                elif len(name) == 2:
                    p.routine = f'"{target_schema}".{name[0].lower()}__{name[1].lower()}'
                else:
                    raise NotExact(f"cannot read the procedure name {p.action}")
            elif p.job_type == "PLSQL_BLOCK":
                block = p.action.strip()
                body = re.sub(r"(?is)^\s*DECLARE\b", "IS", block) if re.match(r"(?is)\s*DECLARE\b", block) \
                    else "IS " + (block if re.match(r"(?is)\s*BEGIN\b", block) else f"BEGIN {block} END;")
                rname = f"job_{p.name.lower()}"
                r = tp.transpile(f"CREATE OR REPLACE PROCEDURE {rname} {body}")
                if r.blockers or not r.converted.strip():
                    raise NotExact("the job's PL/SQL block does not convert: " + "; ".join(r.blockers))
                p.wrapper_sql = r.converted
                p.routine = f'"{target_schema}".{rname}'
            else:
                raise NotExact(f"job type {p.job_type} (an operating-system program or chain) — run it with "
                               f"an external scheduler")
        except NotExact as why:
            p.problem = str(why)
    return plans


def _call(cursor, routine: str) -> str:
    """CALL for a procedure, SELECT for a function — as the routine was converted."""
    kind = "p"
    if cursor is not None:
        try:
            cursor.execute("SELECT prokind FROM pg_proc WHERE oid = to_regproc(%s)", (routine,))
            row = cursor.fetchone()
            kind = row[0] if row else "p"
        except Exception:
            kind = "p"
    return f"CALL {routine}()" if kind == "p" else f"SELECT {routine}()"


def _lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def statements(plans: List[JobPlan], database: str, cursor=None) -> List[str]:
    """pg_cron statements for the converted jobs (run in pg_cron's database)."""
    out = []
    for p in plans:
        if p.problem:
            continue
        cmd = _call(cursor, p.routine)
        sql = f"SELECT cron.schedule_in_database({_lit(p.cron_name)}, {_lit(p.schedule)}, {_lit(cmd)}, {_lit(database)})"
        if not p.enabled:
            sql = (f"SELECT cron.alter_job(cron.schedule_in_database({_lit(p.cron_name)}, {_lit(p.schedule)}, "
                   f"{_lit(cmd)}, {_lit(database)}), active := false)")
        out.append(sql)
    return out


def script(plans: List[JobPlan], database: str, cursor=None) -> str:
    """The jobs as a script for pg_cron's database, with every note and
    every job that was not converted."""
    lines = ["-- Oracle scheduler jobs -> pg_cron. Run in the database pg_cron is installed in",
             "-- (cron.database_name). Schedules use each job's Oracle time zone: set cron.timezone",
             "-- to it (ALTER SYSTEM SET cron.timezone = '...'; then restart) if it differs.", ""]
    for p, sql in zip([p for p in plans if not p.problem], statements(plans, database, cursor)):
        lines.append(f"-- {p.name}: {p.calendar}  [{p.tz or 'time zone unknown'}]"
                     f"{'' if p.enabled else '  (disabled in Oracle)'}")
        lines += [f"--   note: {n}" for n in p.notes]
        lines.append(sql + ";")
        lines.append("")
    for p in plans:
        if p.problem:
            lines.append(f"-- NOT CONVERTED {p.name} ({p.job_type}: {p.action} / {p.calendar}): {p.problem}")
    return "\n".join(lines) + "\n"


def apply(cursor, plans: List[JobPlan], target_schema: str) -> List[Tuple[str, str, str]]:
    """Create the wrapper routines and, when pg_cron is in this database,
    the cron jobs. Returns (job, status, message); status is 'scheduled',
    'script' (pg_cron not here: use script()), or 'not converted'."""
    from schema.compat_pack import with_search_path
    results = []
    cursor.execute("SELECT to_regclass('cron.job') IS NOT NULL, current_database(), "
                   "current_setting('cron.timezone', true)")
    have_cron, database, cron_tz = cursor.fetchone()
    for p in plans:
        if p.problem:
            results.append((p.name, "not converted", p.problem))
            continue
        if p.wrapper_sql:
            cursor.execute("SAVEPOINT dbm_job")
            try:
                cursor.execute(with_search_path(p.wrapper_sql, target_schema))
                cursor.execute("RELEASE SAVEPOINT dbm_job")
            except Exception as exc:
                cursor.execute("ROLLBACK TO SAVEPOINT dbm_job")
                p.problem = f"the job's routine failed to compile: {str(exc).splitlines()[0]}"
                results.append((p.name, "not converted", p.problem))
                continue
        tz_note = ""
        if p.tz and (cron_tz or "GMT").lower() not in (p.tz.lower(), ) and not (
                (cron_tz or "GMT").upper() in ("GMT", "UTC") and p.tz.upper() in ("UTC", "GMT", "+00:00")):
            tz_note = f"; cron.timezone is {cron_tz or 'GMT'} but the job's times are {p.tz}"
            p.notes.append(f"set cron.timezone = '{p.tz}' (now {cron_tz or 'GMT'}) or the job runs at other hours")
        if have_cron:
            sql = statements([p], database, cursor)[0]
            cursor.execute("SAVEPOINT dbm_job")
            try:
                cursor.execute(f"SELECT jobid FROM cron.job WHERE jobname = %s", (p.cron_name,))
                for (jid,) in cursor.fetchall():
                    cursor.execute("SELECT cron.unschedule(%s)", (jid,))
                cursor.execute(sql)
                cursor.execute("RELEASE SAVEPOINT dbm_job")
                results.append((p.name, "scheduled", f"{p.schedule}{tz_note}"))
            except Exception as exc:
                cursor.execute("ROLLBACK TO SAVEPOINT dbm_job")
                results.append((p.name, "script", f"pg_cron refused it ({str(exc).splitlines()[0]}){tz_note}"))
        else:
            results.append((p.name, "script", f"{p.schedule} — pg_cron is not in this database{tz_note}"))
    return results
