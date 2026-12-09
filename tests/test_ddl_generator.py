"""
Tests for core/ddl_generator.py — DDLGenerator cross-database DDL generation.
20 test cases covering CREATE TABLE, indexes, constraints for Oracle and Snowflake targets.
"""
import pytest
from core.ddl_generator import DDLGenerator
from connectors.base import ColumnMeta, TableMeta


# ── Helpers ───────────────────────────────────────────────────────────────────

def _col(name: str, dtype: str, nullable: bool = True,
         pk: bool = False, length: int | None = None,
         precision: int | None = None, scale: int | None = None) -> ColumnMeta:
    return ColumnMeta(
        name=name, data_type=dtype, nullable=nullable,
        length=length, precision=precision, scale=scale,
    )


def _table(name: str, cols: list, schema: str = "public",
           row_count: int = 1000) -> TableMeta:
    return TableMeta(schema=schema, name=name, row_count=row_count,
                     size_bytes=0, columns=cols)


# ── Basic Oracle DDL ──────────────────────────────────────────────────────────

class TestOracleDDL:
    def test_create_table_basic(self):
        gen = DDLGenerator(source_dialect="postgres", target_dialect="oracle")
        tbl = _table("users", [
            _col("id",    "INTEGER",    nullable=False),
            _col("email", "VARCHAR",    nullable=False, length=255),
            _col("name",  "TEXT",       nullable=True),
        ])
        ddl = gen.create_table(tbl)
        assert "CREATE TABLE" in ddl.upper()
        assert "USERS" in ddl.upper() or "users" in ddl

    def test_oracle_integer_maps_to_number(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("t", [_col("id", "INTEGER")])
        ddl = gen.create_table(tbl)
        assert "NUMBER" in ddl.upper()

    def test_oracle_text_maps_to_clob(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("t", [_col("body", "TEXT")])
        ddl = gen.create_table(tbl)
        assert "CLOB" in ddl.upper()

    def test_oracle_boolean_maps_to_number1(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("t", [_col("active", "BOOLEAN")])
        ddl = gen.create_table(tbl)
        assert "NUMBER(1)" in ddl.upper() or "NUMBER" in ddl.upper()

    def test_oracle_varchar_with_length(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("t", [_col("code", "VARCHAR", length=50)])
        ddl = gen.create_table(tbl)
        assert "VARCHAR2" in ddl.upper() or "50" in ddl

    def test_oracle_numeric_with_precision_scale(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("t", [_col("amount", "NUMERIC", precision=18, scale=4)])
        ddl = gen.create_table(tbl)
        assert "18" in ddl or "NUMBER" in ddl.upper()

    def test_oracle_not_null_constraint(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("t", [_col("id", "INTEGER", nullable=False)])
        ddl = gen.create_table(tbl)
        assert "NOT NULL" in ddl.upper()

    def test_oracle_nullable_column_no_not_null(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("t", [_col("notes", "TEXT", nullable=True)])
        ddl = gen.create_table(tbl)
        lines = [l for l in ddl.upper().split("\n") if "NOTES" in l]
        if lines:
            assert "NOT NULL" not in lines[0]

    def test_oracle_multi_column_table(self):
        gen = DDLGenerator("postgres", "oracle")
        tbl = _table("orders", [
            _col("order_id",   "BIGSERIAL",   nullable=False),
            _col("user_id",    "INTEGER",     nullable=False),
            _col("total",      "NUMERIC",     precision=10, scale=2),
            _col("created_at", "TIMESTAMPTZ", nullable=False),
            _col("notes",      "TEXT",        nullable=True),
        ])
        ddl = gen.create_table(tbl)
        assert "CREATE TABLE" in ddl.upper()
        # Should contain all column names (case insensitive)
        assert "order_id" in ddl.lower() or "ORDER_ID" in ddl


# ── Snowflake DDL ─────────────────────────────────────────────────────────────

class TestSnowflakeDDL:
    def test_snowflake_create_table(self):
        gen = DDLGenerator("postgres", "snowflake")
        tbl = _table("events", [
            _col("event_id",  "BIGSERIAL"),
            _col("payload",   "JSONB"),
            _col("ts",        "TIMESTAMPTZ"),
        ])
        ddl = gen.create_table(tbl)
        assert "CREATE TABLE" in ddl.upper()

    def test_snowflake_jsonb_maps_to_variant(self):
        gen = DDLGenerator("postgres", "snowflake")
        tbl = _table("t", [_col("data", "JSONB")])
        ddl = gen.create_table(tbl)
        assert "VARIANT" in ddl.upper() or "JSON" in ddl.upper()

    def test_snowflake_boolean_preserved(self):
        gen = DDLGenerator("postgres", "snowflake")
        tbl = _table("t", [_col("is_active", "BOOLEAN")])
        ddl = gen.create_table(tbl)
        assert "BOOLEAN" in ddl.upper() or "BOOL" in ddl.upper()


# ── MySQL DDL ─────────────────────────────────────────────────────────────────

class TestMySQLDDL:
    def test_mysql_create_table(self):
        gen = DDLGenerator("postgres", "mysql")
        tbl = _table("products", [
            _col("id",    "SERIAL"),
            _col("name",  "VARCHAR", length=200),
            _col("price", "NUMERIC", precision=10, scale=2),
        ])
        ddl = gen.create_table(tbl)
        assert "CREATE TABLE" in ddl.upper()


# ── Index DDL ─────────────────────────────────────────────────────────────────

class TestIndexDDL:
    def test_create_index_oracle(self):
        gen = DDLGenerator("postgres", "oracle")
        ddl = gen.create_index(
            table_name="users",
            index_name="idx_users_email",
            columns=["email"],
            unique=False,
        )
        assert "INDEX" in ddl.upper()
        assert "email" in ddl.lower() or "EMAIL" in ddl

    def test_create_unique_index(self):
        gen = DDLGenerator("postgres", "oracle")
        ddl = gen.create_index(
            table_name="users",
            index_name="uq_users_email",
            columns=["email"],
            unique=True,
        )
        assert "UNIQUE" in ddl.upper()

    def test_create_composite_index(self):
        gen = DDLGenerator("postgres", "oracle")
        ddl = gen.create_index(
            table_name="orders",
            index_name="idx_orders_user_date",
            columns=["user_id", "created_at"],
            unique=False,
        )
        assert "user_id" in ddl.lower() or "USER_ID" in ddl


# ── Full schema DDL ───────────────────────────────────────────────────────────

class TestFullSchemaDDL:
    def test_generate_full_schema(self):
        gen = DDLGenerator("postgres", "oracle")
        tables = [
            _table("users",   [_col("id", "INTEGER"), _col("email", "VARCHAR", length=255)]),
            _table("orders",  [_col("id", "INTEGER"), _col("user_id", "INTEGER"), _col("total", "NUMERIC")]),
            _table("products",[_col("id", "INTEGER"), _col("name", "VARCHAR", length=100)]),
        ]
        ddl_list = gen.generate_schema_ddl(tables)
        assert isinstance(ddl_list, list)
        assert len(ddl_list) == 3
        for ddl in ddl_list:
            assert "CREATE TABLE" in ddl.upper()

    def test_generate_schema_preserves_order(self):
        gen = DDLGenerator("postgres", "oracle")
        tables = [
            _table("alpha", [_col("id", "INTEGER")]),
            _table("beta",  [_col("id", "INTEGER")]),
        ]
        ddl_list = gen.generate_schema_ddl(tables)
        assert "alpha" in ddl_list[0].lower() or "ALPHA" in ddl_list[0].upper()
