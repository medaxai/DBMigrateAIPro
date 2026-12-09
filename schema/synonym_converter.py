"""
SynonymConverter -- converts Oracle synonyms and materialized views to PostgreSQL.
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field


@dataclass
class SynonymResult:
    name: str
    pg_sql: str
    warnings: list[str] = field(default_factory=list)
    manual: bool = False


class SynonymConverter:
    """Convert Oracle PUBLIC/PRIVATE synonyms to PostgreSQL views or search_path notes."""

    def convert(self, syn_name: str, base_object: str, base_schema: str,
                target_schema: str = "public") -> SynonymResult:
        """
        Oracle:  CREATE SYNONYM myalias FOR other_schema.real_table
        PG:      CREATE OR REPLACE VIEW myalias AS SELECT * FROM other_schema.real_table;
        """
        pg_sql = (
            f"-- Synonym: {syn_name} -> {base_schema}.{base_object}\n"
            f'CREATE OR REPLACE VIEW {target_schema}.{syn_name.lower()} AS\n'
            f'  SELECT * FROM {base_schema.lower()}.{base_object.lower()};\n'
        )
        warnings = []
        if base_schema.upper() != target_schema.upper():
            warnings.append(
                f"Synonym {syn_name} references cross-schema object "
                f"{base_schema}.{base_object} -- ensure schema is on search_path"
            )
        return SynonymResult(name=syn_name, pg_sql=pg_sql, warnings=warnings)

    def convert_all(self, rows: list[tuple]) -> list[SynonymResult]:
        """rows = [(syn_name, base_owner, base_name), ...]"""
        return [self.convert(n, obj, owner) for n, owner, obj in rows]


class MaterializedViewConverter:
    """Convert Oracle materialized views to PostgreSQL materialized views."""

    _REFRESH_MAP = {
        'FAST': '-- FAST refresh -> use triggers + MV log (manual setup required)',
        'COMPLETE': '-- COMPLETE refresh -> use REFRESH MATERIALIZED VIEW CONCURRENTLY',
        'FORCE': '-- FORCE refresh -> use REFRESH MATERIALIZED VIEW',
        'NEVER': '-- NEVER refresh -> static snapshot, no auto-refresh',
    }

    def convert(self, mv_name: str, query: str, refresh_type: str = 'COMPLETE',
                on_commit: bool = False, target_schema: str = 'public') -> str:
        refresh_comment = self._REFRESH_MAP.get(refresh_type.upper(),
                                                 '-- Check refresh strategy')
        pg_sql = (
            f"-- Materialized View: {mv_name}\n"
            f"{refresh_comment}\n"
            f"CREATE MATERIALIZED VIEW IF NOT EXISTS "
            f"{target_schema}.{mv_name.lower()} AS\n"
            f"{query}\n"
            f"WITH DATA;\n\n"
        )
        if refresh_type.upper() == 'FAST':
            pg_sql += (
                f"-- WARNING  FAST refresh requires manual setup:\n"
                f"--    1. Create a trigger function that updates the MV\n"
                f"--    2. Or schedule: SELECT cron.schedule('refresh_{mv_name.lower()}',\n"
                f"--         '*/5 * * * *', 'REFRESH MATERIALIZED VIEW CONCURRENTLY "
                f"{target_schema}.{mv_name.lower()}');\n"
            )
        if on_commit:
            pg_sql += (
                f"-- WARNING  ON COMMIT refresh requires a trigger on base tables\n"
                f"--    PostgreSQL does not support ON COMMIT refresh natively\n"
            )
        return pg_sql
