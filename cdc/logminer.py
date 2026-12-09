"""
Oracle LogMiner CDC Reader
Streams INSERT/UPDATE/DELETE events from Oracle redo logs using LogMiner.

Requires:
  - Oracle 11g+ (LogMiner is available from 9i but API differs)
  - DBA_LOGMNR_CONTENTS SELECT privilege
  - EXECUTE on DBMS_LOGMNR and DBMS_LOGMNR_D
  - Supplemental logging enabled on source tables:
      ALTER TABLE <table> ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS;

Usage::

    reader = LogMinerReader(config, tables=["HR.EMPLOYEES"])
    for event in reader.stream(start_scn=None):
        print(event)
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Callable, Generator, Optional

from loguru import logger


# ── Event model ───────────────────────────────────────────────────────────────

#: Oracle month abbreviations, so parsing never depends on the host locale
#: the way strptime's %b does.
_ORACLE_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}

#: Tried in order once the month name has been normalised to a number.
_ORACLE_DT_FORMATS = (
    "%d-%m-%y %I.%M.%S.%f %p",      # 10-OCT-26 03.36.36.690000 PM
    "%d-%m-%Y %I.%M.%S.%f %p",
    "%d-%m-%y %I:%M:%S %p",
    "%d-%m-%y %H.%M.%S.%f",
    "%d-%m-%Y %H.%M.%S.%f",
    "%d-%m-%y %H:%M:%S",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%y",
    "%d-%m-%Y",
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d",
)

#: The ISO renderings the reader's session is pinned to.
_ISO_DT = re.compile(r"\d{4}-\d{2}-\d{2}(?: \d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)?\Z")


def parse_oracle_datetime(literal: str):
    """Oracle date/timestamp rendering -> datetime, or None if unrecognised.

    LogMiner renders temporal values in Oracle's NLS display format, which
    PostgreSQL will not accept: applying "10-OCT-26 03.36.36.690000 PM" to a
    timestamp column fails with "invalid input syntax" and loses the row.
    Handing the driver a real datetime avoids the question entirely.

    Returning None rather than raising lets the caller fall back to the raw
    text: a value the target happens to accept is better than no row at all.
    """
    import datetime as _dt
    import re as _re

    text = (literal or "").strip().strip("'").strip()
    if not text:
        return None
    # Fast path: the reader pins the session to ISO renderings (see
    # LogMinerReader._NLS_SESSION_FORMATS), so this is what nearly every value
    # looks like. None of the DD-MM formats tried first can match an ISO
    # string, so answering it here gives the same result without the failed
    # strptime attempts that dominated apply time.
    if _ISO_DT.match(text):
        try:
            return _dt.datetime.fromisoformat(text)
        except ValueError:          # e.g. month 13: strptime rejects it too
            return None

    def _month_to_number(match):
        name = match.group(0).upper()
        num = _ORACLE_MONTHS.get(name)
        return f"{num:02d}" if num else match.group(0)

    text = _re.sub(r"(?<=-)[A-Za-z]{3}(?=-)", _month_to_number, text)
    text = _re.sub(r"\s+", " ", text)

    for fmt in _ORACLE_DT_FORMATS:
        try:
            return _dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


class CDCOperation(str, Enum):
    INSERT = "INSERT"
    UPDATE = "UPDATE"
    DELETE = "DELETE"
    DDL    = "DDL"
    COMMIT = "COMMIT"


@dataclass
class CDCEvent:
    scn: int
    timestamp: datetime
    operation: CDCOperation
    schema: str
    table: str
    row_data: dict           # col → new value  (INSERT / UPDATE after-image)
    old_data: dict           # col → old value  (UPDATE / DELETE before-image)
    tx_id: str = ""
    sql_redo: str = ""
    # Commit SCN of the source transaction this change belongs to. All changes
    # in one Oracle transaction share it, so it — not the per-change `scn` — is
    # the correct key for transaction grouping, commit ordering, and the resume
    # checkpoint. Defaults to 0 for readers that don't populate it.
    commit_scn: int = 0
    # Where mining must restart to see, from its first change, every
    # transaction committed after this one: the start SCN of the oldest
    # transaction open on the source when this event's window was planned.
    # Stored with the checkpoint. 0 = not provided (resume from commit_scn).
    restart_scn: int = 0

    @property
    def table_fqn(self) -> str:
        return f"{self.schema}.{self.table}"


# ── Reader ────────────────────────────────────────────────────────────────────

class LogMinerReader:
    """
    Poll Oracle LogMiner for CDC events.

    Parameters
    ----------
    config : dict
        Oracle connection kwargs (host, port, service, user, password).
    tables : list[str]
        Fully-qualified table names to track, e.g. ``["HR.EMPLOYEES"]``.
    poll_interval : float
        Seconds between LogMiner polls (default 5s).
    batch_size : int
        Max rows fetched per poll cycle.
    """

    # Start a *bounded* LogMiner session over an explicit SCN window.
    #
    # NOTE: CONTINUOUS_MINE was deprecated in Oracle 12.2 and DESUPPORTED in 19c
    # (START_LOGMNR raises ORA-44609). Since most current databases run 19c+, we
    # do NOT use it. Instead we register the covering redo log files ourselves
    # (see _register_logs) and mine the range [STARTSCN, ENDSCN], re-registering
    # the newest logs each poll cycle to pick up log switches — the behaviour
    # CONTINUOUS_MINE used to provide automatically.
    _START_SQL = """
        BEGIN
          DBMS_LOGMNR.START_LOGMNR(
            STARTSCN => :start_scn,
            ENDSCN   => :end_scn,
            OPTIONS  =>
              DBMS_LOGMNR.DICT_FROM_ONLINE_CATALOG +
              DBMS_LOGMNR.COMMITTED_DATA_ONLY +
              -- NO_ROWID_IN_STMT is the real option (there is no
              -- NO_ROWID_IN_REDO — it raises PLS-00302 at START_LOGMNR).
              DBMS_LOGMNR.NO_ROWID_IN_STMT +
              DBMS_LOGMNR.PRINT_PRETTY_SQL
          );
        END;
    """

    # Archived redo logs whose change range overlaps (start_scn, end_scn].
    # (THREAD#, SEQUENCE#) lets us dedup against the online log that holds the
    # same redo — adding both raises ORA-01289 (duplicate logfile). On RAC every
    # instance writes its own thread with its own SEQUENCE# numbering, so the
    # sequence alone is not a log's identity: thread 2's log 100 is not thread
    # 1's log 100, and LogMiner needs the logs of every thread to merge them.
    _ARCHIVED_LOGS_SQL = """
        SELECT THREAD#, SEQUENCE#, NAME, FIRST_CHANGE#
        FROM V$ARCHIVED_LOG
        WHERE FIRST_CHANGE# <= :end_scn
          AND NEXT_CHANGE#  > :start_scn
          AND STANDBY_DEST = 'NO'
          AND DELETED = 'NO'
          AND NAME IS NOT NULL
        ORDER BY FIRST_CHANGE#
    """

    # Online redo logs whose change range overlaps (start_scn, end_scn].
    # One member per group (MIN) is enough even when redo is multiplexed.
    _ONLINE_LOGS_SQL = """
        SELECT l.THREAD#, l.SEQUENCE#, MIN(lf.MEMBER) AS MEMBER, l.FIRST_CHANGE#
        FROM V$LOG l
        JOIN V$LOGFILE lf ON l.GROUP# = lf.GROUP#
        WHERE l.FIRST_CHANGE# <= :end_scn
          AND (l.NEXT_CHANGE# > :start_scn OR l.STATUS = 'CURRENT')
        GROUP BY l.THREAD#, l.SEQUENCE#, l.FIRST_CHANGE#
        ORDER BY l.FIRST_CHANGE#
    """

    # Order by COMMIT_SCN first so every transaction's changes arrive as one
    # contiguous, commit-ordered run — this is what lets the applier detect
    # transaction boundaries (XID change) without two concurrent transactions
    # interleaving by change-SCN. XID next: two transactions can share a
    # commit SCN, and must not interleave either.
    #
    # Within a transaction, SCN alone is not an order: several changes often
    # share one SCN, and rows with equal sort keys come back in no defined
    # order. Live on 19c an INSERT and its follow-up UPDATE (same SCN) arrived
    # reversed, so the UPDATE matched nothing and the INSERT's values stuck.
    # The redo byte address (RBASQN, RBABLK, RBABYTE) is the exact order the
    # changes were written; a transaction's redo is written by one instance,
    # so it is a total order within the transaction on RAC as well.
    # CSF (SQL_REDO continuation) rows follow their first row in this order.
    _CONTENTS_SQL = """
        SELECT
          SCN,
          COMMIT_SCN,
          TIMESTAMP,
          OPERATION,
          SEG_OWNER,
          TABLE_NAME,
          ROW_ID,
          SQL_REDO,
          SQL_UNDO,
          XID
        FROM V$LOGMNR_CONTENTS
        WHERE COMMIT_SCN > :last_scn
          AND OPERATION IN ('INSERT','UPDATE','DELETE','DDL','SEL_LOB_LOCATOR')
          AND SEG_OWNER NOT IN ('SYS','SYSTEM','SYSMAN','DBSNMP')
          {table_filter}
        ORDER BY COMMIT_SCN, XID, SCN, RBASQN, RBABLK, RBABYTE
    """

    _END_SQL = "BEGIN DBMS_LOGMNR.END_LOGMNR(); END;"

    def __init__(
        self,
        config: dict,
        tables: list[str] | None = None,
        poll_interval: float = 5.0,
        batch_size: int = 1000,
        schema: str = "",
    ):
        self.config = config
        self.schema = schema.upper() if schema else ""
        # Qualify table names with schema if not already qualified
        raw_tables = tables or []
        qualified = []
        for t in raw_tables:
            t_upper = t.upper()
            if "." in t_upper:
                qualified.append(t_upper)
            elif self.schema:
                qualified.append(f"{self.schema}.{t_upper}")
            else:
                qualified.append(t_upper)
        self.tables = qualified
        self.poll_interval = poll_interval
        self.batch_size = batch_size
        self._stop_event = threading.Event()
        self._pause_event = threading.Event()
        self._conn = None

    # ── Public API ────────────────────────────────────────────────────────────

    def get_current_scn(self) -> int:
        """Return the current Oracle SCN (used as start point)."""
        conn = self._get_connection()
        cur = conn.cursor()
        cur.execute("SELECT CURRENT_SCN FROM V$DATABASE")
        row = cur.fetchone()
        return row[0] if row else 0

    # Oldest start SCN among transactions open right now, read together with
    # the current SCN. COMMITTED_DATA_ONLY returns a transaction only if the
    # mined range contains its FIRST change, so the next window must start no
    # later than this — or a transaction still open at a window boundary is
    # dropped whole (live: a 12-second transaction lost all 6 of its rows).
    _OPEN_TXN_SQL = """
        SELECT d.CURRENT_SCN,
               (SELECT MIN(t.START_SCN) FROM V$TRANSACTION t),
               (SELECT MIN(t.START_DATE) FROM V$TRANSACTION t)
          FROM V$DATABASE d
    """

    #: Warn when the oldest open transaction is older than this: every poll
    #: re-mines redo from its start until it ends.
    LONG_TXN_WARN_SECONDS = 600

    def _window_bounds(self, conn):
        """(end_scn, oldest_open_start_scn or None, oldest_open_start_date)."""
        cur = conn.cursor()
        try:
            cur.execute(self._OPEN_TXN_SQL)
            end_scn, open_scn, open_date = cur.fetchone()
            self._open_txn_visible = True
            return int(end_scn), (int(open_scn) if open_scn else None), open_date
        except Exception as exc:
            if getattr(self, "_open_txn_visible", True):
                logger.error(
                    f"[logminer] cannot read V$TRANSACTION ({str(exc).splitlines()[0]}): "
                    f"transactions still open at a window boundary WILL BE LOST. "
                    f"GRANT SELECT ON V_$TRANSACTION TO the CDC user.")
            self._open_txn_visible = False
            return int(self.get_current_scn()), None, None

    def stream(
        self,
        start_scn: Optional[int] = None,
        callback: Optional[Callable[[CDCEvent], None]] = None,
        resume_pos: Optional[int] = None,
        restart_scn: Optional[int] = None,
    ) -> Generator[CDCEvent, None, None]:
        """
        Yield CDC events from Oracle LogMiner.

        Parameters
        ----------
        start_scn : int, optional
            Commit SCN already applied: transactions committed at or before it
            are not emitted. If None, uses the current SCN (live tail only).
        restart_scn : int, optional
            SCN to start mining from, from the checkpoint (see
            CDCEvent.restart_scn). Defaults to ``start_scn``.
        callback : callable, optional
            If given, calls callback(event) instead of yielding.
        """
        # Accept resume_pos as alias for start_scn (CDCChain compatibility)
        if start_scn is None and resume_pos is not None:
            start_scn = resume_pos
        conn = self._get_connection()
        if start_scn is None:
            start_scn = self.get_current_scn()
            logger.info(f"LogMiner starting from current SCN={start_scn}")

        # Two positions, deliberately separate:
        #   committed — transactions with COMMIT_SCN <= this are applied; never
        #               emit them again.
        #   mine_from — where each window starts: at or before the first change
        #               of every transaction not yet emitted. Never decreases
        #               (a transaction cannot start in the past).
        committed = int(start_scn)
        mine_from = int(restart_scn) if restart_scn else committed
        mine_from = min(mine_from, committed)
        last_long_warn = 0.0
        logger.info(f"LogMiner: mining Oracle redo without CONTINUOUS_MINE "
                    f"(19c-compatible) from SCN {mine_from} (applied through "
                    f"commit SCN {committed})")

        fails = 0
        MAX_FAILS = 30
        try:
            while not self._stop_event.is_set():
                # Paused from the dashboard: hold position, mine nothing.
                if self._pause_event.is_set():
                    time.sleep(self.poll_interval)
                    continue
                try:
                    conn = self._get_connection()
                    # Upper bound for this window = the database's current SCN,
                    # read with the start of the oldest still-open transaction.
                    end_scn, open_scn, open_date = self._window_bounds(conn)
                    if end_scn <= committed:
                        time.sleep(self.poll_interval)
                        continue

                    window_start = mine_from
                    # Where the NEXT window must start: before any transaction
                    # open now (it may commit later). Stamped on every event of
                    # this window as its restart point.
                    next_from = min(end_scn, open_scn) if open_scn else end_scn
                    next_from = max(next_from, mine_from)
                    if open_date is not None and time.time() - last_long_warn > 60:
                        age = (datetime.now() - open_date).total_seconds()
                        if age > self.LONG_TXN_WARN_SECONDS:
                            last_long_warn = time.time()
                            logger.warning(
                                f"[logminer] a source transaction has been open for "
                                f"{age / 60:.0f} min — each poll re-reads redo from its "
                                f"start (SCN {open_scn}) until it commits")
                    try:
                        # Autonomous Database forbids DBMS_LOGMNR.ADD_LOGFILE;
                        # START_LOGMNR there takes the SCN range and finds the
                        # logs itself (archived redo is kept for 7 days).
                        if self._is_autonomous(conn):
                            registered = 1
                        else:
                            registered = self._register_logs(conn, window_start, end_scn)
                        if registered == 0:
                            logger.warning(
                                f"No redo logs cover SCN range ({window_start}, {end_scn}] "
                                f"— archived logs may have been purged. Waiting to retry.")
                            time.sleep(self.poll_interval)
                            continue

                        self._start_logminer(conn, window_start, end_scn)
                        # Streamed, not fetched whole: after an outage one window
                        # holds the entire backlog, and loading it at once is
                        # what pushes the process into swap.
                        last_commit = 0
                        for event in self._poll_iter(conn, committed):
                            event.restart_scn = window_start
                            last_commit = event.commit_scn or last_commit
                            if callback:
                                callback(event)
                            else:
                                yield event
                        if last_commit:
                            # End-of-batch flush signal. Every transaction in a
                            # COMMITTED_DATA_ONLY batch is fully committed on the
                            # source, so the applier can commit the trailing one now
                            # instead of waiting for the next transaction to arrive —
                            # bounding visibility latency to one poll interval.
                            flush = CDCEvent(
                                scn=end_scn, timestamp=datetime.now(),
                                operation=CDCOperation.COMMIT, schema="", table="",
                                row_data={}, old_data={}, commit_scn=last_commit,
                                restart_scn=window_start,
                            )
                            if callback:
                                callback(flush)
                            else:
                                yield flush
                    finally:
                        self._end_logminer(conn)

                    # Every transaction committed in this window has been
                    # emitted whole: advance the commit watermark. The next
                    # window starts before any transaction still open, so it
                    # re-reads some redo — the watermark keeps that exactly-once.
                    # Only to commit SCNs actually emitted — never to end_scn, so
                    # a transaction committing on the boundary cannot be skipped.
                    committed = max(committed, last_commit)
                    mine_from = next_from
                    fails = 0
                    if not self._stop_event.is_set():
                        time.sleep(self.poll_interval)

                except Exception as e:
                    # Transient failure — dropped connection (DPY-4011), a
                    # log-switch race, etc. Reconnect with backoff and RESUME
                    # from last_scn; the checkpoint + idempotent apply make
                    # re-mining a window safe. Only give up after MAX_FAILS.
                    fails += 1
                    if fails > MAX_FAILS:
                        logger.error(f"LogMiner: giving up after {fails} consecutive "
                                     f"errors — last was: {e}")
                        raise
                    backoff = min(30, 2 * fails)
                    logger.warning(f"LogMiner transient error ({e}) — reconnecting in "
                                   f"{backoff}s (attempt {fails}/{MAX_FAILS}); will resume "
                                   f"mining from SCN {mine_from}")
                    self._reconnect()
                    time.sleep(backoff)
        finally:
            self._end_logminer(self._conn)

    def _reconnect(self):
        """Drop the (possibly broken) Oracle connection so the next cycle opens
        a fresh one via _get_connection()."""
        try:
            if self._conn is not None:
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def pause(self):
        self._pause_event.set()

    def resume(self):
        self._pause_event.clear()

    def stop(self):
        """Signal the stream to stop on next poll cycle."""
        self._stop_event.set()

    # ── Internal ──────────────────────────────────────────────────────────────

    def _get_connection(self):
        if self._conn is None:
            import oracledb
            self._conn = oracledb.connect(
                user=self.config.get("user", self.config.get("username", "")),
                password=self.config.get("password", ""),
                host=self.config.get("host", "localhost"),
                port=int(self.config.get("port", 1521)),
                service_name=self.config.get("service", self.config.get("database", "")),
            )
            self._conn.autocommit = True
            self._set_nls_formats(self._conn)
            logger.info(f"LogMiner connected: {self.config.get('host')}:{self.config.get('port')}")
        return self._conn

    #: LogMiner renders DATE and TIMESTAMP values in SQL_REDO using the mining
    #: session's NLS formats. Oracle's default DATE format is 'DD-MON-RR',
    #: which has **no time component** — so an Oracle DATE holding
    #: 2026-10-10 15:45:02 is emitted as TO_DATE('10-OCT-26', 'DD-MON-RR') and
    #: lands on the target as midnight. The time is destroyed in the redo
    #: rendering, before any parsing we do, and nothing errors: row counts
    #: match, checksums on other columns match, and every timestamp is
    #: silently wrong. Pinning the formats here is the only place this can be
    #: fixed.
    _NLS_SESSION_FORMATS = (
        "ALTER SESSION SET NLS_DATE_FORMAT = 'YYYY-MM-DD HH24:MI:SS'",
        "ALTER SESSION SET NLS_TIMESTAMP_FORMAT = 'YYYY-MM-DD HH24:MI:SS.FF6'",
        "ALTER SESSION SET NLS_TIMESTAMP_TZ_FORMAT = "
        "'YYYY-MM-DD HH24:MI:SS.FF6 TZH:TZM'",
    )

    @classmethod
    def _set_nls_formats(cls, conn) -> None:
        cur = conn.cursor()
        for stmt in cls._NLS_SESSION_FORMATS:
            try:
                cur.execute(stmt)
            except Exception as exc:        # pragma: no cover - defensive
                logger.error(
                    f"[logminer] could not pin NLS format ({stmt.split('=')[0].strip()}): "
                    f"{exc}. DATE and TIMESTAMP values may lose their time "
                    f"component in the captured redo."
                )

    def _is_autonomous(self, conn) -> bool:
        """True on Oracle Autonomous Database (cached per reader)."""
        if getattr(self, "_autonomous", None) is None:
            from connectors.oracle import autonomous_service
            svc = autonomous_service(conn)
            self._autonomous = bool(svc)
            if svc:
                logger.info(f"LogMiner: Autonomous Database ({svc}) — logs are found by "
                            f"SCN range; ADD_LOGFILE is not used. Archived redo is kept "
                            f"7 days and only one LogMiner session may run at a time.")
        return self._autonomous

    def _start_logminer(self, conn, start_scn: int, end_scn: int):
        cur = conn.cursor()
        cur.execute(self._START_SQL, start_scn=start_scn, end_scn=end_scn)

    def _register_logs(self, conn, start_scn: int, end_scn: int) -> int:
        """Register every redo log (archived + online) covering (start_scn,
        end_scn] with LogMiner. Replaces what CONTINUOUS_MINE did automatically.

        Returns the number of log files registered (0 → range not coverable).
        """
        cur = conn.cursor()
        files: list[tuple] = []          # (first_change#, filename)
        seen_log: set = set()            # dedup by (THREAD#, SEQUENCE#)
        seen_name: set[str] = set()

        # Archived logs first (stable), then online redo (newest). Both queries
        # return (THREAD#, SEQUENCE#, NAME/MEMBER, FIRST_CHANGE#). For a log
        # present as BOTH an archived copy and an online log (or archived to
        # two destinations), keep only the first — registering both is
        # ORA-01289 (duplicate logfile), which is what killed the stream on
        # resume across a log switch.
        for sql in (self._ARCHIVED_LOGS_SQL, self._ONLINE_LOGS_SQL):
            try:
                cur.execute(sql, start_scn=start_scn, end_scn=end_scn)
                for thread, seq, name, first in cur.fetchall():
                    if not name:
                        continue
                    key = (thread, seq)
                    if seq is not None and key in seen_log:
                        continue
                    if name in seen_name:
                        continue
                    seen_log.add(key)
                    seen_name.add(name)
                    files.append((first if first is not None else 0, name))
            except Exception as e:
                logger.debug(f"log-discovery query skipped ({e})")

        files.sort(key=lambda t: t[0])
        for i, (_first, name) in enumerate(files):
            self._add_logfile(cur, name, first=(i == 0))
            logger.debug(f"ADD_LOGFILE[{i}] {name}")

        if files:
            logger.info(f"Registered {len(files)} redo log(s) for SCN range "
                        f"({start_scn}, {end_scn}]")
        return len(files)

    def _add_logfile(self, cur, fname: str, first: bool):
        """Add one redo log to the LogMiner list. The first file uses
        DBMS_LOGMNR.NEW (resets the list); the rest use DBMS_LOGMNR.ADDFILE.
        Both option names are fixed constants — only ``fname`` is user data,
        and it is bound, never interpolated."""
        opt = "DBMS_LOGMNR.NEW" if first else "DBMS_LOGMNR.ADDFILE"
        cur.execute(
            f"BEGIN DBMS_LOGMNR.ADD_LOGFILE(LOGFILENAME => :fname, OPTIONS => {opt}); END;",
            fname=fname,
        )

    def _end_logminer(self, conn):
        try:
            cur = conn.cursor()
            cur.execute(self._END_SQL)
        except Exception:
            pass

    def _poll(self, conn, last_scn: int) -> list[CDCEvent]:
        """All events of the current window (tests; stream() uses _poll_iter)."""
        return list(self._poll_iter(conn, last_scn))

    def _poll_iter(self, conn, last_scn: int):
        """Events of the current LogMiner window for transactions committed
        after ``last_scn``, fetched ``batch_size`` rows at a time — memory stays
        flat however large the window (an outage backlog) is."""
        table_filter = self._build_table_filter()
        sql = self._CONTENTS_SQL.format(table_filter=table_filter)

        cur = conn.cursor()
        cur.arraysize = self.batch_size
        cur.execute(sql, last_scn=last_scn)

        n = 0
        while True:
            rows = cur.fetchmany(self.batch_size)
            if not rows:
                break
            for row in rows:
                scn, commit_scn, ts, op, schema, table, row_id, sql_redo, sql_undo, xid = row
                try:
                    if (op or "").strip() == "SEL_LOB_LOCATOR":
                        event = self._lob_refresh_event(
                            conn, scn, commit_scn, ts, schema, table, sql_redo, xid)
                        if event is None:
                            continue
                    else:
                        event = self._parse_row(scn, commit_scn, ts, op, schema, table,
                                                sql_redo, sql_undo, xid)
                except Exception as e:
                    logger.warning(f"Could not parse LogMiner row at SCN {scn}: {e}")
                    continue
                n += 1
                yield event
        if n:
            logger.debug(f"LogMiner window: {n} events")

    def _build_table_filter(self) -> str:
        if not self.tables:
            return ""
        pairs = []
        for fqn in self.tables:
            parts = fqn.split(".", 1)
            if len(parts) == 2:
                pairs.append(f"(SEG_OWNER='{parts[0]}' AND TABLE_NAME='{parts[1]}')")
            else:
                pairs.append(f"TABLE_NAME='{parts[0]}'")
        return "AND (" + " OR ".join(pairs) + ")"

    def _parse_row(
        self, scn, commit_scn, ts, op, schema, table, sql_redo, sql_undo, xid
    ) -> CDCEvent:
        operation = CDCOperation(op.strip())
        redo = self._strip_stmt(sql_redo)
        row_data: dict = {}
        old_data: dict = {}
        if operation == CDCOperation.INSERT:
            row_data = self._parse_sql_values(redo, CDCOperation.INSERT) if redo else {}
        elif operation == CDCOperation.UPDATE:
            # SQL_REDO for an UPDATE is "SET <new> WHERE <before-image>". With
            # supplemental logging the WHERE carries the full key (the PK for
            # sure), so parse BOTH halves from redo — do NOT rely on SQL_UNDO,
            # whose SET only lists the changed columns (no PK to key on).
            m = self._UPDATE_RE.match(redo)
            if m:
                row_data = self._parse_assignments(m.group(1), sep=",")       # new values
                old_data = self._parse_assignments(m.group(2), sep=" AND ")   # before-image (incl PK)
        elif operation == CDCOperation.DELETE:
            # SQL_REDO WHERE is the full before-image (incl PK).
            old_data = self._parse_sql_values(redo, CDCOperation.DELETE) if redo else {}

        return CDCEvent(
            scn=int(scn),
            timestamp=ts if isinstance(ts, datetime) else datetime.now(),
            operation=operation,
            schema=schema or "",
            table=table or "",
            row_data=row_data,
            old_data=old_data,
            tx_id=str(xid) if xid else "",
            sql_redo=sql_redo or "",
            commit_scn=int(commit_scn) if commit_scn is not None else 0,
        )

    # ── LOB lookup ────────────────────────────────────────────────────────────
    #
    # LogMiner does not put a large LOB value in the INSERT/UPDATE redo. The
    # row change carries EMPTY_CLOB() / EMPTY_BLOB(), and the value follows as
    # a SEL_LOB_LOCATOR operation (which row, which column) plus a run of
    # LOB_WRITE chunks whose SQL_REDO is marked "not re-executable". Small
    # values (in-row) instead arrive as an ordinary follow-up UPDATE, which is
    # already applied. Reassembling LOB_WRITE chunks means tracking offsets,
    # trims and erases per locator; instead, on SEL_LOB_LOCATOR we read the
    # column back from the source for that row AS OF the transaction's commit
    # SCN — exactly the value that transaction committed — and emit it as an
    # ordinary UPDATE. Before this, a large CLOB reached the target as the
    # literal text "EMPTY_CLOB()".

    _SEL_LOB_RE = re.compile(
        r'select\s+"(?P<col>[^"]+)"\s+into\s+\w+\s+from\s+"(?P<owner>[^"]+)"\."(?P<table>[^"]+)"'
        r'\s+where\s+(?P<where>.+?)\s+for\s+update',
        re.IGNORECASE | re.DOTALL,
    )

    #: Errors meaning the AS OF SCN read is not possible (undo gone, SCN too
    #: old, table redefined since). The current value is read instead.
    _FLASHBACK_UNAVAILABLE = ("ORA-01555", "ORA-08180", "ORA-08181", "ORA-01466",
                              "ORA-01031")

    def _lob_refresh_event(self, conn, scn, commit_scn, ts, schema, table,
                           sql_redo, xid) -> Optional[CDCEvent]:
        m = self._SEL_LOB_RE.search(sql_redo or "")
        if not m:
            logger.error(f"[logminer] unrecognised SEL_LOB_LOCATOR redo at SCN {scn} "
                         f"for {schema}.{table} — LOB value not refreshed")
            return None
        col = m.group("col")
        owner, tbl = m.group("owner"), m.group("table")
        before = self._parse_assignments(m.group("where"), sep=" AND ")
        found, value = self._fetch_lob(conn, owner, tbl, col, before,
                                       int(commit_scn) if commit_scn else 0)
        if not found:
            # Row gone at that SCN (deleted later in the same transaction):
            # the DELETE that follows makes the refresh moot.
            logger.debug(f"[logminer] LOB refresh: {owner}.{tbl} row {before} not found")
            return None
        return CDCEvent(
            scn=int(scn),
            timestamp=ts if isinstance(ts, datetime) else datetime.now(),
            operation=CDCOperation.UPDATE,
            schema=schema or owner, table=table or tbl,
            row_data={col: value}, old_data=before,
            tx_id=str(xid) if xid else "",
            sql_redo=f"-- LOB lookup: {col} re-read at commit SCN {commit_scn}",
            commit_scn=int(commit_scn) if commit_scn is not None else 0,
        )

    def _source_pk(self, conn, owner: str, table: str) -> list:
        cache = self.__dict__.setdefault("_pk_cache", {})
        key = (owner, table)
        if key not in cache:
            cur = conn.cursor()
            cur.execute("""
                SELECT cc.COLUMN_NAME FROM ALL_CONSTRAINTS c
                  JOIN ALL_CONS_COLUMNS cc
                    ON cc.OWNER = c.OWNER AND cc.CONSTRAINT_NAME = c.CONSTRAINT_NAME
                 WHERE c.OWNER = :o AND c.TABLE_NAME = :t AND c.CONSTRAINT_TYPE = 'P'
                 ORDER BY cc.POSITION""", o=owner, t=table)
            cache[key] = [r[0] for r in cur.fetchall()]
        return cache[key]

    def _fetch_lob(self, conn, owner: str, table: str, col: str,
                   before: dict, commit_scn: int):
        """Read one LOB column for one row. Keyed on the primary key when the
        before-image has it (other columns may change later in the same
        transaction, so the full before-image might not match at commit);
        otherwise on the whole before-image. Returns (found, value)."""
        pk = self._source_pk(conn, owner, table)
        keys = {k: before[k] for k in pk} if pk and all(k in before for k in pk) else before
        if not keys:
            return False, None
        where = " AND ".join(f'"{k}" = :k{i}' for i, k in enumerate(keys))
        binds = {f"k{i}": keys[k] for i, k in enumerate(keys)}
        base = f'SELECT "{col}" FROM "{owner}"."{table}"'
        cache = self.__dict__.setdefault("_lob_cache", {})
        ck = (commit_scn, owner, table, col, tuple(sorted(binds.items())))
        if ck in cache:
            return cache[ck]

        def _run(sql, params):
            cur = conn.cursor()
            cur.execute(sql, params)
            row = cur.fetchone()
            if row is None:
                return False, None
            v = row[0]
            if hasattr(v, "read"):            # LOB locator → its full value
                v = v.read()
            return True, v

        try:
            if commit_scn:
                result = _run(f"{base} AS OF SCN :scn WHERE {where}",
                              {"scn": commit_scn, **binds})
            else:
                result = _run(f"{base} WHERE {where}", binds)
        except Exception as exc:
            if not any(code in str(exc) for code in self._FLASHBACK_UNAVAILABLE):
                raise
            logger.warning(
                f"[logminer] {owner}.{table}.{col}: value at SCN {commit_scn} not "
                f"readable ({str(exc).splitlines()[0]}); using the current value — "
                f"later changes to the row are refreshed again as they arrive")
            result = _run(f"{base} WHERE {where}", binds)
        if len(cache) > 1000:
            cache.clear()
        cache[ck] = result
        return result

    # ── SQL redo/undo parser ──────────────────────────────────────────────────

    # Very simplified: LogMiner pretty-print SQL is well-structured
    # INSERT INTO t(c1,c2) VALUES (v1,v2)
    # UPDATE t SET c1=v1, c2=v2 WHERE c3=v3
    # DELETE FROM t WHERE c1=v1

    _INSERT_RE = re.compile(
        r"INSERT\s+INTO\s+\S+\s*\(([^)]+)\)\s+VALUES\s*\((.+)\)", re.IGNORECASE | re.DOTALL
    )
    # PRINT_PRETTY_SQL form: ``insert into TBL values "COL" = v, "COL" = v, ...``
    # (no column list, no parentheses) — LogMiner's default pretty output.
    _INSERT_PRETTY_RE = re.compile(
        r"INSERT\s+INTO\s+\S+\s+VALUES\s+(.+)", re.IGNORECASE | re.DOTALL
    )
    _UPDATE_RE = re.compile(
        r"UPDATE\s+\S+\s+SET\s+(.+?)\s+WHERE\s+(.+)", re.IGNORECASE | re.DOTALL
    )
    _DELETE_RE = re.compile(
        r"DELETE\s+FROM\s+\S+\s+WHERE\s+(.+)", re.IGNORECASE | re.DOTALL
    )

    @staticmethod
    def _strip_stmt(sql: str) -> str:
        """Trim whitespace and the trailing statement terminator so the last
        value in a pretty-printed statement doesn't capture a stray ';'."""
        return (sql or "").strip().rstrip(";").strip()

    def _parse_sql_values(self, sql: str, operation: CDCOperation) -> dict:
        sql = self._strip_stmt(sql)
        if operation == CDCOperation.INSERT:
            m = self._INSERT_RE.match(sql)
            if m:
                cols = [c.strip().strip('"') for c in self._split_top_level(m.group(1), ",")]
                vals = [self._coerce_value(v) for v in self._split_top_level(m.group(2), ",")]
                return dict(zip(cols, vals))
            # PRINT_PRETTY_SQL form: "COL" = val, "COL" = val, ...
            m = self._INSERT_PRETTY_RE.match(sql)
            if m:
                return self._parse_assignments(m.group(1), sep=",")
        elif operation == CDCOperation.UPDATE:
            m = self._UPDATE_RE.match(sql)
            if m:
                return self._parse_assignments(m.group(1), sep=",")
        elif operation == CDCOperation.DELETE:
            m = self._DELETE_RE.match(sql)
            if m:
                return self._parse_assignments(m.group(1), sep=" AND ")
        return {}

    # ── Structure-aware splitting ─────────────────────────────────────────────
    # LogMiner pretty-print SQL wraps typed values in function calls, e.g.
    #   TO_DATE('2020-01-15','YYYY-MM-DD'), HEXTORAW('DEADBEEF')
    # A naive comma split corrupts these (the inner comma splits the value and
    # shifts every column after it). We split only on *top-level* separators —
    # ignoring anything inside single-quoted strings or parentheses.

    def _split_top_level(self, s: str, sep: str) -> list:
        """Split ``s`` on top-level occurrences of ``sep`` (a char or a keyword
        like ' AND '), respecting single-quoted strings (with '' escapes) and
        parenthesis nesting."""
        out, cur, depth = [], [], 0
        in_str = False
        i, n, m = 0, len(s), len(sep)
        sep_u = sep.upper()
        while i < n:
            ch = s[i]
            if in_str:
                cur.append(ch)
                if ch == "'":
                    if i + 1 < n and s[i + 1] == "'":   # escaped quote ''
                        cur.append("'")
                        i += 2
                        continue
                    in_str = False
                i += 1
                continue
            if ch == "'":
                in_str = True
                cur.append(ch)
            elif ch == "(":
                depth += 1
                cur.append(ch)
            elif ch == ")":
                depth = max(0, depth - 1)
                cur.append(ch)
            elif depth == 0 and s[i:i + m].upper() == sep_u:
                out.append("".join(cur))
                cur = []
                i += m
                continue
            else:
                cur.append(ch)
            i += 1
        out.append("".join(cur))
        return out

    def _parse_assignments(self, clause: str, sep: str) -> dict:
        """Parse ``col = value [sep col = value ...]`` into a coerced dict.
        Used for UPDATE SET clauses (sep=',') and WHERE clauses (sep=' AND ')."""
        result = {}
        for pair in self._split_top_level(clause, sep):
            segs = self._split_top_level(pair, "=")
            if len(segs) < 2:
                continue
            col = segs[0].strip().strip('"')
            val = "=".join(segs[1:]).strip()
            if col:
                result[col] = self._coerce_value(val)
        return result

    # ── Value coercion ────────────────────────────────────────────────────────

    _FN_UNWRAP = ("TO_DATE", "TO_TIMESTAMP_TZ", "TO_TIMESTAMP",
                  "TO_DSINTERVAL", "TO_YMINTERVAL")

    #: Constructors whose literal is a point in time and must be parsed, not
    #: passed through. LogMiner renders these in Oracle's NLS display format
    #: ("10-OCT-26 03.36.36.690000 PM"), which PostgreSQL cannot parse — the
    #: apply fails with "invalid input syntax for type timestamp" and the
    #: change is lost. Handing the driver a real datetime sidesteps every
    #: question of the target's DateStyle.
    _FN_DATETIME = ("TO_DATE", "TO_TIMESTAMP_TZ", "TO_TIMESTAMP")

    #: Oracle month abbreviations, so parsing does not depend on the host
    #: locale the way %b does.
    _MONTHS = {m: i for i, m in enumerate(
        ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
         "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}

    #: Tried in order against the literal once the month name is normalised.
    _DT_FORMATS = (
        "%d-%m-%y %I.%M.%S.%f %p",     # 10-10-26 03.36.36.690000 PM
        "%d-%m-%Y %I.%M.%S.%f %p",
        "%d-%m-%y %H.%M.%S.%f",
        "%d-%m-%Y %H.%M.%S.%f",
        "%d-%m-%y %H:%M:%S",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%y",
        "%d-%m-%Y",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    )

    @classmethod
    def _parse_oracle_datetime(cls, literal: str):
        """Kept for callers inside this class; see parse_oracle_datetime."""
        return parse_oracle_datetime(literal)

    def _coerce_value(self, tok: str):
        """Convert one LogMiner redo value token into a Python value.

        Handles: NULL, quoted strings (with '' escapes), TO_DATE/TO_TIMESTAMP
        (returns the literal date/timestamp string, which PG casts directly),
        HEXTORAW (returns bytes), and int/float. Unknown function calls fall
        back to the raw token so nothing is silently lost."""
        tok = (tok or "").strip()
        if not tok or tok.upper() == "NULL":
            return None

        up = tok.upper()

        # Date/timestamp/interval constructors → keep the inner literal, and
        # for the datetime ones turn it into a real datetime. Passing Oracle's
        # NLS rendering through as text makes PostgreSQL reject the row.
        for fn in self._FN_UNWRAP:
            if up.startswith(fn + "(") and tok.endswith(")"):
                inner = tok[len(fn) + 1:-1]
                args = self._split_top_level(inner, ",")
                if not args:
                    return None
                literal = self._coerce_value(args[0])
                if fn in self._FN_DATETIME and isinstance(literal, str):
                    parsed = self._parse_oracle_datetime(literal)
                    if parsed is not None:
                        return parsed
                    logger.warning(
                        f"[logminer] could not parse {fn} literal {literal!r}; "
                        f"passing it through as text"
                    )
                return literal

        # An empty LOB is empty, not NULL — and not the text "EMPTY_CLOB()",
        # which is what reached the target before. A large value then follows
        # through the LOB lookup (SEL_LOB_LOCATOR); a small one as an UPDATE.
        if up in ("EMPTY_CLOB()", "EMPTY_NCLOB()"):
            return ""
        if up == "EMPTY_BLOB()":
            return b""

        # RAW/BLOB → real bytes.
        if up.startswith("HEXTORAW(") and tok.endswith(")"):
            hexlit = tok[len("HEXTORAW("):-1].strip().strip("'")
            try:
                return bytes.fromhex(hexlit)
            except ValueError:
                return hexlit

        # Quoted string literal.
        if len(tok) >= 2 and tok.startswith("'") and tok.endswith("'"):
            return tok[1:-1].replace("''", "'")

        # Numerics. Non-integers as Decimal, never float: NUMBER keeps up to 38
        # digits and a float kept ~16 (12345678901234567.123 arrived as
        # 12345678901234568). Both drivers bind Decimal exactly.
        try:
            return int(tok)
        except ValueError:
            pass
        try:
            from decimal import Decimal, InvalidOperation
            d = Decimal(tok)
            if d.is_finite():
                return d
        except (InvalidOperation, ValueError):
            pass

        # Unrecognized (e.g. an un-mapped function) — keep raw for visibility.
        return tok


# ── Supplemental logging helper ───────────────────────────────────────────────

class SupplementalLoggingManager:
    """Enable/disable supplemental logging on Oracle tables."""

    def __init__(self, config: dict):
        self.config = config

    def _connect(self):
        import oracledb
        conn = oracledb.connect(
            user=self.config.get("user", self.config.get("username", "")),
            password=self.config.get("password", ""),
            host=self.config.get("host", "localhost"),
            port=int(self.config.get("port", 1521)),
            service_name=self.config.get("service", self.config.get("database", "")),
        )
        conn.autocommit = True
        return conn

    def enable_for_tables(self, tables: list[str], *, dry_run: bool = False) -> list[str]:
        """Enable ALL COLUMNS supplemental logging. Returns the statements run.

        This used to build the SQL, log it, and return — without ever
        connecting. Anything relying on it believed supplemental logging was
        on when it was not, and CDC then captured UPDATEs and DELETEs with no
        usable row key. Pass dry_run=True for the old print-only behaviour.
        """
        stmts = [
            f"ALTER TABLE {table} ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS"
            for table in tables
        ]
        if dry_run:
            for sql in stmts:
                logger.info(f"[supplemental] (dry run) {sql}")
            return stmts

        conn = self._connect()
        try:
            cur = conn.cursor()
            for sql in stmts:
                cur.execute(sql)
                logger.info(f"[supplemental] applied: {sql}")
        finally:
            conn.close()
        return stmts

    def check_status(self, table: str) -> dict:
        """Report whether *table* actually has supplemental logging.

        Previously returned the SQL to run and left the caller to interpret
        it, which meant nothing in the product ever verified this.
        """
        owner, _, name = table.upper().partition(".")
        if not name:
            owner, name = None, table.upper()
        conn = self._connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT LOG_GROUP_NAME, LOG_GROUP_TYPE
                  FROM ALL_LOG_GROUPS
                 WHERE TABLE_NAME = :t
                   AND (:o IS NULL OR OWNER = :o)
                """,
                t=name, o=owner,
            )
            groups = [{"name": g, "type": ty} for g, ty in cur.fetchall()]
        finally:
            conn.close()

        types = {g["type"] for g in groups}
        return {
            "table": table,
            "groups": groups,
            "all_columns": "ALL COLUMN LOGGING" in types,
            "enabled": bool(groups),
        }
