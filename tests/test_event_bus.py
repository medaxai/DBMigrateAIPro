"""Tests for core/event_bus.py — the engine event bus."""
from datetime import datetime

import pytest

from core.event_bus import (
    EngineEvent, EventBus, EventKind, Severity, bus, set_bus,
)


# ── EngineEvent ───────────────────────────────────────────────────────────────

class TestEngineEvent:
    def test_basic_construction(self):
        ev = EngineEvent(
            kind=EventKind.DATA_FAILED, engine="data",
            severity=Severity.ERROR,
            payload={"table": "orders", "error": "ORA-12899"},
        )
        assert ev.kind == "data.failed"
        assert ev.engine == "data"
        assert ev.severity == "error"
        assert ev.table == "orders"
        assert ev.error == "ORA-12899"

    def test_to_dict_serialisable(self):
        import json
        ev = EngineEvent(
            kind=EventKind.DATA_FAILED, engine="data",
            severity=Severity.ERROR, payload={"x": 1},
        )
        d = ev.to_dict()
        assert d["kind"] == "data.failed"
        # ts is iso-string, json-safe
        json.dumps(d)


# ── EventBus subscribe/publish ────────────────────────────────────────────────

class TestEventBus:
    def test_subscribe_and_publish_kind(self):
        b = EventBus()
        seen = []
        b.subscribe(EventKind.DATA_FAILED, lambda ev: seen.append(ev))
        b.publish(EngineEvent(
            kind=EventKind.DATA_FAILED, engine="data",
            severity=Severity.ERROR, payload={},
        ))
        assert len(seen) == 1
        assert seen[0].kind == "data.failed"

    def test_other_kinds_dont_fire_handler(self):
        b = EventBus()
        seen = []
        b.subscribe(EventKind.DATA_FAILED, lambda ev: seen.append(ev))
        b.publish(EngineEvent(
            kind=EventKind.METADATA_SCANNED, engine="metadata",
            severity=Severity.INFO,
        ))
        assert seen == []

    def test_subscribe_all_receives_everything(self):
        b = EventBus()
        seen = []
        b.subscribe_all(lambda ev: seen.append(ev.kind))
        b.publish(EngineEvent(kind="a.b", engine="x", severity="info"))
        b.publish(EngineEvent(kind="c.d", engine="y", severity="info"))
        assert seen == ["a.b", "c.d"]

    def test_handler_exception_does_not_break_bus(self):
        b = EventBus()
        a, c = [], []
        b.subscribe(EventKind.DATA_FAILED, lambda _: (_ for _ in ()).throw(RuntimeError("boom")))
        b.subscribe(EventKind.DATA_FAILED, lambda ev: c.append(ev))
        # Both subs registered; first one raises, second one must still fire.
        b.publish(EngineEvent(
            kind=EventKind.DATA_FAILED, engine="data", severity="error",
        ))
        assert len(c) == 1

    def test_unsubscribe(self):
        b = EventBus()
        seen = []
        h = lambda ev: seen.append(ev)
        b.subscribe(EventKind.DATA_FAILED, h)
        b.subscribe_all(h)
        removed = b.unsubscribe(h)
        assert removed == 2
        b.publish(EngineEvent(
            kind=EventKind.DATA_FAILED, engine="data", severity="error",
        ))
        assert seen == []


# ── Singleton helpers ─────────────────────────────────────────────────────────

class TestSingleton:
    def test_bus_returns_same_instance(self):
        a = bus()
        b = bus()
        assert a is b

    def test_set_bus_replaces_singleton(self):
        replacement = EventBus()
        set_bus(replacement)
        try:
            assert bus() is replacement
        finally:
            # Reset to a fresh bus so other tests aren't polluted
            set_bus(EventBus())


# ── Integration: MigrationPanel → bus → DiagnosticsPanel ──────────────────────

class TestMigrationFailureWiring:
    """Verify the launch wire: MigrationPanel publishes data.failed; a
    subscriber receives the event with the expected payload."""

    def test_data_failed_event_fired_on_failed_row(self, monkeypatch):
        # Use a fresh bus so we don't see noise from other tests
        local = EventBus()
        set_bus(local)
        try:
            seen = []
            local.subscribe(EventKind.DATA_FAILED, lambda ev: seen.append(ev))

            import os
            os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
            pytest.importorskip("PyQt6")
            from PyQt6.QtWidgets import QApplication
            app = QApplication.instance() or QApplication([])
            from ui.migration_panel import MigrationPanel

            panel = MigrationPanel()
            panel.show_panel(["orders"])
            panel.update_table("orders", rows_done=10, rows_total=100,
                               speed_rps=5.0, elapsed_sec=1.0, status="RUNNING")
            panel.update_table("orders", rows_done=10, rows_total=100,
                               speed_rps=0.0, elapsed_sec=2.0, status="FAILED",
                               error="ORA-12899: value too large for column")
            assert len(seen) == 1
            ev = seen[0]
            assert ev.engine == "data"
            assert ev.severity == "error"
            assert ev.table == "orders"
            assert "ORA-12899" in ev.error
        finally:
            set_bus(EventBus())
