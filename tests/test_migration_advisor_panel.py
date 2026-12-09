"""
Smoke tests for ui/migration_advisor_panel.py.

These tests run headless (offscreen Qt platform) and never open a window.
They check that:
  • the panel can be instantiated
  • analyze_files() takes a list of fixture paths and produces a non-empty
    MigrationReport that matches the engine-side advisor's output
  • the rendering hooks (lists, summary band) are populated as expected
  • the export-to-JSON pathway round-trips
"""
import json
import os
from pathlib import Path

import pytest

# Ensure Qt runs headless before importing any PyQt module.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PyQt6")

from PyQt6.QtWidgets import QApplication                        # noqa: E402
from ui.migration_advisor_panel import (                        # noqa: E402
    MigrationAdvisorPanel, _triage_files,
)
from schema.migration_advisor import MigrationAdvisor           # noqa: E402


FIX = Path(__file__).parent / "fixtures" / "oracle"


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    yield a


# ── Triage helper ────────────────────────────────────────────────────────────

class TestTriage:
    def test_index_file_routes_to_indexes(self):
        out = _triage_files([str(FIX / "indexes" / "bitmap_index.sql")])
        assert len(out["indexes"]) == 1
        assert out["partitions"] == [] and out["plsql"] == []

    def test_partition_file_routes_to_partitions(self):
        out = _triage_files([str(FIX / "partitions" / "range_monthly.sql")])
        assert len(out["partitions"]) == 1
        assert out["indexes"] == [] and out["plsql"] == []

    def test_plsql_file_routes_to_plsql(self):
        out = _triage_files([str(FIX / "plsql" / "autonomous_transaction.sql")])
        assert len(out["plsql"]) == 1
        assert out["partitions"] == [] and out["indexes"] == []

    def test_iot_routes_to_indexes(self):
        out = _triage_files([str(FIX / "indexes" / "iot.sql")])
        assert len(out["indexes"]) == 1


# ── Panel ────────────────────────────────────────────────────────────────────

class TestPanel:
    def test_panel_constructs(self, app):
        panel = MigrationAdvisorPanel()
        assert panel.current_report is None
        # Summary cards should be initialised with placeholders
        assert panel._lbl_total["value"].text() == "—"

    def test_analyze_files_populates_report_and_lists(self, app):
        panel = MigrationAdvisorPanel()
        rep = panel.analyze_files([
            str(FIX / "indexes"    / "bitmap_index.sql"),
            str(FIX / "partitions" / "range_monthly.sql"),
            str(FIX / "plsql"      / "autonomous_transaction.sql"),
        ])
        # Same answer as the engine — UI should be a thin shell
        engine_rep = MigrationAdvisor().report(
            indexes=[(FIX / "indexes" / "bitmap_index.sql").read_text()],
            partitions=[(FIX / "partitions" / "range_monthly.sql").read_text()],
            plsql=[(FIX / "plsql" / "autonomous_transaction.sql").read_text()],
        )
        assert rep.total            == engine_rep.total
        assert len(rep.auto_converted) == len(engine_rep.auto_converted)
        assert len(rep.gaps)        == len(engine_rep.gaps)

        # Summary band reflects the report
        assert panel._lbl_total["value"].text() == str(rep.total)
        assert panel._lbl_pct  ["value"].text() == f"{rep.auto_pct}%"
        # Lists are populated
        assert panel._auto_list.count() == len(rep.auto_converted)
        assert panel._gap_list .count() == len(rep.gaps)
        # current_report exposed for callers
        assert panel.current_report is rep

    def test_selecting_a_gap_renders_reason_and_suggestion(self, app):
        panel = MigrationAdvisorPanel()
        panel.analyze_files([str(FIX / "indexes" / "bitmap_index.sql")])
        # Select the first (and only) gap
        panel._gap_list.setCurrentRow(0)
        body = panel._gap_detail.toPlainText()
        assert "Reason" in body
        assert "Suggestion" in body
        assert "BRIN" in body                             # bitmap → BRIN suggestion

    def test_selecting_an_auto_item_renders_pg_sql(self, app):
        panel = MigrationAdvisorPanel()
        panel.analyze_files([str(FIX / "partitions" / "range_monthly.sql")])
        panel._auto_list.setCurrentRow(0)
        body = panel._auto_detail.toPlainText()
        assert "Converted PostgreSQL" in body
        assert "PARTITION BY RANGE" in body

    def test_export_json_round_trips(self, app, tmp_path, monkeypatch):
        panel = MigrationAdvisorPanel()
        panel.analyze_files([str(FIX / "indexes" / "bitmap_index.sql")])

        out = tmp_path / "report.json"
        # Patch the file dialog to return our path without showing a window
        from PyQt6.QtWidgets import QFileDialog
        monkeypatch.setattr(
            QFileDialog, "getSaveFileName",
            lambda *a, **kw: (str(out), "JSON (*.json)"),
        )
        panel._export("json")

        assert out.exists()
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["summary"]["total"] == 1
        assert payload["gaps"][0]["construct"] == "index"
