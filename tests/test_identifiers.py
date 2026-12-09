"""Generated names longer than PostgreSQL's 63-byte limit stay distinct."""

from __future__ import annotations

from types import SimpleNamespace as NS

from connectors.base import IndexMeta
from schema.identifiers import pg_ident, too_long_for_pg
from schema.metadata_migrator import MetadataMigrator


def test_short_names_are_unchanged():
    assert pg_ident("idx_orders_status") == "idx_orders_status"
    assert pg_ident("x" * 63) == "x" * 63


def test_long_names_fit_and_stay_distinct():
    a = "idx_" + "customer_order_history_" * 3 + "by_region"
    b = "idx_" + "customer_order_history_" * 3 + "by_status"
    assert a[:63] == b[:63]                       # the old [:63] made these collide
    ia, ib = pg_ident(a), pg_ident(b)
    assert ia != ib
    assert len(ia.encode()) <= 63 and len(ib.encode()) <= 63
    assert ia == pg_ident(a)                      # deterministic across runs
    assert ia.startswith("idx_customer_order_history_")


def test_limit_is_bytes_and_characters_are_never_split():
    name = "idx_" + "é" * 40                      # 84 bytes, 44 characters
    out = pg_ident(name)
    assert len(out.encode("utf-8")) <= 63
    out.encode("utf-8").decode("utf-8")           # valid UTF-8
    assert too_long_for_pg(name) and not too_long_for_pg(out)


def test_migrator_gives_two_long_indexes_two_names():
    meta = NS(table_comment="", column_comments={}, primary_key=None,
              unique_constraints=[], check_constraints=[], foreign_keys=[],
              triggers=[], sequences=[], columns=[], column_defaults={},
              indexes=[IndexMeta(name="IX_CUSTOMER_ORDER_HISTORY_BY_REGION_AND_DATE_01", columns=["A"]),
                       IndexMeta(name="IX_CUSTOMER_ORDER_HISTORY_BY_REGION_AND_DATE_02", columns=["B"])])
    mm = MetadataMigrator(None, None, "oracle", "postgres")
    out = mm.collect_all_sql(meta, "s", "customer_order_history_archive")
    names = [s.split('"')[1] for s in out["indexes"]]
    assert len(set(names)) == 2, names
    assert all(len(n.encode()) <= 63 for n in names)
