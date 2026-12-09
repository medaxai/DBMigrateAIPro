from .base import BaseConnector, ConnectionConfig, ColumnMeta, TableMeta
from .oracle import OracleConnector
from .postgres import PostgresConnector
from .mysql import MySQLConnector
from .mssql import MSSQLConnector
from .sybase import SybaseConnector
from .snowflake_conn import SnowflakeConnector
from .bigquery_conn import BigQueryConnector
from .mongodb import MongoDBConnector
from .sqlite_conn import SQLiteConnector
from .redis_conn import RedisConnector
from .elasticsearch_conn import ElasticsearchConnector
from .dynamodb import DynamoDBConnector

# Registry: map DB type string → connector class
# Cloud managed databases (RDS, Aurora, Azure SQL, GCP Cloud SQL, OCI)
# use the SAME connector as their engine type — only the hostname differs.
CONNECTOR_REGISTRY: dict[str, type] = {
    "oracle":         OracleConnector,
    "postgres":       PostgresConnector,
    "mysql":          MySQLConnector,
    "mssql":          MSSQLConnector,
    "sybase":         SybaseConnector,
    "snowflake":      SnowflakeConnector,
    "bigquery":       BigQueryConnector,
    "mongodb":        MongoDBConnector,
    "sqlite":         SQLiteConnector,
    "redis":          RedisConnector,
    "elasticsearch":  ElasticsearchConnector,
    "dynamodb":       DynamoDBConnector,
    # Cloud aliases → same connectors (engine-compatible)
    "aws_rds_pg":     PostgresConnector,
    "aws_rds_mysql":  MySQLConnector,
    "aws_rds_oracle": OracleConnector,
    "aws_rds_mssql":  MSSQLConnector,
    "aws_aurora_pg":  PostgresConnector,
    "aws_aurora_mysql": MySQLConnector,
    "azure_sql":      MSSQLConnector,
    "azure_pg":       PostgresConnector,
    "azure_mysql":    MySQLConnector,
    "gcp_cloudsql_pg": PostgresConnector,
    "gcp_cloudsql_mysql": MySQLConnector,
    "oci_oracle":     OracleConnector,
    "oci_mysql":      MySQLConnector,
    "oci_pg":         PostgresConnector,
    # PostgreSQL-compatible destinations (Phase-1 targets) — PG wire protocol,
    # so they use PostgresConnector; only the host/flavor differs.
    "edb":            PostgresConnector,   # EDB Postgres Advanced Server
    "gcp_alloydb":    PostgresConnector,   # Google AlloyDB for PostgreSQL
}


# Engine "family" for a db_type — every alias collapses to its base engine, so
# PG-compatible targets (edb, aurora_pg, azure_pg, alloydb, cloudsql_pg, ...) are
# all treated as "postgres" for type mapping, DDL, and the fast COPY path.
_FAMILY_BY_CLASS = {
    PostgresConnector: "postgres",
    OracleConnector:   "oracle",
    MySQLConnector:    "mysql",
    MSSQLConnector:    "mssql",
    SybaseConnector:   "sybase",
    MongoDBConnector:  "mongodb",
}


def db_family(db_type: str) -> str:
    """Return the base engine family for a db_type (e.g. 'aws_aurora_pg'→'postgres',
    'oci_oracle'→'oracle'). Unknown/standalone types return themselves lowercased."""
    base = (db_type or "").strip().lower()
    try:
        cls = get_connector(base)
    except ValueError:
        return base
    return _FAMILY_BY_CLASS.get(cls, base)


# Targets that store schemaless documents rather than relational rows. The
# migration engine skips DDL / FK / index-as-DDL steps for these and loads
# typed documents instead of COPY-style rows.
_DOCUMENT_TARGETS = {"mongodb"}


def is_document_target(db_type: str) -> bool:
    """True if the target is a document store (e.g. MongoDB) — needs the
    document load path, not the relational CREATE TABLE + COPY path."""
    return db_family(db_type) in _DOCUMENT_TARGETS


def get_connector(db_type: str) -> type:
    """Return connector class for a given DB type string (case-insensitive)."""
    _ALIASES = {
        "postgresql":  "postgres",
        "sqlserver":   "mssql",
        "mariadb":     "mysql",
        "mongo":       "mongodb",
        "elastic":     "elasticsearch",
        "dynamo":      "dynamodb",
        "sybase_ase":  "sybase",
        "sap_ase":     "sybase",
        # Cloud shorthand
        "aurora_pg":   "aws_aurora_pg",
        "aurora_mysql":"aws_aurora_mysql",
        "rds_pg":      "aws_rds_pg",
        "rds_mysql":   "aws_rds_mysql",
        "rds_oracle":  "aws_rds_oracle",
        "rds_mssql":   "aws_rds_mssql",
        # PostgreSQL-compatible destination shorthands
        "enterprisedb": "edb",
        "edb_postgres": "edb",
        "epas":         "edb",
        "alloydb":      "gcp_alloydb",
        "alloydb_pg":   "gcp_alloydb",
    }
    key = db_type.strip().lower()
    key = _ALIASES.get(key, key)
    cls = CONNECTOR_REGISTRY.get(key)
    if cls is None:
        raise ValueError(
            f"Unknown DB type: '{db_type}'. "
            f"Supported: {list(CONNECTOR_REGISTRY.keys())}"
        )
    return cls


__all__ = [
    "BaseConnector", "ConnectionConfig", "ColumnMeta", "TableMeta",
    "OracleConnector", "PostgresConnector", "MySQLConnector",
    "MSSQLConnector", "SnowflakeConnector", "BigQueryConnector", "MongoDBConnector",
    "SQLiteConnector", "RedisConnector", "ElasticsearchConnector", "DynamoDBConnector",
    "CONNECTOR_REGISTRY", "get_connector", "db_family",
]

# ── Fast PG→PG convenience import ────────────────────────────────────────────
# Import lazily to avoid psycopg3 requirement at startup
def pg_fast_copy_engine():
    """Return PgFastCopyEngine class (imports lazily)."""
    from core.pg_fast_copy import PgFastCopyEngine
    return PgFastCopyEngine
