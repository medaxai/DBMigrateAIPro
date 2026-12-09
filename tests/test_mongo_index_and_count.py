"""
Document-target post-load: MongoDB index derivation from source keys and
loaded-count validation.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from connectors.base import (
    FullTableMeta, ColumnMeta, IndexMeta, UniqueConstraintMeta,
    ConnectionConfig,
)
from connectors.mongodb import MongoDBConnector
from core.mongo_index import (
    plan_document_indexes, apply_document_indexes, validate_document_count,
)

mongomock = pytest.importorskip("mongomock")


def _meta(**kw):
    base = dict(schema="HR", name="EMPLOYEES", row_count=0, size_bytes=0,
                columns=[ColumnMeta(name="ID", data_type="NUMBER")])
    base.update(kw)
    return FullTableMeta(**base)


def _mongo():
    conn = MongoDBConnector(ConnectionConfig(host="x", port=27017, database="t", username="", password=""))
    conn._db = mongomock.MongoClient()["t"]
    return conn


# ── planning ────────────────────────────────────────────────────────────────

def test_pk_becomes_unique_index_lowercased():
    specs = plan_document_indexes(_meta(primary_key=["ID"]))
    assert specs == [{"fields": ["id"], "unique": True, "source": "primary_key"}]


def test_unique_constraint_and_secondary_index():
    specs = plan_document_indexes(_meta(
        unique_constraints=[UniqueConstraintMeta(name="uq_email", columns=["EMAIL"])],
        indexes=[IndexMeta(name="ix_dept", columns=["DEPT_ID"], is_unique=False)],
    ))
    by_fields = {tuple(s["fields"]): s for s in specs}
    assert by_fields[("email",)]["unique"] is True
    assert by_fields[("dept_id",)]["unique"] is False


def test_oracle_hidden_function_based_index_columns_are_skipped():
    # Oracle function-based / virtual indexes are backed by hidden system columns
    # (SYS_NC00037$) that never appear as document fields. They must NOT become
    # dead Mongo indexes — only the real PK survives here.
    specs = plan_document_indexes(_meta(
        primary_key=["ID"],
        indexes=[
            IndexMeta(name="fbi_upper", columns=["SYS_NC00037$"], is_unique=False),
            IndexMeta(name="fbi_comp", columns=["SYS_NC00038$", "SYS_NC00039$"],
                      is_unique=False),
        ],
    ))
    all_fields = {f for s in specs for f in s["fields"]}
    assert not any(f.startswith("sys_nc") for f in all_fields)
    assert specs == [{"fields": ["id"], "unique": True, "source": "primary_key"}]


def test_pk_backing_index_not_duplicated_and_unique_wins():
    # PK on ID plus a non-unique index also on ID → one spec, unique upgraded.
    specs = plan_document_indexes(_meta(
        primary_key=["ID"],
        indexes=[
            IndexMeta(name="pk_idx", columns=["ID"], is_unique=True, is_primary=True),
            IndexMeta(name="dup_id", columns=["ID"], is_unique=False),
        ],
    ))
    id_specs = [s for s in specs if s["fields"] == ["id"]]
    assert len(id_specs) == 1 and id_specs[0]["unique"] is True


def test_composite_key_order_preserved():
    specs = plan_document_indexes(_meta(primary_key=["TENANT_ID", "ID"]))
    assert specs[0]["fields"] == ["tenant_id", "id"]


def test_no_keys_is_empty():
    assert plan_document_indexes(_meta()) == []


# ── apply (mongomock) ─────────────────────────────────────────────────────────

def test_apply_creates_real_indexes():
    conn = _mongo()
    conn._db["employees"].insert_many([{"id": 1, "email": "a"}, {"id": 2, "email": "b"}])
    created = apply_document_indexes(conn, "employees", _meta(
        primary_key=["ID"],
        unique_constraints=[UniqueConstraintMeta(name="uq", columns=["EMAIL"])],
    ))
    assert len(created) == 2
    idx = conn._db["employees"].index_information()
    # _id_ is always present; our two indexes add to it.
    keyed = {tuple(k for k, _ in v["key"]): v for v in idx.values()}
    assert ("id",) in keyed and keyed[("id",)].get("unique")
    assert ("email",) in keyed and keyed[("email",)].get("unique")


def test_apply_skips_failing_index_without_aborting():
    conn = _mongo()
    # Duplicate emails → a unique index on email must fail, but the run continues.
    conn._db["employees"].insert_many([{"id": 1, "email": "dup"}, {"id": 2, "email": "dup"}])
    created = apply_document_indexes(conn, "employees", _meta(
        primary_key=["ID"],
        unique_constraints=[UniqueConstraintMeta(name="uq", columns=["EMAIL"])],
    ))
    # PK index on id succeeds; the unique email index is skipped, not fatal.
    assert {tuple(s["fields"]) for s in created} == {("id",)}


# ── count validation ──────────────────────────────────────────────────────────

def test_validate_count_match():
    conn = _mongo()
    conn._db["w"].insert_many([{"id": i} for i in range(5)])
    rep = validate_document_count(conn, "w", expected=5)
    assert rep == {"expected": 5, "actual": 5, "difference": 0, "match": True}


def test_validate_count_mismatch():
    conn = _mongo()
    conn._db["w"].insert_many([{"id": i} for i in range(3)])
    rep = validate_document_count(conn, "w", expected=5)
    assert rep["actual"] == 3 and rep["difference"] == -2 and rep["match"] is False
