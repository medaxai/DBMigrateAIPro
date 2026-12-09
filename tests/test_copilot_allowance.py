"""
Tests for ai/copilot/allowance.py — Enterprise monthly token allowance (§12).

Metered only on the Enterprise tier; a no-op on Hobby/Pro. Verifies recording,
the exhaustion gate, monthly rollover, and the license plumbing.
"""

from __future__ import annotations

from ai.copilot.allowance import (
    allowance_exceeded,
    allowance_message,
    allowance_status,
    monthly_allowance,
    record_usage,
    remaining_tokens,
    used_tokens,
)


class _FakeLicense:
    def __init__(self, allowance: int):
        self._a = allowance

    def copilot_token_allowance(self) -> int:
        return self._a


METERED = _FakeLicense(1_000)
UNMETERED = _FakeLicense(0)
P = "2026-06"  # fixed accounting period for determinism


class TestUnmetered:
    def test_record_is_noop(self, tmp_path):
        path = tmp_path / "a.json"
        rem = record_usage(500, UNMETERED, period=P, path=path)
        assert rem == 0x7FFFFFFF          # effectively unlimited
        assert not path.exists()          # nothing persisted
        assert allowance_exceeded(UNMETERED, period=P, path=path) is False
        assert used_tokens(UNMETERED, period=P, path=path) == 0

    def test_status_reports_unmetered(self):
        assert allowance_status(UNMETERED, period=P) == (0, 0, 0x7FFFFFFF)


class TestMetered:
    def test_records_and_decrements(self, tmp_path):
        path = tmp_path / "a.json"
        assert remaining_tokens(METERED, period=P, path=path) == 1_000
        rem = record_usage(300, METERED, period=P, path=path)
        assert rem == 700
        assert used_tokens(METERED, period=P, path=path) == 300
        record_usage(200, METERED, period=P, path=path)
        assert remaining_tokens(METERED, period=P, path=path) == 500

    def test_gate_trips_at_exhaustion(self, tmp_path):
        path = tmp_path / "a.json"
        record_usage(999, METERED, period=P, path=path)
        assert allowance_exceeded(METERED, period=P, path=path) is False
        record_usage(1, METERED, period=P, path=path)
        assert allowance_exceeded(METERED, period=P, path=path) is True
        # Overspend is clamped, not negative.
        assert remaining_tokens(METERED, period=P, path=path) == 0

    def test_monthly_rollover_resets(self, tmp_path):
        path = tmp_path / "a.json"
        record_usage(800, METERED, period="2026-06", path=path)
        assert used_tokens(METERED, period="2026-06", path=path) == 800
        # New month → counter resets.
        assert used_tokens(METERED, period="2026-07", path=path) == 0
        assert allowance_exceeded(METERED, period="2026-07", path=path) is False
        record_usage(50, METERED, period="2026-07", path=path)
        assert used_tokens(METERED, period="2026-07", path=path) == 50

    def test_negative_or_zero_tokens_ignored(self, tmp_path):
        path = tmp_path / "a.json"
        record_usage(100, METERED, period=P, path=path)
        record_usage(0, METERED, period=P, path=path)
        record_usage(-50, METERED, period=P, path=path)
        assert used_tokens(METERED, period=P, path=path) == 100

    def test_malformed_ledger_treated_as_fresh(self, tmp_path):
        path = tmp_path / "a.json"
        path.write_text("{ not json", encoding="utf-8")
        assert used_tokens(METERED, period=P, path=path) == 0
        assert record_usage(10, METERED, period=P, path=path) == 990

    def test_status_tuple(self, tmp_path):
        path = tmp_path / "a.json"
        record_usage(250, METERED, period=P, path=path)
        assert allowance_status(METERED, period=P, path=path) == (250, 1_000, 750)

    def test_message_names_allowance(self):
        msg = allowance_message(METERED, period=P)
        assert "1,000" in msg and "resets" in msg.lower()


class TestLicensePlumbing:
    def test_all_plans_unmetered(self):
        # Licensing removed — every plan is unmetered (allowance 0). The
        # metering machinery in allowance.py is still exercised above via
        # _FakeLicense, but no real install carries a token cap any more.
        from core.license import License, Plan
        for plan in (Plan.HOBBY, Plan.PRO, Plan.ENTERPRISE):
            lic = License(plan=plan)
            assert lic.copilot_token_allowance() == 0
            assert monthly_allowance(lic) == 0
