"""
ResourceMonitor -- Real-time system resource monitoring for DBMigratePro.
Reads CPU, memory, disk I/O, and network stats using psutil.
Runs as a daemon thread, exposes current snapshot and history.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import List, Optional

from loguru import logger

try:
    import psutil
    HAS_PSUTIL = True
except ImportError:
    HAS_PSUTIL = False


@dataclass
class ResourceSnapshot:
    """Point-in-time system resource reading."""

    cpu_percent: float = 0.0
    memory_used_gb: float = 0.0
    memory_total_gb: float = 0.0
    memory_percent: float = 0.0
    disk_read_mb_s: float = 0.0
    disk_write_mb_s: float = 0.0
    net_sent_mb_s: float = 0.0
    net_recv_mb_s: float = 0.0
    cpu_count: int = 1
    timestamp: float = 0.0


_BYTES_TO_MB = 1 / (1024 * 1024)
_BYTES_TO_GB = 1 / (1024 ** 3)


class ResourceMonitor:
    """Daemon-threaded system resource sampler.

    Parameters
    ----------
    interval_sec : float
        Seconds between samples (default 2.0).
    history_size : int
        Maximum number of snapshots retained in the ring buffer (default 60).
    """

    def __init__(self, interval_sec: float = 2.0, history_size: int = 60) -> None:
        self._interval = interval_sec
        self._history_size = history_size

        self._history: deque[ResourceSnapshot] = deque(maxlen=history_size)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # Previous I/O counters for delta calculation
        self._prev_disk_read: Optional[int] = None
        self._prev_disk_write: Optional[int] = None
        self._prev_net_sent: Optional[int] = None
        self._prev_net_recv: Optional[int] = None
        self._prev_time: Optional[float] = None

        if not HAS_PSUTIL:
            logger.warning(
                "psutil is not installed -- ResourceMonitor will return dummy snapshots. "
                "Install with: pip install psutil"
            )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the background sampling thread."""
        if self._thread is not None and self._thread.is_alive():
            logger.debug("ResourceMonitor already running")
            return

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="resource-monitor",
            daemon=True,
        )
        self._thread.start()
        logger.info(
            "ResourceMonitor started (interval={}s, history={})",
            self._interval,
            self._history_size,
        )

    def stop(self) -> None:
        """Signal the sampling thread to stop and wait for it to finish."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval * 2)
            self._thread = None
        logger.info("ResourceMonitor stopped")

    def current(self) -> ResourceSnapshot:
        """Return the most recent snapshot, or a zeroed snapshot if none yet."""
        with self._lock:
            if self._history:
                return self._history[-1]
        return ResourceSnapshot(timestamp=time.time())

    def history(self, n: int = 30) -> List[ResourceSnapshot]:
        """Return up to the last *n* snapshots (oldest first)."""
        with self._lock:
            items = list(self._history)
        return items[-n:]

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _run_loop(self) -> None:
        """Main loop executed by the daemon thread."""
        while not self._stop_event.is_set():
            try:
                snap = self._sample()
                with self._lock:
                    self._history.append(snap)
            except Exception:
                logger.opt(exception=True).warning("ResourceMonitor sample failed")
            self._stop_event.wait(timeout=self._interval)

    def _sample(self) -> ResourceSnapshot:
        """Read system metrics and return a `ResourceSnapshot`."""
        now = time.time()

        if not HAS_PSUTIL:
            return ResourceSnapshot(timestamp=now)

        # CPU ----------------------------------------------------------
        cpu_pct = psutil.cpu_percent(interval=None)
        cpu_count = psutil.cpu_count(logical=True) or 1

        # Memory -------------------------------------------------------
        mem = psutil.virtual_memory()
        mem_used_gb = mem.used * _BYTES_TO_GB
        mem_total_gb = mem.total * _BYTES_TO_GB
        mem_pct = mem.percent

        # Disk I/O -----------------------------------------------------
        disk = psutil.disk_io_counters()
        disk_read_mb_s = 0.0
        disk_write_mb_s = 0.0
        if disk is not None and self._prev_time is not None:
            dt = now - self._prev_time
            if dt > 0:
                disk_read_mb_s = (disk.read_bytes - (self._prev_disk_read or 0)) * _BYTES_TO_MB / dt
                disk_write_mb_s = (disk.write_bytes - (self._prev_disk_write or 0)) * _BYTES_TO_MB / dt
        if disk is not None:
            self._prev_disk_read = disk.read_bytes
            self._prev_disk_write = disk.write_bytes

        # Network I/O --------------------------------------------------
        net = psutil.net_io_counters()
        net_sent_mb_s = 0.0
        net_recv_mb_s = 0.0
        if net is not None and self._prev_time is not None:
            dt = now - self._prev_time
            if dt > 0:
                net_sent_mb_s = (net.bytes_sent - (self._prev_net_sent or 0)) * _BYTES_TO_MB / dt
                net_recv_mb_s = (net.bytes_recv - (self._prev_net_recv or 0)) * _BYTES_TO_MB / dt
        if net is not None:
            self._prev_net_sent = net.bytes_sent
            self._prev_net_recv = net.bytes_recv

        self._prev_time = now

        return ResourceSnapshot(
            cpu_percent=cpu_pct,
            memory_used_gb=round(mem_used_gb, 2),
            memory_total_gb=round(mem_total_gb, 2),
            memory_percent=mem_pct,
            disk_read_mb_s=round(disk_read_mb_s, 2),
            disk_write_mb_s=round(disk_write_mb_s, 2),
            net_sent_mb_s=round(net_sent_mb_s, 2),
            net_recv_mb_s=round(net_recv_mb_s, 2),
            cpu_count=cpu_count,
            timestamp=now,
        )
