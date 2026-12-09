"""
CDC choices on the Select Objects dialog.

This is the dialog that actually appears during a migration — the one the
operator sees after pressing Migrate — so it is where capture has to be
chosen. Picking tables here and then retyping their names into a separate CDC
panel is how the migrated set and the captured set drift apart.
"""

from __future__ import annotations

import pytest

pytest.importorskip("PyQt6.QtWidgets")

from ui.main_window import MainWindow, _UNSTREAMABLE   # noqa: E402


class _Col:
    def __init__(self, name, data_type="NUMBER", is_primary_key=False):
        self.name = name
        self.data_type = data_type
        self.is_primary_key = is_primary_key


class _Meta:
    def __init__(self, columns, row_count=0):
        self.columns = columns
        self.row_count = row_count


META = {
    "ORDERS": _Meta([_Col("ID", "NUMBER", True), _Col("TOTAL")], 100_000),
    "PRODUCTS": _Meta([_Col("ID", "NUMBER", True), _Col("DESCRIPTION", "CLOB")],
                      800_000),
    "AUDIT_LOG": _Meta([_Col("WHEN", "DATE"), _Col("MSG", "VARCHAR2")], 1_683_000),
}


class TestRowKeyDetection:
    """A table with no primary key cannot be captured at all — UPDATE and
    DELETE have nothing to match on."""

    def test_table_with_a_primary_key_is_capturable(self):
        assert MainWindow._table_lacks_pk("ORDERS", META) is False

    def test_table_without_one_is_not(self):
        assert MainWindow._table_lacks_pk("AUDIT_LOG", META) is True

    def test_unknown_table_is_not_prejudged(self):
        """No metadata is not evidence of a missing key; the preflight
        against the live source decides."""
        assert MainWindow._table_lacks_pk("MYSTERY", META) is False


class TestUnstreamableTypes:
    """Types CDC cannot capture are flagged; CLOB/NCLOB/BLOB are captured via
    the reader's LOB lookup and are not."""

    @pytest.mark.parametrize("dtype", ["LONG", "LONG RAW", "XMLTYPE", "ROWID", "BFILE"])
    def test_uncapturable_types_are_flagged(self, dtype):
        assert dtype in _UNSTREAMABLE

    @pytest.mark.parametrize("dtype", ["NUMBER", "VARCHAR2", "DATE", "TIMESTAMP",
                                       "CLOB", "NCLOB", "BLOB"])
    def test_capturable_types_are_not(self, dtype):
        assert dtype not in _UNSTREAMABLE

    def test_a_clob_column_is_not_flagged(self):
        flagged = [c.name for c in META["PRODUCTS"].columns
                   if c.data_type.upper() in _UNSTREAMABLE]
        assert flagged == []

    def test_a_lob_table_is_still_capturable(self):
        """It has a key; only the LOB column will not keep up."""
        assert MainWindow._table_lacks_pk("PRODUCTS", META) is False
