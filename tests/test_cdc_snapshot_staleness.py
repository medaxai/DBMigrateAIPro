"""
A dead CDC run went on reporting itself as RUNNING.

The snapshot at ~/.dbmigrate_pro/cdc_status.json holds whatever status the
run last wrote. A process that is killed, crashes, or is closed with the
window never gets to write "STOPPED", so its final snapshot says RUNNING —
and says it forever. The /cdc/status endpoint handled a missing file and
returned an existing one verbatim, so it served a live-looking stream five
hours after the process had ended, while a table sat there not replicating
and nothing in the UI disagreed.

Reported as "I can't see the replication for test table still". The table
was not being captured by anything; the status said RUNNING.

The writer rewrites the file every 2 seconds, so its age is a reliable
signal about the writer rather than about the stream.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cdc.metrics import SNAPSHOT_STALE_AFTER, annotate_staleness

NOW = datetime(2026, 10, 12, 18, 0, 0, tzinfo=timezone.utc)


def _snap(age_seconds: float, status: str = "RUNNING") -> dict:
    written = NOW - timedelta(seconds=age_seconds)
    return {"status": status, "generated_at": written.isoformat(),
            "applied_total": 160}


class TestAStoppedWriterIsReportedStale:
    def test_a_five_hour_old_running_snapshot_is_stale(self):
        out = annotate_staleness(_snap(5 * 3600), now=NOW)
        assert out["status"] == "STALE"

    def test_it_keeps_what_the_status_used_to_say(self):
        out = annotate_staleness(_snap(5 * 3600), now=NOW)
        assert out["stale_status"] == "RUNNING"

    def test_it_says_nothing_is_replicating(self):
        """The whole point: the reader must not keep believing it is live."""
        out = annotate_staleness(_snap(5 * 3600), now=NOW)
        assert "no longer running" in out["stale_reason"]
        assert "Nothing is being replicated" in out["stale_reason"]

    def test_starting_and_paused_go_stale_too(self):
        for s in ("STARTING", "PAUSED"):
            assert annotate_staleness(_snap(3600, s), now=NOW)["status"] == "STALE"


class TestALiveWriterIsLeftAlone:
    def test_a_fresh_snapshot_stays_running(self):
        out = annotate_staleness(_snap(1.0), now=NOW)
        assert out["status"] == "RUNNING"
        assert "stale_reason" not in out

    def test_just_inside_the_threshold_is_still_live(self):
        out = annotate_staleness(_snap(SNAPSHOT_STALE_AFTER - 1), now=NOW)
        assert out["status"] == "RUNNING"

    def test_just_past_the_threshold_is_not(self):
        out = annotate_staleness(_snap(SNAPSHOT_STALE_AFTER + 1), now=NOW)
        assert out["status"] == "STALE"

    def test_the_age_is_reported_either_way(self):
        assert annotate_staleness(_snap(10), now=NOW)["snapshot_age_seconds"] == 10.0
        assert annotate_staleness(_snap(900), now=NOW)["snapshot_age_seconds"] == 900.0


class TestATerminalStatusIsNotRewritten:
    """"STOPPED five hours ago" is still true, and overwriting it with STALE
    would lose the fact that the run ended deliberately."""

    @pytest.mark.parametrize("status", ["STOPPED", "ERROR", "NOT_RUNNING"])
    def test_terminal_statuses_survive(self, status):
        out = annotate_staleness(_snap(5 * 3600, status), now=NOW)
        assert out["status"] == status
        assert "stale_reason" not in out


class TestItDoesNotBreakOnOddInput:
    def test_a_missing_timestamp_is_not_assumed_fresh_or_stale(self):
        out = annotate_staleness({"status": "RUNNING"}, now=NOW)
        assert out["status"] == "RUNNING"
        assert out["snapshot_age_seconds"] is None

    def test_an_unparseable_timestamp_is_handled(self):
        out = annotate_staleness(
            {"status": "RUNNING", "generated_at": "not a date"}, now=NOW)
        assert out["snapshot_age_seconds"] is None
        assert out["status"] == "RUNNING"

    def test_a_naive_timestamp_is_read_as_utc(self):
        naive = (NOW - timedelta(seconds=5)).replace(tzinfo=None).isoformat()
        out = annotate_staleness(
            {"status": "RUNNING", "generated_at": naive}, now=NOW)
        assert out["snapshot_age_seconds"] == 5.0

    def test_an_empty_snapshot_is_tolerated(self):
        assert annotate_staleness({}, now=NOW)["snapshot_age_seconds"] is None

    def test_the_input_is_not_mutated(self):
        src = _snap(5 * 3600)
        annotate_staleness(src, now=NOW)
        assert src["status"] == "RUNNING"
