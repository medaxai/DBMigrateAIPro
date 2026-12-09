"""
Document-target embedding: fold child collections into parent documents as
nested arrays, driven by the source's foreign keys (auto-detect 1:N).
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from connectors.base import (
    FullTableMeta, ColumnMeta, ForeignKeyMeta, ConnectionConfig,
)
from connectors.mongodb import MongoDBConnector
from core.mongo_embed import (
    plan_embeddings, apply_embeddings, embed_migrated_collections, Embedding,
)

mongomock = pytest.importorskip("mongomock")


def _meta(name, fks=None, pk=None):
    return FullTableMeta(
        schema="APP", name=name, row_count=0, size_bytes=0,
        columns=[ColumnMeta(name="ID", data_type="NUMBER")],
        primary_key=pk or ["ID"],
        foreign_keys=fks or [],
    )


def _fk(cols, ref_table, ref_cols):
    return ForeignKeyMeta(
        name=f"fk_{ref_table}", columns=cols, ref_schema="APP",
        ref_table=ref_table, ref_columns=ref_cols,
    )


def _mongo():
    conn = MongoDBConnector(
        ConnectionConfig(host="x", port=27017, database="t", username="", password="")
    )
    conn._db = mongomock.MongoClient()["t"]
    return conn


# ── planning ──────────────────────────────────────────────────────────────────

def test_simple_one_to_many_embeds_child_into_parent():
    tables = {
        "CUSTOMERS": _meta("CUSTOMERS"),
        "ORDERS": _meta("ORDERS", fks=[_fk(["CUSTOMER_ID"], "CUSTOMERS", ["ID"])]),
    }
    plan = plan_embeddings(tables)
    assert len(plan.embeddings) == 1
    e = plan.embeddings[0]
    assert (e.child, e.parent, e.array_field) == ("orders", "customers", "orders")
    assert e.child_key == ["customer_id"] and e.parent_key == ["id"]
    # The parent (root, no FK) stays a standalone collection.
    assert "customers" in plan.standalone
    assert "orders" not in plan.standalone


def test_table_referenced_by_others_stays_standalone():
    # ORDERS is referenced by ORDER_ITEMS, so ORDERS is NOT a leaf and must stay
    # a collection even though it has its own FK to CUSTOMERS.
    tables = {
        "CUSTOMERS": _meta("CUSTOMERS"),
        "ORDERS": _meta("ORDERS", fks=[_fk(["CUSTOMER_ID"], "CUSTOMERS", ["ID"])]),
        "ORDER_ITEMS": _meta("ORDER_ITEMS", fks=[_fk(["ORDER_ID"], "ORDERS", ["ID"])]),
    }
    plan = plan_embeddings(tables)
    embedded_children = {e.child for e in plan.embeddings}
    # order_items (leaf) embeds into orders; orders does NOT embed into customers.
    assert embedded_children == {"order_items"}
    assert "orders" in plan.standalone
    reasons = dict(plan.skipped)
    assert "referenced" in reasons["orders"]


def test_junction_table_with_two_parents_stays_standalone():
    # A M:N junction (2 FKs to 2 distinct parents) has no single owner → skipped.
    tables = {
        "STUDENTS": _meta("STUDENTS"),
        "COURSES": _meta("COURSES"),
        "ENROLLMENTS": _meta("ENROLLMENTS", fks=[
            _fk(["STUDENT_ID"], "STUDENTS", ["ID"]),
            _fk(["COURSE_ID"], "COURSES", ["ID"]),
        ]),
    }
    plan = plan_embeddings(tables)
    assert plan.embeddings == []
    assert "enrollments" in plan.standalone
    reasons = dict(plan.skipped)
    assert "junction" in reasons["enrollments"]


def test_self_referential_fk_stays_standalone():
    tables = {
        "EMPLOYEES": _meta("EMPLOYEES", fks=[_fk(["MANAGER_ID"], "EMPLOYEES", ["ID"])]),
    }
    plan = plan_embeddings(tables)
    assert plan.embeddings == []
    assert "employees" in plan.standalone
    reasons = dict(plan.skipped)
    assert "self-referential" in reasons["employees"]


def test_fk_to_table_not_being_migrated_is_ignored():
    # ORDERS references CUSTOMERS, but CUSTOMERS isn't in the migration set;
    # that FK doesn't count, so ORDERS is treated as a root collection.
    tables = {
        "ORDERS": _meta("ORDERS", fks=[_fk(["CUSTOMER_ID"], "CUSTOMERS", ["ID"])]),
    }
    plan = plan_embeddings(tables)
    assert plan.embeddings == []
    assert plan.standalone == ["orders"]


def test_composite_foreign_key_keys_preserved_and_lowercased():
    tables = {
        "TENANTS": _meta("TENANTS", pk=["TENANT_ID", "ID"]),
        "DOCS": _meta("DOCS", fks=[
            _fk(["TENANT_ID", "PARENT_ID"], "TENANTS", ["TENANT_ID", "ID"])
        ]),
    }
    plan = plan_embeddings(tables)
    e = plan.embeddings[0]
    assert e.child_key == ["tenant_id", "parent_id"]
    assert e.parent_key == ["tenant_id", "id"]


# ── apply (mongomock) ─────────────────────────────────────────────────────────

def _seed_customers_orders(conn):
    conn._db["customers"].insert_many([
        {"id": 1, "name": "Ann"}, {"id": 2, "name": "Bob"},
    ])
    conn._db["orders"].insert_many([
        {"order_id": 10, "customer_id": 1, "total": 5},
        {"order_id": 11, "customer_id": 1, "total": 7},
        {"order_id": 12, "customer_id": 2, "total": 9},
    ])


def _cust_orders_plan():
    tables = {
        "CUSTOMERS": _meta("CUSTOMERS"),
        "ORDERS": _meta("ORDERS", fks=[_fk(["CUSTOMER_ID"], "CUSTOMERS", ["ID"])]),
    }
    return plan_embeddings(tables)


def test_apply_nests_children_and_drops_child_collection():
    conn = _mongo()
    _seed_customers_orders(conn)
    report = apply_embeddings(conn, _cust_orders_plan())

    ann = conn._db["customers"].find_one({"id": 1})
    bob = conn._db["customers"].find_one({"id": 2})
    assert len(ann["orders"]) == 2
    assert {o["order_id"] for o in ann["orders"]} == {10, 11}
    assert len(bob["orders"]) == 1 and bob["orders"][0]["order_id"] == 12

    # Every order found a parent → child collection removed.
    assert "orders" not in conn._db.list_collection_names()

    r = report["orders"]
    assert r["embedded"] == 3 and r["orphaned"] == 0 and r["child_dropped"] is True


def test_apply_count_integrity_embedded_equals_source():
    # Count validation must still hold: total embedded == source child rows.
    conn = _mongo()
    _seed_customers_orders(conn)
    src_orders = conn._db["orders"].count_documents({})
    report = apply_embeddings(conn, _cust_orders_plan())
    total_embedded = sum(
        len(c.get("orders", [])) for c in conn._db["customers"].find({})
    )
    assert total_embedded == src_orders == report["orders"]["embedded"]


def test_apply_keeps_child_collection_when_orphans_remain():
    conn = _mongo()
    conn._db["customers"].insert_many([{"id": 1, "name": "Ann"}])
    conn._db["orders"].insert_many([
        {"order_id": 10, "customer_id": 1},
        {"order_id": 99, "customer_id": 7},   # orphan — no customer 7
    ])
    report = apply_embeddings(conn, _cust_orders_plan())

    ann = conn._db["customers"].find_one({"id": 1})
    assert len(ann["orders"]) == 1 and ann["orders"][0]["order_id"] == 10
    # Orphan present → child collection is NOT dropped (no silent data loss)…
    assert "orders" in conn._db.list_collection_names()
    # …and it holds EXACTLY the orphan — the embedded row was removed so it
    # isn't duplicated between the parent array and the standalone collection.
    remaining = list(conn._db["orders"].find())
    assert len(remaining) == 1 and remaining[0]["order_id"] == 99
    r = report["orders"]
    assert r["embedded"] == 1 and r["orphaned"] == 1 and r["child_dropped"] is False


def test_apply_is_best_effort_on_error():
    # A connector whose find_raw explodes must not abort — logged and reported.
    class _Boom:
        def find_raw(self, *a, **k):
            raise RuntimeError("boom")

    plan = _cust_orders_plan()
    report = apply_embeddings(_Boom(), plan)
    assert report["orders"]["embedded"] == 0 and "error" in report["orders"]


# ── end-to-end orchestration ──────────────────────────────────────────────────

class _FakeSource:
    """Stands in for a relational source connector — serves FullTableMeta."""
    def __init__(self, metas):
        self._metas = metas

    def get_full_table_meta(self, schema, table):
        return self._metas[table]


def test_embed_migrated_collections_end_to_end():
    conn = _mongo()
    _seed_customers_orders(conn)
    source = _FakeSource({
        "CUSTOMERS": _meta("CUSTOMERS"),
        "ORDERS": _meta("ORDERS", fks=[_fk(["CUSTOMER_ID"], "CUSTOMERS", ["ID"])]),
    })
    result = embed_migrated_collections(
        source, conn, tables=["CUSTOMERS", "ORDERS"], schema="APP",
    )
    assert len(result["plan"].embeddings) == 1
    assert result["report"]["orders"]["embedded"] == 3
    ann = conn._db["customers"].find_one({"id": 1})
    assert len(ann["orders"]) == 2
    assert "orders" not in conn._db.list_collection_names()


def test_embed_migrated_collections_survives_metadata_failure():
    # If the source can't return metadata for one table, planning proceeds with
    # the rest instead of aborting the whole pass.
    conn = _mongo()
    _seed_customers_orders(conn)

    class _PartialSource(_FakeSource):
        def get_full_table_meta(self, schema, table):
            if table == "ORDERS":
                raise RuntimeError("catalog read timeout")
            return super().get_full_table_meta(schema, table)

    source = _PartialSource({
        "CUSTOMERS": _meta("CUSTOMERS"),
        "ORDERS": _meta("ORDERS", fks=[_fk(["CUSTOMER_ID"], "CUSTOMERS", ["ID"])]),
    })
    result = embed_migrated_collections(
        source, conn, tables=["CUSTOMERS", "ORDERS"], schema="APP",
    )
    # ORDERS meta missing → no embedding planned, both collections stay intact.
    assert result["plan"].embeddings == []
    assert "orders" in conn._db.list_collection_names()
