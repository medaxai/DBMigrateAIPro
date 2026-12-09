"""
Oracle CDC preflight — everything that must be true before streaming starts.

Each of these, left unchecked, fails *silently*: CDC starts, reports healthy,
and quietly loses or mangles changes. Supplemental logging is the worst of
them — without it an UPDATE's redo carries no before-image, so the applier has
no key to match on and the change is dropped or applied to the wrong row. You
find out during reconciliation, after the data has moved.

This module only reads. Nothing here changes the source database; the
remediation SQL is printed for a DBA to run.

Maps to "02 PREPARE SOURCE" of the reference migration architecture:
  ARCHIVELOG + supplemental logging · CDC user grants · redo retention ·
  start SCN · PK / unique key coverage · LOB, TDE and data types · DDL freeze.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from loguru import logger


class Level(str, Enum):
    """BLOCKER stops the migration. WARN needs a decision, not a fix."""

    BLOCKER = "blocker"
    WARN = "warn"
    OK = "ok"


@dataclass
class Check:
    name: str
    level: Level
    detail: str
    remedy: str = ""

    @property
    def passed(self) -> bool:
        return self.level is Level.OK


@dataclass
class PreflightReport:
    checks: list[Check] = field(default_factory=list)
    start_scn: Optional[int] = None

    def add(self, name: str, level: Level, detail: str, remedy: str = "") -> None:
        self.checks.append(Check(name, level, detail, remedy))

    @property
    def blockers(self) -> list[Check]:
        return [c for c in self.checks if c.level is Level.BLOCKER]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.level is Level.WARN]

    @property
    def ok(self) -> bool:
        return not self.blockers

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "start_scn": self.start_scn,
            "blockers": len(self.blockers),
            "warnings": len(self.warnings),
            "checks": [
                {"name": c.name, "level": c.level.value,
                 "detail": c.detail, "remedy": c.remedy}
                for c in self.checks
            ],
        }

    def render(self) -> str:
        icon = {Level.OK: "[ ok ]", Level.WARN: "[warn]", Level.BLOCKER: "[STOP]"}
        lines = ["Oracle CDC preflight", ""]
        for c in self.checks:
            lines.append(f"  {icon[c.level]} {c.name}")
            lines.append(f"         {c.detail}")
            if c.remedy:
                for rl in c.remedy.splitlines():
                    lines.append(f"         -> {rl}")
        lines.append("")
        if self.start_scn is not None:
            lines.append(f"  start SCN: {self.start_scn}")
        if self.ok:
            lines.append(f"  RESULT: clear to start ({len(self.warnings)} warning(s))")
        else:
            lines.append(
                f"  RESULT: {len(self.blockers)} blocker(s) — do not start CDC")
        return "\n".join(lines)


#: Privileges LogMiner-based capture cannot run without.
REQUIRED_PRIVS = [
    "CREATE SESSION",
    "EXECUTE_CATALOG_ROLE",
    "SELECT ANY TRANSACTION",
    "LOGMINING",
    "EXECUTE ANY PROCEDURE",
]

#: Column types whose redo representation LogMiner does not give us usable
#: values for. Streaming these silently yields NULL or a locator, not data.
UNSUPPORTED_TYPES = {"BFILE", "LONG", "LONG RAW",
                     "XMLTYPE", "ROWID", "UROWID"}

#: LOB columns: LogMiner carries large values only as LOB_WRITE chunks, so the
#: reader re-reads them from the source at each change's commit SCN (LOB
#: lookup). Supported — but the read uses flashback query, so undo retention
#: (or FLASHBACK on another owner's table) decides whether the value is the
#: one committed then or the current one.
LOB_LOOKUP_TYPES = {"CLOB", "NCLOB", "BLOB"}


class CDCPreflight:
    """Read-only readiness check against a live Oracle source."""

    def __init__(self, conn, tables: list[str]):
        """`tables` are fully-qualified SCHEMA.TABLE names, as given to CDC."""
        self.conn = conn
        self.tables = [t.strip().upper() for t in tables if t.strip()]

    # ── individual checks ────────────────────────────────────────────────

    @property
    def autonomous(self) -> Optional[str]:
        """Autonomous Database workload name, or None (cached)."""
        if not hasattr(self, "_adb"):
            from connectors.oracle import autonomous_service
            self._adb = autonomous_service(self.conn)
        return self._adb

    def _scalar(self, sql: str, **binds) -> Any:
        cur = self.conn.cursor()
        cur.execute(sql, **binds)
        row = cur.fetchone()
        return row[0] if row else None

    def check_archivelog(self, r: PreflightReport) -> None:
        mode = self._scalar("SELECT LOG_MODE FROM V$DATABASE")
        if mode == "ARCHIVELOG":
            r.add("ARCHIVELOG mode", Level.OK, "database is in ARCHIVELOG mode")
        elif self.autonomous:
            r.add("ARCHIVELOG mode", Level.BLOCKER,
                  f"LOG_MODE is {mode!r} on Autonomous Database ({self.autonomous})",
                  "Autonomous Database manages ARCHIVELOG itself — raise a service "
                  "request with Oracle; it cannot be changed from SQL.")
        else:
            r.add(
                "ARCHIVELOG mode", Level.BLOCKER,
                f"database LOG_MODE is {mode!r} — LogMiner cannot read past "
                f"changes without archived redo",
                "SHUTDOWN IMMEDIATE;\nSTARTUP MOUNT;\n"
                "ALTER DATABASE ARCHIVELOG;\nALTER DATABASE OPEN;",
            )

    def check_database_supplemental_logging(self, r: PreflightReport) -> None:
        minimal = self._scalar(
            "SELECT SUPPLEMENTAL_LOG_DATA_MIN FROM V$DATABASE")
        if self.autonomous and minimal not in ("YES", "IMPLICIT"):
            # Autonomous Database logs at the PDB level: V$DATABASE shows the
            # CDB, DBA_SUPPLEMENTAL_LOGGING shows this PDB.
            try:
                minimal = self._scalar("SELECT MINIMAL FROM DBA_SUPPLEMENTAL_LOGGING") or minimal
            except Exception:
                pass
        if minimal in ("YES", "IMPLICIT"):
            r.add("Minimal supplemental logging", Level.OK,
                  f"SUPPLEMENTAL_LOG_DATA_MIN = {minimal}")
        else:
            r.add(
                "Minimal supplemental logging", Level.BLOCKER,
                f"SUPPLEMENTAL_LOG_DATA_MIN = {minimal!r} — redo will not "
                f"identify changed rows",
                ("ALTER PLUGGABLE DATABASE ADD SUPPLEMENTAL LOG DATA;" + chr(10) +
                 "-- run as ADMIN. Autonomous Database rejects ALTER DATABASE; "
                 "Always Free Autonomous Database has no supplemental logging."
                 if self.autonomous else
                 "ALTER DATABASE ADD SUPPLEMENTAL LOG DATA;"),
            )

    def check_table_supplemental_logging(self, r: PreflightReport) -> None:
        """The check that matters most, and the one most often skipped.

        Without ALL COLUMNS (or at least the key) logged per table, an UPDATE's
        redo has no before-image: the applier cannot build a WHERE clause and
        the change is lost.
        """
        for fqn in self.tables:
            owner, _, name = fqn.partition(".")
            if not name:
                owner, name = None, fqn
            cur = self.conn.cursor()
            cur.execute(
                """
                SELECT LOG_GROUP_TYPE
                  FROM ALL_LOG_GROUPS
                 WHERE TABLE_NAME = :t
                   AND (:o IS NULL OR OWNER = :o)
                """,
                t=name, o=owner,
            )
            types = {row[0] for row in cur.fetchall()}
            if "ALL COLUMN LOGGING" in types:
                r.add(f"Supplemental logging: {fqn}", Level.OK,
                      "ALL COLUMNS logged")
            elif types:
                r.add(
                    f"Supplemental logging: {fqn}", Level.WARN,
                    f"partial logging only ({', '.join(sorted(types))}) — "
                    f"UPDATEs that touch unlogged columns carry no before-image",
                    f"ALTER TABLE {fqn} ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS;",
                )
            else:
                r.add(
                    f"Supplemental logging: {fqn}", Level.BLOCKER,
                    "no supplemental log group — UPDATE and DELETE redo will "
                    "not carry the row key, so those changes cannot be applied",
                    f"ALTER TABLE {fqn} ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS;",
                )

    def check_privileges(self, r: PreflightReport) -> None:
        cur = self.conn.cursor()
        cur.execute("SELECT PRIVILEGE FROM SESSION_PRIVS")
        held = {row[0].upper() for row in cur.fetchall()}
        cur.execute("SELECT ROLE FROM SESSION_ROLES")
        held |= {row[0].upper() for row in cur.fetchall()}

        missing = [p for p in REQUIRED_PRIVS if p.upper() not in held]
        if not missing:
            r.add("CDC user privileges", Level.OK,
                  "all required privileges present")
        else:
            r.add(
                "CDC user privileges", Level.BLOCKER,
                f"missing: {', '.join(missing)}",
                "\n".join(f"GRANT {p} TO <cdc_user>;" for p in missing),
            )

    def check_open_transactions_visible(self, r: PreflightReport) -> None:
        """The reader starts each mining window at the oldest open transaction
        (V$TRANSACTION). Without that view a transaction still open at a window
        boundary — anything longer than a few seconds — is dropped whole."""
        try:
            n = self._scalar("SELECT COUNT(*) FROM V$TRANSACTION")
        except Exception as exc:
            r.add("Open-transaction view", Level.BLOCKER,
                  f"V$TRANSACTION is not readable ({str(exc).splitlines()[0]}) — "
                  f"long transactions would be lost",
                  "GRANT SELECT ON V_$TRANSACTION TO <cdc_user>;")
            return
        r.add("Open-transaction view", Level.OK,
              f"V$TRANSACTION readable ({n} open now) — long transactions are "
              f"mined from their start")

    def check_logminer_package(self, r: PreflightReport) -> None:
        """DBMS_LOGMNR is the capture mechanism; without it nothing runs."""
        count = self._scalar(
            "SELECT COUNT(*) FROM ALL_OBJECTS "
            "WHERE OBJECT_NAME = 'DBMS_LOGMNR' AND OBJECT_TYPE = 'PACKAGE'"
        )
        if count:
            r.add("DBMS_LOGMNR package", Level.OK, "available to this user")
        else:
            r.add(
                "DBMS_LOGMNR package", Level.BLOCKER,
                "not visible to the CDC user — LogMiner cannot be started",
                "GRANT EXECUTE ON DBMS_LOGMNR TO <cdc_user>;",
            )

    def check_primary_keys(self, r: PreflightReport) -> None:
        """Without a stable key the applier cannot address a row on the target."""
        for fqn in self.tables:
            owner, _, name = fqn.partition(".")
            if not name:
                owner, name = None, fqn
            cur = self.conn.cursor()
            cur.execute(
                """
                SELECT CONSTRAINT_TYPE
                  FROM ALL_CONSTRAINTS
                 WHERE TABLE_NAME = :t
                   AND (:o IS NULL OR OWNER = :o)
                   AND CONSTRAINT_TYPE IN ('P', 'U')
                   AND STATUS = 'ENABLED'
                """,
                t=name, o=owner,
            )
            kinds = {row[0] for row in cur.fetchall()}
            if "P" in kinds:
                r.add(f"Row key: {fqn}", Level.OK, "primary key present")
            elif "U" in kinds:
                r.add(f"Row key: {fqn}", Level.WARN,
                      "no primary key; a unique constraint will be used as the "
                      "row key — confirm it is never updated and never NULL")
            else:
                r.add(
                    f"Row key: {fqn}", Level.BLOCKER,
                    "no primary key and no unique constraint — UPDATE and "
                    "DELETE cannot be addressed on the target",
                    f"ALTER TABLE {fqn} ADD CONSTRAINT <name> PRIMARY KEY (<cols>);",
                )

    def check_column_types(self, r: PreflightReport) -> None:
        for fqn in self.tables:
            owner, _, name = fqn.partition(".")
            if not name:
                owner, name = None, fqn
            cur = self.conn.cursor()
            cur.execute(
                """
                SELECT COLUMN_NAME, DATA_TYPE
                  FROM ALL_TAB_COLUMNS
                 WHERE TABLE_NAME = :t
                   AND (:o IS NULL OR OWNER = :o)
                """,
                t=name, o=owner,
            )
            rows = cur.fetchall()
            bad = [(c, d) for c, d in rows if d.upper() in UNSUPPORTED_TYPES]
            lobs = [(c, d) for c, d in rows if d.upper() in LOB_LOOKUP_TYPES]
            if lobs and not bad:
                r.add(f"Column types: {fqn}", Level.OK,
                      "LOB columns " + ", ".join(f"{c} ({d})" for c, d in lobs)
                      + " are re-read from the source at each change's commit SCN "
                        "(LogMiner does not carry large LOB values)")
            elif not bad:
                r.add(f"Column types: {fqn}", Level.OK,
                      "no types that LogMiner cannot represent")
            else:
                cols = ", ".join(f"{c} ({d})" for c, d in bad)
                r.add(
                    f"Column types: {fqn}", Level.WARN,
                    f"LogMiner does not give usable redo values for: {cols}. "
                    f"These columns stream as NULL or a locator, not data",
                    "Move these columns in the full load and re-sync them at "
                    "cutover, or exclude the table from CDC.",
                )

    def check_redo_retention(self, r: PreflightReport) -> None:
        """If archives are deleted faster than CDC consumes them, a stall
        becomes unrecoverable: the redo CDC still needs is already gone."""
        try:
            oldest = self._scalar(
                "SELECT MIN(FIRST_TIME) FROM V$ARCHIVED_LOG "
                "WHERE DELETED = 'NO' AND STANDBY_DEST = 'NO'")
        except Exception as exc:                      # view may be restricted
            r.add("Archive retention", Level.WARN,
                  f"could not read V$ARCHIVED_LOG ({exc})",
                  "Confirm archive retention covers your longest expected "
                  "outage before starting.")
            return
        if oldest is None:
            r.add("Archive retention", Level.WARN,
                  "no archived redo currently on disk",
                  "Confirm the archive destination and retention policy.")
        else:
            r.add("Archive retention", Level.OK,
                  f"oldest retained archive: {oldest}")

    def check_autonomous(self, r: PreflightReport) -> None:
        """Autonomous Database limits that decide how CDC must be run."""
        svc = self.autonomous
        if not svc:
            return
        r.add("Autonomous Database", Level.WARN,
              f"source is Autonomous Database ({svc}): archived redo is kept "
              f"7 days, only ONE LogMiner session may run per database, and "
              f"DBMS_LOGMNR.ADD_LOGFILE is not allowed (the reader mines by SCN "
              f"range instead)",
              "Do not run another LogMiner-based tool against this database at "
              "the same time, and restart from a fresh initial load if CDC stays "
              "stopped for more than 7 days. Connect over TCPS or with the "
              "wallet (mTLS) — plain TCP is refused.")

    def check_redo_topology(self, r: PreflightReport) -> None:
        """RAC and ASM. On RAC every instance writes its own redo thread and
        LogMiner must be given the logs of every thread for any SCN range; a
        thread whose archives cannot be read stalls capture or loses changes.
        ASM-resident logs need no ASM login: LogMiner opens them inside the
        database. A node-local (non-shared) archive destination, though, is
        readable only from that node's instance."""
        cur = self.conn.cursor()
        try:
            cur.execute("SELECT THREAD#, STATUS, ENABLED, INSTANCE FROM V$THREAD "
                        "ORDER BY THREAD#")
            threads = [(t, s, e, i) for t, s, e, i in cur.fetchall()
                       if (e or "").upper() != "DISABLED"]
        except Exception as exc:                      # view may be restricted
            r.add("Redo threads", Level.WARN,
                  f"could not read V$THREAD ({exc})",
                  "GRANT SELECT ON V_$THREAD TO <cdc_user>; — on RAC the "
                  "preflight cannot otherwise confirm every instance's redo "
                  "is reachable.")
            return
        if len(threads) <= 1:
            r.add("Redo threads", Level.OK, "single instance (1 redo thread)")
        else:
            desc = ", ".join(f"thread {t} = {i or '?'} ({s})" for t, s, _, i in threads)
            r.add("Redo threads", Level.OK,
                  f"RAC: {len(threads)} redo threads — {desc}. Logs of every "
                  f"thread are registered with LogMiner")

        try:
            cur.execute(
                "SELECT THREAD#, MAX(NAME) KEEP (DENSE_RANK LAST ORDER BY SEQUENCE#) "
                "FROM V$ARCHIVED_LOG WHERE DELETED = 'NO' AND STANDBY_DEST = 'NO' "
                "AND NAME IS NOT NULL GROUP BY THREAD#")
            latest = {t: n for t, n in cur.fetchall()}
        except Exception:
            return                                    # retention check reports it

        missing = [t for t, *_ in threads if t not in latest]
        if missing and latest:
            r.add("Archives per thread", Level.WARN,
                  f"no archived redo on disk for thread(s) {missing}",
                  "Check that every instance archives, and to a destination "
                  "this database can read.")
        if not latest:
            return                                    # retention check reports it
        on_asm = all(n.startswith("+") for n in latest.values())
        if on_asm:
            r.add("Archive location", Level.OK,
                  "archives are in ASM — LogMiner reads them inside the "
                  "database, no ASM credentials needed")
        elif len(threads) > 1:
            r.add("Archive location", Level.WARN,
                  "RAC archives are on a filesystem, not ASM: "
                  + "; ".join(f"thread {t}: {n}" for t, n in sorted(latest.items())),
                  "Every thread's archive destination must be shared (ASM, "
                  "NFS or a cluster filesystem) so the instance CDC connects "
                  "to can open the other instances' archives.")
        else:
            r.add("Archive location", Level.OK,
                  f"archives on the database server filesystem ({next(iter(latest.values()))})")

    def check_ddl_governance(self, r: PreflightReport) -> None:
        """Always a WARN: it is a process control, not a database setting."""
        r.add(
            "DDL during CDC", Level.WARN,
            "DDL on a captured table is not replicated and will desynchronise "
            "the target",
            "Freeze DDL on the captured tables for the duration of the run, or "
            "apply each change to both sides deliberately.",
        )

    def capture_start_scn(self, r: PreflightReport) -> None:
        scn = self._scalar("SELECT CURRENT_SCN FROM V$DATABASE")
        r.start_scn = int(scn) if scn is not None else None
        r.add("Start SCN", Level.OK if scn else Level.BLOCKER,
              f"captured SCN {scn}" if scn else "could not read CURRENT_SCN")

    # ── driver ───────────────────────────────────────────────────────────

    def run(self) -> PreflightReport:
        r = PreflightReport()
        steps = (
            self.check_archivelog,
            self.check_database_supplemental_logging,
            self.check_privileges,
            self.check_logminer_package,
            self.check_open_transactions_visible,
            self.check_table_supplemental_logging,
            self.check_primary_keys,
            self.check_column_types,
            self.check_redo_retention,
            self.check_autonomous,
            self.check_redo_topology,
            self.check_ddl_governance,
            self.capture_start_scn,
        )
        for step in steps:
            try:
                step(r)
            except Exception as exc:
                # A check that cannot run is not a check that passed.
                r.add(step.__name__, Level.BLOCKER,
                      f"check could not be completed: {exc}",
                      "Resolve the error above, or grant the CDC user the "
                      "catalog access the check needs, then re-run.")
                logger.error(f"[preflight] {step.__name__} failed: {exc}")
        return r
