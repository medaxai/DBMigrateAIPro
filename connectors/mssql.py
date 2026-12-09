"""
SQL Server Connector — pyodbc + BCP (Bulk Copy Program) for maximum load speed.
Supports SQL Server 2012-2022 and Azure SQL.
BCP achieves 500MB/s+ on local connections.
"""
import io
import os
import subprocess
import tempfile
from typing import Any, Iterator, Optional

from loguru import logger

from .base import (
    BaseConnector, ColumnMeta, ConnectionConfig, TableMeta, FullTableMeta,
    IndexMeta, ForeignKeyMeta, CheckConstraintMeta, UniqueConstraintMeta,
    SequenceMeta, TriggerMeta,
)


class MSSQLConnector(BaseConnector):
    """
    SQL Server connector using pyodbc for queries and BCP for bulk loads.
    BCP bypasses the SQL layer entirely — fastest bulk method for SQL Server.
    """

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._driver = self._detect_driver()

    def _detect_driver(self) -> str:
        """Auto-detect best available ODBC driver."""
        try:
            import pyodbc
            drivers = [d for d in pyodbc.drivers() if "SQL Server" in d]
            # Prefer newest driver
            for preferred in [
                "ODBC Driver 18 for SQL Server",
                "ODBC Driver 17 for SQL Server",
                "ODBC Driver 13 for SQL Server",
                "SQL Server Native Client 11.0",
                "SQL Server",
            ]:
                if preferred in drivers:
                    return preferred
            return drivers[0] if drivers else "ODBC Driver 17 for SQL Server"
        except ImportError:
            return "ODBC Driver 17 for SQL Server"

    def _conn_str(self) -> str:
        ssl = "yes" if self.config.ssl else "no"
        return (
            f"DRIVER={{{self._driver}}};"
            f"SERVER={self.config.host},{self.config.port};"
            f"DATABASE={self.config.database};"
            f"UID={self.config.username};"
            f"PWD={self.config.password};"
            f"Encrypt={ssl};"
            f"TrustServerCertificate=yes;"
            f"Connection Timeout=10;"
        )

    def connect(self) -> None:
        try:
            import pyodbc
        except ImportError:
            raise RuntimeError("pyodbc not installed. Run: pip install pyodbc")

        import pyodbc
        self._conn = pyodbc.connect(self._conn_str(), autocommit=False)
        self._conn.setdecoding(pyodbc.SQL_CHAR, encoding="utf-8")
        self._conn.setdecoding(pyodbc.SQL_WCHAR, encoding="utf-8")
        self._conn.setencoding(encoding="utf-8")
        logger.info(f"SQL Server connected: {self.config.host}:{self.config.port}/{self.config.database}")

    def disconnect(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        cur = self._conn.cursor()
        cur.execute(sql, params or [])
        return cur.fetchone()

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        cur = self._conn.cursor()
        cur.execute(sql, params or [])
        return [tuple(r) for r in cur.fetchall()]

    def stream_rows(
        self,
        table: str,
        where: str,
        columns: list[str],
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[list[tuple]]:
        col_list = ", ".join(f"[{c}]" for c in columns)
        sql = f"SELECT {col_list} FROM {table} WHERE {where}"
        if order_by:
            sql += f" ORDER BY {order_by}"
        cur = self._conn.cursor()
        cur.execute(sql)
        while True:
            rows = cur.fetchmany(batch_size)
            if not rows:
                break
            yield [tuple(r) for r in rows]
        cur.close()

    def list_tables(self, schema: str = "dbo") -> list[str]:
        sql = """
            SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES
            WHERE TABLE_SCHEMA = ? AND TABLE_TYPE = 'BASE TABLE'
            ORDER BY TABLE_NAME
        """
        return [r[0] for r in self.fetchall(sql, (schema,))]

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        # Row count from sys.partitions (no COUNT(*))
        size_sql = """
            SELECT
                p.rows,
                SUM(a.total_pages) * 8192
            FROM sys.tables t
            JOIN sys.schemas s ON t.schema_id = s.schema_id
            JOIN sys.indexes i ON t.object_id = i.object_id
            JOIN sys.partitions p ON i.object_id = p.object_id AND i.index_id = p.index_id
            JOIN sys.allocation_units a ON p.partition_id = a.container_id
            WHERE s.name = ? AND t.name = ? AND i.index_id <= 1
            GROUP BY p.rows
        """
        row = self.fetchone(size_sql, (schema, table))
        row_count = row[0] if row else 0
        size_bytes = row[1] if row else 0

        col_sql = """
            SELECT
                c.COLUMN_NAME,
                c.DATA_TYPE,
                c.IS_NULLABLE,
                c.NUMERIC_PRECISION,
                c.NUMERIC_SCALE,
                c.CHARACTER_MAXIMUM_LENGTH,
                CASE WHEN pk.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS IS_PK
            FROM INFORMATION_SCHEMA.COLUMNS c
            LEFT JOIN (
                SELECT ku.COLUMN_NAME
                FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
                JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE ku
                  ON tc.CONSTRAINT_NAME = ku.CONSTRAINT_NAME
                WHERE tc.TABLE_SCHEMA = ? AND tc.TABLE_NAME = ?
                  AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
            ) pk ON c.COLUMN_NAME = pk.COLUMN_NAME
            WHERE c.TABLE_SCHEMA = ? AND c.TABLE_NAME = ?
            ORDER BY c.ORDINAL_POSITION
        """
        col_rows = self.fetchall(col_sql, (schema, table, schema, table))
        columns = [
            ColumnMeta(
                name=r[0], data_type=r[1], nullable=(r[2] == "YES"),
                precision=r[3], scale=r[4], length=r[5],
                is_primary_key=bool(r[6]),
            )
            for r in col_rows
        ]
        return TableMeta(schema=schema, name=table,
                         row_count=row_count, size_bytes=size_bytes,
                         columns=columns)

    def list_schemas(self) -> list[str]:
        rows = self.fetchall("SELECT name FROM sys.schemas ORDER BY name")
        return [r[0] for r in rows]

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        """Full SQL Server metadata via sys catalog views."""
        tm = self.get_table_meta(schema, table)

        # ── Primary key ───────────────────────────────────────────
        pk_rows = self.fetchall(
            "SELECT col.name "
            "FROM sys.indexes ix "
            "JOIN sys.index_columns ic ON ix.object_id=ic.object_id AND ix.index_id=ic.index_id "
            "JOIN sys.columns col ON ic.object_id=col.object_id AND ic.column_id=col.column_id "
            "WHERE ix.object_id=OBJECT_ID(? + '.' + ?) AND ix.is_primary_key=1 "
            "ORDER BY ic.key_ordinal",
            (schema, table),
        )
        primary_key = [r[0] for r in pk_rows]

        # ── Indexes ───────────────────────────────────────────────
        idx_rows = self.fetchall(
            "SELECT ix.name, col.name, ix.is_unique, ix.type_desc "
            "FROM sys.indexes ix "
            "JOIN sys.index_columns ic ON ix.object_id=ic.object_id AND ix.index_id=ic.index_id "
            "JOIN sys.columns col ON ic.object_id=col.object_id AND ic.column_id=col.column_id "
            "WHERE ix.object_id=OBJECT_ID(? + '.' + ?) "
            "AND ix.is_primary_key=0 AND ix.type>0 "
            "ORDER BY ix.name, ic.key_ordinal",
            (schema, table),
        )
        idx_dict: dict = {}
        for iname, col, is_uniq, itype in idx_rows:
            if iname not in idx_dict:
                idx_dict[iname] = {"cols": [], "unique": bool(is_uniq), "type": itype or "NONCLUSTERED"}
            idx_dict[iname]["cols"].append(col)
        indexes = [
            IndexMeta(name=k, columns=v["cols"], is_unique=v["unique"],
                      is_primary=False, index_type="BTREE")
            for k, v in idx_dict.items()
        ]

        # ── Foreign keys ──────────────────────────────────────────
        fk_rows = self.fetchall(
            "SELECT fk.name, pc.name, rs.name, rt.name, rc.name, "
            "fk.delete_referential_action_desc, fk.update_referential_action_desc "
            "FROM sys.foreign_keys fk "
            "JOIN sys.foreign_key_columns fkc ON fk.object_id=fkc.constraint_object_id "
            "JOIN sys.columns pc ON fkc.parent_object_id=pc.object_id AND fkc.parent_column_id=pc.column_id "
            "JOIN sys.tables rt ON fkc.referenced_object_id=rt.object_id "
            "JOIN sys.schemas rs ON rt.schema_id=rs.schema_id "
            "JOIN sys.columns rc ON fkc.referenced_object_id=rc.object_id AND fkc.referenced_column_id=rc.column_id "
            "WHERE fk.parent_object_id=OBJECT_ID(? + '.' + ?) "
            "ORDER BY fk.name, fkc.constraint_column_id",
            (schema, table),
        )
        fk_dict: dict = {}
        for fname, col, rschema, rtable, rcol, del_act, upd_act in fk_rows:
            if fname not in fk_dict:
                fk_dict[fname] = {
                    "cols": [], "r_schema": rschema, "r_table": rtable,
                    "r_cols": [],
                    "del": (del_act or "NO_ACTION").replace("_", " "),
                    "upd": (upd_act or "NO_ACTION").replace("_", " "),
                }
            fk_dict[fname]["cols"].append(col)
            fk_dict[fname]["r_cols"].append(rcol)
        foreign_keys = [
            ForeignKeyMeta(name=k, columns=v["cols"], ref_schema=v["r_schema"],
                           ref_table=v["r_table"], ref_columns=v["r_cols"],
                           on_delete=v["del"], on_update=v["upd"])
            for k, v in fk_dict.items()
        ]

        # ── Unique constraints ────────────────────────────────────
        uq_rows = self.fetchall(
            "SELECT ix.name, col.name "
            "FROM sys.indexes ix "
            "JOIN sys.index_columns ic ON ix.object_id=ic.object_id AND ix.index_id=ic.index_id "
            "JOIN sys.columns col ON ic.object_id=col.object_id AND ic.column_id=col.column_id "
            "WHERE ix.object_id=OBJECT_ID(? + '.' + ?) AND ix.is_unique_constraint=1 "
            "ORDER BY ix.name, ic.key_ordinal",
            (schema, table),
        )
        uq_dict: dict = {}
        for cname, col in uq_rows:
            uq_dict.setdefault(cname, []).append(col)
        unique_constraints = [
            UniqueConstraintMeta(name=k, columns=v) for k, v in uq_dict.items()
        ]

        # ── Check constraints ─────────────────────────────────────
        ck_rows = self.fetchall(
            "SELECT cc.name, cc.definition "
            "FROM sys.check_constraints cc "
            "WHERE cc.parent_object_id=OBJECT_ID(? + '.' + ?)",
            (schema, table),
        )
        check_constraints = [
            CheckConstraintMeta(name=r[0], condition=str(r[1]).strip("()"))
            for r in ck_rows if r[1]
        ]

        # ── Triggers ──────────────────────────────────────────────
        trig_rows = self.fetchall(
            "SELECT t.name, "
            "CASE WHEN t.is_instead_of_trigger=1 THEN 'INSTEAD OF' "
            "     WHEN EXISTS(SELECT 1 FROM sys.trigger_events te "
            "                  WHERE te.object_id=t.object_id AND te.is_first=1) THEN 'AFTER' "
            "     ELSE 'AFTER' END, "
            "m.definition "
            "FROM sys.triggers t "
            "JOIN sys.sql_modules m ON t.object_id=m.object_id "
            "WHERE t.parent_id=OBJECT_ID(? + '.' + ?) AND t.is_disabled=0",
            (schema, table),
        )
        triggers = [
            TriggerMeta(name=r[0], timing=r[1], events=["INSERT", "UPDATE", "DELETE"],
                        body=str(r[2]) if r[2] else "")
            for r in trig_rows
        ]

        # ── Column defaults ───────────────────────────────────────
        def_rows = self.fetchall(
            "SELECT col.name, dc.definition "
            "FROM sys.default_constraints dc "
            "JOIN sys.columns col ON dc.parent_object_id=col.object_id "
            "AND dc.parent_column_id=col.column_id "
            "WHERE dc.parent_object_id=OBJECT_ID(? + '.' + ?)",
            (schema, table),
        )
        column_defaults = {r[0]: str(r[1]).strip("()") for r in def_rows if r[1]}

        # ── Comments (extended properties) ────────────────────────
        column_comments = {}
        table_comment = ""
        try:
            cmt_rows = self.fetchall(
                "SELECT col.name, CAST(ep.value AS NVARCHAR(MAX)) "
                "FROM sys.extended_properties ep "
                "JOIN sys.columns col ON ep.major_id=col.object_id AND ep.minor_id=col.column_id "
                "WHERE ep.major_id=OBJECT_ID(? + '.' + ?) AND ep.name='MS_Description' "
                "AND ep.minor_id>0",
                (schema, table),
            )
            column_comments = {r[0]: str(r[1]) for r in cmt_rows if r[1]}
            tc_row = self.fetchone(
                "SELECT CAST(value AS NVARCHAR(MAX)) FROM sys.extended_properties "
                "WHERE major_id=OBJECT_ID(? + '.' + ?) AND minor_id=0 AND name='MS_Description'",
                (schema, table),
            )
            table_comment = str(tc_row[0]) if tc_row and tc_row[0] else ""
        except Exception:
            pass

        # ── IDENTITY → SequenceMeta ───────────────────────────────
        sequences = []
        try:
            id_row = self.fetchone(
                "SELECT col.name, IDENT_CURRENT(? + '.' + ?), IDENT_INCR(? + '.' + ?) "
                "FROM sys.identity_columns col "
                "WHERE col.object_id=OBJECT_ID(? + '.' + ?)",
                (schema, table, schema, table, schema, table),
            )
            if id_row and id_row[0]:
                sequences.append(SequenceMeta(
                    name=f"seq_{table}_{id_row[0]}",
                    start_value=int(id_row[1] or 1),
                    increment_by=int(id_row[2] or 1),
                    owned_column=f"{table}.{id_row[0]}",
                ))
        except Exception:
            pass

        return FullTableMeta(
            schema=tm.schema, name=tm.name,
            row_count=tm.row_count, size_bytes=tm.size_bytes,
            columns=tm.columns,
            primary_key=primary_key,
            indexes=indexes,
            foreign_keys=foreign_keys,
            check_constraints=check_constraints,
            unique_constraints=unique_constraints,
            sequences=sequences,
            triggers=triggers,
            column_comments=column_comments,
            table_comment=table_comment,
            column_defaults=column_defaults,
        )

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """
        SQL Server BCP (Bulk Copy Program) — fastest bulk insert method.
        Writes data to temp file then calls BCP command-line tool.
        Falls back to BULK INSERT if BCP executable not found.
        """
        # Write all chunks to a temp file
        with tempfile.NamedTemporaryFile(
            mode="wb", suffix=".tsv", delete=False
        ) as f:
            tmp_path = f.name
            for chunk in data_iter:
                f.write(chunk)

        try:
            row_count = self._bcp_load(schema, table, tmp_path)
        except Exception as e:
            logger.warning(f"BCP failed ({e}), falling back to BULK INSERT")
            row_count = self._bulk_insert(schema, table, tmp_path, columns)
        finally:
            os.unlink(tmp_path)

        return row_count

    def _bcp_load(self, schema: str, table: str, filepath: str) -> int:
        """BCP command-line bulk load — fastest SQL Server method."""
        cmd = [
            "bcp",
            f"{self.config.database}.{schema}.{table}",
            "in", filepath,
            "-S", f"{self.config.host},{self.config.port}",
            "-U", self.config.username,
            "-P", self.config.password,
            "-c",           # character mode
            "-t", "\t",     # tab field terminator
            "-r", "\n",     # newline row terminator
            "-b", "10000",  # batch size
            "-e", "/dev/null",  # error file
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if result.returncode != 0:
            raise RuntimeError(f"BCP error: {result.stderr}")
        # Parse rows from BCP output: "X rows copied."
        for line in result.stdout.splitlines():
            if "rows copied" in line.lower():
                return int(line.strip().split()[0].replace(",", ""))
        return 0

    def _bulk_insert(
        self, schema: str, table: str, filepath: str, columns: list[str]
    ) -> int:
        """BULK INSERT fallback — file must be accessible to SQL Server."""
        col_list = ", ".join(f"[{c}]" for c in columns)
        sql = f"""
            BULK INSERT [{schema}].[{table}]
            FROM '{filepath}'
            WITH (
                FIELDTERMINATOR = '\\t',
                ROWTERMINATOR = '\\n',
                BATCHSIZE = 10000,
                TABLOCK
            )
        """
        cur = self._conn.cursor()
        cur.execute(sql)
        count = cur.rowcount
        self._conn.commit()
        return count

    def table_exists(self, schema: str, table: str) -> bool:
        row = self.fetchone(
            "SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA=? AND TABLE_NAME=?",
            (schema, table),
        )
        return row is not None

    def create_table_from_ddl(self, ddl: str) -> None:
        cur = self._conn.cursor()
        cur.execute(ddl)
        self._conn.commit()

    def disable_indexes(self, schema: str, table: str) -> None:
        """Disable all non-clustered indexes for faster bulk load."""
        sql = f"ALTER INDEX ALL ON [{schema}].[{table}] DISABLE"
        self._conn.cursor().execute(sql)
        self._conn.commit()

    def rebuild_indexes(self, schema: str, table: str) -> None:
        """Rebuild indexes after bulk load completes."""
        sql = f"ALTER INDEX ALL ON [{schema}].[{table}] REBUILD"
        self._conn.cursor().execute(sql)
        self._conn.commit()
