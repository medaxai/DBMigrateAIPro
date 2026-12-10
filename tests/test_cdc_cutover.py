"""
The cutover drain gate.

This is the check that decides whether a migration loses its last
transactions. Watching dashboard lag is a guess — the changes in flight while
you read it are precisely the ones at risk. The applier advances
_cdc_checkpoint in the same transaction that writes the data, so comparing it
against a boundary captured after writes stopped is a real answer.
"""

from __future__ import annotations

import pytest

from cdc.cutover import DrainResult, capture_boundary_scn, drain_to, render


class _FakePg:
    """Yields a scripted series of checkpoint readings."""

    def __init__(self, readings):
        self._readings = list(readings)
        self.polls = 0

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.polls += 1
        idx = min(self.polls - 1, len(self._readings) - 1)
        self._value = self._readings[idx]

    def fetchone(self):
        return None if self._value is None else (self._value,)

    def commit(self):
        pass


class _FakeOracle:
    def __init__(self, scn):
        self._scn = scn

    def cursor(self):
        return self

    def execute(self, sql):
        pass

    def fetchone(self):
        return (self._scn,) if self._scn is not None else None


def _drain(readings, **kw):
    clock = {"t": 0.0}

    def _tick():
        return clock["t"]

    def _sleep(seconds):
        clock["t"] += seconds

    kw.setdefault("poll_seconds", 1.0)
    return drain_to(_FakePg(readings), "cli_cdc", 1000,
                    _clock=_tick, _sleep=_sleep, **kw)


class TestBoundaryCapture:
    def test_reads_current_scn(self):
        assert capture_boundary_scn(_FakeOracle(4242)) == 4242

    def test_missing_scn_is_an_error_not_a_zero(self):
        """Returning 0 would make any drain trivially 'complete'."""
        with pytest.raises(RuntimeError):
            capture_boundary_scn(_FakeOracle(None))


class TestDrain:
    def test_completes_when_checkpoint_reaches_boundary(self):
        r = _drain([900, 980, 1000])
        assert r.drained is True
        assert r.applied_scn == 1000
        assert r.remaining == 0

    def test_completes_when_checkpoint_passes_boundary(self):
        r = _drain([1200])
        assert r.drained is True

    def test_times_out_rather_than_waiting_forever(self):
        r = _drain([500], timeout_seconds=5.0)
        assert r.drained is False
        assert r.remaining == 500

    def test_timeout_says_not_to_switch(self):
        r = _drain([500], timeout_seconds=5.0)
        assert "Do NOT switch" in r.message

    def test_missing_checkpoint_is_not_treated_as_drained(self):
        """No checkpoint row means CDC never applied anything here."""
        r = _drain([None], timeout_seconds=5.0)
        assert r.drained is False
        assert r.applied_scn is None
        assert "is CDC running?" in r.message

    def test_progress_callback_sees_each_poll(self):
        seen = []
        _drain([900, 1000], on_progress=lambda a, b: seen.append((a, b)))
        assert seen[0] == (900, 1000)
        assert seen[-1] == (1000, 1000)


class TestRendering:
    def test_drained_report(self):
        out = render(DrainResult(True, 1000, 1000, 3.2, "ok"))
        assert "DRAINED" in out and "NOT DRAINED" not in out

    def test_not_drained_report_shows_the_shortfall(self):
        out = render(DrainResult(False, 1000, 600, 900.0, "timed out"))
        assert "NOT DRAINED" in out
        assert "400" in out


def test_cutover_command_finds_the_stream_checkpoint_from_its_tables():
    """`cdc-cutover` defaulted to the link name "cli_cdc", but `cdc` keys its
    checkpoint by source and table set (checkpoint_name), so the drain never
    found a checkpoint. --tables gives the same key `cdc` writes."""
    from cdc.chain import checkpoint_name
    from main import _cdc_link_name
    cdc_cfg = dict(host="ora1", port=1521, user="u", password="p", service="ORCL", database=None)
    expected = checkpoint_name("oracle_to_pg", cdc_cfg, ["HR.EMP", "HR.DBM_HEARTBEAT"])
    assert _cdc_link_name("ora1", 1521, "ORCL",
                          "hr.emp=hr.emp, HR.DBM_HEARTBEAT=hr.dbm_heartbeat") == expected
    assert _cdc_link_name("ora1", None, "ORCL", "HR.EMP,HR.DBM_HEARTBEAT") == expected


def test_cutover_command_needs_tables_or_link_name():
    from click.testing import CliRunner
    from main import cli
    r = CliRunner().invoke(cli, ["cdc-cutover", "--source-host", "h", "--source-db", "d",
                                 "--source-user", "u", "--source-pass", "p", "--target-host", "h",
                                 "--target-db", "d", "--target-user", "u", "--target-pass", "p"])
    assert r.exit_code == 2 and "give --tables" in r.output
