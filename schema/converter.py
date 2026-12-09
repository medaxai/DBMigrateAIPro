"""
DDL Converter — translates CREATE TABLE DDL between database dialects.
Uses sqlglot for SQL parsing + type_mapper for data type conversion.
"""
from core.type_mapper import TypeMapper

try:
    import sqlglot
    import sqlglot.expressions as exp
    HAS_SQLGLOT = True
except ImportError:
    HAS_SQLGLOT = False


_DIALECT_MAP = {
    "oracle":   "oracle",
    "postgres": "postgres",
    "mysql":    "mysql",
    "mssql":    "tsql",
    "bigquery": "bigquery",
    "snowflake":"snowflake",
}


class DDLConverter:
    """Convert DDL statements from source dialect to target dialect."""

    def __init__(self, source_db: str, target_db: str):
        self.source_db = source_db
        self.target_db = target_db
        self.type_mapper = TypeMapper(source_db, target_db)

    def convert(self, source_ddl: str) -> str:
        """
        Convert a CREATE TABLE DDL from source dialect to target dialect.
        Falls back to regex-based conversion if sqlglot is unavailable.
        """
        if HAS_SQLGLOT:
            return self._convert_sqlglot(source_ddl)
        return self._convert_regex(source_ddl)

    def _convert_sqlglot(self, ddl: str) -> str:
        src_dialect = _DIALECT_MAP.get(self.source_db, "")
        tgt_dialect = _DIALECT_MAP.get(self.target_db, "postgres")
        try:
            result = sqlglot.transpile(ddl, read=src_dialect, write=tgt_dialect)
            return ";\n".join(result)
        except Exception as e:
            return f"-- sqlglot conversion error: {e}\n{ddl}"

    def _convert_regex(self, ddl: str) -> str:
        """Simple regex-based type replacement fallback."""
        import re
        result = ddl
        for src_type, tgt_type in self.type_mapper._map.items():
            result = re.sub(
                rf"\b{src_type}\b",
                tgt_type,
                result,
                flags=re.IGNORECASE,
            )
        return result
