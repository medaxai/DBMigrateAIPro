"""
AutoScaler -- Dynamic resource-based worker and batch size adjustment.
Reads system resources and adjusts migration parallelism in real-time.
"""

from __future__ import annotations

import os
from collections import deque
from dataclasses import dataclass
from typing import Optional

from loguru import logger

from core.resource_monitor import ResourceSnapshot


@dataclass
class ScaleDecision:
    """Result of an auto-scaling recommendation."""

    new_workers: int
    new_batch: int
    reason: str
    direction: str  # "up" | "down" | "hold"


class AutoScaler:
    """Recommends worker and batch size changes based on live resource snapshots.

    Parameters
    ----------
    min_workers : int
        Floor for worker count (default 1).
    max_workers : int | None
        Ceiling for worker count.  Defaults to logical CPU count.
    min_batch : int
        Minimum batch size (default 1 000).
    max_batch : int
        Maximum batch size (default 500 000).
    """

    def __init__(
        self,
        min_workers: int = 1,
        max_workers: Optional[int] = None,
        min_batch: int = 1_000,
        max_batch: int = 500_000,
    ) -> None:
        self.min_workers = max(1, min_workers)
        self.max_workers = max_workers or (os.cpu_count() or 4)
        self.min_batch = max(1, min_batch)
        self.max_batch = max(self.min_batch, max_batch)

        # Rolling window of throughput samples for trend detection
        self._throughput_history: deque[float] = deque(maxlen=5)

        logger.debug(
            "AutoScaler initialised: workers=[{}, {}], batch=[{}, {}]",
            self.min_workers,
            self.max_workers,
            self.min_batch,
            self.max_batch,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def recommend(
        self,
        snapshot: ResourceSnapshot,
        current_workers: int,
        current_batch: int,
        throughput_rps: float,
    ) -> ScaleDecision:
        """Produce a scaling recommendation from current metrics.

        Parameters
        ----------
        snapshot : ResourceSnapshot
            Latest resource reading.
        current_workers : int
            Active worker/thread count.
        current_batch : int
            Current batch size for row-level operations.
        throughput_rps : float
            Recent rows-per-second measurement.

        Returns
        -------
        ScaleDecision
        """
        self._throughput_history.append(throughput_rps)

        cpu = snapshot.cpu_percent
        mem = snapshot.memory_percent
        new_workers = current_workers
        new_batch = current_batch
        reason = "Optimal"
        direction = "hold"

        # ----- Rule 1: Memory pressure (highest priority) -------------
        if mem > 85:
            new_workers = max(self.min_workers, current_workers // 2)
            new_batch = max(self.min_batch, current_batch // 2)
            reason = "Memory pressure"
            direction = "down"

        # ----- Rule 2: CPU saturated ----------------------------------
        elif cpu > 85:
            new_workers = max(self.min_workers, current_workers // 2)
            new_batch = current_batch
            reason = "CPU saturated"
            direction = "down"

        # ----- Rule 3: Throughput declining ----------------------------
        elif self._is_throughput_declining():
            new_workers = current_workers
            new_batch = max(self.min_batch, int(current_batch * 0.75))
            reason = "Throughput declining"
            direction = "down"

        # ----- Rule 4: Resources underutilised → scale up workers -----
        elif cpu < 30 and mem < 60:
            new_workers = min(self.max_workers, max(current_workers + 1, int(current_workers * 1.25)))
            new_batch = current_batch
            reason = "Resources underutilized"
            direction = "up"

        # ----- Rule 5: Stable and resources available → grow batch ----
        elif self._is_throughput_stable() and cpu < 70 and mem < 75:
            new_workers = current_workers
            new_batch = min(self.max_batch, int(current_batch * 1.25))
            reason = "Stable, increasing batch"
            direction = "up"

        # Clamp to configured bounds
        new_workers = self._clamp(new_workers, self.min_workers, self.max_workers)
        new_batch = self._clamp(new_batch, self.min_batch, self.max_batch)

        decision = ScaleDecision(
            new_workers=new_workers,
            new_batch=new_batch,
            reason=reason,
            direction=direction,
        )

        if direction != "hold":
            logger.info(
                "AutoScaler decision: {} (workers: {} -> {}, batch: {} -> {}, cpu={:.1f}%, mem={:.1f}%)",
                reason,
                current_workers,
                new_workers,
                current_batch,
                new_batch,
                cpu,
                mem,
            )
        else:
            logger.debug(
                "AutoScaler: hold (workers={}, batch={}, cpu={:.1f}%, mem={:.1f}%)",
                current_workers,
                current_batch,
                cpu,
                mem,
            )

        return decision

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _is_throughput_declining(self) -> bool:
        """Return True if the last 3+ throughput samples show a monotonic decline."""
        if len(self._throughput_history) < 3:
            return False
        recent = list(self._throughput_history)[-3:]
        return all(recent[i] < recent[i - 1] for i in range(1, len(recent)))

    def _is_throughput_stable(self) -> bool:
        """Return True when throughput has been roughly flat over the window."""
        if len(self._throughput_history) < 3:
            return False
        recent = list(self._throughput_history)[-3:]
        avg = sum(recent) / len(recent)
        if avg == 0:
            return True
        # Stable if every sample is within 10 % of the mean
        return all(abs(v - avg) / avg < 0.10 for v in recent)

    @staticmethod
    def _clamp(value: int, lo: int, hi: int) -> int:
        """Clamp *value* to [lo, hi]."""
        return max(lo, min(hi, value))
