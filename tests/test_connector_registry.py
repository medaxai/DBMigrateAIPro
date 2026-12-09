"""Tests for the connector registry."""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from connectors import get_connector, CONNECTOR_REGISTRY
from connectors import (
    OracleConnector, PostgresConnector, MySQLConnector,
    MSSQLConnector, SnowflakeConnector, BigQueryConnector,
    MongoDBConnector, SQLiteConnector, RedisConnector,
    ElasticsearchConnector, DynamoDBConnector,
)


def test_all_connectors_registered():
    # Core connectors that must always be present. Additional backends
    # (cloud-managed PG variants, NoSQL, etc.) may also register without
    # breaking this contract.
    must_have = {
        "oracle", "postgres", "mysql", "mssql", "snowflake", "bigquery",
        "mongodb", "sqlite", "redis", "elasticsearch", "dynamodb",
    }
    registered = set(CONNECTOR_REGISTRY.keys())
    missing = must_have - registered
    assert not missing, f"core connectors missing from registry: {missing}"


def test_get_connector_oracle():
    assert get_connector("oracle") is OracleConnector


def test_get_connector_postgres():
    assert get_connector("postgres") is PostgresConnector


def test_get_connector_mysql():
    assert get_connector("mysql") is MySQLConnector


def test_get_connector_mssql():
    assert get_connector("mssql") is MSSQLConnector


def test_get_connector_snowflake():
    assert get_connector("snowflake") is SnowflakeConnector


def test_get_connector_bigquery():
    assert get_connector("bigquery") is BigQueryConnector


def test_get_connector_case_insensitive():
    assert get_connector("ORACLE") is OracleConnector
    assert get_connector("PostgreSQL") is PostgresConnector


def test_get_connector_unknown_raises():
    try:
        get_connector("nonexistent_db")
        assert False, "Should have raised ValueError"
    except ValueError as e:
        assert "nonexistent_db" in str(e)


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
