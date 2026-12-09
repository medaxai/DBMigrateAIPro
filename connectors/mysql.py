"""
MySQL / MariaDB Connector — uses LOAD DATA INFILE for bulk loading.

Supports MySQL 5.7+ and MariaDB 10.3+.
Full metadata extraction via INFORMATION_SCHEMA for post-data migration
(indexes, FKs, triggers, check constraints, comments).
"""
from typing import Any, Iterator, Optional

from loguru import logger

from .base import (
    BaseConnector, ColumnMeta, ConnectionConfig, TableMeta, FullTableMeta,
    IndexMeta, ForeignKeyMeta, CheckConstraintMeta, UniqueConstraintMeta,
    SequenceMeta, TriggerMeta,
)


class MySQLConnector(BaseConnector):

    def connect(self) -> None:
        try:
            import pymysql
        except ImportError:
            raise RuntimeError("pymysql not installed. Run: pip install pymysql")

        import pymysql
        self._conn = pymysql.connect(
            host=self.config.host,
            port=self.config.port,
            user=self.config.username,
            password=self.config.password,
            database=self.config.database,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.SSDictCursor,  # server-side cursor
            connect_timeout=10,
        )
        logger.info(f"MySQL connected: {self.config.host}:{self.config.port}/{self.config.database}")

    def disconnect(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            row = cur.fetchone()
            return tuple(row.values()) if row else None

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        with self._conn.cursor() as cur:
            cur.execute(sql, params)
            return [tuple(r.values()) for r in cur.fetchall()]

    def stream_rows(
        self,
        table: str,
        where: str,
        columns: list[str],
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[list[tuple]]:
        col_list = ", ".join(f"`{c}`" for c in columns)
        sql = f"SELECT {col_list} FROM {table} WHERE {where}"
        if order_by:
            sql += f" ORDER BY {order_by}"
        with self._conn.cursor() as cur:
            cur.execute(sql)
            while True:
                rows = cur.fetchmany(batch_size)
                if not rows:
                    break
                yield [tuple(r.values()) for r in rows]

    def list_tables(self, schema: str) -> list[str]:
        rows = self.fetchall(
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME",
            (schema,),
        )
        return [r[0] for r in rows]

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        row = self.fetchone(
            "SELECT TABLE_ROWS, DATA_LENGTH + INDEX_LENGTH FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
            (schema, table),
        )
        row_count = row[0] or 0
        size_bytes = row[1] or 0

        col_rows = self.fetchall(
            "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, NUMERIC_PRECISION, "
            "NUMERIC_SCALE, CHARACTER_MAXIMUM_LENGTH, COLUMN_KEY "
            "FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
            (schema, table),
        )

        columns = [
            ColumnMeta(
                name=r[0],
                data_type=r[1],
                nullable=(r[2] == "YES"),
                precision=r[3],
                scale=r[4],
                length=r[5],
                is_primary_key=(r[6] == "PRI"),
            )
            for r in col_rows
        ]

        return TableMeta(schema=schema, name=table,
                         row_count=row_count, size_bytes=size_bytes,
                         columns=columns)

    def list_schemas(self) -> list[str]:
        rows = self.fetchall(
            "SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA ORDER BY SCHEMA_NAME"
        )
        return [r[0] for r in rows]

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        """
        Full MySQL metadata: columns, PK, indexes, FKs, triggers,
        check/unique constraints, column defaults and comments.
        """
        tm = self.get_table_meta(schema, table)

        # ── Primary key columns ───────────────────────────────────
        pk_rows = self.fetchall(
            "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
            "AND CONSTRAINT_NAME='PRIMARY' ORDER BY ORDINAL_POSITION",
            (schema, table),
        )
        primary_key = [r[0] for r in pk_rows]

        # ── Indexes ───────────────────────────────────────────────
        idx_rows = self.fetchall(
            "SELECT INDEX_NAME, COLUMN_NAME, NON_UNIQUE, INDEX_TYPE "
            "FROM INFORMATION_SCHEMA.STATISTICS "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
            "ORDER BY INDEX_NAME, SEQ_IN_INDEX",
            (schema, table),
        )
        idx_dict: dict = {}
        for iname, col, non_unique, itype in idx_rows:
            if iname == "PRIMARY":
                continue
            if iname not in idx_dict:
                idx_dict[iname] = {
                    "cols": [], "unique": non_unique == 0,
                    "type": itype or "BTREE",
                }
            idx_dict[iname]["cols"].append(col)
        indexes = [
            IndexMeta(
                name=k, columns=v["cols"], is_unique=v["unique"],
                is_primary=False,
                index_type=v["type"] if v["type"] in ("BTREE","HASH","FULLTEXT","SPATIAL") else "BTREE",
            )
            for k, v in idx_dict.items()
        ]

        # ── Foreign keys ──────────────────────────────────────────
        fk_rows = self.fetchall(
            "SELECT k.CONSTRAINT_NAME, k.COLUMN_NAME, "
            "k.REFERENCED_TABLE_SCHEMA, k.REFERENCED_TABLE_NAME, "
            "k.REFERENCED_COLUMN_NAME, r.DELETE_RULE, r.UPDATE_RULE "
            "FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE k "
            "JOIN INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS r "
            "  ON r.CONSTRAINT_SCHEMA=k.CONSTRAINT_SCHEMA "
            "  AND r.CONSTRAINT_NAME=k.CONSTRAINT_NAME "
            "WHERE k.TABLE_SCHEMA=%s AND k.TABLE_NAME=%s "
            "AND k.REFERENCED_TABLE_NAME IS NOT NULL "
            "ORDER BY k.CONSTRAINT_NAME, k.ORDINAL_POSITION",
            (schema, table),
        )
        fk_dict: dict = {}
        for cname, col, ref_schema, ref_table, ref_col, del_rule, upd_rule in fk_rows:
            if cname not in fk_dict:
                fk_dict[cname] = {
                    "cols": [], "r_schema": ref_schema or schema,
                    "r_table": ref_table, "r_cols": [],
                    "del": del_rule or "NO ACTION",
                    "upd": upd_rule or "NO ACTION",
                }
            fk_dict[cname]["cols"].append(col)
            fk_dict[cname]["r_cols"].append(ref_col)
        foreign_keys = [
            ForeignKeyMeta(
                name=k, columns=v["cols"],
                ref_schema=v["r_schema"], ref_table=v["r_table"],
                ref_columns=v["r_cols"],
                on_delete=v["del"], on_update=v["upd"],
            )
            for k, v in fk_dict.items()
        ]

        # ── Unique constraints ────────────────────────────────────
        uq_rows = self.fetchall(
            "SELECT c.CONSTRAINT_NAME, k.COLUMN_NAME "
            "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS c "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE k "
            "  ON k.CONSTRAINT_SCHEMA=c.CONSTRAINT_SCHEMA "
            "  AND k.CONSTRAINT_NAME=c.CONSTRAINT_NAME "
            "  AND k.TABLE_NAME=c.TABLE_NAME "
            "WHERE c.TABLE_SCHEMA=%s AND c.TABLE_NAME=%s "
            "AND c.CONSTRAINT_TYPE='UNIQUE' "
            "ORDER BY c.CONSTRAINT_NAME, k.ORDINAL_POSITION",
            (schema, table),
        )
        uq_dict: dict = {}
        for cname, col in uq_rows:
            uq_dict.setdefault(cname, []).append(col)
        unique_constraints = [
            UniqueConstraintMeta(name=k, columns=v)
            for k, v in uq_dict.items()
        ]

        # ── Check constraints (MySQL 8.0.16+) ────────────────────
        check_constraints = []
        try:
            ck_rows = self.fetchall(
                "SELECT cc.CONSTRAINT_NAME, cc.CHECK_CLAUSE "
                "FROM INFORMATION_SCHEMA.CHECK_CONSTRAINTS cc "
                "JOIN INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
                "  ON tc.CONSTRAINT_SCHEMA=cc.CONSTRAINT_SCHEMA "
                "  AND tc.CONSTRAINT_NAME=cc.CONSTRAINT_NAME "
                "WHERE tc.TABLE_SCHEMA=%s AND tc.TABLE_NAME=%s "
                "AND tc.CONSTRAINT_TYPE='CHECK'",
                (schema, table),
            )
            check_constraints = [
                CheckConstraintMeta(name=r[0], condition=str(r[1]))
                for r in ck_rows
                if r[1] and "is not null" not in str(r[1]).lower()
            ]
        except Exception:
            pass  # MySQL < 8.0.16 doesn't have CHECK_CONSTRAINTS view

        # ── Triggers ──────────────────────────────────────────────
        trig_rows = self.fetchall(
            "SELECT TRIGGER_NAME, ACTION_TIMING, EVENT_MANIPULATION, "
            "ACTION_STATEMENT "
            "FROM INFORMATION_SCHEMA.TRIGGERS "
            "WHERE TRIGGER_SCHEMA=%s AND EVENT_OBJECT_TABLE=%s",
            (schema, table),
        )
        triggers = [
            TriggerMeta(
                name=r[0], timing=r[1],
                events=[r[2]],
                body=str(r[3]) if r[3] else "",
            )
            for r in trig_rows
        ]

        # ── Column defaults + comments ────────────────────────────
        col_info = self.fetchall(
            "SELECT COLUMN_NAME, COLUMN_DEFAULT, COLUMN_COMMENT "
            "FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION",
            (schema, table),
        )
        column_defaults = {}
        column_comments = {}
        for cname, default, comment in col_info:
            if default is not None and str(default).strip():
                column_defaults[cname] = str(default).strip()
            if comment:
                column_comments[cname] = str(comment)

        # ── Table comment ─────────────────────────────────────────
        tc_row = self.fetchone(
            "SELECT TABLE_COMMENT FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
            (schema, table),
        )
        table_comment = tc_row[0] if tc_row and tc_row[0] else ""

        # ── AUTO_INCREMENT → SequenceMeta ─────────────────────────
        # MySQL doesn't have sequences; AUTO_INCREMENT is the equivalent.
        # We model each AUTO_INCREMENT column as a SequenceMeta so the
        # target can create a SERIAL/SEQUENCE with the correct start value.
        sequences = []
        for col in tm.columns:
            default_val = column_defaults.get(col.name, "")
            # AUTO_INCREMENT columns show up with EXTRA='auto_increment'
            # but COLUMN_DEFAULT is usually NULL; detect via COLUMN_KEY='PRI'
            # and data_type containing 'int'
            pass  # AUTO_INCREMENT handled by TypeMapper (INT→SERIAL)
        try:
            ai_row = self.fetchone(
                "SELECT AUTO_INCREMENT FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
                (schema, table),
            )
            if ai_row and ai_row[0] and ai_row[0] > 1:
                # Find the AUTO_INCREMENT column
                ai_col_row = self.fetchone(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND EXTRA LIKE '%%auto_increment%%'",
                    (schema, table),
                )
                if ai_col_row:
                    sequences.append(SequenceMeta(
                        name=f"seq_{table}_{ai_col_row[0]}",
                        start_value=int(ai_row[0]),
                        increment_by=1,
                        owned_column=f"{table}.{ai_col_row[0]}",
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
        """MySQL LOAD DATA LOCAL INFILE via pipe — fastest bulk method."""
        import io, pymysql

        col_list = ", ".join(f"`{c}`" for c in columns)
        buf = io.BytesIO()
        for chunk in data_iter:
            buf.write(chunk)
        buf.seek(0)

        sql = (
            f"LOAD DATA LOCAL INFILE 'dummy' INTO TABLE `{schema}`.`{table}` "
            f"FIELDS TERMINATED BY '\\t' LINES TERMINATED BY '\\n' ({col_list})"
        )

        with self._conn.cursor() as cur:
            cur.execute(sql, file_object=buf)
            count = cur.rowcount

        self._conn.commit()
        return count
