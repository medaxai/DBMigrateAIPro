"""
SQLite Connector — uses built-in sqlite3 module.
Supports file-based databases and in-memory databases (:memory:).

ConnectionConfig mapping:
  database → file path or ':memory:'
  host     → ignored (local file)
  port     → ignored
  username → ignored
  password → ignored (sqlite3 has no auth; pass extra_params={'key': '...'} for SQLCipher)
  extra_params:
    timeout         → busy timeout in seconds (default: 30)
    isolation_level → None (autocommit) or 'DEFERRED'/'IMMEDIATE'/'EXCLUSIVE'
    detect_types    → sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES flags (int, default: 0)
    check_same_thread → bool (default: False — safe for migration use)
"""
from __future__ import annotations

import sqlite3
import time
from typing import Any, Iterator, Optional

from loguru import logger

from .base import (
    BaseConnector, ColumnMeta, ConnectionConfig, TableMeta,
    FullTableMeta, IndexMeta, ForeignKeyMeta, CheckConstraintMeta,
    UniqueConstraintMeta,
)


class SQLiteConnector(BaseConnector):
    """
    SQLite connector for DBMigratePro.

    Useful as:
      - Lightweight source for development/testing migrations
      - Embedded analytics target
      - Migration of legacy SQLite apps to cloud databases

    Bulk load uses executemany() inside a single transaction for maximum
    write throughput (~100k–500k rows/sec on local NVMe).
    """

    DEFAULT_PORT = 0  # SQLite is file-based; no network port

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._conn: Optional[sqlite3.Connection] = None

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def connect(self) -> None:
        db_path = self.config.database or ":memory:"
        extra = self.config.extra_params or {}

        timeout        = float(extra.get("timeout", 30))
        isolation_lvl  = extra.get("isolation_level", "")   # "" → default (deferred)
        detect_types   = int(extra.get("detect_types", 0))
        check_same_thr = bool(extra.get("check_same_thread", False))

        self._conn = sqlite3.connect(
            database=db_path,
            timeout=timeout,
            isolation_level=isolation_lvl if isolation_lvl else None,
            detect_types=detect_types,
            check_same_thread=check_same_thr,
        )
        # Use Row factory so columns are accessible by name
        self._conn.row_factory = sqlite3.Row
        # Enable WAL for concurrent reads during bulk load
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Tune for bulk operations (can be relaxed for source reads)
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA cache_size=-65536")   # 64 MB page cache
        self._conn.execute("PRAGMA foreign_keys=ON")
        logger.info(f"[SQLite] Connected: {db_path}")

    def disconnect(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None
            logger.debug("[SQLite] Connection closed")

    # ── Query helpers ──────────────────────────────────────────────────────────

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        cur = self._conn.execute(sql, params or [])
        row = cur.fetchone()
        return tuple(row) if row is not None else None

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        cur = self._conn.execute(sql, params or [])
        return [tuple(r) for r in cur.fetchall()]

    def execute(self, sql: str, params: Any = None) -> None:
        """Execute DDL or DML with no return value."""
        self._conn.execute(sql, params or [])
        self._conn.commit()

    # ── Schema introspection ───────────────────────────────────────────────────

    def list_tables(self, schema: str = "main") -> list[str]:
        """
        Return user-defined table names in the attached schema.
        'schema' maps to SQLite's attached database name (default: 'main').
        """
        rows = self.fetchall(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
        return [r[0] for r in rows]

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        """Return column metadata via PRAGMA table_info."""
        # Row count — full scan needed for exact count
        try:
            cnt_row = self.fetchone(f'SELECT COUNT(*) FROM "{table}"')
            row_count = cnt_row[0] if cnt_row else 0
        except Exception:
            row_count = 0

        # Approximate size from page stats
        try:
            page_count_row = self.fetchone("PRAGMA page_count")
            page_size_row  = self.fetchone("PRAGMA page_size")
            total_size = (page_count_row[0] if page_count_row else 0) * \
                         (page_size_row[0] if page_size_row else 4096)
            # Apportion by fraction of tables — rough heuristic
            all_tables = self.list_tables(schema)
            n_tables = max(len(all_tables), 1)
            size_bytes = total_size // n_tables
        except Exception:
            size_bytes = 0

        # Columns via PRAGMA table_info
        # cid | name | type | notnull | dflt_value | pk
        pragma_rows = self.fetchall(f'PRAGMA table_info("{table}")')

        columns = []
        for row in pragma_rows:
            cid, col_name, col_type, notnull, dflt_value, pk = row
            col_type_upper = (col_type or "TEXT").upper()

            # Parse precision / scale / length from type strings
            # e.g. VARCHAR(255), DECIMAL(10,2), NUMERIC(18,4)
            import re
            precision: Optional[int] = None
            scale: Optional[int]     = None
            length: Optional[int]    = None

            m = re.match(r'(\w+)\s*\((\d+)(?:,\s*(\d+))?\)', col_type_upper)
            if m:
                base_type = m.group(1)
                p = int(m.group(2))
                s = int(m.group(3)) if m.group(3) else None
                if base_type in ("CHAR", "VARCHAR", "NCHAR", "NVARCHAR", "TEXT", "BLOB"):
                    length = p
                else:
                    precision = p
                    scale = s
            else:
                base_type = col_type_upper

            columns.append(ColumnMeta(
                name=col_name,
                data_type=col_type or "TEXT",
                nullable=(notnull == 0),
                precision=precision,
                scale=scale,
                length=length,
                is_primary_key=(pk > 0),
            ))

        return TableMeta(
            schema=schema,
            name=table,
            row_count=row_count,
            size_bytes=size_bytes,
            columns=columns,
        )

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        """
        Full metadata: columns + PK + indexes + FKs + check/unique constraints.
        Uses PRAGMA table_info, index_list, foreign_key_list, and sqlite_master.
        """
        base = self.get_table_meta(schema, table)

        # ── Primary Key ──────────────────────────────────────────────
        primary_key = [c.name for c in base.columns if c.is_primary_key]

        # ── Indexes ──────────────────────────────────────────────────
        # PRAGMA index_list: seq | name | unique | origin | partial
        idx_list_rows = self.fetchall(f'PRAGMA index_list("{table}")')
        indexes: list[IndexMeta] = []
        for idx_row in idx_list_rows:
            _seq, idx_name, is_unique, origin, _partial = idx_row
            # PRAGMA index_info: seqno | cid | name
            idx_info_rows = self.fetchall(f'PRAGMA index_info("{idx_name}")')
            idx_cols = [r[2] for r in sorted(idx_info_rows, key=lambda x: x[0])]
            is_pk = (origin == "pk")
            indexes.append(IndexMeta(
                name=idx_name,
                columns=idx_cols,
                is_unique=bool(is_unique),
                is_primary=is_pk,
                index_type="BTREE",
            ))

        # ── Foreign Keys ─────────────────────────────────────────────
        # PRAGMA foreign_key_list: id | seq | table | from | to | on_update | on_delete | match
        fk_raw = self.fetchall(f'PRAGMA foreign_key_list("{table}")')
        # Group by fk id
        fk_dict: dict[int, dict] = {}
        for row in fk_raw:
            fk_id, seq, ref_table, from_col, to_col, on_update, on_delete, _match = row
            if fk_id not in fk_dict:
                fk_dict[fk_id] = {
                    "ref_table": ref_table,
                    "from_cols": [],
                    "to_cols": [],
                    "on_update": on_update or "NO ACTION",
                    "on_delete": on_delete or "NO ACTION",
                }
            fk_dict[fk_id]["from_cols"].append((seq, from_col))
            fk_dict[fk_id]["to_cols"].append((seq, to_col))

        foreign_keys: list[ForeignKeyMeta] = []
        for fk_id, fk_info in fk_dict.items():
            from_cols = [c for _, c in sorted(fk_info["from_cols"])]
            to_cols   = [c for _, c in sorted(fk_info["to_cols"])]
            foreign_keys.append(ForeignKeyMeta(
                name=f"fk_{table}_{fk_id}",
                columns=from_cols,
                ref_schema=schema,
                ref_table=fk_info["ref_table"],
                ref_columns=to_cols,
                on_delete=fk_info["on_delete"],
                on_update=fk_info["on_update"],
            ))

        # ── Check & Unique Constraints from CREATE TABLE DDL ──────────
        check_constraints: list[CheckConstraintMeta] = []
        unique_constraints: list[UniqueConstraintMeta] = []
        try:
            ddl_row = self.fetchone(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            )
            if ddl_row and ddl_row[0]:
                import re
                ddl = ddl_row[0]
                # CHECK constraints: CHECK (<expr>)
                for i, m in enumerate(re.finditer(
                    r'\bCHECK\s*\(([^)]+)\)', ddl, re.IGNORECASE
                )):
                    check_constraints.append(CheckConstraintMeta(
                        name=f"chk_{table}_{i}",
                        condition=m.group(1).strip(),
                    ))
                # Inline UNIQUE (col1, col2, ...)
                for i, m in enumerate(re.finditer(
                    r'\bUNIQUE\s*\(([^)]+)\)', ddl, re.IGNORECASE
                )):
                    cols = [c.strip().strip('"').strip("'") for c in m.group(1).split(",")]
                    unique_constraints.append(UniqueConstraintMeta(
                        name=f"uq_{table}_{i}",
                        columns=cols,
                    ))
        except Exception as e:
            logger.warning(f"[SQLite] DDL parse for {table} failed: {e}")

        return FullTableMeta(
            schema=schema,
            name=table,
            row_count=base.row_count,
            size_bytes=base.size_bytes,
            columns=base.columns,
            primary_key=primary_key,
            indexes=indexes,
            foreign_keys=foreign_keys,
            check_constraints=check_constraints,
            unique_constraints=unique_constraints,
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
        Stream rows via cursor iteration in batches.
        Uses sqlite3's built-in fetchmany() — no server-side cursor needed.
        """
        if columns:
            col_list = ", ".join(f'"{c}"' for c in columns)
        else:
            col_list = "*"

        sql = f'SELECT {col_list} FROM "{table}"'
        if where:
            sql += f" WHERE {where}"
        if order_by:
            sql += f" ORDER BY {order_by}"

        cur = self._conn.cursor()
        cur.arraysize = batch_size
        cur.execute(sql)

        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            yield [tuple(r) for r in rows]

        cur.close()

    # ── Bulk load ──────────────────────────────────────────────────────────────

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """
        Bulk-insert using executemany() inside a single deferred transaction.
        Parses tab-delimited bytes chunks (\\N = NULL) as produced by the
        Arrow pipeline's text-format output.

        Returns total rows loaded.
        """
        placeholders = ", ".join("?" * len(columns))
        col_list     = ", ".join(f'"{c}"' for c in columns)
        insert_sql   = f'INSERT INTO "{table}" ({col_list}) VALUES ({placeholders})'

        total_rows = 0
        self._conn.execute("BEGIN DEFERRED")
        try:
            for chunk in data_iter:
                if not chunk:
                    continue
                lines = chunk.decode("utf-8", errors="replace").splitlines()
                batch: list[tuple] = []
                for line in lines:
                    if not line:
                        continue
                    fields = line.split("\t")
                    row = tuple(
                        None if f == "\\N" else f
                        for f in fields
                    )
                    batch.append(row)

                if batch:
                    self._conn.executemany(insert_sql, batch)
                    total_rows += len(batch)

            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

        logger.debug(f"[SQLite] Loaded {total_rows:,} rows into {table}")
        return total_rows

    # ── DDL helpers ────────────────────────────────────────────────────────────

    def create_table_from_ddl(self, ddl: str) -> None:
        """Execute a CREATE TABLE statement."""
        self._conn.executescript(ddl)
        self._conn.commit()

    def table_exists(self, schema: str, table: str) -> bool:
        row = self.fetchone(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        )
        return row is not None

    def drop_table(self, table: str, if_exists: bool = True) -> None:
        suffix = "IF EXISTS " if if_exists else ""
        self._conn.execute(f'DROP TABLE {suffix}"{table}"')
        self._conn.commit()

    def get_ddl(self, table: str) -> Optional[str]:
        """Return the CREATE TABLE statement stored in sqlite_master."""
        row = self.fetchone(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
        )
        return row[0] if row else None

    def test_connection(self) -> tuple[bool, str]:
        try:
            self.connect()
            tables = self.list_tables()
            self.disconnect()
            return True, f"SQLite connected. Tables: {len(tables)}"
        except Exception as e:
            return False, f"SQLite connection failed: {e}"
