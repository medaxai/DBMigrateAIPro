"""
Cutover gate — prove CDC has drained before the application is switched.

This is the step that decides whether a migration loses data. The operator
stops writes on Oracle, and must then know — not estimate — that every
committed change up to that moment has landed on PostgreSQL. Watching a lag
figure on a dashboard is a guess; the last transactions are exactly the ones
in flight when you look.

The applier advances ``_cdc_checkpoint.commit_scn`` in the same target
transaction that applies the data, so the checkpoint cannot be ahead of what
was actually written. Comparing it against a boundary SCN captured after
writes stopped is therefore a real answer, not an approximation.

Maps to "07 CONTROLLED CUTOVER AND RECOVERY" step 2 of the reference
architecture: drain CDC through the recorded boundary and verify.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional

from loguru import logger


@dataclass
class DrainResult:
    drained: bool
    boundary_scn: int
    applied_scn: Optional[int]
    waited_seconds: float
    message: str

    @property
    def remaining(self) -> Optional[int]:
        if self.applied_scn is None:
            return None
        return max(self.boundary_scn - self.applied_scn, 0)


def capture_boundary_scn(oracle_conn) -> int:
    """The database's current SCN, as a boundary of last resort.

    This is **not** reliably reachable by the CDC checkpoint. CURRENT_SCN is
    instance-wide and advances with any activity at all — background
    processes, other sessions, SYS — while the checkpoint only advances when a
    transaction *on a captured table* is applied. Once application writes
    stop, the gap therefore grows forever and a drain against it can never
    complete.

    Use :func:`write_heartbeat_marker` instead wherever a heartbeat table is
    available. This remains for the case where one is not, and the caller is
    expected to treat a timeout here as inconclusive rather than as proof that
    changes are outstanding.
    """
    cur = oracle_conn.cursor()
    cur.execute("SELECT CURRENT_SCN FROM V$DATABASE")
    row = cur.fetchone()
    if not row or row[0] is None:
        raise RuntimeError("could not read CURRENT_SCN from the Oracle source")
    return int(row[0])


def write_heartbeat_marker(oracle_conn, table: str, marker_id: int = 1) -> int:
    """Commit one row to a captured table and return that commit's SCN.

    This is what makes a drain decidable. The marker is itself a change CDC
    must capture and apply, so the checkpoint is guaranteed to reach its SCN
    once everything committed before it has landed — which is precisely the
    question a cutover asks.

    ``table`` must be one of the tables CDC is capturing, or the checkpoint
    will never see the marker and the drain will time out.

    ORA_ROWSCN gives the row's actual commit SCN. Reading CURRENT_SCN after
    the commit would return a value slightly *ahead* of it, reintroducing the
    same unreachable-target problem in miniature.
    """
    cur = oracle_conn.cursor()
    cur.execute(
        f"MERGE INTO {table} t USING (SELECT :mid AS id FROM dual) s "
        f"ON (t.marker_id = s.id) "
        f"WHEN MATCHED THEN UPDATE SET t.beat_at = SYSTIMESTAMP, t.beats = t.beats + 1 "
        f"WHEN NOT MATCHED THEN INSERT (marker_id, beat_at, beats) "
        f"VALUES (s.id, SYSTIMESTAMP, 1)",
        mid=marker_id,
    )
    oracle_conn.commit()

    # ORA_ROWSCN is only row-level accurate on a table created with ROWDEPENDENCIES;
    # otherwise it is block-level, which is still >= this commit and therefore
    # still a valid target, just marginally conservative.
    cur.execute(f"SELECT ORA_ROWSCN FROM {table} WHERE marker_id = :mid", mid=marker_id)
    row = cur.fetchone()
    if not row or row[0] is None:
        raise RuntimeError(
            f"wrote the heartbeat to {table} but could not read its ORA_ROWSCN"
        )
    return int(row[0])


HEARTBEAT_DDL = """\
CREATE TABLE {table} (
  marker_id NUMBER(10) PRIMARY KEY,
  beat_at   TIMESTAMP,
  beats     NUMBER(19)
) ROWDEPENDENCIES"""


def read_applied_scn(pg_conn, link_name: str) -> Optional[int]:
    """Last commit SCN durably applied to the target by this CDC link."""
    cur = pg_conn.cursor()
    cur.execute(
        "SELECT commit_scn FROM _cdc_checkpoint WHERE link_name = %s",
        [link_name],
    )
    row = cur.fetchone()
    pg_conn.commit()
    return int(row[0]) if row and row[0] is not None else None


def drain_to(
    pg_conn,
    link_name: str,
    boundary_scn: int,
    *,
    timeout_seconds: float = 900.0,
    poll_seconds: float = 2.0,
    marker_backed: bool = True,
    on_progress: Optional[Callable[[Optional[int], int], None]] = None,
    _clock: Callable[[], float] = time.monotonic,
    _sleep: Callable[[float], None] = time.sleep,
) -> DrainResult:
    """Block until the target has applied everything up to *boundary_scn*.

    ``marker_backed`` says whether the boundary is a committed change on a
    captured table (see :func:`write_heartbeat_marker`) and so is actually
    reachable by the checkpoint. When it is not, a timeout is reported as
    inconclusive rather than as outstanding changes.

    Returns rather than raises on timeout: the caller decides whether to keep
    waiting or abort, and that decision belongs to a human during a cutover
    window.
    """
    started = _clock()
    last_seen: Optional[int] = None
    stalled_since = started

    while True:
        applied = read_applied_scn(pg_conn, link_name)
        if on_progress:
            on_progress(applied, boundary_scn)

        if applied is not None and applied >= boundary_scn:
            waited = _clock() - started
            logger.info(
                f"[cutover] drained: applied SCN {applied} >= boundary "
                f"{boundary_scn} after {waited:.1f}s"
            )
            return DrainResult(
                True, boundary_scn, applied, waited,
                "CDC has applied every change through the boundary.",
            )

        now = _clock()
        if applied != last_seen:
            last_seen = applied
            stalled_since = now

        if now - started >= timeout_seconds:
            waited = now - started
            behind = (boundary_scn - applied) if applied is not None else None
            if applied is None:
                detail = "no checkpoint recorded — is CDC running?"
            elif marker_backed:
                detail = (f"{behind} SCN still to apply. Do NOT switch the "
                          f"application; investigate CDC first.")
            else:
                # Without a marker the target is the instance-wide SCN, which
                # the checkpoint is not obliged to reach. Saying "changes are
                # outstanding" here would be a guess presented as a fact.
                detail = (
                    f"{behind} SCN short of the database's current SCN. This "
                    f"boundary was not marker-backed, so it may simply be "
                    f"unreachable: CURRENT_SCN advances with any instance "
                    f"activity while the checkpoint only moves for captured "
                    f"tables. Re-run with a heartbeat table for a decidable "
                    f"answer, and do not treat this as proof either way."
                )
            return DrainResult(False, boundary_scn, applied, waited,
                               f"Timed out after {waited:.0f}s with " + detail)

        # A checkpoint that has not moved at all is a different problem from
        # one that is merely slow, and it is worth saying so out loud.
        if now - stalled_since >= 60.0:
            logger.warning(
                f"[cutover] checkpoint has not advanced for "
                f"{now - stalled_since:.0f}s (applied={applied}, "
                f"boundary={boundary_scn}) — check the CDC process and its errors"
            )
            stalled_since = now

        _sleep(poll_seconds)


def render(result: DrainResult) -> str:
    lines = ["CDC cutover drain", ""]
    lines.append(f"  boundary SCN : {result.boundary_scn}")
    lines.append(f"  applied SCN  : {result.applied_scn if result.applied_scn is not None else '(none)'}")
    if result.remaining is not None:
        lines.append(f"  remaining    : {result.remaining}")
    lines.append(f"  waited       : {result.waited_seconds:.1f}s")
    lines.append("")
    lines.append(f"  {'DRAINED' if result.drained else 'NOT DRAINED'} — {result.message}")
    return "\n".join(lines)
