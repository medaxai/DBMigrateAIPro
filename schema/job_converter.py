"""
JobConverter -- converts Oracle DBMS_SCHEDULER / DBMS_JOB jobs to pg_cron DDL.

Oracle:
    DBMS_SCHEDULER.CREATE_JOB(
        job_name   => 'NIGHTLY_CLEANUP',
        job_type   => 'PLSQL_BLOCK',
        job_action => 'BEGIN cleanup_old_records; END;',
        start_date => SYSDATE,
        repeat_interval => 'FREQ=DAILY;BYHOUR=2;BYMINUTE=0',
        enabled    => TRUE
    );

PostgreSQL (pg_cron):
    SELECT cron.schedule('nightly_cleanup', '0 2 * * *',
        $$ SELECT public.cleanup_old_records(); $$);

Also handles DBMS_JOB (older Oracle API):
    DBMS_JOB.SUBMIT(job, 'cleanup_old_records;', SYSDATE, 'SYSDATE+1');
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class JobConversionResult:
    job_name:    str
    pg_sql:      str
    cron_expr:   str = ""
    warnings:    list[str] = field(default_factory=list)
    manual:      bool = False


def _day(day_str: str) -> str:
    """Convert Oracle day abbreviation to cron day-of-week number."""
    _DAY_MAP = {
        'MON': '1', 'TUE': '2', 'WED': '3', 'THU': '4',
        'FRI': '5', 'SAT': '6', 'SUN': '0',
    }
    return _DAY_MAP.get(day_str.upper()[:3], day_str)


class JobConverter:
    """Convert Oracle scheduler jobs to pg_cron schedules."""

    # CALENDAR -> CRON expression map for common patterns
    _CALENDAR_MAP = {
        r'FREQ=DAILY;BYHOUR=(\d+);BYMINUTE=(\d+)':
            lambda m: f"{m.group(2)} {m.group(1)} * * *",
        r'FREQ=HOURLY;BYMINUTE=(\d+)':
            lambda m: f"{m.group(1)} * * * *",
        r'FREQ=WEEKLY;BYDAY=(\w+);BYHOUR=(\d+);BYMINUTE=(\d+)':
            lambda m: f"{m.group(3)} {m.group(2)} * * {_day(m.group(1))}",
        r'FREQ=MONTHLY;BYMONTHDAY=(\d+);BYHOUR=(\d+);BYMINUTE=(\d+)':
            lambda m: f"{m.group(3)} {m.group(2)} {m.group(1)} * *",
        r'FREQ=MINUTELY;INTERVAL=(\d+)':
            lambda m: f"*/{m.group(1)} * * * *",
    }

    _DAY_MAP = {
        'MON': '1', 'TUE': '2', 'WED': '3', 'THU': '4',
        'FRI': '5', 'SAT': '6', 'SUN': '0',
    }

    def convert_scheduler_job(self, ddl: str) -> JobConversionResult:
        """Convert DBMS_SCHEDULER.CREATE_JOB call."""
        # Extract job_name
        m = re.search(r"JOB_NAME\s*=>\s*['\"]?(\w+)['\"]?", ddl, re.IGNORECASE)
        job_name = m.group(1) if m else "unnamed_job"

        # Extract job_action
        m = re.search(r"JOB_ACTION\s*=>\s*'(.+?)'(?:\s*,|\s*\))", ddl,
                      re.IGNORECASE | re.DOTALL)
        action = m.group(1).strip() if m else ""

        # Extract repeat_interval (calendar string)
        m = re.search(r"REPEAT_INTERVAL\s*=>\s*'(.+?)'", ddl, re.IGNORECASE)
        calendar = m.group(1).strip() if m else ""

        cron_expr = self._calendar_to_cron(calendar)
        pg_action = self._convert_action(action)

        warnings = []
        manual = False

        if not cron_expr:
            # Never guess a schedule: the job is written out commented, for a
            # person to set (the old fallback ran it daily at 2am).
            warnings.append(
                f"Could not convert calendar '{calendar}' to cron exactly -- the job is left "
                "unscheduled; set its cron expression by hand."
            )
            manual = True
            pg_sql = (
                f"-- WARNING  MANUAL REVIEW REQUIRED -- {job_name}: calendar '{calendar}' has no exact cron form\n"
                f"-- SELECT cron.schedule('{job_name.lower()}', '<cron expression>', $job$ {pg_action} $job$);\n"
            )
            return JobConversionResult(job_name=job_name, pg_sql=pg_sql, cron_expr="",
                                       warnings=warnings, manual=manual)

        pg_sql = (
            f"-- Job: {job_name}\n"
            f"-- Original interval: {calendar}\n"
            f"SELECT cron.schedule(\n"
            f"  '{job_name.lower()}',\n"
            f"  '{cron_expr}',\n"
            f"  $job$ {pg_action} $job$\n"
            f");\n"
        )

        if manual:
            pg_sql = (
                f"-- WARNING  MANUAL REVIEW REQUIRED -- {job_name}\n"
                f"-- Original Oracle DDL:\n"
                + "\n".join(f"-- {l}" for l in ddl.splitlines()) + "\n\n"
                + pg_sql
            )

        return JobConversionResult(
            job_name=job_name, pg_sql=pg_sql,
            cron_expr=cron_expr, warnings=warnings, manual=manual,
        )

    def convert_dbms_job(self, ddl: str) -> JobConversionResult:
        """Convert older DBMS_JOB.SUBMIT call."""
        m = re.search(r"DBMS_JOB\.SUBMIT\s*\(\s*(\w+)\s*,\s*'(.+?)'\s*,", ddl,
                      re.IGNORECASE | re.DOTALL)
        if not m:
            return JobConversionResult(
                job_name="unknown_job",
                pg_sql=f"-- WARNING  Could not parse DBMS_JOB:\n-- {ddl}\n",
                warnings=["Could not parse DBMS_JOB -- apply manually"],
                manual=True,
            )

        var_name = m.group(1)
        action   = m.group(2).strip()
        pg_action = self._convert_action(action)

        pg_sql = (
            f"-- Converted from DBMS_JOB ({var_name})\n"
            f"-- WARNING  Schedule (interval) must be set manually -- DBMS_JOB used SYSDATE arithmetic\n"
            f"SELECT cron.schedule(\n"
            f"  'job_{var_name.lower()}',\n"
            f"  '0 * * * *',   -- TODO: set correct cron expression\n"
            f"  $job$ {pg_action} $job$\n"
            f");\n"
        )
        return JobConversionResult(
            job_name=var_name, pg_sql=pg_sql,
            warnings=["DBMS_JOB interval arithmetic requires manual cron expression"],
            manual=True,
        )

    def convert_all_jobs(self, source_ddl: str) -> list[JobConversionResult]:
        """Find and convert all scheduler job definitions in a DDL block."""
        results = []
        for m in re.finditer(
            r'DBMS_SCHEDULER\.CREATE_JOB\s*\(.*?\)\s*;',
            source_ddl, re.IGNORECASE | re.DOTALL
        ):
            results.append(self.convert_scheduler_job(m.group(0)))

        for m in re.finditer(
            r'DBMS_JOB\.SUBMIT\s*\(.*?\)\s*;',
            source_ddl, re.IGNORECASE | re.DOTALL
        ):
            results.append(self.convert_dbms_job(m.group(0)))

        return results

    # -- helpers --------------------------------------------------------------

    def _calendar_to_cron(self, calendar: str) -> str:
        for pat, fn in self._CALENDAR_MAP.items():
            m = re.search(pat, calendar, re.IGNORECASE)
            if m:
                try:
                    return fn(m)
                except Exception:
                    pass
        return ""

    def _convert_action(self, action: str) -> str:
        """Best-effort conversion of PL/SQL action block."""
        action = action.strip().rstrip(';')
        # Wrap bare procedure calls
        if not re.search(r'\bBEGIN\b', action, re.IGNORECASE):
            action = f"CALL {action}();"
        else:
            # Keep as anonymous block using DO $$...$$
            action = f"DO $do$ {action} $do$;"
        return action
