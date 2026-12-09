"""
Redo retention guard.

Lag alone is a performance number. Lag against how long the source keeps its
archived redo is a survival number: past that line the stream cannot be
resumed at all and the only remedy is a fresh full load. Twenty minutes of
lag is fine against a four-hour window and nearly fatal against a
thirty-minute one, and the lag figure alone cannot tell you which you have.
"""

from __future__ import annotations

import pytest

from cdc.retention_guard import (
    Headroom,
    RetentionGuard,
    assess,
    read_retention_seconds,
)

HOUR = 3600.0


class TestAssessment:
    def test_low_lag_is_healthy(self):
        s = assess(60, 4 * HOUR)
        assert s.level is Headroom.HEALTHY
        assert s.actionable is False

    def test_half_the_window_is_watch(self):
        s = assess(2 * HOUR, 4 * HOUR)
        assert s.level is Headroom.WATCH
        assert s.actionable is False

    def test_three_quarters_is_critical(self):
        s = assess(3 * HOUR, 4 * HOUR)
        assert s.level is Headroom.CRITICAL
        assert s.actionable is True

    def test_past_the_window_is_lost(self):
        s = assess(5 * HOUR, 4 * HOUR)
        assert s.level is Headroom.LOST
        assert s.actionable is True
        assert "will not recover" in s.message

    def test_same_lag_differs_by_retention(self):
        """The point of the guard: 25 minutes of lag means opposite things
        against a four-hour window and a thirty-minute one."""
        assert assess(25 * 60, 4 * HOUR).level is Headroom.HEALTHY
        assert assess(25 * 60, 30 * 60).level is Headroom.CRITICAL

    def test_headroom_is_reported(self):
        s = assess(HOUR, 4 * HOUR)
        assert s.headroom_seconds == pytest.approx(3 * HOUR)
        assert s.consumed_fraction == pytest.approx(0.25)


class TestUnknownRetention:
    def test_unknown_retention_is_not_treated_as_safe(self):
        """V$ARCHIVED_LOG is often not granted; silence must not read as OK."""
        s = assess(60, None)
        assert s.level is Headroom.WATCH
        assert "could not be determined" in s.message

    def test_zero_retention_is_not_divided_by(self):
        s = assess(60, 0)
        assert s.level is Headroom.WATCH


class TestGuardTransitions:
    def test_reports_each_level_change(self):
        g = RetentionGuard(4 * HOUR)
        assert g.check(60).level is Headroom.HEALTHY
        assert g.check(2 * HOUR).level is Headroom.WATCH
        assert g.check(3.5 * HOUR).level is Headroom.CRITICAL

    def test_retention_can_be_refreshed_at_runtime(self):
        """Archives age out during a run, so the window is not a constant."""
        g = RetentionGuard(4 * HOUR)
        assert g.check(25 * 60).level is Headroom.HEALTHY
        g.update_retention(30 * 60)
        assert g.check(25 * 60).level is Headroom.CRITICAL


class TestReadRetention:
    def test_reads_seconds_from_the_oldest_archive(self):
        class _Conn:
            def cursor(self):
                return self

            def execute(self, sql):
                pass

            def fetchone(self):
                return (7200.0,)

        assert read_retention_seconds(_Conn()) == 7200.0

    def test_restricted_view_returns_none_rather_than_raising(self):
        class _Conn:
            def cursor(self):
                raise RuntimeError("ORA-00942: table or view does not exist")

        assert read_retention_seconds(_Conn()) is None


class TestSerialisation:
    def test_dict_form_carries_the_decision_inputs(self):
        d = assess(HOUR, 4 * HOUR).to_dict()
        assert d["level"] == "healthy"
        assert d["headroom_seconds"] == pytest.approx(3 * HOUR)
        assert d["consumed_fraction"] == pytest.approx(0.25)
