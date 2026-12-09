#!/usr/bin/env python
"""
A deterministic insert/update/delete workload for validating CDC end to end.

Validating CDC by hand usually means typing some DML and squinting at the
target, which tells you replication is "working" without telling you what it
got wrong. This produces a workload whose correct outcome is known exactly
before it runs, so the check is an equality rather than an impression:

    baseline            50 rows   (ids 1-50, loaded before CDC starts)
    + inserts          100 rows   (ids 51-150)
    - deletes           20 rows   (ids 41-60)
    ----------------------------
    expected final     130 rows   (ids 1-40 and 61-150)
    of which updated    40 rows   (ids 1-40, STATUS = 'UPDATED')

The delete range straddles the boundary on purpose: ids 41-50 existed before
CDC began and 51-60 were inserted by CDC itself, so it covers deleting a row
the target got from the initial load and a row it only knows about from the
stream. Those fail differently when the row key is mishandled.

The column list is chosen from defects this project has actually shipped and
fixed, so a regression shows up here rather than in a migration:

  * EVENT_DATE is an Oracle DATE carrying a real time component. Oracle DATE
    is not a date, and mapping it to PostgreSQL ``date`` silently truncates
    every value to midnight.
  * EVENT_TS is TIMESTAMP(6) with microseconds, which a redo parser has to
    render and re-parse without dropping precision.

Usage (the phases are separate so CDC runs between baseline and workload):

    python scripts/cdc_validation.py setup      # create the table, log ALL cols
    python scripts/cdc_validation.py baseline   # the 50 pre-CDC rows
    #  ... run the initial load, then start `main.py cdc` ...
    python scripts/cdc_validation.py workload   # 100 inserts, 40 updates, 20 deletes
    python scripts/cdc_validation.py verify     # exact comparison, non-zero on mismatch
    python scripts/cdc_validation.py teardown   # drop it from both sides

Connection details come from the environment, falling back to the local
development defaults:

    ORA_HOST ORA_PORT ORA_DB ORA_USER ORA_PASS ORA_SCHEMA
    PG_HOST  PG_PORT  PG_DB  PG_USER  PG_PASS  PG_SCHEMA
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from connectors import get_connector                      # noqa: E402
from connectors.base import ConnectionConfig              # noqa: E402

# ── Workload shape ───────────────────────────────────────────────────────────

TABLE = "CDC_VALIDATE"

BASELINE_ROWS = 50          # ids 1 .. 50, present before CDC starts
INSERT_FROM, INSERT_TO = 51, 150     # inserted while CDC runs
UPDATE_FROM, UPDATE_TO = 1, 40       # updated while CDC runs
DELETE_FROM, DELETE_TO = 41, 60      # straddles the baseline/stream boundary

#: A DATE with a real time component — midnight would hide the truncation bug.
EVENT_DATE_LITERAL = "TO_DATE('2026-03-15 13:47:22', 'YYYY-MM-DD HH24:MI:SS')"
#: Microseconds a redo parser must round-trip without loss.
EVENT_TS_LITERAL = (
    "TO_TIMESTAMP('2026-03-15 13:47:22.123456', 'YYYY-MM-DD HH24:MI:SS.FF6')"
)
UPDATED_DATE_LITERAL = "TO_DATE('2026-06-02 09:15:44', 'YYYY-MM-DD HH24:MI:SS')"
UPDATED_TS_LITERAL = (
    "TO_TIMESTAMP('2026-06-02 09:15:44.654321', 'YYYY-MM-DD HH24:MI:SS.FF6')"
)


def expected_ids() -> set[int]:
    kept = set(range(1, BASELINE_ROWS + 1)) | set(range(INSERT_FROM, INSERT_TO + 1))
    return kept - set(range(DELETE_FROM, DELETE_TO + 1))


def expected_updated_ids() -> set[int]:
    """Updated rows that survive the deletes."""
    return set(range(UPDATE_FROM, UPDATE_TO + 1)) - set(
        range(DELETE_FROM, DELETE_TO + 1)
    )


# ── Connections ──────────────────────────────────────────────────────────────

def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


ORA_SCHEMA = _env("ORA_SCHEMA", "ERAS").upper()
PG_SCHEMA = _env("PG_SCHEMA", "eras").lower()


def oracle():
    conn = get_connector("oracle")(
        ConnectionConfig(
            host=_env("ORA_HOST", "DESKTOP-U3NHLLG"),
            port=int(_env("ORA_PORT", "1521")),
            database=_env("ORA_DB", "migret"),
            username=_env("ORA_USER", "eras"),
            password=_env("ORA_PASS", "eras"),
        )
    )
    conn.connect()
    return conn


def postgres():
    conn = get_connector("postgres")(
        ConnectionConfig(
            host=_env("PG_HOST", "127.0.0.1"),
            port=int(_env("PG_PORT", "5432")),
            database=_env("PG_DB", "postgres"),
            username=_env("PG_USER", "postgres"),
            password=_env("PG_PASS", "postgres"),
        )
    )
    conn.connect()
    return conn


def ora_exec(conn, sql: str, *, ignore: tuple[str, ...] = ()) -> None:
    """Run one statement. *ignore* holds ORA- prefixes that are not errors
    here (a drop of something absent, say)."""
    with conn._conn.cursor() as cur:
        try:
            cur.execute(sql)
        except Exception as exc:
            text = str(exc)
            if any(code in text for code in ignore):
                return
            raise
    conn._conn.commit()


# ── Phases ───────────────────────────────────────────────────────────────────

DDL = f"""
CREATE TABLE {ORA_SCHEMA}.{TABLE} (
  ID          NUMBER(10)    NOT NULL,
  NAME        VARCHAR2(60)  NOT NULL,
  AMOUNT      NUMBER(12,2),
  EVENT_DATE  DATE,
  EVENT_TS    TIMESTAMP(6),
  STATUS      VARCHAR2(20),
  CONSTRAINT PK_{TABLE} PRIMARY KEY (ID)
)
"""


def cmd_setup() -> int:
    ora = oracle()
    try:
        # ORA-00942: table does not exist — fine, this is the first run.
        ora_exec(ora, f"DROP TABLE {ORA_SCHEMA}.{TABLE} PURGE",
                 ignore=("ORA-00942",))
        ora_exec(ora, DDL)
        # CDC needs every column in the redo, not just the changed ones, or an
        # UPDATE arrives without the columns it did not touch and the applier
        # cannot build a complete row.
        ora_exec(
            ora,
            f"ALTER TABLE {ORA_SCHEMA}.{TABLE} "
            f"ADD SUPPLEMENTAL LOG DATA (ALL) COLUMNS",
        )
        print(f"[setup] {ORA_SCHEMA}.{TABLE} created, ALL COLUMNS logged")
    finally:
        ora.disconnect()
    return 0


def cmd_baseline() -> int:
    """The rows that must arrive via the initial load, not the stream."""
    ora = oracle()
    try:
        ora_exec(ora, f"DELETE FROM {ORA_SCHEMA}.{TABLE}")
        with ora._conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {ORA_SCHEMA}.{TABLE} "
                f"(ID, NAME, AMOUNT, EVENT_DATE, EVENT_TS, STATUS) "
                f"SELECT LEVEL, 'baseline-' || LEVEL, LEVEL * 10.25, "
                f"       {EVENT_DATE_LITERAL}, {EVENT_TS_LITERAL}, 'BASELINE' "
                f"FROM DUAL CONNECT BY LEVEL <= {BASELINE_ROWS}"
            )
        ora._conn.commit()
        print(f"[baseline] {BASELINE_ROWS} row(s) inserted — load these before "
              f"starting CDC")
    finally:
        ora.disconnect()
    return 0


def cmd_workload() -> int:
    """The DML CDC has to carry. Each phase commits separately so the stream
    sees three distinct transactions rather than one."""
    ora = oracle()
    try:
        with ora._conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {ORA_SCHEMA}.{TABLE} "
                f"(ID, NAME, AMOUNT, EVENT_DATE, EVENT_TS, STATUS) "
                f"SELECT {INSERT_FROM} + LEVEL - 1, "
                f"       'inserted-' || ({INSERT_FROM} + LEVEL - 1), "
                f"       ({INSERT_FROM} + LEVEL - 1) * 3.5, "
                f"       {EVENT_DATE_LITERAL}, {EVENT_TS_LITERAL}, 'INSERTED' "
                f"FROM DUAL CONNECT BY LEVEL <= "
                f"     {INSERT_TO - INSERT_FROM + 1}"
            )
        ora._conn.commit()
        n_ins = INSERT_TO - INSERT_FROM + 1
        print(f"[workload] {n_ins} insert(s): ids {INSERT_FROM}-{INSERT_TO}")

        with ora._conn.cursor() as cur:
            cur.execute(
                f"UPDATE {ORA_SCHEMA}.{TABLE} "
                f"   SET STATUS = 'UPDATED', "
                f"       NAME = 'updated-' || ID, "
                f"       AMOUNT = AMOUNT + 1000, "
                f"       EVENT_DATE = {UPDATED_DATE_LITERAL}, "
                f"       EVENT_TS = {UPDATED_TS_LITERAL} "
                f" WHERE ID BETWEEN {UPDATE_FROM} AND {UPDATE_TO}"
            )
            updated = cur.rowcount
        ora._conn.commit()
        print(f"[workload] {updated} update(s): ids {UPDATE_FROM}-{UPDATE_TO}")

        with ora._conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {ORA_SCHEMA}.{TABLE} "
                f" WHERE ID BETWEEN {DELETE_FROM} AND {DELETE_TO}"
            )
            deleted = cur.rowcount
        ora._conn.commit()
        print(f"[workload] {deleted} delete(s): ids {DELETE_FROM}-{DELETE_TO} "
              f"(spans baseline and stream-inserted rows)")

        print(f"[workload] expected final state: {len(expected_ids())} rows")
    finally:
        ora.disconnect()
    return 0


# ── Verification ─────────────────────────────────────────────────────────────

def _ids(conn, fqn: str) -> set[int]:
    return {int(r[0]) for r in conn.fetchall(f"SELECT ID FROM {fqn}")}


def cmd_verify() -> int:
    ora, pg = oracle(), postgres()
    failures: list[str] = []
    try:
        src_fqn = f"{ORA_SCHEMA}.{TABLE}"
        tgt_fqn = f"{PG_SCHEMA}.{TABLE.lower()}"

        src_ids = _ids(ora, src_fqn)
        tgt_ids = _ids(pg, tgt_fqn)
        want = expected_ids()

        print(f"  source rows : {len(src_ids)}")
        print(f"  target rows : {len(tgt_ids)}")
        print(f"  expected    : {len(want)}")

        if src_ids != want:
            failures.append(
                f"the source itself is not in the expected state "
                f"(missing {sorted(want - src_ids)[:5]}, "
                f"extra {sorted(src_ids - want)[:5]}) — re-run setup/baseline/workload"
            )
        if tgt_ids != src_ids:
            missing = sorted(src_ids - tgt_ids)
            extra = sorted(tgt_ids - src_ids)
            if missing:
                failures.append(
                    f"{len(missing)} row(s) never arrived: {missing[:10]}"
                    + (" …" if len(missing) > 10 else "")
                )
            if extra:
                failures.append(
                    f"{len(extra)} deleted row(s) still present: {extra[:10]}"
                    + (" …" if len(extra) > 10 else "")
                    + " — DELETE was not applied"
                )

        # Updates: the row key matched, but did the new values land?
        upd = sorted(expected_updated_ids())
        if upd:
            lo, hi = upd[0], upd[-1]
            got = pg.fetchone(
                f"SELECT COUNT(*) FROM {tgt_fqn} "
                f"WHERE id BETWEEN {lo} AND {hi} AND status = 'UPDATED'"
            )[0]
            print(f"  updated rows: {got} of {len(upd)} carry STATUS='UPDATED'")
            if int(got) != len(upd):
                failures.append(
                    f"{len(upd) - int(got)} update(s) did not apply — the row "
                    f"exists but still holds its pre-update values"
                )

        # The two type defects this table exists to catch.
        row = pg.fetchone(
            f"SELECT event_date, event_ts FROM {tgt_fqn} "
            f"WHERE id = {INSERT_TO} "
        )
        if row is None:
            failures.append(f"id {INSERT_TO} absent, cannot check type fidelity")
        else:
            ev_date, ev_ts = row
            print(f"  event_date  : {ev_date}")
            print(f"  event_ts    : {ev_ts}")
            if getattr(ev_date, "hour", 0) == 0 and getattr(ev_date, "minute", 0) == 0:
                failures.append(
                    "EVENT_DATE arrived at midnight — Oracle DATE carries a "
                    "time component and it was truncated"
                )
            if getattr(ev_ts, "microsecond", 0) == 0:
                failures.append(
                    "EVENT_TS lost its microseconds — TIMESTAMP(6) precision "
                    "was dropped in the redo round-trip"
                )
    finally:
        ora.disconnect()
        pg.disconnect()

    print()
    if failures:
        print("RESULT: FAILED")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("RESULT: CDC replicated every insert, update and delete exactly")
    return 0


def cmd_teardown() -> int:
    ora = oracle()
    try:
        ora_exec(ora, f"DROP TABLE {ORA_SCHEMA}.{TABLE} PURGE",
                 ignore=("ORA-00942",))
        print(f"[teardown] dropped {ORA_SCHEMA}.{TABLE}")
    finally:
        ora.disconnect()
    pg = postgres()
    try:
        with pg._conn.cursor() as cur:
            cur.execute(f'DROP TABLE IF EXISTS {PG_SCHEMA}."{TABLE.lower()}"')
        pg._conn.commit()
        print(f"[teardown] dropped {PG_SCHEMA}.{TABLE.lower()}")
    finally:
        pg.disconnect()
    return 0


COMMANDS = {
    "setup": cmd_setup,
    "baseline": cmd_baseline,
    "workload": cmd_workload,
    "verify": cmd_verify,
    "teardown": cmd_teardown,
}


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(argv if argv is not None else sys.argv[1:])
    if len(argv) != 1 or argv[0] not in COMMANDS:
        print(__doc__)
        print(f"commands: {', '.join(COMMANDS)}")
        return 2
    return COMMANDS[argv[0]]()


if __name__ == "__main__":
    raise SystemExit(main())
