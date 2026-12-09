"""
Table Partition Splitter.
Divides large tables into N equal chunks for parallel extraction.

Strategy per DB:
  Oracle     — ROWID range split via DBMS_ROWID
  PostgreSQL — ctid range split OR primary key range
  MySQL      — Primary key range split
  SQL Server — %%physloc%% or PK range split
"""
from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class Partition:
    """Represents one chunk of a table to be migrated."""
    chunk_id: int
    table_name: str
    where_clause: str          # SQL fragment to select this chunk
    estimated_rows: int = 0
    extra: dict = None         # DB-specific metadata (e.g. rowid bounds)

    def __post_init__(self):
        if self.extra is None:
            self.extra = {}


class PartitionSplitter:
    """Splits a table into N parallel-extractable partitions."""

    def __init__(self, connector, num_workers: int = 64):
        self.conn = connector
        self.num_workers = num_workers

    # ──────────────────────────────────────────────
    # Oracle: ORA_HASH partitioning (correct + fast)
    # ──────────────────────────────────────────────
    def split_oracle(self, table_name: str, schema: str) -> list[Partition]:
        """
        Partition using ORA_HASH(ROWID, N-1) = chunk_id.

        WHY NOT NTILE + ROWID BETWEEN
        ───────────────────────────────
        The old approach used:
            NTILE(n) OVER (ORDER BY ROWID)  →  MIN/MAX per group  →  ROWID BETWEEN lo AND hi

        This has two fatal flaws:
          1. NTILE forces a serial full-table scan + sort before any parallel
             extraction can start.  On a 1 M-row table this can take minutes.
          2. MIN/MAX operate on ROWIDTOCHAR strings (lexicographic order).
             Oracle's ROWID BETWEEN uses physical order
             (object# → relative_file# → block# → row_slot#).
             These orderings are DIFFERENT, so the string-derived lo/hi bounds
             do NOT cover all rows assigned to that NTILE group — rows fall
             through the gaps and are silently missed.

        WHY ORA_HASH WORKS
        ──────────────────
        ORA_HASH(expr, max_bucket) returns a deterministic integer in
        [0 .. max_bucket] for every row.  Assigning WHERE ORA_HASH(ROWID, N-1) = i
        guarantees:
          • Every row belongs to exactly one partition  (no gaps, no duplicates)
          • No pre-scan / sort needed  (hash evaluated inline during SELECT)
          • Even distribution (~total/N rows per chunk)
          • Works on heap tables, partitioned tables, IOTs and clusters
        """
        n = self.num_workers
        partitions = []
        for i in range(n):
            # ORA_HASH(ROWID, max_bucket) — max_bucket is inclusive, so N-1 gives N buckets
            where = f"ORA_HASH(ROWID, {n - 1}) = {i}"
            partitions.append(Partition(
                chunk_id=i,
                # Quoted, as the PostgreSQL and MySQL splitters below already
                # do. Unquoted, Oracle folds the name to upper case when it
                # parses the extractor's SELECT, so a table created as
                # "ITEM_DUMMY_NEW_v1" raised ORA-00942 in every chunk while
                # its metadata read back fine.
                table_name=f'"{schema}"."{table_name}"',
                where_clause=where,
                extra={"hash_bucket": i, "hash_buckets": n},
            ))
        self._estimate_rows(partitions, table_name, schema, "oracle")
        return partitions

    # ──────────────────────────────────────────────
    # PostgreSQL: ctid range OR PK range
    # ──────────────────────────────────────────────
    def split_postgres(self, table_name: str, schema: str = "public") -> list[Partition]:
        """
        Uses PostgreSQL COPY with LIMIT/OFFSET or ctid-based range.
        For very large tables, PK range split is faster.
        """
        pk_col = self._get_pk_column_pg(table_name, schema)

        if pk_col:
            return self._pk_range_split(table_name, schema, pk_col, dialect="pg")
        else:
            # Fallback: offset-based (slower but always works)
            total = self.conn.fetchone(
                f"SELECT COUNT(*) FROM {schema}.{table_name}"
            )[0]
            chunk_size = max(1, total // self.num_workers)
            partitions = []
            for i in range(self.num_workers):
                offset = i * chunk_size
                limit = chunk_size if i < self.num_workers - 1 else total - offset
                where = f"TRUE LIMIT {limit} OFFSET {offset}"
                partitions.append(Partition(
                    chunk_id=i,
                    table_name=f"{schema}.{table_name}",
                    where_clause=where,
                    estimated_rows=limit,
                ))
            return partitions

    # ──────────────────────────────────────────────
    # MySQL: Primary key range split
    # ──────────────────────────────────────────────
    def split_mysql(self, table_name: str, database: str) -> list[Partition]:
        pk_col = self._get_pk_column_mysql(table_name, database)
        if pk_col:
            return self._pk_range_split(table_name, database, pk_col, dialect="mysql")
        # Fallback: LIMIT/OFFSET
        total = self.conn.fetchone(
            f"SELECT COUNT(*) FROM `{database}`.`{table_name}`"
        )[0]
        chunk_size = max(1, total // self.num_workers)
        partitions = []
        for i in range(self.num_workers):
            offset = i * chunk_size
            limit = chunk_size if i < self.num_workers - 1 else total - offset
            where = f"1=1 LIMIT {limit} OFFSET {offset}"
            partitions.append(Partition(
                chunk_id=i,
                table_name=f"`{database}`.`{table_name}`",
                where_clause=where,
                estimated_rows=limit,
            ))
        return partitions

    # ──────────────────────────────────────────────
    # Generic PK range split (works for PG, MySQL, MSSQL)
    # ──────────────────────────────────────────────
    def _pk_range_split(
        self,
        table_name: str,
        schema: str,
        pk_col: str,
        dialect: str,
    ) -> list[Partition]:
        if dialect == "mysql":
            min_sql = f"SELECT MIN(`{pk_col}`), MAX(`{pk_col}`) FROM `{schema}`.`{table_name}`"
        else:
            min_sql = f'SELECT MIN("{pk_col}"), MAX("{pk_col}") FROM "{schema}"."{table_name}"'

        min_val, max_val = self.conn.fetchone(min_sql)
        if min_val is None:
            return []

        chunk_size = max(1, (max_val - min_val) // self.num_workers)
        partitions = []
        for i in range(self.num_workers):
            lo = min_val + i * chunk_size
            hi = lo + chunk_size - 1 if i < self.num_workers - 1 else max_val

            if dialect == "mysql":
                where = f"`{pk_col}` BETWEEN {lo} AND {hi}"
                tname = f"`{schema}`.`{table_name}`"
            else:
                where = f'"{pk_col}" BETWEEN {lo} AND {hi}'
                tname = f'"{schema}"."{table_name}"'

            partitions.append(Partition(
                chunk_id=i,
                table_name=tname,
                where_clause=where,
                extra={"pk_col": pk_col, "lo": lo, "hi": hi},
            ))
        return partitions

    def _get_pk_column_pg(self, table_name: str, schema: str) -> Optional[str]:
        sql = """
            SELECT a.attname
            FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
            WHERE i.indrelid = %s::regclass AND i.indisprimary
            LIMIT 1
        """
        row = self.conn.fetchone(sql, (f"{schema}.{table_name}",))
        return row[0] if row else None

    def _get_pk_column_mysql(self, table_name: str, database: str) -> Optional[str]:
        sql = """
            SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            AND CONSTRAINT_NAME = 'PRIMARY'
            ORDER BY ORDINAL_POSITION LIMIT 1
        """
        row = self.conn.fetchone(sql, (database, table_name))
        return row[0] if row else None

    def _estimate_rows(
        self,
        partitions: list[Partition],
        table_name: str,
        schema: str,
        dialect: str,
    ) -> None:
        """Populate estimated_rows from DB stats (fast, no full scan)."""
        try:
            if dialect == "oracle":
                # Match the stored name as well as the upper-cased one: a
                # table created with a quoted mixed-case name matched neither,
                # so every chunk was estimated at 0 rows and the progress bar
                # sat at 0.0% for the whole load.
                sql = f"""
                    SELECT NUM_ROWS FROM ALL_TABLES
                    WHERE (OWNER = '{schema}' OR OWNER = UPPER('{schema}'))
                      AND (TABLE_NAME = '{table_name}'
                           OR TABLE_NAME = UPPER('{table_name}'))
                """
                row = self.conn.fetchone(sql)
                total = row[0] if row and row[0] else 0
            else:
                total = 0

            if total and partitions:
                per_chunk = total // len(partitions)
                for p in partitions:
                    p.estimated_rows = per_chunk
        except Exception:
            pass  # estimates are non-critical
