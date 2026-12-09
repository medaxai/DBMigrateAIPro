"""Tests for TypeMapper — Oracle → PostgreSQL type mapping."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.type_mapper import TypeMapper, ColumnType


def test_oracle_number_to_numeric():
    m = TypeMapper("oracle", "postgres")
    col = ColumnType(name="NUMBER", precision=10, scale=2)
    result = m.map(col)
    assert result.name == "NUMERIC"
    assert result.precision == 10
    assert result.scale == 2


def test_oracle_varchar2_to_varchar():
    m = TypeMapper("oracle", "postgres")
    col = ColumnType(name="VARCHAR2", length=200)
    result = m.map(col)
    assert result.name == "VARCHAR"


def test_oracle_clob_to_text():
    m = TypeMapper("oracle", "postgres")
    col = ColumnType(name="CLOB")
    result = m.map(col)
    assert result.name == "TEXT"


def test_oracle_blob_to_bytea():
    m = TypeMapper("oracle", "postgres")
    col = ColumnType(name="BLOB")
    result = m.map(col)
    assert result.name == "BYTEA"


def test_oracle_date_to_timestamp():
    m = TypeMapper("oracle", "postgres")
    col = ColumnType(name="DATE")
    result = m.map(col)
    assert result.name == "TIMESTAMP"


def test_oracle_xmltype_to_xml():
    # XMLType holds XML, not JSON — must map to PG's native xml type (jsonb
    # rejects XML content on COPY, which broke migrations of XML columns).
    m = TypeMapper("oracle", "postgres")
    result = m.map(ColumnType(name="XMLTYPE"))
    assert result.name == "XML"


def test_unknown_type_fallback():
    m = TypeMapper("oracle", "postgres")
    col = ColumnType(name="MYSTERY_TYPE_99")
    result = m.map(col)
    assert result.name == "TEXT"


def test_ddl_mapping():
    m = TypeMapper("oracle", "postgres")
    assert m.map_ddl("NUMBER(10,2)") == "NUMERIC(10,2)"
    assert m.map_ddl("VARCHAR2(100)") == "VARCHAR(100)"
    assert m.map_ddl("CLOB") == "TEXT"


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except AssertionError as e:
            print(f"  FAIL  {t.__name__}: {e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")


def test_pg_to_pg_money_preserved():
    # PG -> PG must preserve money: the direct-pipe COPY streams the raw
    # value ("$1.50"), which only loads into a money column.
    m = TypeMapper("postgres", "postgres")
    assert m.map(ColumnType(name="money")).name == "MONEY"


def test_pg_to_pg_jsonb_preserved():
    m = TypeMapper("postgres", "postgres")
    assert m.map(ColumnType(name="jsonb")).name == "JSONB"


def test_oracle_xmltype_to_pg_xml():
    # Oracle XMLType holds XML, not JSON — must map to PG's native xml type,
    # never jsonb (which rejects XML content on COPY).
    m = TypeMapper("oracle", "postgres")
    assert m.map(ColumnType(name="XMLTYPE")).name == "XML"


def test_mssql_xml_to_pg_xml():
    m = TypeMapper("mssql", "postgres")
    assert m.map(ColumnType(name="XML")).name == "XML"
