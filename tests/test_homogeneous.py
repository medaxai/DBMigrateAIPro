"""Same-engine migrations: Oracle → Oracle and PostgreSQL → PostgreSQL are
copied natively (core.oracle_native_copy, core.pg_fast_copy) instead of
through the converting path."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from core.oracle_native_copy import OraCopyResult, remap_schema, split_trigger_ddl


# ── Oracle helpers ──────────────────────────────────────────────────────────

class TestRemapSchema:
    def test_quoted_and_bare_qualifiers(self):
        sql = 'SELECT * FROM "ERAS"."T" JOIN eras.u ON 1 = 1'
        assert remap_schema(sql, "ERAS", "COPY1") == \
            'SELECT * FROM "COPY1"."T" JOIN "COPY1".u ON 1 = 1'

    def test_lookalikes_untouched(self):
        sql = "SELECT xeras.a, eras_hist.b, eras FROM eras2.t"
        assert remap_schema(sql, "ERAS", "COPY1") == sql

    def test_same_schema_is_a_no_op(self):
        assert remap_schema("ERAS.T", "eras", "ERAS") == "ERAS.T"


class TestSplitTrigger:
    def test_enable_statement_is_separate(self):
        ddl = ('CREATE OR REPLACE EDITIONABLE TRIGGER "TRG" BEFORE INSERT ON T\n'
               'FOR EACH ROW\nBEGIN\n  NULL;\nEND;\nALTER TRIGGER "TRG" ENABLE')
        parts = split_trigger_ddl(ddl)
        assert len(parts) == 2
        assert parts[0].endswith("END;") and parts[1] == 'ALTER TRIGGER "TRG" ENABLE'

    def test_disabled_trigger_keeps_its_state(self):
        parts = split_trigger_ddl('CREATE TRIGGER "X" AFTER DELETE ON T BEGIN NULL; END;\n'
                                  'ALTER TRIGGER "X" DISABLE')
        assert parts[-1] == 'ALTER TRIGGER "X" DISABLE'

    def test_alter_trigger_inside_the_body_is_not_a_split_point(self):
        ddl = ("CREATE TRIGGER \"X\" AFTER DELETE ON T BEGIN\n"
               "  EXECUTE IMMEDIATE 'ALTER TRIGGER \"Y\" ENABLE';\nEND;")
        assert split_trigger_ddl(ddl) == [ddl]


# ── worker routing ──────────────────────────────────────────────────────────

@dataclass
class _Cfg:
    source_db_type: str = "oracle"
    target_db_type: str = "oracle"
    source_schema: str = "ERAS"
    target_schema: str = "COPY1"
    source_config: dict = field(default_factory=dict)
    target_config: dict = field(default_factory=dict)
    source_table: str = ""
    target_table: str = ""
    skip_post_data: bool = False
    drop_target_if_exists: bool = False
    schema_only: bool = False


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("src,tgt,family", [
    ("oracle", "oracle", "oracle"),
    ("postgres", "postgres", "postgres"),
    ("postgres", "aws_aurora_pg", "postgres"),
])
def test_same_engine_runs_natively(qapp, monkeypatch, src, tgt, family):
    from ui.main_window import MigrationWorker
    w = MigrationWorker(_Cfg(src, tgt), ["T1"], ["T1"])
    seen = []
    monkeypatch.setattr(w, "_run_homogeneous", seen.append)
    monkeypatch.setattr(w, "_apply_post_data_all",
                        lambda: pytest.fail("the converting path must not run"))
    w._run_impl()
    assert seen == [family]


@pytest.mark.parametrize("src,tgt", [("oracle", "postgres"), ("postgres", "oracle"),
                                     ("mysql", "mysql"), ("oracle", "mongodb")])
def test_other_pairs_keep_the_converting_path(qapp, src, tgt):
    from ui.main_window import MigrationWorker
    assert MigrationWorker(_Cfg(src, tgt), [], [])._homogeneous_family() == ""


def test_native_summary_reports_everything(qapp, monkeypatch):
    from ui.main_window import MigrationWorker
    w = MigrationWorker(_Cfg(), ["T1", "T2"], ["T1", "T2"], scope="schema")
    res = OraCopyResult(tables_ok=2, total_rows=0, not_copied=["3 object grants"],
                        invalid_after=["VIEW V_BAD"], errors=["view V_BAD: ORA-00942"],
                        ddl_failed=1)
    calls = []

    def fake(tables, with_data):
        calls.append((tables, with_data))
        return res
    monkeypatch.setattr(w, "_run_oracle_native", fake)
    logs, done = [], []
    w.log_line.connect(logs.append)
    w.finished.connect(done.append)
    w._run_impl()
    assert calls == [(["T1", "T2"], False)]          # structure-only scope
    text = "\n".join(logs)
    assert "same engine, copied natively" in text and "structure only" in text
    assert "[SKIP]  not copied: 3 object grants" in text
    assert "invalid on the target after recompile: VIEW V_BAD" in text
    assert "[FAILED]  view V_BAD: ORA-00942" in text
    assert done[0].startswith("Finished with errors: 2 table(s) copied, 1 problem(s)")


def test_call_timeout_lifted_for_the_copy_and_restored(monkeypatch):
    from core.oracle_native_copy import OracleNativeCopy

    class Conn:
        call_timeout = 300_000

    src, tgt = Conn(), Conn()
    eng = OracleNativeCopy(src, tgt, "A", "B")
    seen = []
    monkeypatch.setattr(eng, "_run", lambda: seen.append((src.call_timeout, tgt.call_timeout))
                        or eng.result)
    eng.run()
    assert seen == [(0, 0)]
    assert src.call_timeout == tgt.call_timeout == 300_000


class _QConn:
    """Fake oracledb connection answering by SQL keyword."""

    def __init__(self, answers):
        self.answers, self.executed = answers, []

    def cursor(self):
        conn = self

        class C:
            def execute(self, sql, binds=None):
                conn.executed.append(" ".join(sql.split()))
                self._rows = next((v for k, v in conn.answers.items() if k in sql), [])

            def fetchall(self):
                return self._rows
        return C()


def test_nologging_switch_is_restored_exactly():
    from core.oracle_native_copy import OracleNativeCopy
    tgt = _QConn({"FROM all_tables": [("YES",)],
                  "FROM all_lobs": [("BIO", "YES", "YES"), ("DOC", "NO", "NO")]})
    restore = OracleNativeCopy(None, tgt, "A", "B")._nologging_on("T")
    assert [x for x in tgt.executed if x.startswith("ALTER")] == ['ALTER TABLE "T" NOLOGGING',
                                 'ALTER TABLE "T" MODIFY LOB ("BIO") (NOCACHE NOLOGGING)']
    assert restore == ['ALTER TABLE "T" LOGGING',
                       'ALTER TABLE "T" MODIFY LOB ("BIO") (CACHE LOGGING)']   # DOC already NOLOGGING


def test_preflight_warns_before_the_archiver_fills_up():
    from core.oracle_native_copy import OracleNativeCopy
    src = _QConn({"dba_segments": [(40 * 1024 ** 3,)]})
    tgt = _QConn({"v$database": [("ARCHIVELOG", "NO")],
                  "v$recovery_file_dest": [(50 * 1024 ** 3, 30 * 1024 ** 3, 0)]})
    eng = OracleNativeCopy(src, tgt, "A", "B", log=lambda m: None)
    eng.preflight()
    w = " | ".join(eng.result.warnings)
    assert "ARCHIVELOG" in w and "~40.0 GB" in w and "20.0 GB free" in w


def test_preflight_quiet_without_archivelog():
    from core.oracle_native_copy import OracleNativeCopy
    eng = OracleNativeCopy(_QConn({}), _QConn({"v$database": [("NOARCHIVELOG", "NO")]}), "A", "B",
                           log=lambda m: None)
    eng.preflight()
    assert eng.result.warnings == []


# ── Grants that Oracle creates by itself ──────────────────────────────────────

class TestInternalGrantFilter:
    """
    Every schema copy reported "1 object grants not copied", even schemas with
    no grants. The culprit was the INHERIT PRIVILEGES grant Oracle adds to every
    user from 12c, which the target user gets on creation anyway. Confirmed live
    on SUPERMARKET, SCOTT and ERAS: all three reported 1, all three now report 0.
    """

    def test_the_implicit_inherit_privileges_grant_is_ignored(self):
        from core.oracle_native_copy import is_oracle_internal_grant
        assert is_oracle_internal_grant(
            "PUBLIC", "INHERIT PRIVILEGES", "SUPERMARKET", "SUPERMARKET")

    def test_case_differences_do_not_hide_it(self):
        from core.oracle_native_copy import is_oracle_internal_grant
        assert is_oracle_internal_grant(
            "public", "inherit privileges", "supermarket", "SUPERMARKET")

    def test_a_real_grant_is_still_reported(self):
        from core.oracle_native_copy import is_oracle_internal_grant
        assert not is_oracle_internal_grant(
            "REPORTING", "SELECT", "ORDERS", "SUPERMARKET")

    def test_inherit_privileges_on_another_user_is_still_reported(self):
        """Only the schema's grant on *itself* is Oracle's own doing."""
        from core.oracle_native_copy import is_oracle_internal_grant
        assert not is_oracle_internal_grant(
            "PUBLIC", "INHERIT PRIVILEGES", "OTHER_USER", "SUPERMARKET")

    def test_inherit_privileges_to_a_named_user_is_still_reported(self):
        from core.oracle_native_copy import is_oracle_internal_grant
        assert not is_oracle_internal_grant(
            "ANALYST", "INHERIT PRIVILEGES", "SUPERMARKET", "SUPERMARKET")

    def test_missing_values_do_not_raise(self):
        from core.oracle_native_copy import is_oracle_internal_grant
        assert not is_oracle_internal_grant(None, None, None, "SUPERMARKET")
