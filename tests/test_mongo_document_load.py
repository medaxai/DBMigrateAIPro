"""
Document-target load path (Oracle/PG → MongoDB): typed Arrow batch ->
BSON-ready documents -> insert into Mongo, preserving types.
"""
import sys, os, datetime, decimal
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pyarrow as pa
import pytest

from core.loader import arrow_batch_to_documents
from connectors import is_document_target
from connectors.mongodb import MongoDBConnector
from connectors.base import ConnectionConfig

mongomock = pytest.importorskip("mongomock")


def _batch():
    return pa.RecordBatch.from_pydict({
        "ID":   pa.array([1, 2], pa.int64()),
        "NAME": pa.array(["José", "b"], pa.string()),
        "TS":   pa.array([datetime.datetime(2026, 6, 26, 12, 0), None], pa.timestamp("us")),
        "AMT":  pa.array([decimal.Decimal("1.50"), decimal.Decimal("2.25")], pa.decimal128(10, 2)),
        "FLAG": pa.array([True, False], pa.bool_()),
        "DATA": pa.array([b"\x00\x01", None], pa.binary()),
    })


def test_is_document_target():
    assert is_document_target("mongodb") is True
    assert is_document_target("mongo") is True
    assert is_document_target("postgres") is False
    assert is_document_target("oracle") is False


def test_arrow_to_documents_is_typed_and_lowercased():
    docs = arrow_batch_to_documents(_batch())
    assert len(docs) == 2
    d0 = docs[0]
    assert set(d0.keys()) == {"id", "name", "ts", "amt", "flag", "data"}   # lower-cased
    assert d0["id"] == 1 and isinstance(d0["id"], int)                     # number, not str
    assert d0["name"] == "José"                                            # unicode preserved
    assert isinstance(d0["ts"], datetime.datetime)                        # ISODate
    assert d0["flag"] is True
    assert d0["data"] == b"\x00\x01"                                       # binary
    from bson import Decimal128
    assert isinstance(d0["amt"], Decimal128)                              # lossless numeric
    assert docs[1]["ts"] is None and docs[1]["data"] is None              # nulls


def test_bulk_load_documents_round_trip_in_mongo():
    conn = MongoDBConnector(ConnectionConfig(host="x", port=27017, database="t", username="", password=""))
    conn._db = mongomock.MongoClient()["t"]
    docs = arrow_batch_to_documents(_batch())
    assert conn.bulk_load_documents("widget", docs) == 2
    got = sorted(conn._db["widget"].find(), key=lambda d: d["id"])
    assert got[0]["name"] == "José" and isinstance(got[0]["id"], int)
    assert isinstance(got[0]["ts"], datetime.datetime)
    assert got[0]["data"] == b"\x00\x01"


def test_empty_docs_is_noop():
    conn = MongoDBConnector(ConnectionConfig(host="x", port=27017, database="t", username="", password=""))
    conn._db = mongomock.MongoClient()["t"]
    assert conn.bulk_load_documents("widget", []) == 0


def test_parallel_loader_document_path(monkeypatch):
    """Extractor IPC bytes -> ParallelLoader(document_target=True) -> Mongo,
    proving the engine's Arrow->document load route end-to-end (relational
    source shape into a collection), with pymongo swapped for mongomock."""
    import pymongo
    from core.arrow_buffer import ArrowBufferManager
    from core.extractor import ExtractResult
    from core.loader import ParallelLoader

    # One shared in-memory Mongo so the loader's fresh connect() sees our data.
    shared_client = mongomock.MongoClient()
    monkeypatch.setattr(pymongo, "MongoClient", lambda *a, **k: shared_client)

    batch = _batch()
    buf = ArrowBufferManager(schema=pa.schema(batch.schema))
    ipc = buf.batch_to_ipc_bytes(batch)
    extract = ExtractResult(chunk_id=0, ipc_batches=[ipc],
                            rows_extracted=batch.num_rows, elapsed_sec=0.0)

    loader = ParallelLoader(
        connector_cls=MongoDBConnector,
        connector_config=dict(host="localhost", port=27017, database="t", username="", password=""),
        target_schema="t",
        target_table="widget",
        columns=[n.lower() for n in batch.schema.names],
        arrow_schema=pa.schema(batch.schema),
        num_workers=1,
        document_target=True,
    )
    result = loader.load_single(extract)
    assert result.error == "" and result.rows_loaded == 2

    got = sorted(shared_client["t"]["widget"].find(), key=lambda d: d["id"])
    assert [d["name"] for d in got] == ["José", "b"]
    assert isinstance(got[0]["id"], int)
    assert isinstance(got[0]["ts"], datetime.datetime)
    assert got[0]["data"] == b"\x00\x01"
