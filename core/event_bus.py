"""
Engine event bus — the foundation of the self-driving migration architecture.

Every engine (metadata, code conversion, data migration, CDC, validation,
optimization) publishes EngineEvent objects to a single in-process bus. The
AIOrchestrator subscribes and decides what to do — diagnose, retry, surface
to Diagnostics, or apply a confident auto-fix.

This module ships at launch with the bus + event types only. The full
orchestrator + RCA chain land in Phase 2 (see docs/ARCHITECTURE_SELF_DRIVING.md).
At launch we use the bus for one live wire: MigrationPanel failures →
DiagnosticsPanel intake.
"""
from __future__ import annotations

import threading
from collections import defaultdict
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Callable, Dict, List, Optional


# ── Event types ────────────────────────────────────────────────────────────────

# Standard event-kind strings. Keep this list short and stable — the
# orchestrator's RCA chain dispatches on these names. Add new kinds with
# care; treat each one as a public API.
class EventKind:
    # Metadata AI
    METADATA_SCANNED          = "metadata.scanned"
    METADATA_ADVISORY         = "metadata.advisory"
    METADATA_UNMAPPABLE       = "metadata.unmappable_column"

    # Code Conversion AI
    CODE_TRANSLATED           = "code.translated"
    CODE_CONFIDENCE_LOW       = "code.confidence_low"
    CODE_GAP                  = "code.gap"

    # Data Migration
    DATA_BATCH_LOADED         = "data.batch_loaded"
    DATA_ROW_REJECTED         = "data.row_rejected"
    DATA_FAILED               = "data.failed"

    # CDC
    CDC_DML_APPLIED           = "cdc.dml_applied"
    CDC_LAG_HIGH              = "cdc.lag_high"
    CDC_FAILED                = "cdc.failed"

    # Validation
    VALIDATION_MATCH          = "validation.match"
    VALIDATION_MISMATCH       = "validation.mismatch"
    VALIDATION_CHECKSUM_FAIL  = "validation.checksum_failed"

    # Optimization
    PERF_RECOMMENDATION       = "perf.recommendation"
    PERF_REGRESSION           = "perf.regression_detected"

    # Orchestrator output (consumed by Diagnostics UI)
    DIAGNOSTICS_REPORT        = "diagnostics.report"


class Severity:
    INFO     = "info"
    WARNING  = "warning"
    ERROR    = "error"
    CRITICAL = "critical"


# ── Event ─────────────────────────────────────────────────────────────────────

@dataclass
class EngineEvent:
    """One thing that happened in one of the engines."""
    kind:     str                          # one of EventKind.* (or future)
    engine:   str                          # "metadata" | "code" | "data" | "cdc" | "validation" | "optimization"
    severity: str                          # one of Severity.*
    payload:  dict = field(default_factory=dict)
    ts:       datetime = field(default_factory=datetime.utcnow)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ts"] = self.ts.isoformat()
        return d

    # Common payload accessors — keep these short. Engines should put the
    # canonical keys (table, error, sql, severity reason) at the top level
    # of payload so handlers don't have to negotiate the shape.
    @property
    def table(self) -> Optional[str]:
        return self.payload.get("table")

    @property
    def error(self) -> Optional[str]:
        return self.payload.get("error")


# ── Bus ───────────────────────────────────────────────────────────────────────

Handler = Callable[[EngineEvent], None]


class EventBus:
    """
    In-process publish/subscribe for engine events.

    Synchronous by default — handlers run on the publisher's thread. That's
    fine for the launch wire (UI panels listening to UI events). When we add
    long-running diagnosers in Phase 2, swap individual subscribers behind a
    QThread / QtConcurrent worker; the bus contract doesn't change.
    """

    def __init__(self) -> None:
        self._kind_handlers: Dict[str, List[Handler]] = defaultdict(list)
        self._wildcard_handlers: List[Handler] = []
        self._lock = threading.RLock()

    # ── Subscribe ────────────────────────────────────────────────────────────

    def subscribe(self, kind: str, handler: Handler) -> None:
        """Subscribe to a specific event kind (e.g. 'data.failed')."""
        with self._lock:
            self._kind_handlers[kind].append(handler)

    def subscribe_all(self, handler: Handler) -> None:
        """Receive every event regardless of kind. Useful for an audit log
        or the AIOrchestrator that triages everything."""
        with self._lock:
            self._wildcard_handlers.append(handler)

    def unsubscribe(self, handler: Handler) -> int:
        """Remove handler from every subscription. Returns how many were
        removed (handy for tests)."""
        removed = 0
        with self._lock:
            for handlers in self._kind_handlers.values():
                while handler in handlers:
                    handlers.remove(handler)
                    removed += 1
            while handler in self._wildcard_handlers:
                self._wildcard_handlers.remove(handler)
                removed += 1
        return removed

    # ── Publish ──────────────────────────────────────────────────────────────

    def publish(self, event: EngineEvent) -> None:
        """Synchronously deliver to all matching handlers. Handler exceptions
        are swallowed (with a log) so one broken subscriber can't take down
        a migration run."""
        from loguru import logger
        with self._lock:
            kind_subs = list(self._kind_handlers.get(event.kind, []))
            wildcard_subs = list(self._wildcard_handlers)

        for h in kind_subs + wildcard_subs:
            try:
                h(event)
            except Exception as exc:                                # noqa: BLE001
                logger.warning(
                    f"[EventBus] handler {getattr(h, '__name__', h)!r} "
                    f"raised on {event.kind!r}: {exc}"
                )


# ── Process-wide singleton ────────────────────────────────────────────────────

_singleton: Optional[EventBus] = None
_singleton_lock = threading.Lock()


def bus() -> EventBus:
    """Return the process-wide event bus, creating it lazily.

    Tests can replace it via `set_bus(EventBus())` for isolation.
    """
    global _singleton
    with _singleton_lock:
        if _singleton is None:
            _singleton = EventBus()
        return _singleton


def set_bus(new_bus: EventBus) -> None:
    """Replace the singleton (use only in tests)."""
    global _singleton
    with _singleton_lock:
        _singleton = new_bus


__all__ = [
    "EventBus", "EngineEvent", "EventKind", "Severity",
    "bus", "set_bus",
]
