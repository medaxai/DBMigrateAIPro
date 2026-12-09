"""Oracle 21c/23ai/26ai types and float specials on the Oracle → PostgreSQL load.

* Native JSON (OSON) → jsonb; the driver gives Python objects whose numbers are
  Decimal — they must stay JSON numbers, not become strings.
* VECTOR (AI Vector Search) → DOUBLE PRECISION[]; the driver gives array.array.
* BINARY_FLOAT / BINARY_DOUBLE NaN and ±Infinity are real values in Oracle and
  PostgreSQL; loading them as NULL silently changed the data.
"""
import array
import decimal
import json

from loguru import logger

from core.engine import _copy_type_hint
from core.flash_pipe import _fmt_value
from core.type_mapper import ColumnType, TypeMapper

logger.remove()


def _map(name):
    return TypeMapper("oracle", "postgres").map(ColumnType(name=name, nullable=True)).name


def test_native_json_maps_to_jsonb():
    assert _map("JSON") == "JSONB"
    assert _copy_type_hint("JSON") == "json"


def test_vector_maps_to_double_precision_array():
    assert _map("VECTOR") == "DOUBLE PRECISION[]"
    assert _copy_type_hint("VECTOR") == "array"


def test_json_decimals_stay_numbers():
    out = _fmt_value({"price": decimal.Decimal("19.99"), "qty": decimal.Decimal("3"),
                      "tags": ["a", "b"]}, "json")
    assert json.loads(out) == {"price": 19.99, "qty": 3, "tags": ["a", "b"]}


def test_vector_array_array_becomes_pg_array_literal():
    assert _fmt_value(array.array("f", [0.5, 1.25, -2.0]), "array") == "{0.5,1.25,-2.0}"
    assert _fmt_value(array.array("b", [1, -3]), "array") == "{1,-3}"


def test_sparse_vector_is_densified():
    class Sparse:                      # shape of python-oracledb SparseVector
        num_dimensions = 4
        indices = array.array("I", [1, 3])
        values = array.array("d", [2.5, -1.0])
    assert _fmt_value(Sparse(), "array") == "{0.0,2.5,0.0,-1.0}"


def test_nan_and_infinity_are_kept_not_nulled():
    assert _fmt_value(float("nan")) == "NaN"
    assert _fmt_value(float("inf")) == "Infinity"
    assert _fmt_value(float("-inf")) == "-Infinity"
    assert _fmt_value(None) == "\\N"
