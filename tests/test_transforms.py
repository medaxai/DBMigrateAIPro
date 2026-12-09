"""Tests for the TransformPipeline."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pyarrow as pa
from ui.transforms import TransformPipeline, FilterTransform, RenameTransform, CastTransform


def _make_batch():
    return pa.record_batch({
        "id":     pa.array([1, 2, 3, 4, 5]),
        "name":   pa.array(["Alice", "Bob", None, "Dave", "Eve"]),
        "salary": pa.array([50000, 75000, 60000, 45000, 90000]),
        "active": pa.array([True, True, False, True, False]),
    })


def test_filter_gt():
    batch = _make_batch()
    pipeline = TransformPipeline().filter("salary", "gt", 60000)
    result = pipeline.apply(batch)
    assert result.num_rows == 2  # Bob (75k) and Eve (90k)


def test_filter_not_null():
    batch = _make_batch()
    pipeline = TransformPipeline().filter("name", "not_null")
    result = pipeline.apply(batch)
    assert result.num_rows == 4  # None row removed


def test_rename_columns():
    batch = _make_batch()
    pipeline = TransformPipeline().rename({"id": "employee_id", "name": "full_name"})
    result = pipeline.apply(batch)
    assert "employee_id" in result.schema.names
    assert "full_name" in result.schema.names
    assert "id" not in result.schema.names


def test_cast_int_to_float():
    batch = _make_batch()
    pipeline = TransformPipeline().cast("salary", pa.float64())
    result = pipeline.apply(batch)
    assert result.schema.field("salary").type == pa.float64()


def test_drop_column():
    batch = _make_batch()
    pipeline = TransformPipeline().drop("active")
    result = pipeline.apply(batch)
    assert "active" not in result.schema.names
    assert result.num_columns == 3


def test_add_constant():
    batch = _make_batch()
    pipeline = TransformPipeline().add_constant("source_db", "oracle")
    result = pipeline.apply(batch)
    assert "source_db" in result.schema.names
    assert result.column("source_db")[0].as_py() == "oracle"


def test_pipeline_chain():
    batch = _make_batch()
    pipeline = (TransformPipeline()
        .filter("salary", "gte", 50000)
        .rename({"name": "full_name"})
        .drop("active")
        .add_constant("migrated", "yes"))
    result = pipeline.apply(batch)
    assert "full_name" in result.schema.names
    assert "active" not in result.schema.names
    assert "migrated" in result.schema.names
    assert result.num_rows == 4  # Dave (45k) excluded


def test_empty_pipeline_passthrough():
    batch = _make_batch()
    pipeline = TransformPipeline()
    result = pipeline.apply(batch)
    assert result.num_rows == batch.num_rows
    assert result.num_columns == batch.num_columns


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
