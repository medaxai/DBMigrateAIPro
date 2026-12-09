"""One DDL file per table: 02_schema_ddl/tables/<table>.sql."""

from __future__ import annotations

from types import SimpleNamespace as NS

from core.project_manager import ProjectManager


def _worker(tmp_path):
    from ui.main_window import MigrationWorker
    w = MigrationWorker.__new__(MigrationWorker)
    w._project_manager = ProjectManager.create("oracle", "h", "ERAS", "postgres", "h", "eras",
                                               project_name="t", base_dir=tmp_path)
    w._base_config = NS(source_db_type="oracle", source_schema="ERAS",
                        target_db_type="postgres", target_schema="eras")
    w._table_ddl_map = {"orders": 'CREATE TABLE "eras"."orders" (id numeric, user_id numeric);'}
    w.lines = []
    w.log_line = NS(emit=w.lines.append)
    return w


SQL = {
    "primary_keys": ['ALTER TABLE "eras"."orders" ADD CONSTRAINT "pk_orders" PRIMARY KEY ("id");'],
    "indexes": ['CREATE INDEX IF NOT EXISTS "idx_orders_u" ON "eras"."orders" ("user_id");'],
    "foreign_keys": ['ALTER TABLE "eras"."orders" ADD CONSTRAINT "fk_orders_u" FOREIGN KEY ...;'],
    "triggers": ["CREATE OR REPLACE FUNCTION ...;", 'CREATE TRIGGER "T1" ...;'],
    "comments": ["COMMENT ON TABLE \"eras\".\"orders\" IS 'x';"],
    "unique_constraints": [], "check_constraints": [], "sequences": [],
    "notes": ["FK fk_old: disabled in the source — not created"],
}


def test_one_file_per_table_in_apply_order(tmp_path):
    w = _worker(tmp_path)
    assert w._save_per_table_ddl({"orders": SQL}, triggers_here=True) == 1
    text = (w._project_manager.dir / "02_schema_ddl/tables/orders.sql").read_text(encoding="utf-8")
    order = [text.index(s) for s in ("CREATE TABLE", "PRIMARY KEY", "CREATE INDEX",
                                     "FOREIGN KEY", 'CREATE TRIGGER "T1"', "COMMENT ON TABLE")]
    assert order == sorted(order)
    assert "-- FK fk_old: disabled in the source" in text
    assert "Unique constraints" not in text            # empty sections are left out


def test_oracle_run_points_triggers_to_code_migration(tmp_path):
    w = _worker(tmp_path)
    w._save_per_table_ddl({"orders": SQL}, triggers_here=False)
    text = (w._project_manager.dir / "02_schema_ddl/tables/orders.sql").read_text(encoding="utf-8")
    assert 'CREATE TRIGGER "T1"' not in text
    assert "03_code_objects/converted/triggers/" in text


def test_unsafe_file_name_characters_are_replaced(tmp_path):
    w = _worker(tmp_path)
    w._save_per_table_ddl({'we"ird/name': {}}, triggers_here=True)
    assert (w._project_manager.dir / "02_schema_ddl/tables/we_ird_name.sql").exists()
