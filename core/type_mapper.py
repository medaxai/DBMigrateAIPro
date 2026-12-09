"""
Cross-database data type mapping engine.
Translates source DB types to target DB types with full precision/scale preservation.
"""
from dataclasses import dataclass
from typing import Dict, Optional


@dataclass
class ColumnType:
    name: str
    precision: Optional[int] = None
    scale: Optional[int] = None
    nullable: bool = True
    length: Optional[int] = None


# Oracle → PostgreSQL type map
ORACLE_TO_PG: dict[str, str] = {
    "NUMBER":           "NUMERIC",
    "INTEGER":          "INTEGER",
    "FLOAT":            "DOUBLE PRECISION",
    "BINARY_FLOAT":     "REAL",
    "BINARY_DOUBLE":    "DOUBLE PRECISION",
    "VARCHAR2":         "VARCHAR",
    "NVARCHAR2":        "VARCHAR",
    "CHAR":             "CHAR",
    "NCHAR":            "CHAR",
    "CLOB":             "TEXT",
    "NCLOB":            "TEXT",
    "BLOB":             "BYTEA",
    "RAW":              "BYTEA",
    "LONG RAW":         "BYTEA",
    "DATE":             "TIMESTAMP",
    "TIMESTAMP":        "TIMESTAMP",
    "TIMESTAMP WITH TIME ZONE":         "TIMESTAMPTZ",
    "TIMESTAMP WITH LOCAL TIME ZONE":   "TIMESTAMPTZ",
    "INTERVAL YEAR TO MONTH":           "INTERVAL",
    "INTERVAL DAY TO SECOND":           "INTERVAL",
    "XMLTYPE":          "XML",     # PG has a native xml type; XML content is not valid JSON
    "SDO_GEOMETRY":     "geometry(Geometry,4326)",  # PostGIS
    "BOOLEAN":          "BOOLEAN",
    "LONG":             "TEXT",
    "ROWID":            "TEXT",
    "UROWID":           "TEXT",
    "SYS.ANYDATA":      "JSONB",
    # Oracle 21c+ native JSON (binary OSON) — the driver returns Python
    # objects; stored as jsonb, not text (TEXT would keep a Python repr).
    "JSON":             "JSONB",
    # Oracle 23ai/26ai AI Vector Search. DOUBLE PRECISION[] holds every
    # dense format (FLOAT32/FLOAT64/INT8/BINARY) without loss and casts
    # straight to pgvector:  ALTER TABLE t ALTER c TYPE vector(n) USING c::vector
    "VECTOR":           "DOUBLE PRECISION[]",
}

# MySQL → PostgreSQL type map
MYSQL_TO_PG: dict[str, str] = {
    "TINYINT":          "SMALLINT",
    "SMALLINT":         "SMALLINT",
    "MEDIUMINT":        "INTEGER",
    "INT":              "INTEGER",
    "BIGINT":           "BIGINT",
    "DECIMAL":          "NUMERIC",
    "FLOAT":            "REAL",
    "DOUBLE":           "DOUBLE PRECISION",
    "BIT":              "BIT",
    "VARCHAR":          "VARCHAR",
    "CHAR":             "CHAR",
    "TEXT":             "TEXT",
    "TINYTEXT":         "TEXT",
    "MEDIUMTEXT":       "TEXT",
    "LONGTEXT":         "TEXT",
    "BLOB":             "BYTEA",
    "TINYBLOB":         "BYTEA",
    "MEDIUMBLOB":       "BYTEA",
    "LONGBLOB":         "BYTEA",
    "DATE":             "DATE",
    "DATETIME":         "TIMESTAMP",
    "TIMESTAMP":        "TIMESTAMPTZ",
    "TIME":             "TIME",
    "YEAR":             "SMALLINT",
    "ENUM":             "TEXT",
    "SET":              "TEXT[]",
    "JSON":             "JSONB",
    "GEOMETRY":         "geometry(Geometry,4326)",
}

# SQL Server → PostgreSQL type map
MSSQL_TO_PG: dict[str, str] = {
    "TINYINT":          "SMALLINT",
    "SMALLINT":         "SMALLINT",
    "INT":              "INTEGER",
    "BIGINT":           "BIGINT",
    "BIT":              "BOOLEAN",
    "DECIMAL":          "NUMERIC",
    "NUMERIC":          "NUMERIC",
    "FLOAT":            "DOUBLE PRECISION",
    "REAL":             "REAL",
    "MONEY":            "NUMERIC(19,4)",
    "SMALLMONEY":       "NUMERIC(10,4)",
    "CHAR":             "CHAR",
    "VARCHAR":          "VARCHAR",
    "NCHAR":            "CHAR",
    "NVARCHAR":         "VARCHAR",
    "TEXT":             "TEXT",
    "NTEXT":            "TEXT",
    "BINARY":           "BYTEA",
    "VARBINARY":        "BYTEA",
    "IMAGE":            "BYTEA",
    "DATE":             "DATE",
    "TIME":             "TIME",
    "DATETIME":         "TIMESTAMP",
    "DATETIME2":        "TIMESTAMP",
    "DATETIMEOFFSET":   "TIMESTAMPTZ",
    "SMALLDATETIME":    "TIMESTAMP",
    "UNIQUEIDENTIFIER": "UUID",
    "XML":              "XML",     # PG has a native xml type; XML content is not valid JSON
    "JSON":             "JSONB",
    "GEOGRAPHY":        "geometry(Geometry,4326)",
    "GEOMETRY":         "geometry(Geometry,4326)",
}

# PostgreSQL → PostgreSQL (identity mapping — preserves native PG types exactly)
PG_TO_PG: dict[str, str] = {
    "SMALLINT":             "SMALLINT",
    "INTEGER":              "INTEGER",
    "INT":                  "INTEGER",
    "INT2":                 "SMALLINT",
    "INT4":                 "INTEGER",
    "INT8":                 "BIGINT",
    "BIGINT":               "BIGINT",
    "SERIAL":               "INTEGER",
    "BIGSERIAL":            "BIGINT",
    "SMALLSERIAL":          "SMALLINT",
    "NUMERIC":              "NUMERIC",
    "DECIMAL":              "NUMERIC",
    "REAL":                 "REAL",
    "FLOAT4":               "REAL",
    "DOUBLE PRECISION":     "DOUBLE PRECISION",
    "FLOAT8":               "DOUBLE PRECISION",
    # Preserve money on PG->PG: the direct-pipe COPY streams the raw value
    # (e.g. "$1.50"), which only loads into a money column. Converting to
    # numeric would need value transformation the pipe doesn't do.
    "MONEY":                "MONEY",
    "CHARACTER VARYING":    "VARCHAR",
    "VARCHAR":              "VARCHAR",
    "CHARACTER":            "CHAR",
    "CHAR":                 "CHAR",
    "TEXT":                 "TEXT",
    "BYTEA":                "BYTEA",
    "BOOLEAN":              "BOOLEAN",
    "BOOL":                 "BOOLEAN",
    "DATE":                 "DATE",
    "TIME":                 "TIME",
    "TIME WITHOUT TIME ZONE":       "TIME",
    "TIME WITH TIME ZONE":          "TIMETZ",
    "TIMESTAMP":                    "TIMESTAMP",
    "TIMESTAMP WITHOUT TIME ZONE":  "TIMESTAMP",
    "TIMESTAMP WITH TIME ZONE":     "TIMESTAMPTZ",
    "TIMESTAMPTZ":          "TIMESTAMPTZ",
    "INTERVAL":             "INTERVAL",
    "UUID":                 "UUID",
    "JSON":                 "JSONB",
    "JSONB":                "JSONB",
    # Identity: the source column only holds well-formed XML, which loads
    # back into xml unchanged. TEXT dropped the type and its validation.
    "XML":                  "XML",
    "POINT":                "POINT",
    "LINE":                 "LINE",
    "LSEG":                 "LSEG",
    "BOX":                  "BOX",
    "PATH":                 "PATH",
    "POLYGON":              "POLYGON",
    "CIRCLE":               "CIRCLE",
    "CIDR":                 "CIDR",
    "INET":                 "INET",
    "MACADDR":              "MACADDR",
    "TSVECTOR":             "TSVECTOR",
    "TSQUERY":              "TSQUERY",
    "OID":                  "INTEGER",
    "REGCLASS":             "TEXT",
    "REGTYPE":              "TEXT",
    "NAME":                 "TEXT",
    "BPCHAR":               "CHAR",
    "INT4RANGE":            "INT4RANGE",
    "INT8RANGE":            "INT8RANGE",
    "NUMRANGE":             "NUMRANGE",
    "TSRANGE":              "TSRANGE",
    "TSTZRANGE":            "TSTZRANGE",
    "DATERANGE":            "DATERANGE",
    "HSTORE":               "JSONB",
    "BIT":                  "BIT",
    "BIT VARYING":          "BIT VARYING",
    "VARBIT":               "BIT VARYING",
    "USER-DEFINED":         "TEXT",     # e.g. enums → text fallback
}

# PostgreSQL → Oracle type map
PG_TO_ORACLE: dict[str, str] = {
    # ── Integers ──────────────────────────────────────────────────────────────
    "SMALLINT":             "NUMBER(5)",
    "INTEGER":              "NUMBER(10)",
    "INT":                  "NUMBER(10)",
    "INT2":                 "NUMBER(5)",
    "INT4":                 "NUMBER(10)",
    "INT8":                 "NUMBER(19)",
    "BIGINT":               "NUMBER(19)",
    # SERIAL types → NUMBER + sequence (sequence must be created separately)
    "SERIAL":               "NUMBER(10)",
    "BIGSERIAL":            "NUMBER(19)",
    "SMALLSERIAL":          "NUMBER(5)",
    # ── Numeric ───────────────────────────────────────────────────────────────
    "NUMERIC":              "NUMBER",
    "DECIMAL":              "NUMBER",
    "REAL":                 "BINARY_FLOAT",
    "FLOAT4":               "BINARY_FLOAT",
    "DOUBLE PRECISION":     "BINARY_DOUBLE",
    "FLOAT8":               "BINARY_DOUBLE",
    "MONEY":                "NUMBER(19,4)",
    # ── Character ─────────────────────────────────────────────────────────────
    "CHARACTER VARYING":    "VARCHAR2",
    "VARCHAR":              "VARCHAR2",
    "CHARACTER":            "CHAR",
    "CHAR":                 "CHAR",
    "BPCHAR":               "CHAR",
    "TEXT":                 "CLOB",
    "NAME":                 "VARCHAR2(64)",
    # ── Binary ────────────────────────────────────────────────────────────────
    "BYTEA":                "BLOB",
    # ── Boolean ── Oracle has no BOOLEAN; use NUMBER(1) 1=true / 0=false ─────
    "BOOLEAN":              "NUMBER(1)",
    "BOOL":                 "NUMBER(1)",
    # ── Date / Time ───────────────────────────────────────────────────────────
    "DATE":                 "DATE",
    "TIME":                 "VARCHAR2(15)",          # Oracle has no TIME type
    "TIME WITHOUT TIME ZONE":       "VARCHAR2(15)",
    "TIME WITH TIME ZONE":          "VARCHAR2(21)",
    "TIMESTAMP":                    "TIMESTAMP",
    "TIMESTAMP WITHOUT TIME ZONE":  "TIMESTAMP",
    "TIMESTAMP WITH TIME ZONE":     "TIMESTAMP WITH TIME ZONE",
    "TIMESTAMPTZ":          "TIMESTAMP WITH TIME ZONE",
    "INTERVAL":             "INTERVAL DAY(9) TO SECOND(6)",
    # ── UUID ──────────────────────────────────────────────────────────────────
    "UUID":                 "VARCHAR2(36)",
    # ── Semi-structured ───────────────────────────────────────────────────────
    "JSON":                 "CLOB",                  # store as JSON string in CLOB
    "JSONB":                "CLOB",                  # Oracle 21c has JSON type; CLOB is safe
    "XML":                  "XMLTYPE",
    "HSTORE":               "CLOB",                  # no native equivalent
    # ── Network ───────────────────────────────────────────────────────────────
    "INET":                 "VARCHAR2(45)",           # IPv4/IPv6 text
    "CIDR":                 "VARCHAR2(43)",
    "MACADDR":              "VARCHAR2(17)",
    "MACADDR8":             "VARCHAR2(23)",
    # ── Text search ───────────────────────────────────────────────────────────
    "TSVECTOR":             "CLOB",
    "TSQUERY":              "CLOB",
    # ── Range types ── Oracle has no range types; store as CLOB ──────────────
    "INT4RANGE":            "CLOB",
    "INT8RANGE":            "CLOB",
    "NUMRANGE":             "CLOB",
    "TSRANGE":              "CLOB",
    "TSTZRANGE":            "CLOB",
    "DATERANGE":            "CLOB",
    # ── Bit string ────────────────────────────────────────────────────────────
    "BIT":                  "RAW",
    "BIT VARYING":          "RAW",
    "VARBIT":               "RAW",
    # ── Geometric ─────────────────────────────────────────────────────────────
    "POINT":                "VARCHAR2(50)",
    "LINE":                 "VARCHAR2(100)",
    "LSEG":                 "VARCHAR2(100)",
    "BOX":                  "VARCHAR2(100)",
    "PATH":                 "CLOB",
    "POLYGON":              "CLOB",
    "CIRCLE":               "VARCHAR2(50)",
    # ── System / OID ─────────────────────────────────────────────────────────
    "OID":                  "NUMBER(10)",
    "REGCLASS":             "VARCHAR2(128)",
    "REGTYPE":              "VARCHAR2(128)",
    # ── User-defined / enum fallback ─────────────────────────────────────────
    "USER-DEFINED":         "VARCHAR2(255)",
}

PG_TO_MYSQL: dict[str, str] = {
    "SMALLINT":             "SMALLINT",
    "INTEGER":              "INT",
    "BIGINT":               "BIGINT",
    "NUMERIC":              "DECIMAL",
    "REAL":                 "FLOAT",
    "DOUBLE PRECISION":     "DOUBLE",
    "BOOLEAN":              "TINYINT(1)",
    "SERIAL":               "INT AUTO_INCREMENT",
    "BIGSERIAL":            "BIGINT AUTO_INCREMENT",
    "VARCHAR":              "VARCHAR",
    "CHAR":                 "CHAR",
    "TEXT":                 "LONGTEXT",
    "BYTEA":                "LONGBLOB",
    "DATE":                 "DATE",
    "TIME":                 "TIME",
    "TIMESTAMP":            "DATETIME(6)",
    "TIMESTAMPTZ":          "DATETIME(6)",
    "INTERVAL":             "VARCHAR(64)",
    "JSONB":                "JSON",
    "JSON":                 "JSON",
    "UUID":                 "CHAR(36)",
    "INET":                 "VARCHAR(45)",
    "CIDR":                 "VARCHAR(45)",
    "MACADDR":              "VARCHAR(17)",
    "XML":                  "LONGTEXT",
    "MONEY":                "DECIMAL(19,4)",
    "BIT":                  "BIT",
    "BIT VARYING":          "VARBINARY(255)",
    "POINT":                "POINT",
    "LINE":                 "LINESTRING",
    "POLYGON":              "POLYGON",
    "geometry":             "GEOMETRY",
    "ARRAY":                "JSON",
    "HSTORE":               "JSON",
    "TSVECTOR":             "LONGTEXT",
    "OID":                  "INT UNSIGNED",
}

PG_TO_MSSQL: dict[str, str] = {
    "SMALLINT":             "SMALLINT",
    "INTEGER":              "INT",
    "BIGINT":               "BIGINT",
    "NUMERIC":              "NUMERIC",
    "REAL":                 "FLOAT",
    "DOUBLE PRECISION":     "FLOAT",
    "BOOLEAN":              "BIT",
    "SERIAL":               "INT IDENTITY(1,1)",
    "BIGSERIAL":            "BIGINT IDENTITY(1,1)",
    "VARCHAR":              "NVARCHAR",
    "CHAR":                 "NCHAR",
    "TEXT":                 "NVARCHAR(MAX)",
    "BYTEA":                "VARBINARY(MAX)",
    "DATE":                 "DATE",
    "TIME":                 "TIME",
    "TIMESTAMP":            "DATETIME2",
    "TIMESTAMPTZ":          "DATETIMEOFFSET",
    "INTERVAL":             "NVARCHAR(64)",
    "JSONB":                "NVARCHAR(MAX)",
    "JSON":                 "NVARCHAR(MAX)",
    "UUID":                 "UNIQUEIDENTIFIER",
    "INET":                 "NVARCHAR(45)",
    "XML":                  "XML",
    "MONEY":                "MONEY",
    "BIT":                  "BIT",
    "BOOLEAN":              "BIT",
    "geometry":             "GEOMETRY",
    "TSVECTOR":             "NVARCHAR(MAX)",
}

MYSQL_TO_MYSQL: dict[str, str] = {k: k for k in [
    "TINYINT", "SMALLINT", "MEDIUMINT", "INT", "BIGINT", "DECIMAL", "FLOAT",
    "DOUBLE", "BIT", "VARCHAR", "CHAR", "TEXT", "TINYTEXT", "MEDIUMTEXT",
    "LONGTEXT", "BLOB", "TINYBLOB", "MEDIUMBLOB", "LONGBLOB", "DATE",
    "DATETIME", "TIMESTAMP", "TIME", "YEAR", "ENUM", "SET", "JSON", "GEOMETRY",
]}

MSSQL_TO_MSSQL: dict[str, str] = {k: k for k in [
    "TINYINT", "SMALLINT", "INT", "BIGINT", "NUMERIC", "DECIMAL", "FLOAT",
    "REAL", "MONEY", "SMALLMONEY", "BIT", "VARCHAR", "NVARCHAR", "CHAR",
    "NCHAR", "TEXT", "NTEXT", "VARBINARY", "BINARY", "IMAGE", "DATE",
    "DATETIME", "DATETIME2", "DATETIMEOFFSET", "SMALLDATETIME", "TIME",
    "UNIQUEIDENTIFIER", "XML", "GEOMETRY", "GEOGRAPHY",
]}

# ── Sybase ASE ──────────────────────────────────────────────────────────────
SYBASE_TO_PG: dict[str, str] = {
    "TINYINT":          "SMALLINT",
    "SMALLINT":         "SMALLINT",
    "INT":              "INTEGER",
    "BIGINT":           "BIGINT",
    "NUMERIC":          "NUMERIC",
    "DECIMAL":          "NUMERIC",
    "FLOAT":            "DOUBLE PRECISION",
    "REAL":             "REAL",
    "MONEY":            "NUMERIC(19,4)",
    "SMALLMONEY":       "NUMERIC(10,4)",
    "BIT":              "BOOLEAN",
    "VARCHAR":          "VARCHAR",
    "CHAR":             "CHAR",
    "NVARCHAR":         "VARCHAR",
    "NCHAR":            "CHAR",
    "TEXT":             "TEXT",
    "UNITEXT":          "TEXT",
    "IMAGE":            "BYTEA",
    "BINARY":           "BYTEA",
    "VARBINARY":        "BYTEA",
    "DATE":             "DATE",
    "TIME":             "TIME",
    "DATETIME":         "TIMESTAMP",
    "SMALLDATETIME":    "TIMESTAMP",
    "BIGDATETIME":      "TIMESTAMP",
    "BIGTIME":          "TIME",
    "TIMESTAMP":        "BYTEA",       # Sybase TIMESTAMP is a binary version stamp
    "UNIQUEIDENTIFIER": "UUID",
    "XML":              "TEXT",
}

PG_TO_SYBASE: dict[str, str] = {
    "SMALLINT":             "SMALLINT",
    "INTEGER":              "INT",
    "BIGINT":               "BIGINT",
    "NUMERIC":              "NUMERIC",
    "REAL":                 "REAL",
    "DOUBLE PRECISION":     "FLOAT",
    "BOOLEAN":              "BIT",
    "SERIAL":               "INT IDENTITY",
    "BIGSERIAL":            "BIGINT IDENTITY",
    "VARCHAR":              "VARCHAR",
    "CHAR":                 "CHAR",
    "TEXT":                 "TEXT",
    "BYTEA":                "IMAGE",
    "DATE":                 "DATE",
    "TIME":                 "TIME",
    "TIMESTAMP":            "DATETIME",
    "TIMESTAMPTZ":          "DATETIME",
    "INTERVAL":             "VARCHAR(64)",
    "JSONB":                "TEXT",
    "JSON":                 "TEXT",
    "UUID":                 "UNIQUEIDENTIFIER",
    "MONEY":                "MONEY",
    "XML":                  "TEXT",
}

_MAPS = {
    ("oracle",      "postgres"):    ORACLE_TO_PG,
    ("mysql",       "postgres"):    MYSQL_TO_PG,
    ("mssql",       "postgres"):    MSSQL_TO_PG,
    ("sybase",      "postgres"):    SYBASE_TO_PG,
    ("postgres",    "postgres"):    PG_TO_PG,
    ("postgres",    "oracle"):      PG_TO_ORACLE,
    ("postgres",    "mysql"):       PG_TO_MYSQL,
    ("postgres",    "mssql"):       PG_TO_MSSQL,
    ("postgres",    "sybase"):      PG_TO_SYBASE,
    ("mysql",       "mysql"):       MYSQL_TO_MYSQL,
    ("mssql",       "mssql"):       MSSQL_TO_MSSQL,
    ("oracle",      "mysql"):       MYSQL_TO_PG,
    ("oracle",      "mssql"):       MSSQL_TO_PG,
    ("sybase",      "mssql"):       MSSQL_TO_MSSQL,   # similar dialects
    ("sybase",      "mysql"):       MYSQL_TO_PG,
    ("sybase",      "oracle"):      PG_TO_ORACLE,
    ("mssql",       "oracle"):      PG_TO_ORACLE,
    ("mysql",       "oracle"):      PG_TO_ORACLE,
}


class TypeMapper:
    """Maps source column types to target column types."""

    def __init__(self, source_db: str, target_db: str, overrides: Dict[str, str] = None):
        # Collapse engine aliases to their family so PG-compatible targets
        # (edb, aurora_pg, azure_pg, alloydb, cloudsql_pg, …) map like postgres
        # instead of falling back to TEXT.
        try:
            from connectors import db_family
            src = db_family(source_db)
            tgt = db_family(target_db)
        except Exception:
            src = (source_db or "").strip().lower()
            tgt = (target_db or "").strip().lower()
        key = (src, tgt)
        self._map = _MAPS.get(key, {})
        self.source_db = src
        self.target_db = tgt
        self._overrides = overrides or {}  # {"table.column": "BIGINT", ...}

        if not self._map and src and tgt:
            from loguru import logger
            logger.warning(
                f"[TypeMapper] No mapping for ({src}, {tgt}); "
                f"all types will fall back to TEXT. "
                f"Supported: {list(_MAPS.keys())}"
            )

    def map(self, col: ColumnType) -> ColumnType:
        """Return the target ColumnType for a given source ColumnType."""
        src_name = col.name.strip().upper()

        # Strip inline precision for lookup. Every bracketed group goes, not
        # just everything after the first "(": Oracle reports
        # "TIMESTAMP(6) WITH TIME ZONE" and "INTERVAL DAY(2) TO SECOND(6)",
        # which the old split cut to "TIMESTAMP" (the time zone silently
        # dropped) and "INTERVAL DAY" (no match, so TEXT).
        import re as _re
        unbracketed = " ".join(_re.sub(r"\([^)]*\)", " ", src_name).split())
        base_name = src_name.split("(")[0].strip()

        mapped_name = (self._map.get(src_name) or self._map.get(unbracketed)
                       or self._map.get(base_name))

        if mapped_name is None:
            # fallback: try prefix match (e.g. "TIMESTAMP WITH LOCAL TIME ZONE" → "TIMESTAMP")
            for k, v in self._map.items():
                if src_name.startswith(k):
                    mapped_name = v
                    break

        if mapped_name is None:
            from loguru import logger
            logger.warning(
                f"[TypeMapper] No mapping for '{src_name}' "
                f"({self.source_db}→{self.target_db}); falling back to TEXT"
            )
            mapped_name = "TEXT"  # safe fallback

        # ── Oracle FLOAT(p) for PostgreSQL ────────────────────────────
        # FLOAT is a NUMBER subtype: decimal storage, p in BINARY digits, 126
        # (~38 decimal digits) when unspecified. DOUBLE PRECISION keeps ~17,
        # so a live DEMO_SRC run stored .74787837308240439162093398746609619413
        # as 0.7478783730824043 on every row — caught only by content
        # verification. Up to FLOAT(49) (~15 decimal digits) a double holds
        # every value exactly; beyond that the column becomes NUMERIC.
        if (base_name == "FLOAT" and self.source_db == "oracle"
                and self.target_db == "postgres"):
            p = col.precision
            return ColumnType(
                name="DOUBLE PRECISION" if p is not None and p <= 49 else "NUMERIC",
                precision=None, scale=None, nullable=col.nullable, length=col.length)

        # ── Smart Oracle NUMBER mapping for PostgreSQL target ─────────
        # Oracle NUMBER(p,s) rules:
        #   NUMBER              → NUMERIC (no precision)
        #   NUMBER(p)           → pick best integer type if scale is 0/NULL
        #   NUMBER(p,s) s>0     → NUMERIC(p,s)
        #   NUMBER(p,0) p<=4    → SMALLINT
        #   NUMBER(p,0) p<=9    → INTEGER
        #   NUMBER(p,0) p<=18   → BIGINT
        #   NUMBER(p,0) p>18    → NUMERIC(p)
        if (base_name == "NUMBER" and mapped_name == "NUMERIC"
                and self.target_db == "postgres"):
            p = col.precision
            s = col.scale
            if p is not None and (s is None or s == 0):
                if p <= 4:
                    mapped_name = "SMALLINT"
                elif p <= 9:
                    mapped_name = "INTEGER"
                elif p <= 18:
                    mapped_name = "BIGINT"
                else:
                    mapped_name = "NUMERIC"
                # Clear precision/scale for integer types — they don't take params
                if mapped_name in ("SMALLINT", "INTEGER", "BIGINT"):
                    return ColumnType(
                        name=mapped_name,
                        precision=None,
                        scale=None,
                        nullable=col.nullable,
                        length=col.length,
                    )

        return ColumnType(
            name=mapped_name,
            precision=col.precision,
            scale=col.scale,
            nullable=col.nullable,
            length=col.length,
        )

    def map_with_context(self, col: ColumnType, table_name: str = "",
                         column_name: str = "") -> ColumnType:
        """Map with per-column override support."""
        key = f"{table_name}.{column_name}".upper()
        override = self._overrides.get(key)
        if override:
            return ColumnType(
                name=override,
                precision=col.precision,
                scale=col.scale,
                nullable=col.nullable,
                length=col.length,
            )
        # Fall through to standard mapping
        return self.map(col)

    @staticmethod
    def get_available_types(target_db: str) -> list[str]:
        """Return valid target type names for a given target database."""
        db = (target_db or "").strip().lower()
        _type_lists: dict[str, list[str]] = {
            "postgres": [
                "SMALLINT", "INTEGER", "BIGINT", "NUMERIC", "REAL",
                "DOUBLE PRECISION", "VARCHAR", "CHAR", "TEXT", "BOOLEAN",
                "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ", "INTERVAL",
                "UUID", "JSONB", "BYTEA", "BIT", "SERIAL", "BIGSERIAL",
            ],
            "oracle": [
                "NUMBER", "VARCHAR2", "CHAR", "CLOB", "BLOB", "DATE",
                "TIMESTAMP", "RAW", "XMLTYPE", "BOOLEAN",
            ],
            "mysql": [
                "TINYINT", "SMALLINT", "INT", "BIGINT", "DECIMAL", "FLOAT",
                "DOUBLE", "VARCHAR", "CHAR", "TEXT", "BLOB", "DATE",
                "DATETIME", "TIMESTAMP", "JSON", "ENUM",
            ],
            "mssql": [
                "TINYINT", "SMALLINT", "INT", "BIGINT", "DECIMAL", "NUMERIC",
                "FLOAT", "REAL", "MONEY", "CHAR", "VARCHAR", "NCHAR",
                "NVARCHAR", "TEXT", "NTEXT", "BINARY", "VARBINARY",
                "DATE", "TIME", "DATETIME", "DATETIME2", "DATETIMEOFFSET",
                "BIT", "UNIQUEIDENTIFIER", "XML", "JSON",
            ],
        }
        return _type_lists.get(db, [])

    def map_ddl(self, source_ddl_type: str) -> str:
        """Quick string-level DDL type mapping."""
        upper = source_ddl_type.strip().upper()
        # strip length/precision for lookup
        base = upper.split("(")[0].strip()
        if base == "FLOAT" and self.source_db == "oracle" and self.target_db == "postgres":
            # Same rule as map(): FLOAT(p) beyond 49 binary digits outgrows a double.
            import re as _re
            m = _re.search(r"\(\s*(\d+)", upper)
            return "DOUBLE PRECISION" if m and int(m.group(1)) <= 49 else "NUMERIC"
        result = self._map.get(upper) or self._map.get(base)

        if result is None:
            # prefix match
            for k, v in self._map.items():
                if upper.startswith(k):
                    result = v
                    break

        if result is None:
            from loguru import logger
            logger.warning(
                f"[TypeMapper] map_ddl: no mapping for '{source_ddl_type}' "
                f"({self.source_db}→{self.target_db}); falling back to TEXT"
            )
            result = "TEXT"

        # preserve precision/scale if target type supports it
        _precision_types = {
            "NUMERIC", "VARCHAR", "CHAR",          # PostgreSQL / generic
            "NUMBER", "VARCHAR2", "NVARCHAR2",     # Oracle
            "NVARCHAR", "DECIMAL",
        }
        if "(" in source_ddl_type and result in _precision_types:
            suffix = source_ddl_type[source_ddl_type.index("("):]
            return result + suffix
        return result
