"""
Tests for core.update_checker.

Covers:
  • SemVer-ish parsing and comparison edge cases
  • Cache hit / miss behaviour against the 6-hour interval
  • DBMP_NO_UPDATE_CHECK=1 short-circuit
  • Network failure → silent error (no exception)
  • Critical update detection via min_supported
  • skipped_version round-trip
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from core import update_checker
from core.update_checker import (
    UpdateChecker,
    UpdateInfo,
    _is_newer,
    _parse_version,
    get_skipped_version,
    set_skipped_version,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    """Redirect the persistent state file to a temp path for each test."""
    state_path = tmp_path / "update_state.json"
    monkeypatch.setattr(update_checker, "_STATE_PATH", state_path)
    yield state_path


def _payload(latest="1.1.0", min_supported="1.0.0", channel="stable"):
    return {
        "latest": latest,
        "min_supported": min_supported,
        "channel": channel,
        "download_url": "https://example.com/download",
        "release_notes_url": "https://example.com/notes",
        "notes": "Some new stuff.",
        "schema_version": 1,
    }


def _mock_fetch(payload: dict | None, raise_exc: Exception | None = None):
    """Patch urllib.request.urlopen to return the given JSON payload."""
    if raise_exc is not None:
        return patch("core.update_checker.urllib.request.urlopen",
                     side_effect=raise_exc)

    body = json.dumps(payload).encode("utf-8")
    fake_resp = MagicMock()
    fake_resp.read.return_value = body
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    return patch("core.update_checker.urllib.request.urlopen",
                 return_value=fake_resp)


# ── Parsing ───────────────────────────────────────────────────────────────────

def test_parse_version_basic():
    assert _parse_version("1.0.0") == (1, 0, 0)
    assert _parse_version("0.0.1") == (0, 0, 1)
    assert _parse_version("12.5.99") == (12, 5, 99)


def test_parse_version_pre_release_strip():
    assert _parse_version("1.0.0-rc1") == (1, 0, 0)
    assert _parse_version("2.0.0-beta+meta") == (2, 0, 0)


def test_parse_version_short_pads_to_three():
    assert _parse_version("1") == (1, 0, 0)
    assert _parse_version("1.5") == (1, 5, 0)


def test_parse_version_non_numeric_segment_becomes_zero():
    assert _parse_version("1.x.0") == (1, 0, 0)


def test_is_newer():
    assert _is_newer("1.0.1", "1.0.0") is True
    assert _is_newer("1.1.0", "1.0.99") is True
    assert _is_newer("1.0.0", "1.0.0") is False
    assert _is_newer("0.9.0", "1.0.0") is False
    # Pre-release suffix is ignored — same core version → not newer
    assert _is_newer("1.0.0-rc1", "1.0.0") is False


# ── DBMP_NO_UPDATE_CHECK ─────────────────────────────────────────────────────

def test_env_var_disables_check(tmp_state, monkeypatch):
    monkeypatch.setenv("DBMP_NO_UPDATE_CHECK", "1")
    info = UpdateChecker().check()
    assert info.update_available is False
    assert "DBMP_NO_UPDATE_CHECK" in info.error
    # Should not even have attempted a fetch — no state file written
    assert not tmp_state.exists()


# ── Successful fetch ─────────────────────────────────────────────────────────

def test_check_returns_update_available_when_remote_is_newer(
    tmp_state, monkeypatch
):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_checker, "_current_version", lambda: "1.0.0")
    with _mock_fetch(_payload(latest="1.1.0")):
        info = UpdateChecker().check(force=True)
    assert info.update_available is True
    assert info.latest == "1.1.0"
    assert info.current == "1.0.0"
    assert info.download_url == "https://example.com/download"
    assert info.error == ""


def test_check_returns_no_update_when_versions_match(
    tmp_state, monkeypatch
):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_checker, "_current_version", lambda: "1.0.0")
    with _mock_fetch(_payload(latest="1.0.0")):
        info = UpdateChecker().check(force=True)
    assert info.update_available is False
    assert info.error == ""


def test_check_critical_when_current_below_min_supported(
    tmp_state, monkeypatch
):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_checker, "_current_version", lambda: "0.9.0")
    with _mock_fetch(_payload(latest="1.0.1", min_supported="1.0.0")):
        info = UpdateChecker().check(force=True)
    assert info.update_available is True
    assert info.is_critical is True


# ── Failure modes ────────────────────────────────────────────────────────────

def test_check_silent_on_network_error(tmp_state, monkeypatch):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    with _mock_fetch(None, raise_exc=OSError("network down")):
        info = UpdateChecker().check(force=True)
    assert info.update_available is False
    assert "network down" in info.error


def test_check_silent_on_malformed_json(tmp_state, monkeypatch):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    fake_resp = MagicMock()
    fake_resp.read.return_value = b"not json {"
    fake_resp.__enter__.return_value = fake_resp
    fake_resp.__exit__.return_value = False
    with patch("core.update_checker.urllib.request.urlopen",
               return_value=fake_resp):
        info = UpdateChecker().check(force=True)
    assert info.update_available is False
    assert info.error != ""


# ── Cache behaviour ──────────────────────────────────────────────────────────

def test_check_uses_cache_within_interval(tmp_state, monkeypatch):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_checker, "_current_version", lambda: "1.0.0")
    # First call — populates cache
    with _mock_fetch(_payload(latest="1.1.0")) as urlopen_mock:
        info1 = UpdateChecker().check(force=False)
    assert info1.update_available is True
    assert urlopen_mock.call_count == 1

    # Second call — should hit cache, no network
    with patch("core.update_checker.urllib.request.urlopen") as urlopen_mock:
        info2 = UpdateChecker().check(force=False)
    assert urlopen_mock.call_count == 0
    assert info2.latest == "1.1.0"


def test_check_force_bypasses_cache(tmp_state, monkeypatch):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_checker, "_current_version", lambda: "1.0.0")
    with _mock_fetch(_payload(latest="1.1.0")):
        UpdateChecker().check(force=False)

    with _mock_fetch(_payload(latest="1.2.0")) as urlopen_mock:
        info = UpdateChecker().check(force=True)
    assert urlopen_mock.call_count == 1
    assert info.latest == "1.2.0"


def test_check_refetches_after_interval_expires(tmp_state, monkeypatch):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_checker, "_current_version", lambda: "1.0.0")
    with _mock_fetch(_payload(latest="1.1.0")):
        UpdateChecker(check_interval_sec=1).check(force=False)
    time.sleep(1.1)
    with _mock_fetch(_payload(latest="1.2.0")) as urlopen_mock:
        info = UpdateChecker(check_interval_sec=1).check(force=False)
    assert urlopen_mock.call_count == 1
    assert info.latest == "1.2.0"


# ── skipped_version round-trip ───────────────────────────────────────────────

def test_skipped_version_round_trip(tmp_state):
    assert get_skipped_version() == ""
    set_skipped_version("1.1.0")
    assert get_skipped_version() == "1.1.0"
    set_skipped_version("1.2.0")
    assert get_skipped_version() == "1.2.0"


# ── Async wrapper ────────────────────────────────────────────────────────────

def test_check_async_invokes_callback(tmp_state, monkeypatch):
    monkeypatch.delenv("DBMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setattr(update_checker, "_current_version", lambda: "1.0.0")
    received: list[UpdateInfo] = []

    def cb(info):
        received.append(info)

    with _mock_fetch(_payload(latest="1.1.0")):
        thread = UpdateChecker().check_async(cb, force=True)
        thread.join(timeout=5.0)

    assert thread.is_alive() is False
    assert len(received) == 1
    assert received[0].update_available is True
    assert received[0].latest == "1.1.0"
