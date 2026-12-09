"""What already exists on the target (core/target_inventory.py) and the
per-table drop-and-re-create wiring."""

from __future__ import annotations

from core.target_inventory import existing_tables, match_existing, target_name


class FakeConn:
    def __init__(self, rows=None, fail=False):
        self.rows, self.fail, self.sql = rows or [], fail, []

    def fetchall(self, sql, params=None):
        self.sql.append((sql, params))
        if self.fail:
            raise RuntimeError("permission denied for pg_class")
        return self.rows


def test_postgres_uses_catalogue_estimates_not_count():
    conn = FakeConn([("orders", 1200), ("audit_log", 0)])
    assert existing_tables(conn, "postgres", "eras") == {"orders": 1200, "audit_log": 0}
    sql, params = conn.sql[0]
    assert "count(" not in sql.lower() and params == ("eras",)


def test_unknown_estimates_stay_unknown():
    assert existing_tables(FakeConn([("T1", None)]), "oracle", "hr") == {"T1": None}


def test_unreadable_catalogue_means_nothing_known():
    assert existing_tables(FakeConn(fail=True), "postgres", "eras") == {}


def test_matching_follows_target_identifier_folding():
    existing = {"orders": 5, "customers": 0}
    assert match_existing(["ORDERS", "CUSTOMERS", "INVOICES"], existing, "postgres") == {
        "ORDERS": 5, "CUSTOMERS": 0}
    assert target_name("ORDERS", "postgres") == "orders"
    assert target_name("ORDERS", "oracle") == "ORDERS"


def test_worker_drops_only_the_confirmed_tables():
    from dataclasses import dataclass, replace

    from ui.main_window import MigrationWorker

    @dataclass
    class Cfg:
        source_table: str = ""
        target_table: str = ""
        skip_post_data: bool = False
        drop_target_if_exists: bool = False
        target_db_type: str = "postgres"

    w = MigrationWorker(Cfg(), ["ORDERS", "CUSTOMERS"], ["orders", "customers"],
                        recreate_tables=["orders"])
    assert w._recreate == {"orders"}
    flags = {t: (t.lower() in w._recreate) or Cfg().drop_target_if_exists
             for t in ("orders", "customers")}
    assert flags == {"orders": True, "customers": False}
    assert replace(Cfg(), drop_target_if_exists=flags["orders"]).drop_target_if_exists
