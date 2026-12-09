"""What a run migrates: metadata + data, metadata only, or PL/SQL code only."""

from __future__ import annotations

from dataclasses import dataclass

import pytest


@dataclass
class _Cfg:
    source_table: str = ""
    target_table: str = ""
    skip_post_data: bool = False
    drop_target_if_exists: bool = False
    schema_only: bool = False
    source_db_type: str = "oracle"
    target_db_type: str = "postgres"


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_engine_config_has_schema_only():
    from core.engine import MigrationConfig
    assert MigrationConfig.__dataclass_fields__["schema_only"].default is False


def test_unknown_scope_falls_back_to_data(qapp):
    from ui.main_window import MigrationWorker
    assert MigrationWorker(_Cfg(), [], [], scope="everything")._scope == "data"


def test_code_only_runs_phase_four_alone(qapp, monkeypatch):
    from ui.main_window import MigrationWorker
    w = MigrationWorker(_Cfg(), [], [], scope="code")
    calls, finished, logs = [], [], []

    def fake_code():
        calls.append("code")
        w._code_totals = {"ok": 3, "pkg_ok": 1, "skipped": 2, "failed": 0}

    monkeypatch.setattr(w, "_migrate_code_objects", fake_code)
    monkeypatch.setattr(w, "_apply_post_data_all",
                        lambda: pytest.fail("no table phase in a code-only run"))
    w.finished.connect(finished.append)
    w.log_line.connect(logs.append)
    w._run_impl()
    assert calls == ["code"]
    assert finished == ["Code migration done: 4 applied, 2 need review"]
    assert any("no tables are migrated" in l for l in logs)


def test_code_only_reports_failures(qapp, monkeypatch):
    from ui.main_window import MigrationWorker
    w = MigrationWorker(_Cfg(), [], [], scope="code")
    monkeypatch.setattr(w, "_migrate_code_objects", lambda: setattr(
        w, "_code_totals", {"ok": 1, "pkg_ok": 0, "skipped": 0, "failed": 2}))
    out = []
    w.finished.connect(out.append)
    w._run_impl()
    assert out[0].startswith("Code migration finished with errors: 1 applied, 2 failed")
