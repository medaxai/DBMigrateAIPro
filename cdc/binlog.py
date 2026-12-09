"""
MySQL Binlog CDC Reader
Streams INSERT/UPDATE/DELETE events from MySQL binary log using mysql-replication.

Requires:
  - pip install mysql-replication
  - MySQL server setting: binlog_format=ROW  (not STATEMENT or MIXED)
  - MySQL user with REPLICATION SLAVE, REPLICATION CLIENT privileges:
      GRANT REPLICATION SLAVE, REPLICATION CLIENT ON *.* TO 'cdc_user'@'%';

Usage::

    reader = BinlogReader(config, databases=["mydb"], tables=["orders"])
    for event in reader.stream(resume_pos=None):
        print(event)
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Generator, Optional

from loguru import logger

from .logminer import CDCEvent, CDCOperation   # reuse event model


# ── Resume position ───────────────────────────────────────────────────────────

@dataclass
class BinlogPosition:
    """Serializable binlog cursor position for resume."""
    log_file: str
    log_pos: int

    def to_dict(self) -> dict:
        return {"log_file": self.log_file, "log_pos": self.log_pos}

    @classmethod
    def from_dict(cls, d: dict) -> "BinlogPosition":
        return cls(log_file=d["log_file"], log_pos=d["log_pos"])

    def __str__(self) -> str:
        return f"{self.log_file}:{self.log_pos}"


# ── Reader ────────────────────────────────────────────────────────────────────

class BinlogReader:
    """
    Stream CDC events from MySQL binary log.

    Parameters
    ----------
    config : dict
        MySQL connection params: host, port, user, password, server_id.
        server_id must be unique across all replicas (e.g. 9999).
    databases : list[str], optional
        Filter to these databases only.
    tables : list[str], optional
        Filter to these tables only (unqualified names).
    poll_interval : float
        Seconds to sleep when no new events (default 1.0).
    """

    def __init__(
        self,
        config: dict,
        databases: list[str] | None = None,
        tables: list[str] | None = None,
        poll_interval: float = 1.0,
    ):
        self.config = config
        self.databases = [d.lower() for d in (databases or [])]
        self.tables = [t.lower() for t in (tables or [])]
        self.poll_interval = poll_interval
        self._stop_event = threading.Event()

    # ── Public API ────────────────────────────────────────────────────────────

    def get_current_position(self) -> BinlogPosition:
        """Return current master binlog position (SHOW MASTER STATUS)."""
        import pymysql
        conn = pymysql.connect(**self._conn_kwargs())
        try:
            cur = conn.cursor()
            cur.execute("SHOW MASTER STATUS")
            row = cur.fetchone()
            if not row:
                raise RuntimeError(
                    "SHOW MASTER STATUS returned nothing — enable binary logging: "
                    "set global log_bin=ON"
                )
            return BinlogPosition(log_file=row[0], log_pos=row[1])
        finally:
            conn.close()

    def stream(
        self,
        resume_pos: Optional[BinlogPosition] = None,
        callback: Optional[Callable[[CDCEvent], None]] = None,
    ) -> Generator[CDCEvent, None, None]:
        """
        Yield CDC events from MySQL binlog.

        Parameters
        ----------
        resume_pos : BinlogPosition, optional
            Resume from this position. If None, reads from current position.
        callback : callable, optional
            Called with each CDCEvent instead of yielding.
        """
        try:
            from pymysqlreplication import BinLogStreamReader
            from pymysqlreplication.row_event import (
                WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent,
            )
        except ImportError:
            raise ImportError(
                "mysql-replication is required for MySQL CDC. "
                "pip install mysql-replication"
            )

        if resume_pos is None:
            resume_pos = self.get_current_position()
            logger.info(f"MySQL binlog starting from {resume_pos}")

        stream_kwargs = dict(
            connection_settings=self._conn_kwargs(),
            server_id=self.config.get("server_id", 9999),
            log_file=resume_pos.log_file,
            log_pos=resume_pos.log_pos,
            resume_stream=True,
            blocking=True,
            only_events=[WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent],
        )
        if self.databases:
            stream_kwargs["only_schemas"] = self.databases
        if self.tables:
            stream_kwargs["only_tables"] = self.tables

        stream = BinLogStreamReader(**stream_kwargs)

        try:
            for binlog_event in stream:
                if self._stop_event.is_set():
                    break

                schema = binlog_event.schema
                table = binlog_event.table

                # Apply filters if set
                if self.databases and schema.lower() not in self.databases:
                    continue
                if self.tables and table.lower() not in self.tables:
                    continue

                events = self._parse_binlog_event(binlog_event, schema, table)
                for event in events:
                    if callback:
                        callback(event)
                    else:
                        yield event

        finally:
            stream.close()
            logger.info("MySQL binlog stream closed")

    def stop(self):
        self._stop_event.set()

    # ── Internal ──────────────────────────────────────────────────────────────

    def _conn_kwargs(self) -> dict:
        return {
            "host":   self.config.get("host", "localhost"),
            "port":   int(self.config.get("port", 3306)),
            "user":   self.config["user"],
            "passwd": self.config["password"],
        }

    def _parse_binlog_event(self, event, schema: str, table: str) -> list[CDCEvent]:
        from pymysqlreplication.row_event import (
            WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent,
        )
        ts = datetime.fromtimestamp(event.timestamp) if event.timestamp else datetime.now()
        results = []

        if isinstance(event, WriteRowsEvent):
            for row in event.rows:
                results.append(CDCEvent(
                    scn=event.packet.log_pos,
                    timestamp=ts,
                    operation=CDCOperation.INSERT,
                    schema=schema,
                    table=table,
                    row_data=dict(row["values"]),
                    old_data={},
                    sql_redo="",
                ))

        elif isinstance(event, UpdateRowsEvent):
            for row in event.rows:
                results.append(CDCEvent(
                    scn=event.packet.log_pos,
                    timestamp=ts,
                    operation=CDCOperation.UPDATE,
                    schema=schema,
                    table=table,
                    row_data=dict(row["after_values"]),
                    old_data=dict(row["before_values"]),
                    sql_redo="",
                ))

        elif isinstance(event, DeleteRowsEvent):
            for row in event.rows:
                results.append(CDCEvent(
                    scn=event.packet.log_pos,
                    timestamp=ts,
                    operation=CDCOperation.DELETE,
                    schema=schema,
                    table=table,
                    row_data={},
                    old_data=dict(row["values"]),
                    sql_redo="",
                ))

        return results


# ── GTID-based reader (MySQL 5.6+ recommended) ────────────────────────────────

class GTIDBinlogReader(BinlogReader):
    """
    Binlog reader using GTID (Global Transaction ID) instead of file+pos.
    More reliable for failover/replica switchover scenarios.

    Extra config key: ``gtid_set`` — resume from this GTID set string.
    Example: ``"3E11FA47-71CA-11E1-9E33-C80AA9429562:1-23"``
    """

    def stream(
        self,
        resume_pos: Optional[BinlogPosition] = None,
        callback: Optional[Callable[[CDCEvent], None]] = None,
    ) -> Generator[CDCEvent, None, None]:
        try:
            from pymysqlreplication import BinLogStreamReader
            from pymysqlreplication.row_event import (
                WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent,
            )
        except ImportError:
            raise ImportError("pip install mysql-replication")

        gtid_set = self.config.get("gtid_set", "")
        if not gtid_set and resume_pos is None:
            # Get current GTID
            gtid_set = self._get_current_gtid()

        logger.info(f"MySQL GTID binlog starting from: {gtid_set or '(current)'}")

        stream_kwargs = dict(
            connection_settings=self._conn_kwargs(),
            server_id=self.config.get("server_id", 9999),
            blocking=True,
            only_events=[WriteRowsEvent, UpdateRowsEvent, DeleteRowsEvent],
            auto_position=gtid_set,
        )
        if self.databases:
            stream_kwargs["only_schemas"] = self.databases
        if self.tables:
            stream_kwargs["only_tables"] = self.tables

        stream = BinLogStreamReader(**stream_kwargs)
        try:
            for binlog_event in stream:
                if self._stop_event.is_set():
                    break
                schema = binlog_event.schema
                table = binlog_event.table
                events = self._parse_binlog_event(binlog_event, schema, table)
                for event in events:
                    if callback:
                        callback(event)
                    else:
                        yield event
        finally:
            stream.close()

    def _get_current_gtid(self) -> str:
        import pymysql
        conn = pymysql.connect(**self._conn_kwargs())
        try:
            cur = conn.cursor()
            cur.execute("SELECT @@GLOBAL.GTID_EXECUTED")
            row = cur.fetchone()
            return row[0] if row else ""
        finally:
            conn.close()
