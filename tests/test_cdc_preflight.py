"""
CDC preflight — the checks that stop a migration losing data quietly.

Each condition here fails *silently* once streaming starts: CDC reports
healthy and drops or misapplies changes, and you find out at reconciliation.
So the preflight's own correctness matters more than most — a check that
wrongly passes is worse than no check.

Driven against a fake Oracle cursor; no database required.
"""

from __future__ import annotations

import pytest

from cdc.preflight import CDCPreflight, Level


class _FakeCursor:
    def __init__(self, responses: dict):
        self._responses = responses
        self._rows: list = []

    def execute(self, sql, **binds):
        key = next((k for k in self._responses if k.lower() in sql.lower()), None)
        if key is None:
            raise AssertionError(f"unexpected query: {sql.strip()[:70]}")
        value = self._responses[key]
        if isinstance(value, Exception):
            raise value
        self._rows = value(binds) if callable(value) else list(value)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, responses: dict):
        self._responses = responses

    def cursor(self):
        return _FakeCursor(self._responses)


def _healthy(**overrides):
    base = {
        "LOG_MODE": [("ARCHIVELOG",)],
        "SUPPLEMENTAL_LOG_DATA_MIN": [("YES",)],
        "SESSION_PRIVS": [("CREATE SESSION",), ("SELECT ANY TRANSACTION",),
                          ("LOGMINING",), ("EXECUTE ANY PROCEDURE",)],
        "SESSION_ROLES": [("EXECUTE_CATALOG_ROLE",)],
        "ALL_OBJECTS": [(1,)],
        "ALL_LOG_GROUPS": [("ALL COLUMN LOGGING",)],
        "ALL_CONSTRAINTS": [("P",)],
        "ALL_TAB_COLUMNS": [("ID", "NUMBER"), ("NAME", "VARCHAR2")],
        "V$THREAD": [(1, "OPEN", "PUBLIC", "orcl")],
        "V$TRANSACTION": [(0,)],
        # Per-thread latest archive (topology check) — must precede the
        # broader V$ARCHIVED_LOG key, which the fake matches by substring.
        "GROUP BY THREAD#": [(1, "/u01/arch/1_100.arc")],
        "V$ARCHIVED_LOG": [("2026-10-01",)],
        "CURRENT_SCN": [(123456,)],
    }
    base.update(overrides)
    return _FakeConn(base)


def _check(report, prefix):
    return next(c for c in report.checks if c.name.startswith(prefix))


class TestHealthySource:
    def test_clears_with_no_blockers(self):
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run()
        assert r.ok is True
        assert r.blockers == []

    def test_captures_the_start_scn(self):
        """CDC must begin exactly where the snapshot ended."""
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run()
        assert r.start_scn == 123456

    def test_ddl_is_always_flagged(self):
        """A process control, not a setting — it can never be verified."""
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run()
        assert _check(r, "DDL during CDC").level is Level.WARN


class TestBlockers:
    def test_noarchivelog_blocks(self):
        r = CDCPreflight(_healthy(LOG_MODE=[("NOARCHIVELOG",)]),
                         ["HR.EMPLOYEES"]).run()
        c = _check(r, "ARCHIVELOG")
        assert c.level is Level.BLOCKER
        assert "ALTER DATABASE ARCHIVELOG" in c.remedy
        assert r.ok is False

    def test_no_minimal_supplemental_logging_blocks(self):
        r = CDCPreflight(_healthy(SUPPLEMENTAL_LOG_DATA_MIN=[("NO",)]),
                         ["HR.EMPLOYEES"]).run()
        assert _check(r, "Minimal supplemental").level is Level.BLOCKER

    def test_table_without_supplemental_logging_blocks(self):
        """The one that matters most: without it, UPDATE/DELETE redo has no
        row key and those changes cannot be applied at all."""
        r = CDCPreflight(_healthy(ALL_LOG_GROUPS=[]), ["HR.EMPLOYEES"]).run()
        c = _check(r, "Supplemental logging: HR.EMPLOYEES")
        assert c.level is Level.BLOCKER
        assert "ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS" in c.remedy

    def test_partial_table_logging_warns_rather_than_blocks(self):
        r = CDCPreflight(_healthy(ALL_LOG_GROUPS=[("PRIMARY KEY LOGGING",)]),
                         ["HR.EMPLOYEES"]).run()
        assert _check(r, "Supplemental logging: HR.EMPLOYEES").level is Level.WARN

    def test_missing_privilege_blocks_and_names_it(self):
        r = CDCPreflight(
            _healthy(SESSION_PRIVS=[("CREATE SESSION",)], SESSION_ROLES=[]),
            ["HR.EMPLOYEES"],
        ).run()
        c = _check(r, "CDC user privileges")
        assert c.level is Level.BLOCKER
        assert "LOGMINING" in c.detail and "SELECT ANY TRANSACTION" in c.detail

    def test_missing_execute_any_procedure_blocks(self):
        """LogMiner cannot be started without it. The GUI panel checked this
        and the shared engine did not, so the two disagreed."""
        r = CDCPreflight(
            _healthy(SESSION_PRIVS=[("CREATE SESSION",), ("LOGMINING",),
                                    ("SELECT ANY TRANSACTION",)]),
            ["HR.EMPLOYEES"],
        ).run()
        c = _check(r, "CDC user privileges")
        assert c.level is Level.BLOCKER
        assert "EXECUTE ANY PROCEDURE" in c.detail

    def test_missing_logminer_package_blocks(self):
        r = CDCPreflight(_healthy(ALL_OBJECTS=[(0,)]), ["HR.EMPLOYEES"]).run()
        c = _check(r, "DBMS_LOGMNR package")
        assert c.level is Level.BLOCKER

    def test_logminer_package_present_passes(self):
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run()
        assert _check(r, "DBMS_LOGMNR package").level is Level.OK

    def test_table_without_any_row_key_blocks(self):
        r = CDCPreflight(_healthy(ALL_CONSTRAINTS=[]), ["HR.EMPLOYEES"]).run()
        c = _check(r, "Row key: HR.EMPLOYEES")
        assert c.level is Level.BLOCKER

    def test_unique_key_only_warns(self):
        r = CDCPreflight(_healthy(ALL_CONSTRAINTS=[("U",)]),
                         ["HR.EMPLOYEES"]).run()
        assert _check(r, "Row key: HR.EMPLOYEES").level is Level.WARN


class TestColumnTypes:
    def test_lob_columns_pass_via_lookup(self):
        """CLOB/BLOB values are re-read from the source (LOB lookup)."""
        r = CDCPreflight(
            _healthy(ALL_TAB_COLUMNS=[("ID", "NUMBER"), ("DOC", "BLOB")]),
            ["HR.EMPLOYEES"],
        ).run()
        c = _check(r, "Column types: HR.EMPLOYEES")
        assert c.level is Level.OK
        assert "DOC" in c.detail and "re-read" in c.detail

    def test_long_and_xmltype_columns_warn(self):
        r = CDCPreflight(
            _healthy(ALL_TAB_COLUMNS=[("ID", "NUMBER"), ("NOTES", "LONG"), ("DOC", "CLOB")]),
            ["HR.EMPLOYEES"],
        ).run()
        c = _check(r, "Column types: HR.EMPLOYEES")
        assert c.level is Level.WARN
        assert "NOTES" in c.detail

    def test_plain_columns_pass(self):
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run()
        assert _check(r, "Column types: HR.EMPLOYEES").level is Level.OK


class TestFailureHandling:
    def test_a_check_that_errors_is_a_blocker_not_a_pass(self):
        """Silently treating an unrunnable check as passed is how preflights
        give false assurance."""
        r = CDCPreflight(
            _healthy(LOG_MODE=RuntimeError("ORA-00942: table or view does not exist")),
            ["HR.EMPLOYEES"],
        ).run()
        assert r.ok is False
        assert any("could not be completed" in c.detail for c in r.blockers)

    def test_restricted_archive_view_warns_only(self):
        """V$ARCHIVED_LOG is often not granted; that alone must not block."""
        r = CDCPreflight(
            _healthy(**{"V$ARCHIVED_LOG": RuntimeError("ORA-00942")}),
            ["HR.EMPLOYEES"],
        ).run()
        assert _check(r, "Archive retention").level is Level.WARN
        assert r.ok is True


class TestRacAndAsm:
    """On RAC, LogMiner needs every instance's redo thread. These checks say
    whether that redo is reachable from the instance CDC connects to."""

    _TWO_NODES = [(1, "OPEN", "PUBLIC", "orcl1"), (2, "OPEN", "PUBLIC", "orcl2")]

    def test_single_instance_is_reported_as_such(self):
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run()
        assert "single instance" in _check(r, "Redo threads").detail

    def test_rac_threads_are_listed(self):
        r = CDCPreflight(_healthy(**{
            "V$THREAD": self._TWO_NODES,
            "GROUP BY THREAD#": [(1, "+FRA/a/t1_9"), (2, "+FRA/a/t2_7")],
        }), ["HR.EMPLOYEES"]).run()
        c = _check(r, "Redo threads")
        assert "RAC: 2 redo threads" in c.detail and "orcl2" in c.detail
        assert _check(r, "Archive location").level is Level.OK
        assert "ASM" in _check(r, "Archive location").detail
        assert r.ok is True

    def test_rac_archives_on_local_filesystem_warn(self):
        r = CDCPreflight(_healthy(**{
            "V$THREAD": self._TWO_NODES,
            "GROUP BY THREAD#": [(1, "/node1/arch/t1_9"), (2, "/node2/arch/t2_7")],
        }), ["HR.EMPLOYEES"]).run()
        c = _check(r, "Archive location")
        assert c.level is Level.WARN and "shared" in c.remedy

    def test_rac_thread_without_archives_warns(self):
        r = CDCPreflight(_healthy(**{
            "V$THREAD": self._TWO_NODES,
            "GROUP BY THREAD#": [(1, "+FRA/a/t1_9")],
        }), ["HR.EMPLOYEES"]).run()
        c = _check(r, "Archives per thread")
        assert c.level is Level.WARN and "[2]" in c.detail

    def test_disabled_thread_is_ignored(self):
        r = CDCPreflight(_healthy(**{
            "V$THREAD": [(1, "OPEN", "PUBLIC", "orcl"), (2, "CLOSED", "DISABLED", None)],
        }), ["HR.EMPLOYEES"]).run()
        assert "single instance" in _check(r, "Redo threads").detail

    def test_restricted_thread_view_warns_only(self):
        r = CDCPreflight(_healthy(**{"V$THREAD": RuntimeError("ORA-00942")}),
                         ["HR.EMPLOYEES"]).run()
        assert _check(r, "Redo threads").level is Level.WARN
        assert r.ok is True


class TestReportRendering:
    def test_blocked_report_says_do_not_start(self):
        r = CDCPreflight(_healthy(LOG_MODE=[("NOARCHIVELOG",)]),
                         ["HR.EMPLOYEES"]).run()
        assert "do not start CDC" in r.render()

    def test_clear_report_says_clear(self):
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run()
        assert "clear to start" in r.render()

    def test_dict_form_carries_counts_and_scn(self):
        d = CDCPreflight(_healthy(), ["HR.EMPLOYEES"]).run().to_dict()
        assert d["ok"] is True and d["start_scn"] == 123456
        assert d["blockers"] == 0

    def test_every_table_is_checked(self):
        r = CDCPreflight(_healthy(), ["HR.EMPLOYEES", "HR.DEPARTMENTS"]).run()
        names = " ".join(c.name for c in r.checks)
        assert "HR.EMPLOYEES" in names and "HR.DEPARTMENTS" in names
