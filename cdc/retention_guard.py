"""
Redo retention guard — the failure that makes a CDC stall unrecoverable.

Replication lag on its own is a performance question. Lag measured against
how long the source keeps its archived redo is a survival question: once the
redo CDC still needs has been deleted, the stream cannot be resumed at all.
The only remedy left is a fresh full load.

This is a slow failure with a hard edge. Lag can sit at twenty minutes for
hours and be fine; the same twenty minutes against a thirty-minute retention
window is minutes away from being unrecoverable, and nothing in a lag figure
tells you which of those you are looking at.

The guard turns the two numbers into the one that matters — headroom — and
says plainly how long is left.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from loguru import logger


class Headroom(str, Enum):
    HEALTHY = "healthy"       # comfortable margin
    WATCH = "watch"           # margin shrinking; worth a look
    CRITICAL = "critical"     # act now or lose the stream
    LOST = "lost"             # the redo we need is already gone


#: Fractions of the retention window consumed by current lag.
WATCH_AT = 0.50
CRITICAL_AT = 0.75


@dataclass
class RetentionStatus:
    level: Headroom
    lag_seconds: float
    retention_seconds: Optional[float]
    headroom_seconds: Optional[float]
    message: str

    @property
    def consumed_fraction(self) -> Optional[float]:
        if not self.retention_seconds:
            return None
        return self.lag_seconds / self.retention_seconds

    @property
    def actionable(self) -> bool:
        return self.level in (Headroom.CRITICAL, Headroom.LOST)

    def to_dict(self) -> dict:
        return {
            "level": self.level.value,
            "lag_seconds": round(self.lag_seconds, 1),
            "retention_seconds": (round(self.retention_seconds, 1)
                                  if self.retention_seconds else None),
            "headroom_seconds": (round(self.headroom_seconds, 1)
                                 if self.headroom_seconds is not None else None),
            "consumed_fraction": (round(self.consumed_fraction, 3)
                                  if self.consumed_fraction is not None else None),
            "message": self.message,
        }


def _fmt(seconds: float) -> str:
    seconds = max(seconds, 0)
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def assess(lag_seconds: float, retention_seconds: Optional[float]) -> RetentionStatus:
    """Turn lag and retention into headroom, which is the number to act on."""
    if retention_seconds is None or retention_seconds <= 0:
        return RetentionStatus(
            Headroom.WATCH, lag_seconds, None, None,
            f"Lag is {_fmt(lag_seconds)}, but archive retention could not be "
            f"determined — confirm it by hand before relying on recovery.",
        )

    headroom = retention_seconds - lag_seconds
    consumed = lag_seconds / retention_seconds

    if headroom <= 0:
        return RetentionStatus(
            Headroom.LOST, lag_seconds, retention_seconds, headroom,
            f"Lag ({_fmt(lag_seconds)}) has passed the retention window "
            f"({_fmt(retention_seconds)}). The redo this stream needs may "
            f"already be deleted; a restart will not recover it. Stop and "
            f"reassess before doing anything else.",
        )
    if consumed >= CRITICAL_AT:
        return RetentionStatus(
            Headroom.CRITICAL, lag_seconds, retention_seconds, headroom,
            f"Lag ({_fmt(lag_seconds)}) has consumed "
            f"{consumed * 100:.0f}% of the retention window; about "
            f"{_fmt(headroom)} of headroom remains. Extend archive retention "
            f"or reduce apply latency now — past this point the stream cannot "
            f"be resumed.",
        )
    if consumed >= WATCH_AT:
        return RetentionStatus(
            Headroom.WATCH, lag_seconds, retention_seconds, headroom,
            f"Lag ({_fmt(lag_seconds)}) is {consumed * 100:.0f}% of the "
            f"retention window, {_fmt(headroom)} of headroom left. Watch it.",
        )
    return RetentionStatus(
        Headroom.HEALTHY, lag_seconds, retention_seconds, headroom,
        f"Lag {_fmt(lag_seconds)} against {_fmt(retention_seconds)} retention "
        f"— {_fmt(headroom)} of headroom.",
    )


def read_retention_seconds(oracle_conn) -> Optional[float]:
    """How far back the source's on-disk archived redo actually reaches.

    Deliberately measured from the archives present rather than from a
    configured policy: the policy says what should happen, and this says what
    is there to read.
    """
    try:
        cur = oracle_conn.cursor()
        cur.execute(
            """
            SELECT (SYSDATE - MIN(FIRST_TIME)) * 86400
              FROM V$ARCHIVED_LOG
             WHERE DELETED = 'NO' AND STANDBY_DEST = 'NO'
            """
        )
        row = cur.fetchone()
        if row and row[0] is not None:
            return float(row[0])
    except Exception as exc:
        logger.warning(f"[retention] could not read archive retention: {exc}")
    return None


class RetentionGuard:
    """Stateful wrapper that only speaks when the situation changes."""

    def __init__(self, retention_seconds: Optional[float] = None):
        self.retention_seconds = retention_seconds
        self._last_level: Optional[Headroom] = None

    def update_retention(self, seconds: Optional[float]) -> None:
        self.retention_seconds = seconds

    def check(self, lag_seconds: float) -> RetentionStatus:
        status = assess(lag_seconds, self.retention_seconds)
        if status.level is not self._last_level:
            # Log on transition only: a line every poll is noise, and noise
            # is why nobody reads the one that matters.
            log = logger.error if status.actionable else logger.info
            log(f"[retention] {status.level.value}: {status.message}")
            self._last_level = status.level
        return status
