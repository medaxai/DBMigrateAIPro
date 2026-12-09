"""
Schema Introspector — reads source DB metadata and returns structured schema info.
"""
from connectors.base import BaseConnector, TableMeta


class SchemaIntrospector:

    def __init__(self, connector: BaseConnector):
        self.conn = connector

    def get_all_tables(self, schema: str) -> list[str]:
        return self.conn.list_tables(schema)

    def get_table(self, schema: str, table: str) -> TableMeta:
        return self.conn.get_table_meta(schema, table)

    def get_all_table_meta(self, schema: str) -> list[TableMeta]:
        tables = self.get_all_tables(schema)
        return [self.get_table(schema, t) for t in tables]

    def estimate_total_size(self, schema: str) -> int:
        """Return total size in bytes for all tables in schema."""
        metas = self.get_all_table_meta(schema)
        return sum(m.size_bytes for m in metas)
