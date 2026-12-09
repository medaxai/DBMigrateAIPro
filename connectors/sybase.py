"""
Sybase ASE / SAP ASE Connector — uses pyodbc for connectivity.

Supports Sybase ASE 15.x–16.x and SAP ASE 16.0.
Uses ODBC (FreeTDS on Linux, SAP ASE ODBC on Windows).
"""
from typing import Any, Iterator, Optional

from loguru import logger

from .base import (
    BaseConnector, ColumnMeta, ConnectionConfig, TableMeta, FullTableMeta,
    IndexMeta, ForeignKeyMeta, CheckConstraintMeta, UniqueConstraintMeta,
    SequenceMeta, TriggerMeta,
)


class SybaseConnector(BaseConnector):
    """
    Sybase ASE connector using pyodbc.
    Connection string uses FreeTDS or SAP ASE ODBC driver.
    """

    def connect(self) -> None:
        try:
            import pyodbc
        except ImportError:
            raise RuntimeError(
                "pyodbc not installed. Run: pip install pyodbc\n"
                "Also ensure FreeTDS or SAP ASE ODBC driver is installed."
            )

        port = self.config.port or 5000
        # Try SAP ASE ODBC driver, fall back to FreeTDS
        driver = self._detect_driver()

        conn_str = (
            f"DRIVER={{{driver}}};"
            f"SERVER={self.config.host};"
            f"PORT={port};"
            f"DATABASE={self.config.database};"
            f"UID={self.config.username};"
            f"PWD={self.config.password};"
            f"charset=utf8;"
        )

        import pyodbc
        self._conn = pyodbc.connect(conn_str, timeout=30)
        self._conn.setdecoding(pyodbc.SQL_CHAR, encoding="utf-8")
        self._conn.setdecoding(pyodbc.SQL_WCHAR, encoding="utf-8")
        self._conn.setencoding(encoding="utf-8")
        logger.info(
            f"Sybase connected: {self.config.host}:{port}/{self.config.database} "
            f"(driver={driver})"
        )

    @staticmethod
    def _detect_driver() -> str:
        """Auto-detect best available ODBC driver for Sybase."""
        import pyodbc
        drivers = pyodbc.drivers()
        # Prefer SAP ASE ODBC driver
        for d in drivers:
            if "adaptive server" in d.lower() or "sap ase" in d.lower():
                return d
        # FreeTDS (common on Linux)
        for d in drivers:
            if "freetds" in d.lower():
                return d
        # Fallback
        return "FreeTDS"

    def disconnect(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        cur = self._conn.cursor()
        cur.execute(sql, params or ())
        row = cur.fetchone()
        cur.close()
        return tuple(row) if row else None

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        cur = self._conn.cursor()
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        cur.close()
        return [tuple(r) for r in rows]

    def stream_rows(
        self,
        table: str,
        where: str,
        columns: list[str],
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[list[tuple]]:
        col_list = ", ".join(f'[{c}]' for c in columns)
        sql = f"SELECT {col_list} FROM {table}"
        if where:
            sql += f" WHERE {where}"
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
        rows = self.fetchall(
            "SELECT name FROM sysobjects "
            "WHERE type = 'U' ORDER BY name"
        )
        return [r[0] for r in rows]

    def list_schemas(self) -> list[str]:
        rows = self.fetchall(
            "SELECT name FROM sysusers WHERE uid < 16384 ORDER BY name"
        )
        return [r[0] for r in rows]

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        # Row count + size estimate
        row = self.fetchone(
            "SELECT row_count(db_id(), object_id(?)), "
            "data_pages(db_id(), object_id(?)) * @@maxpagesize",
            (table, table),
        )
        if row:
            row_count = row[0] or 0
            size_bytes = row[1] or 0
        else:
            # Fallback
            r = self.fetchone(f"SELECT COUNT(*) FROM [{schema}].[{table}]")
            row_count = r[0] if r else 0
            size_bytes = 0

        # Column metadata
        col_rows = self.fetchall(
            "SELECT c.name, t.name AS type_name, "
            "CASE WHEN c.status & 8 = 8 THEN 'YES' ELSE 'NO' END, "
            "c.prec, c.scale, c.length, "
            "CASE WHEN EXISTS(SELECT 1 FROM sysindexes i "
            "  JOIN syskeys k ON i.id = k.id AND i.indid = k.indid "
            "  WHERE i.id = c.id AND k.key1 = c.colid "
            "  AND i.status & 2048 = 2048) THEN 1 ELSE 0 END "
            "FROM syscolumns c "
            "JOIN systypes t ON c.usertype = t.usertype "
            "WHERE c.id = object_id(?) ORDER BY c.colid",
            (f"{schema}.{table}",),
        )

        columns = [
            ColumnMeta(
                name=r[0], data_type=r[1],
                nullable=(r[2] == "YES"),
                precision=r[3], scale=r[4], length=r[5],
                is_primary_key=bool(r[6]),
            )
            for r in col_rows
        ]
        return TableMeta(
            schema=schema, name=table,
            row_count=row_count, size_bytes=size_bytes,
            columns=columns,
        )

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        """Full Sybase metadata via system tables."""
        tm = self.get_table_meta(schema, table)
        obj_id_param = f"{schema}.{table}"

        # ── Primary key ───────────────────────────────────────────
        pk_rows = self.fetchall(
            "SELECT INDEX_COL(?, c.indid, c.colid) "
            "FROM sysindexes i "
            "JOIN syscolumns c ON c.id = i.id "
            "WHERE i.id = object_id(?) AND i.status & 2048 = 2048 "
            "AND INDEX_COL(?, i.indid, c.colid) IS NOT NULL "
            "ORDER BY c.colid",
            (obj_id_param, obj_id_param, obj_id_param),
        )
        primary_key = [r[0] for r in pk_rows if r[0]]

        # ── Indexes ───────────────────────────────────────────────
        idx_rows = self.fetchall(
            "SELECT i.name, INDEX_COL(?, i.indid, 1), "
            "INDEX_COL(?, i.indid, 2), INDEX_COL(?, i.indid, 3), "
            "CASE WHEN i.status & 2 = 2 THEN 1 ELSE 0 END "
            "FROM sysindexes i "
            "WHERE i.id = object_id(?) AND i.indid > 0 AND i.indid < 255 "
            "AND i.status & 2048 = 0 "
            "ORDER BY i.name",
            (obj_id_param, obj_id_param, obj_id_param, obj_id_param),
        )
        indexes = []
        for iname, c1, c2, c3, is_uniq in idx_rows:
            cols = [c for c in [c1, c2, c3] if c]
            if cols and iname:
                indexes.append(IndexMeta(
                    name=iname, columns=cols, is_unique=bool(is_uniq),
                    is_primary=False, index_type="BTREE",
                ))

        # ── Foreign keys ──────────────────────────────────────────
        fk_rows = self.fetchall(
            "SELECT object_name(r.constrid), "
            "COL_NAME(r.tableid, r.fokey1), "
            "object_name(r.reftabid), "
            "COL_NAME(r.reftabid, r.refkey1) "
            "FROM sysreferences r "
            "WHERE r.tableid = object_id(?)",
            (obj_id_param,),
        )
        foreign_keys = [
            ForeignKeyMeta(
                name=r[0] or f"fk_{table}_{i}",
                columns=[r[1]] if r[1] else [],
                ref_schema=schema,
                ref_table=r[2] or "",
                ref_columns=[r[3]] if r[3] else [],
                on_delete="NO ACTION",
                on_update="NO ACTION",
            )
            for i, r in enumerate(fk_rows) if r[1]
        ]

        # ── Check constraints ─────────────────────────────────────
        ck_rows = self.fetchall(
            "SELECT object_name(constrid), text "
            "FROM sysconstraints sc "
            "JOIN syscomments cm ON sc.constrid = cm.id "
            "WHERE sc.tableid = object_id(?) AND sc.status & 128 = 128",
            (obj_id_param,),
        )
        check_constraints = [
            CheckConstraintMeta(name=r[0] or f"ck_{i}", condition=str(r[1]).strip())
            for i, r in enumerate(ck_rows) if r[1]
        ]

        # ── Unique constraints ────────────────────────────────────
        unique_constraints = [
            UniqueConstraintMeta(name=idx.name, columns=idx.columns)
            for idx in indexes if idx.is_unique
        ]

        # ── Triggers ──────────────────────────────────────────────
        trig_rows = self.fetchall(
            "SELECT t.name, cm.text "
            "FROM sysobjects t "
            "JOIN syscomments cm ON t.id = cm.id "
            "WHERE t.type = 'TR' "
            "AND t.deltrig = object_id(?) OR t.instrig = object_id(?) "
            "OR t.updtrig = object_id(?)",
            (obj_id_param, obj_id_param, obj_id_param),
        )
        triggers = [
            TriggerMeta(
                name=r[0], timing="AFTER",
                events=["INSERT", "UPDATE", "DELETE"],
                body=str(r[1]) if r[1] else "",
            )
            for r in trig_rows if r[0]
        ]

        # ── Column defaults ───────────────────────────────────────
        def_rows = self.fetchall(
            "SELECT c.name, cm.text "
            "FROM syscolumns c "
            "JOIN syscomments cm ON c.cdefault = cm.id "
            "WHERE c.id = object_id(?) AND c.cdefault > 0",
            (obj_id_param,),
        )
        column_defaults = {r[0]: str(r[1]).strip() for r in def_rows if r[1]}

        # ── IDENTITY → SequenceMeta ───────────────────────────────
        sequences = []
        try:
            id_rows = self.fetchall(
                "SELECT c.name, IDENT_CURRENT(?) "
                "FROM syscolumns c "
                "WHERE c.id = object_id(?) AND c.status & 128 = 128",
                (table, obj_id_param),
            )
            for cname, curr_val in id_rows:
                sequences.append(SequenceMeta(
                    name=f"seq_{table}_{cname}",
                    start_value=int(curr_val or 1),
                    increment_by=1,
                    owned_column=f"{table}.{cname}",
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
            column_comments={},
            table_comment="",
            column_defaults=column_defaults,
        )

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """Insert rows via executemany (Sybase BCP not exposed via pyodbc)."""
        col_list = ", ".join(f"[{c}]" for c in columns)
        placeholders = ", ".join(["?"] * len(columns))
        sql = f"INSERT INTO [{schema}].[{table}] ({col_list}) VALUES ({placeholders})"

        total = 0
        with self._conn.cursor() as cur:
            cur.fast_executemany = True
            for chunk in data_iter:
                if isinstance(chunk, bytes):
                    # Parse tab-delimited text
                    lines = chunk.decode("utf-8").strip().split("\n")
                    rows = [tuple(line.split("\t")) for line in lines if line]
                else:
                    rows = chunk
                if rows:
                    cur.executemany(sql, rows)
                    total += len(rows)
        self._conn.commit()
        return total
