"""LOB detection for the engine's batch-size guard (core.engine)."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core.engine import _columns_have_lob
from connectors.base import ColumnMeta


def _col(dt):
    return ColumnMeta(name="c", data_type=dt)


def test_detects_lob_types():
    for dt in ("CLOB", "NCLOB", "BLOB", "LONG", "LONG RAW", "XMLTYPE", "BFILE"):
        assert _columns_have_lob([_col(dt)]) is True, dt


def test_no_lob_for_scalar_columns():
    assert _columns_have_lob([_col("NUMBER"), _col("VARCHAR2(100)"), _col("DATE")]) is False


def test_detects_lob_among_scalars():
    assert _columns_have_lob([_col("NUMBER"), _col("CLOB"), _col("DATE")]) is True


def test_empty_columns():
    assert _columns_have_lob([]) is False
