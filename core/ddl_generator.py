"""
Smart DDL Generator — creates optimized target DDL from source metadata.

Supports Oracle, PostgreSQL, MySQL, MSSQL, Snowflake, BigQuery as target
dialects.  Handles AUTO_INCREMENT/SERIAL → identity/sequence, auto-suggests
indexes based on column naming conventions, generates comments, constraints,
and rollback (DROP) scripts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from loguru import logger

# ── Cross-dialect type mapping tables ─────────────────────────────────────
# Source DB type → per-target mapping.  Each inner dict maps
# normalised source type names to a target DDL type string.

# fmt: off
_TYPE_MAP: dict[str, dict[str, str]] = {

    # ─── Oracle source ───────────────────────────────────────────────────
    "oracle": {
        "postgres": {
            "NUMBER":              "NUMERIC",
            "INTEGER":             "INTEGER",
            "FLOAT":               "DOUBLE PRECISION",
            "BINARY_FLOAT":        "REAL",
            "BINARY_DOUBLE":       "DOUBLE PRECISION",
            "VARCHAR2":            "VARCHAR",
            "NVARCHAR2":           "VARCHAR",
            "CHAR":                "CHAR",
            "NCHAR":               "CHAR",
            "CLOB":                "TEXT",
            "NCLOB":               "TEXT",
            "BLOB":                "BYTEA",
            "RAW":                 "BYTEA",
            "LONG RAW":            "BYTEA",
            "LONG":                "TEXT",
            "DATE":                "TIMESTAMP",
            "TIMESTAMP":           "TIMESTAMP",
            "TIMESTAMP WITH TIME ZONE":       "TIMESTAMPTZ",
            "TIMESTAMP WITH LOCAL TIME ZONE": "TIMESTAMPTZ",
            "INTERVAL YEAR TO MONTH":         "INTERVAL",
            "INTERVAL DAY TO SECOND":         "INTERVAL",
            "XMLTYPE":             "JSONB",
            "BOOLEAN":             "BOOLEAN",
            "ROWID":               "TEXT",
            "UROWID":              "TEXT",
        },
        "mysql": {
            "NUMBER":              "DECIMAL",
            "INTEGER":             "INT",
            "FLOAT":               "DOUBLE",
            "BINARY_FLOAT":        "FLOAT",
            "BINARY_DOUBLE":       "DOUBLE",
            "VARCHAR2":            "VARCHAR(4000)",
            "NVARCHAR2":           "VARCHAR(4000)",
            "CHAR":                "CHAR",
            "NCHAR":               "CHAR",
            "CLOB":                "LONGTEXT",
            "NCLOB":               "LONGTEXT",
            "BLOB":                "LONGBLOB",
            "RAW":                 "VARBINARY(2000)",
            "DATE":                "DATETIME",
            "TIMESTAMP":           "DATETIME",
            "TIMESTAMP WITH TIME ZONE": "DATETIME",
            "BOOLEAN":             "TINYINT(1)",
            "XMLTYPE":             "LONGTEXT",
        },
        "mssql": {
            "NUMBER":              "NUMERIC",
            "INTEGER":             "INT",
            "FLOAT":               "FLOAT",
            "BINARY_FLOAT":        "REAL",
            "BINARY_DOUBLE":       "FLOAT",
            "VARCHAR2":            "NVARCHAR",
            "NVARCHAR2":           "NVARCHAR",
            "CHAR":                "NCHAR",
            "NCHAR":               "NCHAR",
            "CLOB":                "NVARCHAR(MAX)",
            "NCLOB":               "NVARCHAR(MAX)",
            "BLOB":                "VARBINARY(MAX)",
            "RAW":                 "VARBINARY",
            "DATE":                "DATETIME2",
            "TIMESTAMP":           "DATETIME2",
            "TIMESTAMP WITH TIME ZONE": "DATETIMEOFFSET",
            "BOOLEAN":             "BIT",
            "XMLTYPE":             "XML",
        },
        "snowflake": {
            "NUMBER":              "NUMBER",
            "INTEGER":             "INTEGER",
            "FLOAT":               "FLOAT",
            "BINARY_FLOAT":        "FLOAT",
            "BINARY_DOUBLE":       "FLOAT",
            "VARCHAR2":            "VARCHAR",
            "NVARCHAR2":           "VARCHAR",
            "CHAR":                "CHAR",
            "NCHAR":               "CHAR",
            "CLOB":                "TEXT",
            "NCLOB":               "TEXT",
            "BLOB":                "BINARY",
            "RAW":                 "BINARY",
            "DATE":                "TIMESTAMP_NTZ",
            "TIMESTAMP":           "TIMESTAMP_NTZ",
            "TIMESTAMP WITH TIME ZONE": "TIMESTAMP_TZ",
            "BOOLEAN":             "BOOLEAN",
            "XMLTYPE":             "VARIANT",
        },
        "bigquery": {
            "NUMBER":              "NUMERIC",
            "INTEGER":             "INT64",
            "FLOAT":               "FLOAT64",
            "BINARY_FLOAT":        "FLOAT64",
            "BINARY_DOUBLE":       "FLOAT64",
            "VARCHAR2":            "STRING",
            "NVARCHAR2":           "STRING",
            "CHAR":                "STRING",
            "NCHAR":               "STRING",
            "CLOB":                "STRING",
            "NCLOB":               "STRING",
            "BLOB":                "BYTES",
            "RAW":                 "BYTES",
            "DATE":                "DATETIME",
            "TIMESTAMP":           "DATETIME",
            "TIMESTAMP WITH TIME ZONE": "TIMESTAMP",
            "BOOLEAN":             "BOOL",
            "XMLTYPE":             "JSON",
        },
        "oracle": {  # identity mapping
            "NUMBER":              "NUMBER",
            "INTEGER":             "INTEGER",
            "FLOAT":               "FLOAT",
            "VARCHAR2":            "VARCHAR2",
            "CHAR":                "CHAR",
            "CLOB":                "CLOB",
            "BLOB":                "BLOB",
            "DATE":                "DATE",
            "TIMESTAMP":           "TIMESTAMP",
            "TIMESTAMP WITH TIME ZONE": "TIMESTAMP WITH TIME ZONE",
            "BOOLEAN":             "NUMBER(1)",
        },
    },

    # ─── PostgreSQL source ───────────────────────────────────────────────
    "postgres": {
        "oracle": {
            "SMALLINT":            "NUMBER(5)",
            "INTEGER":             "NUMBER(10)",
            "INT":                 "NUMBER(10)",
            "BIGINT":              "NUMBER(19)",
            "SERIAL":              "NUMBER(10)",
            "BIGSERIAL":           "NUMBER(19)",
            "NUMERIC":             "NUMBER",
            "DECIMAL":             "NUMBER",
            "REAL":                "BINARY_FLOAT",
            "DOUBLE PRECISION":    "BINARY_DOUBLE",
            "MONEY":               "NUMBER(19,4)",
            "VARCHAR":             "VARCHAR2",
            "CHARACTER VARYING":   "VARCHAR2",
            "CHAR":                "CHAR",
            "TEXT":                "CLOB",
            "BYTEA":               "BLOB",
            "BOOLEAN":             "NUMBER(1)",
            "DATE":                "DATE",
            "TIMESTAMP":           "TIMESTAMP",
            "TIMESTAMPTZ":         "TIMESTAMP WITH TIME ZONE",
            "UUID":                "VARCHAR2(36)",
            "JSON":                "CLOB",
            "JSONB":               "CLOB",
            "XML":                 "XMLTYPE",
        },
        "mysql": {
            "SMALLINT":            "SMALLINT",
            "INTEGER":             "INT",
            "INT":                 "INT",
            "BIGINT":              "BIGINT",
            "SERIAL":              "INT AUTO_INCREMENT",
            "BIGSERIAL":           "BIGINT AUTO_INCREMENT",
            "NUMERIC":             "DECIMAL",
            "REAL":                "FLOAT",
            "DOUBLE PRECISION":    "DOUBLE",
            "MONEY":               "DECIMAL(19,4)",
            "VARCHAR":             "VARCHAR",
            "TEXT":                "LONGTEXT",
            "BYTEA":               "LONGBLOB",
            "BOOLEAN":             "TINYINT(1)",
            "DATE":                "DATE",
            "TIMESTAMP":           "DATETIME",
            "TIMESTAMPTZ":         "DATETIME",
            "UUID":                "VARCHAR(36)",
            "JSON":                "JSON",
            "JSONB":               "JSON",
        },
        "mssql": {
            "SMALLINT":            "SMALLINT",
            "INTEGER":             "INT",
            "INT":                 "INT",
            "BIGINT":              "BIGINT",
            "SERIAL":              "INT IDENTITY(1,1)",
            "BIGSERIAL":           "BIGINT IDENTITY(1,1)",
            "NUMERIC":             "NUMERIC",
            "REAL":                "REAL",
            "DOUBLE PRECISION":    "FLOAT",
            "VARCHAR":             "NVARCHAR",
            "TEXT":                "NVARCHAR(MAX)",
            "BYTEA":               "VARBINARY(MAX)",
            "BOOLEAN":             "BIT",
            "DATE":                "DATE",
            "TIMESTAMP":           "DATETIME2",
            "TIMESTAMPTZ":         "DATETIMEOFFSET",
            "UUID":                "UNIQUEIDENTIFIER",
            "JSON":                "NVARCHAR(MAX)",
            "JSONB":               "NVARCHAR(MAX)",
        },
        "snowflake": {
            "SMALLINT":            "SMALLINT",
            "INTEGER":             "INTEGER",
            "INT":                 "INTEGER",
            "BIGINT":              "BIGINT",
            "SERIAL":              "INTEGER AUTOINCREMENT",
            "BIGSERIAL":           "BIGINT AUTOINCREMENT",
            "NUMERIC":             "NUMBER",
            "REAL":                "FLOAT",
            "DOUBLE PRECISION":    "FLOAT",
            "VARCHAR":             "VARCHAR",
            "TEXT":                "TEXT",
            "BYTEA":               "BINARY",
            "BOOLEAN":             "BOOLEAN",
            "DATE":                "DATE",
            "TIMESTAMP":           "TIMESTAMP_NTZ",
            "TIMESTAMPTZ":         "TIMESTAMP_TZ",
            "UUID":                "VARCHAR(36)",
            "JSON":                "VARIANT",
            "JSONB":               "VARIANT",
        },
        "bigquery": {
            "SMALLINT":            "INT64",
            "INTEGER":             "INT64",
            "INT":                 "INT64",
            "BIGINT":              "INT64",
            "SERIAL":              "INT64",
            "BIGSERIAL":           "INT64",
            "NUMERIC":             "NUMERIC",
            "REAL":                "FLOAT64",
            "DOUBLE PRECISION":    "FLOAT64",
            "VARCHAR":             "STRING",
            "TEXT":                "STRING",
            "BYTEA":               "BYTES",
            "BOOLEAN":             "BOOL",
            "DATE":                "DATE",
            "TIMESTAMP":           "DATETIME",
            "TIMESTAMPTZ":         "TIMESTAMP",
            "UUID":                "STRING",
            "JSON":                "JSON",
            "JSONB":               "JSON",
        },
        "postgres": {  # identity
            "SMALLINT":            "SMALLINT",
            "INTEGER":             "INTEGER",
            "INT":                 "INTEGER",
            "BIGINT":              "BIGINT",
            "SERIAL":              "SERIAL",
            "BIGSERIAL":           "BIGSERIAL",
            "NUMERIC":             "NUMERIC",
            "REAL":                "REAL",
            "DOUBLE PRECISION":    "DOUBLE PRECISION",
            "VARCHAR":             "VARCHAR",
            "TEXT":                "TEXT",
            "BYTEA":               "BYTEA",
            "BOOLEAN":             "BOOLEAN",
            "DATE":                "DATE",
            "TIMESTAMP":           "TIMESTAMP",
            "TIMESTAMPTZ":         "TIMESTAMPTZ",
            "UUID":                "UUID",
            "JSON":                "JSONB",
            "JSONB":               "JSONB",
        },
    },

    # ─── MySQL source ─────────────────────────────────────────────────────
    "mysql": {
        "postgres": {
            "TINYINT":             "SMALLINT",
            "SMALLINT":            "SMALLINT",
            "MEDIUMINT":           "INTEGER",
            "INT":                 "INTEGER",
            "BIGINT":              "BIGINT",
            "DECIMAL":             "NUMERIC",
            "FLOAT":               "REAL",
            "DOUBLE":              "DOUBLE PRECISION",
            "VARCHAR":             "VARCHAR",
            "TINYTEXT":            "TEXT",
            "TEXT":                "TEXT",
            "MEDIUMTEXT":          "TEXT",
            "LONGTEXT":            "TEXT",
            "CHAR":                "CHAR",
            "TINYBLOB":            "BYTEA",
            "BLOB":                "BYTEA",
            "MEDIUMBLOB":          "BYTEA",
            "LONGBLOB":            "BYTEA",
            "BINARY":              "BYTEA",
            "VARBINARY":           "BYTEA",
            "TINYINT(1)":          "BOOLEAN",
            "DATE":                "DATE",
            "DATETIME":            "TIMESTAMP",
            "TIMESTAMP":           "TIMESTAMPTZ",
            "TIME":                "TIME",
            "YEAR":                "SMALLINT",
            "JSON":                "JSONB",
            "ENUM":                "VARCHAR(255)",
            "SET":                 "TEXT",
        },
        "oracle": {
            "TINYINT":             "NUMBER(3)",
            "SMALLINT":            "NUMBER(5)",
            "MEDIUMINT":           "NUMBER(7)",
            "INT":                 "NUMBER(10)",
            "BIGINT":              "NUMBER(19)",
            "DECIMAL":             "NUMBER",
            "FLOAT":               "BINARY_FLOAT",
            "DOUBLE":              "BINARY_DOUBLE",
            "VARCHAR":             "VARCHAR2",
            "TEXT":                "CLOB",
            "LONGTEXT":            "CLOB",
            "CHAR":                "CHAR",
            "BLOB":                "BLOB",
            "LONGBLOB":            "BLOB",
            "TINYINT(1)":          "NUMBER(1)",
            "DATE":                "DATE",
            "DATETIME":            "TIMESTAMP",
            "JSON":                "CLOB",
        },
    },

    # ─── MSSQL source ─────────────────────────────────────────────────────
    "mssql": {
        "postgres": {
            "TINYINT":             "SMALLINT",
            "SMALLINT":            "SMALLINT",
            "INT":                 "INTEGER",
            "BIGINT":              "BIGINT",
            "NUMERIC":             "NUMERIC",
            "DECIMAL":             "NUMERIC",
            "REAL":                "REAL",
            "FLOAT":               "DOUBLE PRECISION",
            "MONEY":               "NUMERIC(19,4)",
            "SMALLMONEY":          "NUMERIC(10,4)",
            "NCHAR":               "CHAR",
            "CHAR":                "CHAR",
            "VARCHAR":             "VARCHAR",
            "NVARCHAR":            "VARCHAR",
            "TEXT":                "TEXT",
            "NTEXT":               "TEXT",
            "BINARY":              "BYTEA",
            "VARBINARY":           "BYTEA",
            "IMAGE":               "BYTEA",
            "BIT":                 "BOOLEAN",
            "DATE":                "DATE",
            "TIME":                "TIME",
            "DATETIME":            "TIMESTAMP",
            "DATETIME2":           "TIMESTAMP",
            "DATETIMEOFFSET":      "TIMESTAMPTZ",
            "SMALLDATETIME":       "TIMESTAMP",
            "UNIQUEIDENTIFIER":    "UUID",
            "XML":                 "TEXT",
        },
    },
}
# fmt: on

# ── Auto-index name patterns ───────────────────────────────────────────────

_INDEX_SUFFIXES = (
    "_id", "_key", "_code", "_num", "_no",
    "_date", "_at", "_on", "_time",
    "_status", "_type", "_flag", "_ref",
    "_email", "_phone", "_zip", "_postal",
)


# ── Dataclasses ────────────────────────────────────────────────────────────

@dataclass
class GeneratedDDL:
    """All DDL statements generated for one table."""
    table_name: str
    target_db_type: str
    create_table_sql: str
    drop_table_sql: str
    create_index_sqls: list[str] = field(default_factory=list)
    create_sequence_sqls: list[str] = field(default_factory=list)
    add_pk_sql: str = ""
    add_fk_sqls: list[str] = field(default_factory=list)
    add_comment_sqls: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def full_script(self) -> str:
        """Return all SQL statements concatenated in execution order."""
        parts: list[str] = [
            f"-- DDL for {self.table_name} → {self.target_db_type}",
            "",
        ]

        if self.create_sequence_sqls:
            parts.append("-- Sequences")
            parts.extend(self.create_sequence_sqls)
            parts.append("")

        parts.append("-- Table")
        parts.append(self.create_table_sql)
        parts.append("")

        if self.add_pk_sql:
            parts.append("-- Primary Key")
            parts.append(self.add_pk_sql)
            parts.append("")

        if self.create_index_sqls:
            parts.append("-- Indexes")
            parts.extend(self.create_index_sqls)
            parts.append("")

        if self.add_fk_sqls:
            parts.append("-- Foreign Keys")
            parts.extend(self.add_fk_sqls)
            parts.append("")

        if self.add_comment_sqls:
            parts.append("-- Comments")
            parts.extend(self.add_comment_sqls)
            parts.append("")

        if self.warnings:
            parts.append("-- Warnings")
            parts.extend(f"-- WARNING: {w}" for w in self.warnings)

        return "\n".join(parts)


# ── DDLGenerator ──────────────────────────────────────────────────────────

class DDLGenerator:
    """
    Generates optimized DDL for any supported target database from
    source table metadata (FullTableMeta or TableMeta objects).
    """

    _DIALECTS = {"oracle", "postgres", "mysql", "mssql", "snowflake", "bigquery"}

    def __init__(self, source_db_type: str = "", target_db_type: str = "",
                 *, source_dialect: str = "", target_dialect: str = ""):
        """
        Parameters
        ----------
        source_db_type : str
            e.g. 'oracle', 'postgres', 'mysql', 'mssql'
            (also accepted as keyword *source_dialect*)
        target_db_type : str
            e.g. 'oracle', 'postgres', 'mysql', 'mssql', 'snowflake', 'bigquery'
            (also accepted as keyword *target_dialect*)
        """
        src = source_db_type or source_dialect
        tgt = target_db_type or target_dialect
        self._src = src.lower()
        self._tgt = tgt.lower()
        if self._tgt not in self._DIALECTS:
            raise ValueError(
                f"Unsupported target DB: '{target_db_type}'. "
                f"Supported: {sorted(self._DIALECTS)}"
            )
        logger.debug(f"DDLGenerator: {self._src} → {self._tgt}")

    # ── Public API ──────────────────────────────────────────────────────────

    def generate(self, table_meta, target_schema: Optional[str] = None) -> GeneratedDDL:
        """
        Generate DDL for a single table.

        Parameters
        ----------
        table_meta : TableMeta | FullTableMeta
            Source table metadata object.
        target_schema : str, optional
            Override schema/owner for generated DDL.

        Returns
        -------
        GeneratedDDL
        """
        schema = target_schema or getattr(table_meta, "schema", None) or ""
        dispatch = {
            "oracle":    self._generate_for_oracle,
            "postgres":  self._generate_for_postgres,
            "mysql":     self._generate_for_mysql,
            "mssql":     self._generate_for_mssql,
            "snowflake": self._generate_for_snowflake,
            "bigquery":  self._generate_for_bigquery,
        }
        fn = dispatch[self._tgt]
        result = fn(table_meta, schema)
        logger.debug(
            f"Generated DDL for {table_meta.name} → {self._tgt}"
            f"  warnings={len(result.warnings)}"
        )
        return result

    def generate_batch(
        self,
        tables: list,
        target_schema: Optional[str] = None,
    ) -> list[GeneratedDDL]:
        """
        Generate DDL for multiple tables.

        Returns list of GeneratedDDL objects in the same order as input.
        """
        results = []
        for meta in tables:
            try:
                results.append(self.generate(meta, target_schema))
            except Exception as exc:
                logger.error(f"DDL generation failed for {meta.name}: {exc}")
        return results

    # ── Convenience / compatibility methods ─────────────────────────────────

    def create_table(self, table_meta, target_schema: Optional[str] = None) -> str:
        """
        Generate CREATE TABLE DDL and return it as a plain string.

        This is a thin wrapper around :meth:`generate` that returns only the
        ``create_table_sql`` portion of the result.
        """
        result = self.generate(table_meta, target_schema)
        return result.create_table_sql

    def create_index(
        self,
        table_name: str,
        index_name: str,
        columns: list[str],
        unique: bool = False,
        schema: str = "",
    ) -> str:
        """
        Generate a single CREATE INDEX statement.

        Parameters
        ----------
        table_name : str
            Target table name.
        index_name : str
            Name for the index.
        columns : list[str]
            Column names to include in the index.
        unique : bool
            If *True*, generate a UNIQUE index.
        schema : str, optional
            Schema / owner qualifier.
        """
        dialect = self._tgt
        qualified = (
            f'{self._quote_col(dialect, schema)}.{self._quote_col(dialect, table_name)}'
            if schema
            else self._quote_col(dialect, table_name)
        )
        col_list = ", ".join(self._quote_col(dialect, c) for c in columns)
        unique_kw = "UNIQUE " if unique else ""
        return f"CREATE {unique_kw}INDEX {index_name} ON {qualified} ({col_list});"

    def generate_schema_ddl(
        self,
        tables: list,
        target_schema: Optional[str] = None,
    ) -> list[str]:
        """
        Generate CREATE TABLE DDL for every table and return a list of SQL
        strings (one per table, in the same order as *tables*).
        """
        return [self.create_table(t, target_schema) for t in tables]

    # ── Per-dialect generators ───────────────────────────────────────────────

    def _generate_for_postgres(self, meta, schema: str) -> GeneratedDDL:
        """Generate PostgreSQL DDL."""
        tbl = meta.name
        qualified = f'"{schema}"."{tbl}"' if schema else f'"{tbl}"'
        warnings: list[str] = []
        sequences: list[str] = []
        pk_cols = getattr(meta, "primary_key", [])

        col_lines = []
        for col in meta.columns:
            mapped = self._map_type(col, "postgres")
            null_kw = "" if getattr(col, "nullable", True) else " NOT NULL"
            default_expr = self._get_default(meta, col, "postgres")

            # Handle serial/auto-increment
            if self._is_auto_increment(col):
                if "BIGINT" in mapped.upper() or "BIGSERIAL" in mapped.upper():
                    col_type = "BIGSERIAL"
                else:
                    col_type = "SERIAL"
            else:
                col_type = mapped

            col_lines.append(
                f"    {self._quote_col('postgres', col.name)} {col_type}"
                f"{default_expr}{null_kw}"
            )

        if pk_cols:
            pk_list = ", ".join(self._quote_col("postgres", c) for c in pk_cols)
            col_lines.append(f"    CONSTRAINT pk_{tbl} PRIMARY KEY ({pk_list})")

        # Unique constraints
        for uc in getattr(meta, "unique_constraints", []):
            uc_cols = ", ".join(self._quote_col("postgres", c) for c in uc.columns)
            col_lines.append(
                f"    CONSTRAINT {uc.name} UNIQUE ({uc_cols})"
            )

        create_sql = (
            f"CREATE TABLE IF NOT EXISTS {qualified} (\n"
            + ",\n".join(col_lines)
            + "\n);"
        )
        drop_sql = f"DROP TABLE IF EXISTS {qualified} CASCADE;"

        # Indexes
        index_sqls = self._build_index_sqls("postgres", meta, schema)

        # FKs
        fk_sqls = self._build_fk_sqls("postgres", meta, schema)

        # Comments
        comment_sqls = self._build_comment_sqls("postgres", meta, schema)

        return GeneratedDDL(
            table_name=tbl,
            target_db_type="postgres",
            create_table_sql=create_sql,
            drop_table_sql=drop_sql,
            create_index_sqls=index_sqls,
            create_sequence_sqls=sequences,
            add_pk_sql="",
            add_fk_sqls=fk_sqls,
            add_comment_sqls=comment_sqls,
            warnings=warnings,
        )

    def _generate_for_oracle(self, meta, schema: str) -> GeneratedDDL:
        """Generate Oracle DDL."""
        tbl = meta.name
        qualified = f'"{schema}"."{tbl}"' if schema else f'"{tbl}"'
        warnings: list[str] = []
        sequences: list[str] = []
        pk_cols = getattr(meta, "primary_key", [])

        col_lines = []
        for col in meta.columns:
            mapped = self._map_type(col, "oracle")
            null_kw = "" if getattr(col, "nullable", True) else " NOT NULL"

            if self._is_auto_increment(col):
                # Oracle 12c+ identity column
                col_lines.append(
                    f"    {self._quote_col('oracle', col.name)} {mapped}"
                    f" GENERATED ALWAYS AS IDENTITY{null_kw}"
                )
                # Also provide a sequence for backward-compat (<12c)
                seq_name = f"seq_{tbl}_{col.name}"
                if schema:
                    seq_name = f'"{schema}"."{seq_name}"'
                sequences.append(
                    f"CREATE SEQUENCE {seq_name} START WITH 1 INCREMENT BY 1 NOCACHE NOCYCLE;"
                )
                warnings.append(
                    f"Column {col.name}: GENERATED ALWAYS AS IDENTITY requires Oracle 12c+. "
                    "A companion sequence is also provided for compatibility."
                )
            else:
                col_lines.append(
                    f"    {self._quote_col('oracle', col.name)} {mapped}{null_kw}"
                )

        create_sql = (
            f"CREATE TABLE {qualified} (\n"
            + ",\n".join(col_lines)
            + "\n);"
        )
        drop_sql = f"DROP TABLE {qualified} CASCADE CONSTRAINTS;"

        pk_sql = ""
        if pk_cols:
            pk_list = ", ".join(self._quote_col("oracle", c) for c in pk_cols)
            pk_sql = (
                f"ALTER TABLE {qualified}\n"
                f"ADD CONSTRAINT pk_{tbl} PRIMARY KEY ({pk_list});"
            )

        index_sqls = self._build_index_sqls("oracle", meta, schema)
        fk_sqls    = self._build_fk_sqls("oracle", meta, schema)
        comment_sqls = self._build_comment_sqls("oracle", meta, schema)

        return GeneratedDDL(
            table_name=tbl,
            target_db_type="oracle",
            create_table_sql=create_sql,
            drop_table_sql=drop_sql,
            create_index_sqls=index_sqls,
            create_sequence_sqls=sequences,
            add_pk_sql=pk_sql,
            add_fk_sqls=fk_sqls,
            add_comment_sqls=comment_sqls,
            warnings=warnings,
        )

    def _generate_for_mysql(self, meta, schema: str) -> GeneratedDDL:
        """Generate MySQL DDL."""
        tbl = meta.name
        db_part = f"`{schema}`." if schema else ""
        qualified = f"{db_part}`{tbl}`"
        warnings: list[str] = []
        pk_cols = getattr(meta, "primary_key", [])

        col_lines = []
        for col in meta.columns:
            mapped = self._map_type(col, "mysql")
            null_kw = " NULL" if getattr(col, "nullable", True) else " NOT NULL"

            if self._is_auto_increment(col):
                mapped_base = mapped.split()[0]  # strip any trailing keywords
                col_lines.append(
                    f"    `{col.name}` {mapped_base} NOT NULL AUTO_INCREMENT"
                )
            else:
                col_lines.append(f"    `{col.name}` {mapped}{null_kw}")

        if pk_cols:
            pk_list = ", ".join(f"`{c}`" for c in pk_cols)
            col_lines.append(f"    PRIMARY KEY ({pk_list})")

        # Unique constraints
        for uc in getattr(meta, "unique_constraints", []):
            uc_cols = ", ".join(f"`{c}`" for c in uc.columns)
            col_lines.append(f"    UNIQUE KEY `{uc.name}` ({uc_cols})")

        create_sql = (
            f"CREATE TABLE IF NOT EXISTS {qualified} (\n"
            + ",\n".join(col_lines)
            + "\n) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;"
        )
        drop_sql = f"DROP TABLE IF EXISTS {qualified};"

        index_sqls   = self._build_index_sqls("mysql", meta, schema)
        fk_sqls      = self._build_fk_sqls("mysql", meta, schema)
        comment_sqls = self._build_comment_sqls("mysql", meta, schema)

        return GeneratedDDL(
            table_name=tbl,
            target_db_type="mysql",
            create_table_sql=create_sql,
            drop_table_sql=drop_sql,
            create_index_sqls=index_sqls,
            create_sequence_sqls=[],
            add_pk_sql="",
            add_fk_sqls=fk_sqls,
            add_comment_sqls=comment_sqls,
            warnings=warnings,
        )

    def _generate_for_mssql(self, meta, schema: str) -> GeneratedDDL:
        """Generate Microsoft SQL Server DDL."""
        tbl = meta.name
        schema_part = f"[{schema}]." if schema else ""
        qualified = f"{schema_part}[{tbl}]"
        warnings: list[str] = []
        pk_cols = getattr(meta, "primary_key", [])

        col_lines = []
        for col in meta.columns:
            mapped = self._map_type(col, "mssql")
            null_kw = " NULL" if getattr(col, "nullable", True) else " NOT NULL"

            if self._is_auto_increment(col):
                col_lines.append(
                    f"    [{col.name}] {mapped} IDENTITY(1,1) NOT NULL"
                )
            else:
                col_lines.append(f"    [{col.name}] {mapped}{null_kw}")

        if pk_cols:
            pk_list = ", ".join(f"[{c}]" for c in pk_cols)
            col_lines.append(
                f"    CONSTRAINT [pk_{tbl}] PRIMARY KEY CLUSTERED ({pk_list})"
            )

        create_sql = (
            f"IF NOT EXISTS (SELECT * FROM sys.objects WHERE object_id = "
            f"OBJECT_ID(N'{qualified}') AND type = N'U')\n"
            f"CREATE TABLE {qualified} (\n"
            + ",\n".join(col_lines)
            + "\n);"
        )
        drop_sql = f"IF OBJECT_ID('{qualified}', 'U') IS NOT NULL DROP TABLE {qualified};"

        index_sqls   = self._build_index_sqls("mssql", meta, schema)
        fk_sqls      = self._build_fk_sqls("mssql", meta, schema)
        comment_sqls = self._build_comment_sqls("mssql", meta, schema)

        return GeneratedDDL(
            table_name=tbl,
            target_db_type="mssql",
            create_table_sql=create_sql,
            drop_table_sql=drop_sql,
            create_index_sqls=index_sqls,
            create_sequence_sqls=[],
            add_pk_sql="",
            add_fk_sqls=fk_sqls,
            add_comment_sqls=comment_sqls,
            warnings=warnings,
        )

    def _generate_for_snowflake(self, meta, schema: str) -> GeneratedDDL:
        """Generate Snowflake DDL."""
        tbl = meta.name.upper()
        schema_part = f"{schema.upper()}." if schema else ""
        qualified = f"{schema_part}{tbl}"
        warnings: list[str] = []
        pk_cols = getattr(meta, "primary_key", [])

        col_lines = []
        for col in meta.columns:
            mapped = self._map_type(col, "snowflake")
            null_kw = "" if getattr(col, "nullable", True) else " NOT NULL"

            if self._is_auto_increment(col):
                col_lines.append(
                    f"    {col.name.upper()} {mapped} AUTOINCREMENT{null_kw}"
                )
            else:
                col_lines.append(
                    f"    {col.name.upper()} {mapped}{null_kw}"
                )

        if pk_cols:
            pk_list = ", ".join(c.upper() for c in pk_cols)
            col_lines.append(f"    PRIMARY KEY ({pk_list})")

        create_sql = (
            f"CREATE TABLE IF NOT EXISTS {qualified} (\n"
            + ",\n".join(col_lines)
            + "\n)\nDATA_RETENTION_TIME_IN_DAYS = 7;"
        )
        drop_sql = f"DROP TABLE IF EXISTS {qualified};"

        index_sqls = []  # Snowflake doesn't have user-created indexes
        warnings.append(
            "Snowflake does not support user-defined indexes; "
            "micro-partition pruning is automatic."
        )

        fk_sqls      = self._build_fk_sqls("snowflake", meta, schema)
        comment_sqls = self._build_comment_sqls("snowflake", meta, schema)

        return GeneratedDDL(
            table_name=tbl,
            target_db_type="snowflake",
            create_table_sql=create_sql,
            drop_table_sql=drop_sql,
            create_index_sqls=index_sqls,
            create_sequence_sqls=[],
            add_pk_sql="",
            add_fk_sqls=fk_sqls,
            add_comment_sqls=comment_sqls,
            warnings=warnings,
        )

    def _generate_for_bigquery(self, meta, schema: str) -> GeneratedDDL:
        """Generate BigQuery DDL (dataset.table syntax)."""
        tbl = meta.name
        dataset_part = f"`{schema}`." if schema else ""
        qualified = f"{dataset_part}`{tbl}`"
        warnings: list[str] = []
        pk_cols = getattr(meta, "primary_key", [])

        col_lines = []
        for col in meta.columns:
            mapped = self._map_type(col, "bigquery")
            # BigQuery: NOT NULL via mode, not inline
            mode = "NOT NULL" if not getattr(col, "nullable", True) else ""
            comment = getattr(col, "comment", "")
            options = f" OPTIONS(description='{comment}')" if comment else ""
            col_lines.append(f"    `{col.name}` {mapped} {mode}{options}".rstrip())

        pk_hint = ""
        if pk_cols:
            pk_list = ", ".join(f"`{c}`" for c in pk_cols)
            pk_hint = f"\n    PRIMARY KEY ({pk_list}) NOT ENFORCED"

        partition_hint = self._bq_partition_hint(meta)
        cluster_hint   = self._bq_cluster_hint(meta)

        create_sql = (
            f"CREATE TABLE IF NOT EXISTS {qualified} (\n"
            + ",\n".join(col_lines)
            + (f",{pk_hint}" if pk_hint else "")
            + "\n)"
            + (f"\nPARTITION BY {partition_hint}" if partition_hint else "")
            + (f"\nCLUSTER BY {cluster_hint}" if cluster_hint else "")
            + ";"
        )
        drop_sql = f"DROP TABLE IF EXISTS {qualified};"

        warnings.append(
            "BigQuery PKs are NOT ENFORCED; data integrity must be managed at ingest time."
        )
        warnings.append(
            "BigQuery does not support traditional indexes; "
            "use PARTITION BY and CLUSTER BY for performance."
        )

        return GeneratedDDL(
            table_name=tbl,
            target_db_type="bigquery",
            create_table_sql=create_sql,
            drop_table_sql=drop_sql,
            create_index_sqls=[],
            create_sequence_sqls=[],
            add_pk_sql="",
            add_fk_sqls=[],
            add_comment_sqls=[],
            warnings=warnings,
        )

    # ── Type mapping ─────────────────────────────────────────────────────────

    def _map_type(self, col_meta, target_db: str) -> str:
        """
        Map a source column's data_type to the appropriate target DDL type string.
        Falls back to TEXT/NVARCHAR(MAX)/CLOB etc. if no mapping is found.
        """
        raw = col_meta.data_type.strip().upper()
        base = raw.split("(")[0].strip()

        src_map = _TYPE_MAP.get(self._src, {})
        tgt_map = src_map.get(target_db, {})

        # Exact match
        mapped = tgt_map.get(raw) or tgt_map.get(base)

        # Prefix match (e.g. "TIMESTAMP(6)" → match "TIMESTAMP")
        if not mapped:
            for key, val in tgt_map.items():
                if raw.startswith(key):
                    mapped = val
                    break

        if not mapped:
            mapped = _safe_fallback(target_db)
            logger.warning(
                f"No type mapping for {self._src}.{raw} → {target_db}; "
                f"using fallback {mapped}"
            )

        # Preserve length/precision for character types
        _len_types = {
            "VARCHAR", "VARCHAR2", "NVARCHAR", "NVARCHAR2", "CHAR", "NCHAR",
            "NUMERIC", "NUMBER", "DECIMAL",
        }
        mapped_base = mapped.split("(")[0].strip()
        if "(" in raw and mapped_base in _len_types and "(" not in mapped:
            suffix = raw[raw.index("("):]
            mapped = mapped_base + suffix

        return mapped

    # ── Index / FK / Comment builders ────────────────────────────────────────

    def _suggest_indexes(self, meta) -> list[str]:
        """
        Return column names that should be indexed based on naming conventions.

        Columns whose names end with common index-worthy suffixes are included.
        Primary key columns are excluded (already indexed).
        """
        pk_set = set(c.upper() for c in getattr(meta, "primary_key", []))
        candidates = []
        for col in meta.columns:
            col_lower = col.name.lower()
            if col.name.upper() in pk_set:
                continue
            for suffix in _INDEX_SUFFIXES:
                if col_lower.endswith(suffix):
                    candidates.append(col.name)
                    break
        return candidates

    def _build_index_sqls(self, dialect: str, meta, schema: str) -> list[str]:
        """Build CREATE INDEX statements for existing and suggested indexes."""
        sqls: list[str] = []
        tbl = meta.name
        schema_prefix = self._schema_prefix(dialect, schema)
        qualified = f"{schema_prefix}{self._quote_tbl(dialect, tbl)}"

        # Explicit indexes from metadata
        for idx in getattr(meta, "indexes", []):
            if getattr(idx, "is_primary", False):
                continue  # PK index is covered by the CREATE TABLE / ALTER TABLE
            unique_kw = "UNIQUE " if getattr(idx, "is_unique", False) else ""
            cols = ", ".join(
                self._quote_col(dialect, c) for c in getattr(idx, "columns", [])
            )
            if not cols:
                continue
            if dialect == "mssql":
                sqls.append(
                    f"CREATE {unique_kw}INDEX [{idx.name}] ON {qualified} ({cols});"
                )
            elif dialect == "mysql":
                sqls.append(
                    f"CREATE {unique_kw}INDEX `{idx.name}` ON {qualified} ({cols});"
                )
            elif dialect in ("postgres", "snowflake"):
                sqls.append(
                    f"CREATE {unique_kw}INDEX IF NOT EXISTS "
                    f"{self._quote_col(dialect, idx.name)} ON {qualified} ({cols});"
                )
            elif dialect == "oracle":
                sqls.append(
                    f"CREATE {unique_kw}INDEX {schema + '.' if schema else ''}"
                    f'{idx.name} ON {qualified} ({cols});'
                )

        # Suggested indexes (if no explicit indexes provided for those columns)
        existing_cols = set()
        for idx in getattr(meta, "indexes", []):
            for c in getattr(idx, "columns", []):
                existing_cols.add(c.upper())

        for col_name in self._suggest_indexes(meta):
            if col_name.upper() in existing_cols:
                continue
            idx_name = f"idx_{tbl[:20]}_{col_name[:20]}"
            col_q = self._quote_col(dialect, col_name)
            if dialect in ("postgres", "snowflake"):
                sqls.append(
                    f"CREATE INDEX IF NOT EXISTS {idx_name} ON {qualified} ({col_q});"
                )
            elif dialect == "mysql":
                sqls.append(
                    f"CREATE INDEX `{idx_name}` ON {qualified} ({col_q});"
                )
            elif dialect == "oracle":
                sqls.append(
                    f"CREATE INDEX {schema + '.' if schema else ''}"
                    f"{idx_name} ON {qualified} ({col_q});"
                )
            elif dialect == "mssql":
                sqls.append(
                    f"CREATE INDEX [{idx_name}] ON {qualified} ({col_q});"
                )

        return sqls

    def _build_fk_sqls(self, dialect: str, meta, schema: str) -> list[str]:
        """Build ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY statements."""
        sqls: list[str] = []
        tbl = meta.name
        schema_prefix = self._schema_prefix(dialect, schema)
        qualified = f"{schema_prefix}{self._quote_tbl(dialect, tbl)}"

        for fk in getattr(meta, "foreign_keys", []):
            src_cols = ", ".join(self._quote_col(dialect, c) for c in fk.columns)
            ref_schema = getattr(fk, "ref_schema", schema) or schema
            ref_tbl = fk.ref_table
            ref_cols = ", ".join(self._quote_col(dialect, c) for c in fk.ref_columns)
            ref_prefix = self._schema_prefix(dialect, ref_schema)
            ref_qualified = f"{ref_prefix}{self._quote_tbl(dialect, ref_tbl)}"

            on_del = getattr(fk, "on_delete", "NO ACTION")
            on_upd = getattr(fk, "on_update", "NO ACTION")

            if dialect == "bigquery":
                sqls.append(
                    f"-- FK {fk.name}: BigQuery FKs are not enforced and omitted from DDL."
                )
                continue

            sqls.append(
                f"ALTER TABLE {qualified}\n"
                f"ADD CONSTRAINT {self._quote_col(dialect, fk.name)}\n"
                f"  FOREIGN KEY ({src_cols})\n"
                f"  REFERENCES {ref_qualified} ({ref_cols})\n"
                f"  ON DELETE {on_del} ON UPDATE {on_upd};"
            )

        return sqls

    def _build_comment_sqls(self, dialect: str, meta, schema: str) -> list[str]:
        """Build COMMENT ON TABLE / COLUMN statements."""
        sqls: list[str] = []
        tbl = meta.name
        schema_prefix = self._schema_prefix(dialect, schema)
        qualified = f"{schema_prefix}{self._quote_tbl(dialect, tbl)}"

        tbl_comment = getattr(meta, "table_comment", "") or ""
        col_comments = getattr(meta, "column_comments", {}) or {}

        if dialect in ("postgres", "oracle"):
            if tbl_comment:
                safe = tbl_comment.replace("'", "''")
                sqls.append(f"COMMENT ON TABLE {qualified} IS '{safe}';")
            for col_name, comment in col_comments.items():
                if comment:
                    safe = comment.replace("'", "''")
                    col_q = self._quote_col(dialect, col_name)
                    sqls.append(
                        f"COMMENT ON COLUMN {qualified}.{col_q} IS '{safe}';"
                    )
        elif dialect == "mysql":
            # MySQL: inline comments in ALTER TABLE
            for col_name, comment in col_comments.items():
                if comment:
                    safe = comment.replace("'", "''")
                    sqls.append(
                        f"ALTER TABLE {qualified} MODIFY COLUMN "
                        f"`{col_name}` COMMENT '{safe}';"
                    )
        elif dialect == "mssql":
            if tbl_comment:
                safe = tbl_comment.replace("'", "''")
                sqls.append(
                    f"EXEC sys.sp_addextendedproperty "
                    f"@name=N'MS_Description', @value=N'{safe}', "
                    f"@level0type=N'SCHEMA', @level0name=N'{schema}', "
                    f"@level1type=N'TABLE',  @level1name=N'{tbl}';"
                )
        elif dialect == "snowflake":
            if tbl_comment:
                safe = tbl_comment.replace("'", "''")
                sqls.append(f"COMMENT ON TABLE {qualified} IS '{safe}';")

        return sqls

    # ── Utility helpers ───────────────────────────────────────────────────────

    def _is_auto_increment(self, col) -> bool:
        """Detect serial/auto-increment columns by type name."""
        t = col.data_type.upper()
        return t in (
            "SERIAL", "SMALLSERIAL", "BIGSERIAL",          # PostgreSQL
            "INT AUTO_INCREMENT", "BIGINT AUTO_INCREMENT",  # MySQL
        ) or "IDENTITY" in t or "AUTO_INCREMENT" in t

    def _get_default(self, meta, col, dialect: str) -> str:
        """Return a ' DEFAULT expr' clause if defined."""
        defaults = getattr(meta, "column_defaults", {}) or {}
        expr = defaults.get(col.name) or defaults.get(col.name.upper())
        if not expr:
            return ""
        return f" DEFAULT {expr}"

    def _quote_col(self, dialect: str, name: str) -> str:
        if dialect in ("postgres", "oracle", "snowflake", "bigquery"):
            return f'"{name}"'
        elif dialect == "mysql":
            return f"`{name}`"
        elif dialect == "mssql":
            return f"[{name}]"
        return name

    def _quote_tbl(self, dialect: str, name: str) -> str:
        return self._quote_col(dialect, name)

    def _schema_prefix(self, dialect: str, schema: str) -> str:
        if not schema:
            return ""
        return self._quote_col(dialect, schema) + "."

    def _bq_partition_hint(self, meta) -> str:
        """Suggest BigQuery PARTITION BY clause based on column names."""
        for col in meta.columns:
            cn = col.name.lower()
            t  = col.data_type.upper()
            if any(kw in cn for kw in ("_date", "_at", "_time", "created", "updated")):
                if any(t.startswith(dt) for dt in ("DATE", "DATETIME", "TIMESTAMP")):
                    return f"DATE(`{col.name}`)"
        return ""

    def _bq_cluster_hint(self, meta) -> str:
        """Suggest BigQuery CLUSTER BY columns."""
        pk_cols = getattr(meta, "primary_key", [])
        if pk_cols:
            return ", ".join(f"`{c}`" for c in pk_cols[:4])
        # Fall back to first column
        if meta.columns:
            return f"`{meta.columns[0].name}`"
        return ""


# ── Module-level utility ───────────────────────────────────────────────────

def _safe_fallback(target_db: str) -> str:
    """Return a universally safe text type for the given target DB."""
    fallbacks = {
        "postgres":  "TEXT",
        "oracle":    "CLOB",
        "mysql":     "LONGTEXT",
        "mssql":     "NVARCHAR(MAX)",
        "snowflake": "TEXT",
        "bigquery":  "STRING",
    }
    return fallbacks.get(target_db, "TEXT")
