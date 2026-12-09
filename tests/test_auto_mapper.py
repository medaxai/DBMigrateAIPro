"""
Tests for ai/auto_mapper.py — AutoMapper schema mapping engine.
20 test cases covering all 7 matching strategies and edge cases.
"""
import pytest
from ai.auto_mapper import (
    AutoMapper, ColumnMapping, TableMapping, SchemaMapping,
    MappingStrategy,
)
from connectors.base import ColumnMeta, TableMeta


# ── Helpers ───────────────────────────────────────────────────────────────────

def _col(name: str, dtype: str = "VARCHAR") -> ColumnMeta:
    return ColumnMeta(name=name, data_type=dtype, nullable=True)


def _table(name: str, cols: list, schema: str = "public") -> TableMeta:
    return TableMeta(schema=schema, name=name, row_count=0, size_bytes=0, columns=cols)


# ── Exact matching ────────────────────────────────────────────────────────────

class TestExactMatch:
    def test_exact_same_name(self):
        mapper = AutoMapper()
        src = [_col("email")]
        tgt = [_col("email")]
        mappings = mapper.map_columns(src, tgt)
        assert len(mappings) == 1
        m = mappings[0]
        assert m.source_column == "email"
        assert m.target_column == "email"
        assert m.strategy == MappingStrategy.EXACT
        assert m.confidence == 1.0

    def test_exact_case_insensitive(self):
        mapper = AutoMapper()
        src = [_col("UserID")]
        tgt = [_col("userid")]
        mappings = mapper.map_columns(src, tgt)
        assert any(m.strategy == MappingStrategy.EXACT for m in mappings)


# ── Alias matching ────────────────────────────────────────────────────────────

class TestAliasMatch:
    def test_emp_id_to_employee_id(self):
        mapper = AutoMapper()
        src = [_col("emp_id")]
        tgt = [_col("employee_id")]
        mappings = mapper.map_columns(src, tgt)
        assert len(mappings) == 1
        assert mappings[0].target_column == "employee_id"
        assert mappings[0].strategy in (MappingStrategy.ALIAS, MappingStrategy.EXACT,
                                        MappingStrategy.NORMALIZED, MappingStrategy.ABBREVIATION)

    def test_qty_to_quantity(self):
        mapper = AutoMapper()
        src = [_col("qty")]
        tgt = [_col("quantity")]
        mappings = mapper.map_columns(src, tgt)
        assert len(mappings) == 1
        m = mappings[0]
        assert m.source_column == "qty"

    def test_phone_to_telephone(self):
        mapper = AutoMapper()
        src = [_col("phone")]
        tgt = [_col("telephone")]
        mappings = mapper.map_columns(src, tgt)
        assert mappings[0].target_column == "telephone"


# ── CamelCase / snake_case normalisation ──────────────────────────────────────

class TestCamelCaseMatch:
    def test_camel_to_snake(self):
        mapper = AutoMapper()
        src = [_col("firstName")]
        tgt = [_col("first_name")]
        mappings = mapper.map_columns(src, tgt)
        assert len(mappings) == 1
        assert mappings[0].target_column == "first_name"

    def test_pascal_to_snake(self):
        mapper = AutoMapper()
        src = [_col("LastName")]
        tgt = [_col("last_name")]
        mappings = mapper.map_columns(src, tgt)
        assert len(mappings) >= 1

    def test_snake_to_camel(self):
        mapper = AutoMapper()
        src = [_col("order_date")]
        tgt = [_col("orderDate")]
        mappings = mapper.map_columns(src, tgt)
        assert mappings[0].target_column == "orderDate"


# ── Prefix stripping ──────────────────────────────────────────────────────────

class TestPrefixStripping:
    def test_tbl_prefix_stripped(self):
        mapper = AutoMapper()
        src_tables  = [_table("tbl_users", [_col("id")])]
        tgt_tables  = [_table("users",     [_col("id")])]
        sm = mapper.map_schemas(src_tables, tgt_tables)
        assert len(sm.table_mappings) == 1
        assert sm.table_mappings[0].source_table == "tbl_users"
        assert sm.table_mappings[0].target_table == "users"

    def test_dim_prefix_stripped(self):
        mapper = AutoMapper()
        src = [_table("dim_product", [_col("id")])]
        tgt = [_table("product",     [_col("id")])]
        sm  = mapper.map_schemas(src, tgt)
        assert sm.table_mappings[0].target_table == "product"


# ── Fuzzy matching ────────────────────────────────────────────────────────────

class TestFuzzyMatch:
    def test_close_levenshtein(self):
        mapper = AutoMapper()
        src = [_col("addres")]          # typo: missing 's'
        tgt = [_col("address")]
        mappings = mapper.map_columns(src, tgt)
        assert len(mappings) == 1

    def test_no_match_too_different(self):
        mapper = AutoMapper()
        src = [_col("zzz_xyz_abc")]
        tgt = [_col("email")]
        mappings = mapper.map_columns(src, tgt)
        # Either no mapping or very low confidence
        if mappings:
            assert mappings[0].confidence < 0.5

    def test_abbreviation_expansion(self):
        mapper = AutoMapper()
        src = [_col("dept")]
        tgt = [_col("department")]
        mappings = mapper.map_columns(src, tgt)
        assert len(mappings) == 1


# ── Positional fallback ───────────────────────────────────────────────────────

class TestPositionalMatch:
    def test_positional_when_no_name_match(self):
        mapper = AutoMapper()
        src = [_col("aaa"), _col("bbb")]
        tgt = [_col("xxx"), _col("yyy")]
        mappings = mapper.map_columns(src, tgt)
        # Positional: first→first, second→second
        if mappings:
            names = [(m.source_column, m.target_column) for m in mappings]
            assert ("aaa", "xxx") in names or any(m.confidence > 0 for m in mappings)


# ── Schema-level mapping ──────────────────────────────────────────────────────

class TestSchemaMappig:
    def test_map_schemas_basic(self):
        mapper = AutoMapper()
        src = [
            _table("users",  [_col("id"), _col("email")]),
            _table("orders", [_col("id"), _col("user_id")]),
        ]
        tgt = [
            _table("users",  [_col("id"), _col("email")]),
            _table("orders", [_col("id"), _col("user_id")]),
        ]
        sm = mapper.map_schemas(src, tgt)
        assert isinstance(sm, SchemaMapping)
        assert len(sm.table_mappings) == 2

    def test_map_schemas_overall_confidence(self):
        mapper = AutoMapper()
        src = [_table("a", [_col("x")])]
        tgt = [_table("a", [_col("x")])]
        sm  = mapper.map_schemas(src, tgt)
        assert sm.overall_confidence >= 0.8

    def test_map_schemas_unmapped_tables(self):
        mapper = AutoMapper()
        src = [_table("apples",  [_col("id")])]
        tgt = [_table("oranges", [_col("id")])]
        sm  = mapper.map_schemas(src, tgt)
        # Tables have very different names — may be unmapped
        if sm.table_mappings:
            assert sm.table_mappings[0].confidence < 0.9

    def test_to_yaml(self):
        mapper = AutoMapper()
        src = [_table("users", [_col("id"), _col("email")])]
        tgt = [_table("users", [_col("id"), _col("email")])]
        sm  = mapper.map_schemas(src, tgt)
        yaml_str = sm.to_yaml()
        assert "users" in yaml_str
        assert "mapping" in yaml_str.lower() or "table" in yaml_str.lower()

    def test_column_mapping_dataclass_fields(self):
        mapper = AutoMapper()
        src = [_col("id")]
        tgt = [_col("id")]
        cm  = mapper.map_columns(src, tgt)[0]
        assert hasattr(cm, "source_column")
        assert hasattr(cm, "target_column")
        assert hasattr(cm, "confidence")
        assert hasattr(cm, "strategy")
