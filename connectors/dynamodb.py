"""
AWS DynamoDB Connector — uses boto3.

Supports DynamoDB as both SOURCE and TARGET.

Source:
  - list_tables()     → ListTables API
  - get_table_meta()  → DescribeTable (key schema + GSIs + LSIs)
  - stream_rows()     → Scan with parallel segments + pagination

Target:
  - bulk_load()       → BatchWriteItem (25 items/request, AWS limit)

ConnectionConfig mapping:
  host      → custom endpoint URL (optional, for DynamoDB Local or LocalStack)
  port      → port for custom endpoint (default: 8000 for local)
  database  → AWS account alias / namespace (informational only)
  username  → AWS Access Key ID
  password  → AWS Secret Access Key
  ssl       → bool (default: True for AWS; False for DynamoDB Local)
  extra_params:
    region_name      → AWS region (default: "us-east-1")
    session_token    → AWS STS session token (for temporary credentials)
    profile_name     → AWS CLI profile name (alternative to access/secret key)
    endpoint_url     → full endpoint override e.g. "http://localhost:8000"
    scan_segment_count → parallel scan segments (default: 4)
    page_size         → items per Scan page (default: 1000)
    consistent_read   → bool, use strongly consistent reads (default: False)
    projection_expression → comma-separated attribute names to project
    timeout           → connection timeout seconds (default: 10)
"""
from __future__ import annotations

import json
import math
import time
from decimal import Decimal
from typing import Any, Iterator, List, Optional

from loguru import logger

from .base import BaseConnector, ColumnMeta, ConnectionConfig, TableMeta, FullTableMeta


# DynamoDB attribute type codes → SQL-like types
_DYNAMO_ATTR_TYPE_MAP: dict[str, str] = {
    "S": "VARCHAR",
    "N": "NUMERIC",
    "B": "BYTEA",
    "BOOL": "BOOLEAN",
    "NULL": "TEXT",
    "M": "JSONB",
    "L": "JSONB",
    "SS": "TEXT[]",
    "NS": "NUMERIC[]",
    "BS": "BYTEA[]",
}


def _deserialize_value(value: Any) -> Any:
    """
    Recursively convert DynamoDB typed values to plain Python objects.
    Handles Decimal → float/int, Binary → bytes, sets → list.
    """
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, dict):
        return {k: _deserialize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deserialize_value(v) for v in value]
    if isinstance(value, set):
        return [_deserialize_value(v) for v in value]
    return value


class DynamoDBConnector(BaseConnector):
    """
    AWS DynamoDB connector for DBMigratePro.

    DynamoDB is schemaless except for key attributes. Schema introspection
    is performed by sampling items from the table to infer non-key columns.
    Each DynamoDB table maps to a migration 'table'. Items map to rows.
    """

    DEFAULT_PORT = 8000  # DynamoDB Local default

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._session   = None
        self._resource  = None   # boto3.resource('dynamodb')
        self._client    = None   # boto3.client('dynamodb') for raw API calls

    # ── Connection ─────────────────────────────────────────────────────────────

    def connect(self) -> None:
        try:
            import boto3
            from botocore.config import Config as BotoConfig
        except ImportError:
            raise ImportError("boto3 is required: pip install boto3")

        extra        = self.config.extra_params or {}
        region       = extra.get("region_name", "us-east-1")
        access_key   = self.config.username or None
        secret_key   = self.config.password or None
        session_token = extra.get("session_token") or None
        profile_name  = extra.get("profile_name") or None
        timeout       = float(extra.get("timeout", 10))

        # Endpoint URL resolution
        endpoint_url = extra.get("endpoint_url") or None
        if not endpoint_url and self.config.host and self.config.host not in ("", "localhost"):
            # Custom host provided but no full endpoint URL
            scheme = "http" if not self.config.ssl else "https"
            port   = self.config.port or self.DEFAULT_PORT
            endpoint_url = f"{scheme}://{self.config.host}:{port}"
        elif not endpoint_url and self.config.host == "localhost":
            port = self.config.port or self.DEFAULT_PORT
            endpoint_url = f"http://localhost:{port}"

        boto_config = BotoConfig(
            connect_timeout=timeout,
            read_timeout=timeout,
            retries={"max_attempts": 5, "mode": "adaptive"},
        )

        session_kwargs: dict = {}
        if profile_name:
            session_kwargs["profile_name"] = profile_name

        session = boto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            aws_session_token=session_token,
            region_name=region,
            **session_kwargs,
        )

        resource_kwargs: dict = {"config": boto_config}
        if endpoint_url:
            resource_kwargs["endpoint_url"] = endpoint_url

        self._session  = session
        self._resource = session.resource("dynamodb", **resource_kwargs)
        self._client   = session.client("dynamodb", **resource_kwargs)

        # Connectivity check — list tables with limit 1
        self._client.list_tables(Limit=1)
        logger.info(
            f"[DynamoDB] Connected: region={region}"
            + (f" endpoint={endpoint_url}" if endpoint_url else "")
        )

    def disconnect(self) -> None:
        self._resource = None
        self._client   = None
        self._session  = None
        logger.debug("[DynamoDB] Disconnected")

    # ── Query helpers ──────────────────────────────────────────────────────────

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        """
        sql is interpreted as a table name.
        Returns the first scanned item as a tuple of attribute values.
        """
        table_name = sql.strip()
        try:
            resp = self._client.scan(TableName=table_name, Limit=1)
            items = resp.get("Items", [])
            if items:
                from boto3.dynamodb.types import TypeDeserializer
                deser = TypeDeserializer()
                plain = {k: deser.deserialize(v) for k, v in items[0].items()}
                return tuple(_deserialize_value(v) for v in plain.values())
        except Exception as e:
            logger.warning(f"[DynamoDB] fetchone failed on {table_name}: {e}")
        return None

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        """
        sql is interpreted as a table name.
        Returns up to 1000 items (single Scan page).
        For large tables use stream_rows() instead.
        """
        from boto3.dynamodb.types import TypeDeserializer
        deser = TypeDeserializer()

        table_name = sql.strip()
        resp = self._client.scan(TableName=table_name, Limit=1000)
        rows = []
        for raw_item in resp.get("Items", []):
            plain = {k: _deserialize_value(deser.deserialize(v)) for k, v in raw_item.items()}
            rows.append(tuple(plain.values()))
        return rows

    # ── Schema introspection ───────────────────────────────────────────────────

    def list_tables(self, schema: str = "") -> list[str]:
        """
        List all DynamoDB table names using ListTables with pagination.
        'schema' acts as an optional prefix filter.
        """
        tables: list[str] = []
        kwargs: dict = {}
        while True:
            resp = self._client.list_tables(**kwargs)
            for name in resp.get("TableNames", []):
                if not schema or name.startswith(schema):
                    tables.append(name)
            last = resp.get("LastEvaluatedTableName")
            if not last:
                break
            kwargs["ExclusiveStartTableName"] = last
        return sorted(tables)

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        """
        Introspect via DescribeTable + item sampling for non-key attributes.
        Key attributes are typed from the KeySchema / AttributeDefinitions.
        Non-key attributes are inferred by sampling up to 200 items.
        """
        desc = self._client.describe_table(TableName=table)["Table"]

        # Row count and size from table description
        row_count  = desc.get("ItemCount", 0)
        size_bytes = desc.get("TableSizeBytes", 0)

        # Key attribute types from AttributeDefinitions
        attr_type_map: dict[str, str] = {}
        for attr_def in desc.get("AttributeDefinitions", []):
            attr_name = attr_def["AttributeName"]
            dynamo_type = attr_def["AttributeType"]  # S, N, B
            attr_type_map[attr_name] = _DYNAMO_ATTR_TYPE_MAP.get(dynamo_type, "TEXT")

        # Primary key columns (partition key + optional sort key)
        key_schema = desc.get("KeySchema", [])
        pk_cols = {ks["AttributeName"] for ks in key_schema}

        # Build key columns first
        columns: list[ColumnMeta] = []
        for ks in sorted(key_schema, key=lambda x: 0 if x["KeyType"] == "HASH" else 1):
            attr_name = ks["AttributeName"]
            columns.append(ColumnMeta(
                name=attr_name,
                data_type=attr_type_map.get(attr_name, "TEXT"),
                nullable=False,
                precision=None,
                scale=None,
                length=None,
                is_primary_key=True,
            ))

        # Sample items to infer non-key attributes
        try:
            sample_resp = self._client.scan(TableName=table, Limit=200)
            from boto3.dynamodb.types import TypeDeserializer
            deser = TypeDeserializer()
            inferred: dict[str, str] = {}  # attr_name → SQL type

            for raw_item in sample_resp.get("Items", []):
                plain = {k: _deserialize_value(deser.deserialize(v)) for k, v in raw_item.items()}
                for attr_name, val in plain.items():
                    if attr_name not in pk_cols and attr_name not in inferred:
                        inferred[attr_name] = self._infer_python_type(val)

            for attr_name, sql_type in inferred.items():
                columns.append(ColumnMeta(
                    name=attr_name,
                    data_type=sql_type,
                    nullable=True,
                    precision=None,
                    scale=None,
                    length=None,
                    is_primary_key=False,
                ))
        except Exception as e:
            logger.warning(f"[DynamoDB] Item sampling failed for {table}: {e}")

        return TableMeta(
            schema=schema or "dynamodb",
            name=table,
            row_count=row_count,
            size_bytes=size_bytes,
            columns=columns,
        )

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        """
        Extended metadata including GSIs and LSIs as indexes,
        plus the primary key columns.
        """
        base = self.get_table_meta(schema, table)
        desc = self._client.describe_table(TableName=table)["Table"]

        # Primary key
        key_schema = desc.get("KeySchema", [])
        primary_key = [ks["AttributeName"] for ks in
                       sorted(key_schema, key=lambda x: 0 if x["KeyType"] == "HASH" else 1)]

        # GSIs as indexes
        from .base import IndexMeta
        indexes = []
        for gsi in desc.get("GlobalSecondaryIndexes", []):
            gsi_cols = [k["AttributeName"] for k in
                        sorted(gsi.get("KeySchema", []), key=lambda x: 0 if x["KeyType"] == "HASH" else 1)]
            indexes.append(IndexMeta(
                name=gsi["IndexName"],
                columns=gsi_cols,
                is_unique=False,
                is_primary=False,
                index_type="BTREE",
            ))
        for lsi in desc.get("LocalSecondaryIndexes", []):
            lsi_cols = [k["AttributeName"] for k in
                        sorted(lsi.get("KeySchema", []), key=lambda x: 0 if x["KeyType"] == "HASH" else 1)]
            indexes.append(IndexMeta(
                name=lsi["IndexName"],
                columns=lsi_cols,
                is_unique=False,
                is_primary=False,
                index_type="BTREE",
            ))

        return FullTableMeta(
            schema=base.schema,
            name=base.name,
            row_count=base.row_count,
            size_bytes=base.size_bytes,
            columns=base.columns,
            primary_key=primary_key,
            indexes=indexes,
        )

    # ── Data streaming ─────────────────────────────────────────────────────────

    def stream_rows(
        self,
        table: str,
        where: str = "",
        columns: Optional[list[str]] = None,
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[list[tuple]]:
        """
        Stream items using Scan with parallel segments.
        'where' is interpreted as a JSON FilterExpression dict (optional).

        Parallelism is controlled by extra_params['scan_segment_count'] (default: 4).
        Each segment is scanned sequentially here; callers can parallelize segments
        by running multiple stream_rows() calls with different segment parameters.
        """
        from boto3.dynamodb.types import TypeDeserializer
        deser = TypeDeserializer()

        extra         = self.config.extra_params or {}
        total_segments = int(extra.get("scan_segment_count", 4))
        page_size      = int(extra.get("page_size", 1000))
        consistent     = bool(extra.get("consistent_read", False))

        # Optional filter
        filter_kwargs: dict = {}
        if where and where.strip():
            try:
                fe = json.loads(where)
                filter_kwargs["FilterExpression"] = fe
            except json.JSONDecodeError:
                logger.warning(f"[DynamoDB] 'where' is not valid JSON, ignoring: {where}")

        # Optional projection
        if columns:
            non_reserved = [c for c in columns if c.upper() not in _DYNAMO_RESERVED]
            if non_reserved:
                # Use ExpressionAttributeNames to handle reserved words
                expr_names: dict = {}
                proj_parts: list[str] = []
                for col in columns:
                    safe = f"#attr_{col}"
                    expr_names[safe] = col
                    proj_parts.append(safe)
                filter_kwargs["ProjectionExpression"] = ", ".join(proj_parts)
                filter_kwargs["ExpressionAttributeNames"] = expr_names

        batch: list[tuple] = []

        for segment in range(total_segments):
            kwargs: dict = {
                "TableName":    table,
                "Segment":      segment,
                "TotalSegments": total_segments,
                "Limit":        page_size,
                "ConsistentRead": consistent,
                **filter_kwargs,
            }

            while True:
                resp = self._client.scan(**kwargs)
                raw_items = resp.get("Items", [])

                for raw_item in raw_items:
                    plain = {
                        k: _deserialize_value(deser.deserialize(v))
                        for k, v in raw_item.items()
                    }
                    if columns:
                        row = tuple(plain.get(c) for c in columns)
                    else:
                        row = tuple(plain.values())

                    batch.append(row)
                    if len(batch) >= batch_size:
                        yield batch
                        batch = []

                last_key = resp.get("LastEvaluatedKey")
                if not last_key:
                    break
                kwargs["ExclusiveStartKey"] = last_key

        if batch:
            yield batch

    # ── Bulk load ──────────────────────────────────────────────────────────────

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """
        Bulk-write items using BatchWriteItem (max 25 items per batch, AWS limit).
        Parses tab-delimited rows from the Arrow pipeline output.
        Exponential backoff is applied for UnprocessedItems.
        """
        from boto3.dynamodb.types import TypeSerializer
        ser = TypeSerializer()

        AWS_BATCH_LIMIT = 25
        total_rows = 0
        pending: list[dict] = []

        def _flush(items: list[dict]) -> None:
            """Write a batch of up to 25 items with retry on UnprocessedItems."""
            put_reqs = [{"PutRequest": {"Item": item}} for item in items]
            retries = 0
            while put_reqs and retries < 8:
                resp = self._client.batch_write_item(
                    RequestItems={table: put_reqs}
                )
                unprocessed = resp.get("UnprocessedItems", {}).get(table, [])
                if not unprocessed:
                    break
                put_reqs = unprocessed
                sleep_secs = min(0.1 * (2 ** retries), 30.0)
                time.sleep(sleep_secs)
                retries += 1
            if put_reqs:
                logger.warning(
                    f"[DynamoDB] {len(put_reqs)} items still unprocessed after retries"
                )

        for chunk in data_iter:
            if not chunk:
                continue
            lines = chunk.decode("utf-8", errors="replace").splitlines()
            for line in lines:
                if not line:
                    continue
                fields = line.split("\t")
                doc: dict = {}
                for col, val in zip(columns, fields):
                    if val == "\\N":
                        continue  # skip nulls — DynamoDB doesn't store null attributes
                    doc[col] = ser.serialize(val)

                if not doc:
                    continue

                pending.append(doc)
                total_rows += 1

                if len(pending) >= AWS_BATCH_LIMIT:
                    _flush(pending)
                    pending = []

        if pending:
            _flush(pending)

        logger.debug(f"[DynamoDB] Written {total_rows:,} items to '{table}'")
        return total_rows

    # ── Table management ────────────────────────────────────────────────────────

    def table_exists(self, table: str) -> bool:
        try:
            self._client.describe_table(TableName=table)
            return True
        except self._client.exceptions.ResourceNotFoundException:
            return False

    def create_table(
        self,
        table: str,
        partition_key: str,
        partition_key_type: str = "S",
        sort_key: Optional[str] = None,
        sort_key_type: str = "S",
        billing_mode: str = "PAY_PER_REQUEST",
        wait: bool = True,
    ) -> None:
        """Create a DynamoDB table. billing_mode: PAY_PER_REQUEST | PROVISIONED."""
        attr_defs = [{"AttributeName": partition_key, "AttributeType": partition_key_type}]
        key_schema = [{"AttributeName": partition_key, "KeyType": "HASH"}]

        if sort_key:
            attr_defs.append({"AttributeName": sort_key, "AttributeType": sort_key_type})
            key_schema.append({"AttributeName": sort_key, "KeyType": "RANGE"})

        kwargs: dict = {
            "TableName": table,
            "AttributeDefinitions": attr_defs,
            "KeySchema": key_schema,
            "BillingMode": billing_mode,
        }

        self._client.create_table(**kwargs)
        logger.info(f"[DynamoDB] Created table: {table}")

        if wait:
            waiter = self._client.get_waiter("table_exists")
            waiter.wait(TableName=table)
            logger.info(f"[DynamoDB] Table active: {table}")

    # ── Connection test ────────────────────────────────────────────────────────

    def test_connection(self) -> tuple[bool, str]:
        try:
            self.connect()
            tables = self.list_tables()
            self.disconnect()
            return True, f"DynamoDB connected. Tables: {len(tables)}"
        except Exception as e:
            return False, f"DynamoDB connection failed: {e}"

    # ── Helpers ────────────────────────────────────────────────────────────────

    @staticmethod
    def _infer_python_type(val: Any) -> str:
        """Map a Python value (after DynamoDB deserialization) to a SQL-like type."""
        if val is None:
            return "TEXT"
        if isinstance(val, bool):
            return "BOOLEAN"
        if isinstance(val, int):
            return "BIGINT"
        if isinstance(val, float):
            return "DOUBLE PRECISION"
        if isinstance(val, (dict, list)):
            return "JSONB"
        if isinstance(val, bytes):
            return "BYTEA"
        # Attempt to detect numeric strings
        s = str(val).strip()
        try:
            int(s)
            return "BIGINT"
        except ValueError:
            pass
        try:
            float(s)
            return "DOUBLE PRECISION"
        except ValueError:
            pass
        return "TEXT"


# Partial list of DynamoDB reserved words that need expression attribute names.
# Full list: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/ReservedWords.html
_DYNAMO_RESERVED: frozenset[str] = frozenset({
    "ABORT", "ABSOLUTE", "ACTION", "ADD", "AFTER", "AGENT", "ALL", "ALLOCATE",
    "ALTER", "ANALYZE", "AND", "ANY", "ARCHIVE", "ARE", "ARRAY", "AS", "ASC",
    "ASCII", "ASENSITIVE", "ASSERTION", "ASYMMETRIC", "AT", "ATOMIC", "ATTACH",
    "ATTRIBUTE", "AUTH", "AUTHORIZATION", "AUTHORIZE", "AUTO", "AVG",
    "BACK", "BACKUP", "BASE", "BATCH", "BEFORE", "BEGIN", "BETWEEN", "BIGINT",
    "BINARY", "BIT", "BLOB", "BLOCK", "BOOLEAN", "BOTH", "BREADTH", "BUCKET",
    "BULK", "BY", "BYTE",
    "CALL", "CALLED", "CALLING", "CAPACITY", "CASCADE", "CASCADED", "CASE",
    "CAST", "CATALOG", "CHAR", "CHARACTER", "CHECK", "CLASS", "CLOB", "CLOSE",
    "CLUSTER", "CLUSTERED", "CLUSTERING", "CLUSTERS", "COALESCE", "COLLATE",
    "COLUMN", "COLUMNS", "COMBINE", "COMMENT", "COMMIT", "COMPACT", "COMPILE",
    "COMPRESS", "CONDITION", "CONFLICT", "CONNECT", "CONNECTION", "CONSISTENCY",
    "CONSISTENT", "CONSTRAINT", "CONSTRAINTS", "CONTINUE", "CONVERT", "COUNT",
    "COUNTER", "CREATE", "CROSS", "CURRENT", "CURSOR", "CYCLE",
    "DATA", "DATABASE", "DATE", "DATETIME", "DAY", "DEALLOCATE", "DEC",
    "DECIMAL", "DECLARE", "DEFAULT", "DEFERRABLE", "DEFERRED", "DEFINE",
    "DELETE", "DELIMITED", "DEPTH", "DEREF", "DESC", "DESCRIBE", "DESCRIPTOR",
    "DETACH", "DETERMINISTIC", "DIAGNOSTICS", "DIRECTORIES", "DISABLE",
    "DISCONNECT", "DISTINCT", "DISTRIBUTE", "DO", "DOMAIN", "DOUBLE", "DROP",
    "DUMP", "DURATION", "DYNAMIC",
    "EACH", "ELEMENT", "ELSE", "ELSEIF", "EMPTY", "ENABLE", "END", "EQUAL",
    "EQUALS", "ERROR", "ESCAPE", "EUROPEAN", "EVALUATE", "EXCEEDED", "EXCEPT",
    "EXCEPTION", "EXCEPTIONS", "EXCLUSIVE", "EXEC", "EXECUTE", "EXISTS",
    "EXPLAIN", "EXPLODE", "EXPORT", "EXPRESSION", "EXTENDED", "EXTERNAL",
    "EXTRACT",
    "FAIL", "FALSE", "FAMILY", "FETCH", "FIELDS", "FILE", "FILTER", "FILTERING",
    "FINAL", "FINISH", "FIRST", "FIXED", "FLATTERN", "FLOAT", "FOR", "FORCE",
    "FOREIGN", "FORMAT", "FORWARD", "FOUND", "FREE", "FROM", "FULL", "FUNCTION",
    "FUNCTIONS",
    "GENERAL", "GENERATE", "GET", "GLOB", "GO", "GOTO", "GRANT", "GREATER",
    "GROUP", "GROUPING",
    "HANDLER", "HASH", "HAVE", "HAVING", "HEAP", "HIDDEN", "HOUR",
    "IDENTIFIED", "IF", "IGNORE", "IMMEDIATE", "IMPORT", "IN", "INCLUDING",
    "INCLUSIVE", "INCREMENT", "INCREMENTAL", "INDEX", "INDEXED", "INDEXES",
    "INDICATOR", "INFINITE", "INITIALLY", "INLINE", "INNER", "INNTER", "INOUT",
    "INPUT", "INSENSITIVE", "INSERT", "INSTEAD", "INT", "INTEGER", "INTERSECT",
    "INTERVAL", "INTO", "INVALIDATE", "IS", "ISOLATION", "ITEM", "ITEMS",
    "KEY", "KEYS",
    "LANGUAGE", "LARGE", "LAST", "LATERAL", "LEADING", "LIMIT", "LIST",
    "LOCAL", "LOWER", "MATCH", "MAX", "MAXLEN", "MERGE", "MIN", "MINUS",
    "MINUTE", "MODULE", "MONTH",
    "NAMES", "NATIONAL", "NATURAL", "NCHAR", "NEXT", "NO", "NONE", "NOT",
    "NULL", "NULLIF", "NUMBER", "NUMERIC",
    "OBJECT", "OF", "OFFLINE", "OFFSET", "OLD", "ON", "ONLINE", "ONLY",
    "OPAQUE", "OPEN", "OPERATOR", "OPTION", "OR", "ORDER", "ORDINALITY",
    "OTHER", "OTHERS", "OUT", "OUTER", "OUTPUT", "OVER", "OVERLAPS",
    "OVERRIDE",
    "OWNER", "PAD", "PARALLEL", "PARAMETER", "PARAMETERS", "PARTIAL",
    "PARTITION", "PARTITIONED", "PARTITIONS", "PATH", "PERCENT", "PERCENTILE",
    "PERMISSIONS", "PIPE", "PIPELINED", "PLAN", "POOL", "POSITION", "PRECISION",
    "PREPARE", "PRESERVE", "PRIMARY", "PRIOR", "PRIVATE", "PRIVILEGES",
    "PROCEDURE", "PROCESSED", "PROJECT", "PROJECTION", "PROPERTY", "PROVISIONING",
    "PUBLIC", "PUT",
    "QUERY", "QUIT",
    "RANGE", "RANK", "RAW", "READ", "READS", "REAL", "REBUILD", "RECORD",
    "RECURSIVE", "REDUCE", "REF", "REFERENCE", "REFERENCES", "REFERENCING",
    "REGEXP", "REINDEX", "RELATIVE", "RELEASE", "REMAINDER", "RENAME",
    "REPEAT", "REPLACE", "REQUEST", "RESET", "RESIGNAL", "RESTRICT", "RESULT",
    "RETURN", "RETURNING", "RETURNS", "REVERSE", "REVOKE", "RIGHT", "ROLE",
    "ROLES", "ROLLBACK", "ROLLUP", "ROUTINE", "ROW", "ROWS", "RULE",
    "SAVE", "SAVEPOINT", "SCAN", "SCHEMA", "SCOPE", "SCROLL", "SECOND",
    "SECTION", "SEGMENT", "SELECT", "SENSITIVE", "SEQUENCE", "SERIALIZABLE",
    "SESSION", "SET", "SETS", "SIGNAL", "SIMILAR", "SKIP", "SOME", "SOURCE",
    "SPACE", "SPECIFIC", "SPECIFICTYPE", "SPLIT", "SQL", "SQLCODE", "SQLERROR",
    "SQLEXCEPTION", "SQLSTATE", "SQLWARNING", "START", "STATE", "STATIC",
    "STATUS", "STORAGE", "STORE", "STORED", "STREAM", "STRING", "STRUCT",
    "STYLE", "SUB", "SUBMULTISET", "SUBPARTITION", "SUBSTRING", "SUBTYPE",
    "SUM", "SUPER", "SYMMETRIC", "SYNONYM", "SYSTEM",
    "TABLE", "TABLESAMPLE", "TEMP", "TEMPORARY", "TERMINATED", "TEXT",
    "THEN", "TIME", "TIMESTAMP", "TIMEZONE", "TINYINT", "TO", "TOKEN",
    "TOTAL", "TOUCH", "TRAILING", "TRANSACTION", "TRANSFORM", "TRANSLATE",
    "TRANSLATION", "TREAT", "TRIGGER", "TRIM", "TRUE", "TRUNCATE", "TTL",
    "TUPLE", "TYPE", "UNDER", "UNDO", "UNION", "UNIQUE", "UNIT", "UNKNOWN",
    "UNLOGGED", "UNNEST", "UNPROCESSED", "UNSIGNED", "UNTIL", "UPDATE",
    "UPPER", "URL", "USAGE", "USE", "USER", "USERS", "USING",
    "UUID",
    "VACUUM", "VALUE", "VALUED", "VALUES", "VARCHAR", "VARIABLE", "VARIANCE",
    "VARINT", "VARYING", "VIEW", "VIEWS", "VIRTUAL", "VOID",
    "WAIT", "WHEN", "WHENEVER", "WHERE", "WHILE", "WINDOW", "WITH", "WITHIN",
    "WITHOUT", "WORK", "WRAPPED", "WRITE",
    "YEAR", "ZONE",
    # Commonly conflicting attribute names
    "NAME", "STATUS", "TYPE", "ROLE", "DATA", "VALUE",
})
