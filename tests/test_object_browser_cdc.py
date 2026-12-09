"""
Per-table CDC selection on the object page.

CDC is a property of each table, not of the run: some tables want continuous
capture and others only a one-time copy. Choosing it beside the table — rather
than retyping table names into a separate panel afterwards — is what makes the
two sets impossible to get out of step.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from PyQt6.QtCore import Qt                      # noqa: E402
from PyQt6.QtWidgets import QApplication          # noqa: E402

from ui.object_browser import ObjectBrowserPanel  # noqa: E402


@pytest.fixture(scope="module")
def _app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def panel(_app):
    p = ObjectBrowserPanel()
    p._on_objects_ready({
        "tables": ["ORDERS", "PAYMENTS", "AUDIT_LOG"],
        "views": ["V_SALES"],
        "sequences": ["ORDERS_SEQ"],
    })
    return p


def _table(panel, name):
    root = panel._cat_root("tables")
    for i in range(root.childCount()):
        child = root.child(i)
        if child.data(0, Qt.ItemDataRole.UserRole) == name:
            return child
    raise AssertionError(f"{name} not in the tree")


def _select(panel, name, cdc=False):
    item = _table(panel, name)
    item.setCheckState(0, Qt.CheckState.Checked)
    panel._set_cdc_enabled(item, True)
    if cdc:
        item.setCheckState(1, Qt.CheckState.Checked)
    return item


class TestPerTableSelection:
    def test_cdc_and_full_load_are_separate_sets(self, panel):
        _select(panel, "ORDERS", cdc=True)
        _select(panel, "PAYMENTS", cdc=True)
        _select(panel, "AUDIT_LOG", cdc=False)

        assert sorted(panel.get_cdc_tables()) == ["ORDERS", "PAYMENTS"]
        assert panel.get_full_load_tables() == ["AUDIT_LOG"]

    def test_the_two_sets_partition_the_selection(self, panel):
        _select(panel, "ORDERS", cdc=True)
        _select(panel, "AUDIT_LOG")
        plan = panel.get_selection_plan()
        assert sorted(plan["cdc_tables"] + plan["full_load_tables"]) == \
            sorted(plan["tables"])

    def test_unticked_cdc_means_one_time_copy(self, panel):
        _select(panel, "ORDERS")
        assert panel.get_cdc_tables() == []
        assert panel.get_full_load_tables() == ["ORDERS"]


class TestCdcRequiresTheTable:
    def test_cdc_box_is_disabled_until_the_table_is_selected(self, panel):
        item = _table(panel, "ORDERS")
        assert item.checkState(1) == Qt.CheckState.Unchecked

    def test_deselecting_the_table_clears_its_cdc_tick(self, panel):
        item = _select(panel, "ORDERS", cdc=True)
        assert panel.get_cdc_tables() == ["ORDERS"]

        panel._set_cdc_enabled(item, False)       # what deselecting triggers
        assert panel.get_cdc_tables() == [], (
            "a table that is not being migrated cannot be captured"
        )

    def test_cdc_on_an_unselected_table_is_not_reported(self, panel):
        """Guards against a stale tick surviving a deselect."""
        item = _table(panel, "ORDERS")
        item.setCheckState(1, Qt.CheckState.Checked)   # table itself unchecked
        assert panel.get_cdc_tables() == []


class TestViewsAndSequences:
    def test_views_have_no_cdc_column(self, panel):
        """Offering it would promise something CDC cannot deliver."""
        root = panel._cat_root("views")
        view = root.child(0)
        assert view.checkState(1) == Qt.CheckState.Unchecked
        view.setCheckState(0, Qt.CheckState.Checked)
        assert panel.get_cdc_tables() == []

    def test_selecting_views_does_not_affect_the_cdc_set(self, panel):
        _select(panel, "ORDERS", cdc=True)
        root = panel._cat_root("views")
        root.child(0).setCheckState(0, Qt.CheckState.Checked)
        assert panel.get_cdc_tables() == ["ORDERS"]


class TestBulkCdcToggle:
    def test_all_selected_applies_only_to_selected_tables(self, panel):
        _select(panel, "ORDERS")
        _select(panel, "PAYMENTS")
        # AUDIT_LOG deliberately left unselected
        panel._set_cdc_all(True)
        assert sorted(panel.get_cdc_tables()) == ["ORDERS", "PAYMENTS"]

    def test_none_clears_every_tick(self, panel):
        _select(panel, "ORDERS", cdc=True)
        _select(panel, "PAYMENTS", cdc=True)
        panel._set_cdc_all(False)
        assert panel.get_cdc_tables() == []


class TestModeFollowsTheTicks:
    def _mode(self, panel, combo_index):
        captured = {}
        panel.migration_requested.connect(
            lambda objs, mode: captured.update(objs=objs, mode=mode))
        panel._mode_combo.setCurrentIndex(combo_index)
        panel._on_start_clicked()
        return captured.get("mode")

    def test_ticking_cdc_upgrades_an_initial_only_run(self, panel):
        _select(panel, "ORDERS", cdc=True)
        assert self._mode(panel, 0) == "initial+cdc"

    def test_no_ticks_downgrades_a_cdc_run(self, panel):
        """A CDC mode with nothing marked would stream an empty table set."""
        _select(panel, "ORDERS")
        assert self._mode(panel, 1) == "initial"

    def test_plan_is_published_alongside_the_signal(self, panel):
        _select(panel, "ORDERS", cdc=True)
        _select(panel, "AUDIT_LOG")
        panel._on_start_clicked()
        plan = panel.last_selection_plan
        assert plan["cdc_tables"] == ["ORDERS"]
        assert plan["full_load_tables"] == ["AUDIT_LOG"]


class TestSelectionSummary:
    def test_summary_names_the_split(self, panel):
        _select(panel, "ORDERS", cdc=True)
        _select(panel, "AUDIT_LOG")
        panel._update_sel_count()
        text = panel._sel_count.text()
        assert "1 with CDC" in text and "1 full load only" in text

    def test_summary_says_full_load_only_when_nothing_streams(self, panel):
        _select(panel, "ORDERS")
        panel._update_sel_count()
        assert "full load only" in panel._sel_count.text()


class TestPartialSelectionIsRespected:
    """Ticking one table used to select every table in the category.

    ItemIsAutoTristate marks the header PartiallyChecked whenever a subset is
    ticked; the handler read that as a header click, resolved it to Checked,
    and pushed the selection back down to all children. A migration then ran
    against objects nobody had chosen.
    """

    def test_ticking_one_table_selects_only_that_table(self, panel):
        _table(panel, "ORDERS").setCheckState(0, Qt.CheckState.Checked)
        assert panel.get_selected_tables() == ["ORDERS"]

    def test_ticking_a_second_adds_to_the_selection(self, panel):
        _table(panel, "ORDERS").setCheckState(0, Qt.CheckState.Checked)
        _table(panel, "AUDIT_LOG").setCheckState(0, Qt.CheckState.Checked)
        assert sorted(panel.get_selected_tables()) == ["AUDIT_LOG", "ORDERS"]

    def test_header_click_still_selects_every_table(self, panel):
        panel._cat_root("tables").setCheckState(0, Qt.CheckState.Checked)
        assert sorted(panel.get_selected_tables()) == [
            "AUDIT_LOG", "ORDERS", "PAYMENTS"]

    def test_header_unclick_still_clears_every_table(self, panel):
        root = panel._cat_root("tables")
        root.setCheckState(0, Qt.CheckState.Checked)
        root.setCheckState(0, Qt.CheckState.Unchecked)
        assert panel.get_selected_tables() == []

    def test_untick_one_of_many_leaves_the_rest(self, panel):
        panel._cat_root("tables").setCheckState(0, Qt.CheckState.Checked)
        _table(panel, "PAYMENTS").setCheckState(0, Qt.CheckState.Unchecked)
        assert sorted(panel.get_selected_tables()) == ["AUDIT_LOG", "ORDERS"]
