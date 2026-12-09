"""
Snowflake Connector — uses PUT (stage upload) + COPY INTO for bulk loads.
This is the fastest Snowflake ingest method: PUT uploads to internal stage,
COPY INTO loads from stage into table at ~200MB/s per warehouse credit.
"""
import io
import os
import gzip
import tempfile
from typing import Any, Iterator, Optional

from loguru import logger

from .base import BaseConnector, ColumnMeta, ConnectionConfig, TableMeta


# Snowflake → Arrow/PG type map (for introspection)
SNOWFLAKE_TYPE_MAP = {
    "NUMBER":       "NUMERIC",
    "DECIMAL":      "NUMERIC",
    "NUMERIC":      "NUMERIC",
    "INT":          "BIGINT",
    "INTEGER":      "BIGINT",
    "BIGINT":       "BIGINT",
    "SMALLINT":     "INTEGER",
    "TINYINT":      "INTEGER",
    "BYTEINT":      "SMALLINT",
    "FLOAT":        "DOUBLE PRECISION",
    "FLOAT4":       "REAL",
    "FLOAT8":       "DOUBLE PRECISION",
    "DOUBLE":       "DOUBLE PRECISION",
    "REAL":         "REAL",
    "VARCHAR":      "VARCHAR",
    "CHAR":         "CHAR",
    "CHARACTER":    "CHAR",
    "STRING":       "TEXT",
    "TEXT":         "TEXT",
    "BINARY":       "BYTEA",
    "VARBINARY":    "BYTEA",
    "BOOLEAN":      "BOOLEAN",
    "DATE":         "DATE",
    "DATETIME":     "TIMESTAMP",
    "TIME":         "TIME",
    "TIMESTAMP":    "TIMESTAMP",
    "TIMESTAMP_LTZ":"TIMESTAMPTZ",
    "TIMESTAMP_NTZ":"TIMESTAMP",
    "TIMESTAMP_TZ": "TIMESTAMPTZ",
    "VARIANT":      "JSONB",
    "OBJECT":       "JSONB",
    "ARRAY":        "JSONB",
    "GEOGRAPHY":    "TEXT",
    "GEOMETRY":     "TEXT",
}


class SnowflakeConnector(BaseConnector):
    """
    Snowflake connector with PUT+COPY bulk load pipeline.

    Bulk load flow:
      1. Write data as gzip-compressed CSV to temp file
      2. PUT file to Snowflake internal stage (@~/{table}_stage/)
      3. COPY INTO target table from stage
      4. Remove stage files
    """

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        # Snowflake-specific extras: account, warehouse, role
        self._account   = config.extra_params.get("account", "")
        self._warehouse = config.extra_params.get("warehouse", "COMPUTE_WH")
        self._role      = config.extra_params.get("role", "")

    def connect(self) -> None:
        try:
            import snowflake.connector
        except ImportError:
            raise RuntimeError(
                "snowflake-connector-python not installed.\n"
                "Run: pip install snowflake-connector-python"
            )

        import snowflake.connector
        conn_params = {
            "account":   self._account,
            "user":      self.config.username,
            "password":  self.config.password,
            "database":  self.config.database,
            "schema":    self.config.schema or "PUBLIC",
            "warehouse": self._warehouse,
        }
        if self._role:
            conn_params["role"] = self._role

        self._conn = snowflake.connector.connect(**conn_params)
        logger.info(f"Snowflake connected: {self._account}/{self.config.database}")

    def disconnect(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        cur = self._conn.cursor()
        cur.execute(sql, params)
        return cur.fetchone()

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        cur = self._conn.cursor()
        cur.execute(sql, params)
        return cur.fetchall()

    def stream_rows(
        self,
        table: str,
        where: str,
        columns: list[str],
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[list[tuple]]:
        col_list = ", ".join(f'"{c}"' for c in columns)
        sql = f'SELECT {col_list} FROM {table} WHERE {where}'
        if order_by:
            sql += f" ORDER BY {order_by}"
        cur = self._conn.cursor()
        cur.execute(sql)
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            yield rows
        cur.close()

    def list_tables(self, schema: str = "PUBLIC") -> list[str]:
        rows = self.fetchall(
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' "
            "ORDER BY TABLE_NAME",
            (schema.upper(),),
        )
        return [r[0] for r in rows]

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        # Row count from INFORMATION_SCHEMA (stats-based, no COUNT(*))
        row = self.fetchone(
            "SELECT ROW_COUNT, BYTES FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
            (schema.upper(), table.upper()),
        )
        row_count = row[0] if row else 0
        size_bytes = row[1] if row else 0

        col_rows = self.fetchall(
            "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, "
            "NUMERIC_PRECISION, NUMERIC_SCALE, CHARACTER_MAXIMUM_LENGTH "
            "FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
            "ORDER BY ORDINAL_POSITION",
            (schema.upper(), table.upper()),
        )
        columns = [
            ColumnMeta(
                name=r[0], data_type=r[1], nullable=(r[2] == "YES"),
                precision=r[3], scale=r[4], length=r[5],
                is_primary_key=False,  # Snowflake has no enforced PKs
            )
            for r in col_rows
        ]
        return TableMeta(schema=schema, name=table,
                         row_count=row_count, size_bytes=size_bytes,
                         columns=columns)

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """
        Snowflake bulk load via PUT + COPY INTO.
        Step 1: Write chunks to gzip temp file
        Step 2: PUT to internal stage
        Step 3: COPY INTO table from stage
        Step 4: Clean up stage
        """
        stage_name = f"MIGRET_{table.upper()}_STAGE"
        cur = self._conn.cursor()

        # Create temp stage
        cur.execute(f'CREATE TEMPORARY STAGE IF NOT EXISTS "{stage_name}"')

        # Write to gzip temp file
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=".csv.gz", delete=False
        ) as f:
            tmp_path = f.name
            with gzip.open(f, "wt", encoding="utf-8") as gz:
                for chunk in data_iter:
                    gz.write(chunk.decode("utf-8", errors="replace"))

        try:
            # PUT to stage
            cur.execute(f"PUT 'file://{tmp_path}' @\"{stage_name}\" AUTO_COMPRESS=FALSE")
            logger.debug(f"Snowflake PUT complete: {tmp_path} → @{stage_name}")

            # COPY INTO table from stage
            col_list = ", ".join(f'"{c}"' for c in columns)
            copy_sql = f"""
                COPY INTO "{schema}"."{table}" ({col_list})
                FROM @"{stage_name}"
                FILE_FORMAT = (
                    TYPE = CSV
                    FIELD_DELIMITER = '\\t'
                    NULL_IF = ('\\\\N', 'NULL', '')
                    EMPTY_FIELD_AS_NULL = TRUE
                    COMPRESSION = GZIP
                )
                PURGE = TRUE
                ON_ERROR = CONTINUE
            """
            cur.execute(copy_sql)
            result = cur.fetchone()
            rows_loaded = result[3] if result else 0   # rows_loaded column
            logger.info(f"Snowflake COPY INTO complete: {rows_loaded:,} rows")
            return rows_loaded

        finally:
            os.unlink(tmp_path)
            cur.execute(f'DROP STAGE IF EXISTS "{stage_name}"')

    def table_exists(self, schema: str, table: str) -> bool:
        row = self.fetchone(
            "SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
            (schema.upper(), table.upper()),
        )
        return row is not None

    def create_table_from_ddl(self, ddl: str) -> None:
        self._conn.cursor().execute(ddl)

    def create_schema_if_not_exists(self, schema: str) -> None:
        self._conn.cursor().execute(
            f'CREATE SCHEMA IF NOT EXISTS "{schema}"'
        )
