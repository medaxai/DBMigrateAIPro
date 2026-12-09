"""
Type fidelity for the MongoDB document target.

Regression guard: a Mongo target has no source→target SQL type map, so a
naive TypeMapper(oracle, mongodb) falls back to TEXT for EVERY column and the
Arrow transport batch arrives all-strings — numbers, dates and BLOBs would all
become strings in the documents. The engine fixes this by deriving the Arrow
schema through the source→postgres map for document targets.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pyarrow as pa
import pytest

from connectors.base import FullTableMeta, ColumnMeta, ConnectionConfig
from connectors import OracleConnector, MongoDBConnector
from core.engine import FlashMigrationEngine, MigrationConfig
from core.type_mapper import TypeMapper

mongomock = pytest.importorskip("mongomock")


def _engine():
    cfg = MigrationConfig(
        source_connector_cls=OracleConnector, source_config={},
        source_schema="HR", source_table="EMP",
        target_connector_cls=MongoDBConnector, target_config={},
        target_schema="hr", target_table="emp",
        source_db_type="oracle", target_db_type="mongodb",
    )
    return FlashMigrationEngine(cfg)


def _oracle_meta():
    cols = [
        ColumnMeta(name="ID",       data_type="NUMBER", precision=10, scale=0),
        ColumnMeta(name="SALARY",   data_type="NUMBER", precision=12, scale=2),
        ColumnMeta(name="NAME",     data_type="VARCHAR2", length=100),
        ColumnMeta(name="HIRED",    data_type="DATE"),
        ColumnMeta(name="UPDATED",  data_type="TIMESTAMP"),
        ColumnMeta(name="NOTES",    data_type="CLOB"),
        ColumnMeta(name="PHOTO",    data_type="BLOB"),
    ]
    return FullTableMeta(schema="HR", name="EMP", row_count=0, size_bytes=0, columns=cols)


def test_document_target_schema_is_typed_not_all_strings():
    """The fix: oracle→postgres-derived Arrow schema carries real types."""
    eng = _engine()
    schema, names = eng._build_arrow_schema(_oracle_meta(), TypeMapper("oracle", "postgres"))
    by = {f.name: f.type for f in schema}

    assert pa.types.is_integer(by["ID"])                      # NUMBER(10,0) → int
    assert pa.types.is_floating(by["SALARY"]) or pa.types.is_decimal(by["SALARY"])
    assert pa.types.is_string(by["NAME"]) or pa.types.is_large_string(by["NAME"])
    # Oracle DATE carries time-of-day → PG TIMESTAMP → ISODate in Mongo (not a string).
    assert pa.types.is_timestamp(by["HIRED"]) or pa.types.is_date(by["HIRED"])
    assert pa.types.is_timestamp(by["UPDATED"])               # TIMESTAMP → timestamp
    assert pa.types.is_string(by["NOTES"]) or pa.types.is_large_string(by["NOTES"])  # CLOB → text
    assert pa.types.is_binary(by["PHOTO"]) or pa.types.is_large_binary(by["PHOTO"])  # BLOB → Binary
    assert names == ["ID", "SALARY", "NAME", "HIRED", "UPDATED", "NOTES", "PHOTO"]


def test_document_target_keeps_numeric_as_decimal128_not_float():
    """Exact-decimal fidelity: NUMERIC(p,s) → Arrow decimal128 for doc targets
    (so salary/money land as BSON Decimal128, not a lossy double). Verified
    against a real mongod in the dogfood; this pins the schema behaviour."""
    eng = _engine()
    meta = FullTableMeta(
        schema="HR", name="PAY", row_count=0, size_bytes=0,
        columns=[
            ColumnMeta(name="SALARY", data_type="NUMERIC", precision=12, scale=2),
            ColumnMeta(name="UNSCALED", data_type="NUMERIC"),  # no precision
        ],
    )
    schema, _ = eng._build_arrow_schema(
        meta, TypeMapper("postgres", "postgres"), prefer_decimal=True
    )
    by = {f.name: f.type for f in schema}
    assert pa.types.is_decimal(by["SALARY"])
    assert by["SALARY"].precision == 12 and by["SALARY"].scale == 2
    # Unconstrained NUMERIC has no precision → can't form a fixed decimal128;
    # keep the existing float mapping (no regression, still numeric).
    assert pa.types.is_floating(by["UNSCALED"])


def test_make_batch_floats_into_decimal128_field_are_not_stringified():
    """Regression (live Oracle bug): python-oracledb returns NUMBER(p,s) as a
    Python float by default. Feeding floats to a decimal128 Arrow field must
    produce a real decimal128 column (lossless), NOT fall through to the string
    fallback — which previously made money land in MongoDB as "12500.25" strings.
    Exercises _make_batch + arrow_batch_to_documents, the path the schema-only
    test missed."""
    from core.arrow_buffer import ArrowBufferManager
    from core.loader import arrow_batch_to_documents
    from bson import Decimal128
    import decimal as _dec

    schema = pa.schema([
        pa.field("payment_id", pa.int64()),
        pa.field("amount_paid", pa.decimal128(10, 2)),
        pa.field("late_fee", pa.decimal128(8, 2)),
    ])
    # Float inputs, exactly as the Oracle driver hands them over.
    rows = [(1, 12500.25, 10.75), (2, 9999.50, 0.0)]
    batch = ArrowBufferManager(schema=schema)._make_batch(rows)

    assert pa.types.is_decimal(batch.schema.field("amount_paid").type)
    assert pa.types.is_decimal(batch.schema.field("late_fee").type)

    docs = arrow_batch_to_documents(batch)
    assert isinstance(docs[0]["amount_paid"], Decimal128)
    assert docs[0]["amount_paid"].to_decimal() == _dec.Decimal("12500.25")
    assert docs[0]["late_fee"].to_decimal() == _dec.Decimal("10.75")
    # Scale preserved (no float drift, no truncation to 9999.5).
    assert str(docs[1]["amount_paid"].to_decimal()) == "9999.50"


def test_relational_target_unaffected_by_prefer_decimal_default():
    """The default (prefer_decimal=False) leaves NUMERIC as float64 — the
    PG/relational Arrow path must be untouched by the doc-target change."""
    eng = _engine()
    meta = FullTableMeta(
        schema="HR", name="PAY", row_count=0, size_bytes=0,
        columns=[ColumnMeta(name="SALARY", data_type="NUMERIC", precision=12, scale=2)],
    )
    schema, _ = eng._build_arrow_schema(meta, TypeMapper("postgres", "postgres"))
    assert pa.types.is_floating(schema.field("SALARY").type)


def test_naive_mongodb_map_would_be_all_strings():
    """Documents the bug the fix avoids: the empty (oracle,mongodb) map → all TEXT."""
    eng = _engine()
    schema, _ = eng._build_arrow_schema(_oracle_meta(), TypeMapper("oracle", "mongodb"))
    # Every column collapses to a string type — exactly what we must NOT ship.
    assert all(pa.types.is_string(f.type) or pa.types.is_large_string(f.type)
               for f in schema)


def test_clob_and_blob_round_trip_as_text_and_binary():
    """End-to-end: a typed batch with CLOB-sized text + BLOB bytes lands in
    Mongo as a string and Binary, preserving a large LOB payload."""
    from core.loader import arrow_batch_to_documents

    big_text = "x" * 200_000          # a CLOB-scale string
    blob = bytes(range(256)) * 64      # 16 KB of binary
    batch = pa.RecordBatch.from_pydict({
        "ID":    pa.array([1], pa.int64()),
        "NOTES": pa.array([big_text], pa.large_string()),
        "PHOTO": pa.array([blob], pa.large_binary()),
    })
    docs = arrow_batch_to_documents(batch)

    conn = MongoDBConnector(ConnectionConfig(host="x", port=27017, database="t", username="", password=""))
    conn._db = mongomock.MongoClient()["t"]
    assert conn.bulk_load_documents("emp", docs) == 1

    got = conn._db["emp"].find_one()
    assert isinstance(got["notes"], str) and len(got["notes"]) == 200_000
    assert got["photo"] == blob


def test_bulk_load_partial_failure_counts_survivors(monkeypatch):
    """A rejected document (simulating an oversize >16 MB BSON row) must not
    abort the batch — survivors land and the returned count reflects reality."""
    from pymongo.errors import BulkWriteError

    conn = MongoDBConnector(ConnectionConfig(host="x", port=27017, database="t", username="", password=""))
    real = mongomock.MongoClient()["t"]
    conn._db = real

    class _Wrapped:
        def __getitem__(self, name):
            coll = real[name]
            orig = coll.insert_many

            def insert_many(docs, ordered=False):
                # Insert all but the last, then raise as if the last was rejected.
                orig(docs[:-1], ordered=False)
                raise BulkWriteError({"nInserted": len(docs) - 1, "writeErrors": [{"index": len(docs) - 1}]})

            coll.insert_many = insert_many
            return coll

    conn._db = _Wrapped()
    docs = [{"id": i} for i in range(5)]
    inserted = conn.bulk_load_documents("emp", docs)
    assert inserted == 4                          # 4 survived, 1 rejected — no crash
    assert real["emp"].count_documents({}) == 4
