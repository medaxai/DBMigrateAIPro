"""
Update Checker — fetches version metadata from medaxai.com on startup
and reports whether a newer build is available.

Design constraints:
  • Non-blocking. App must not stall on app launch if the network is down.
  • Silent on failure. A bad fetch never shows an error dialog — it just
    means no banner appears.
  • Air-gapped friendly. `DBMP_NO_UPDATE_CHECK=1` disables the check
    entirely; honored by enterprise customers running on isolated networks.
  • Anonymous. We send only `User-Agent: DBMigratePro/<version> (plan=<plan>)`
    so we can later see Hobby vs Pro upgrade rates. No email, no machine ID,
    no telemetry payload.
  • Cached. The result is cached to `~/.dbmigratepro/update_state.json`
    for `_CHECK_INTERVAL_SEC` (6 hours) so we don't hammer the server.

Usage::

    from core.update_checker import UpdateChecker

    def on_result(info: UpdateInfo):
        if info.update_available:
            show_banner(info.latest, info.download_url, info.release_notes_url)

    UpdateChecker().check_async(on_result)
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable, Optional

from loguru import logger

# ── Config ────────────────────────────────────────────────────────────────────

_VERSION_URL        = os.environ.get(
    "DBMP_VERSION_URL",
    "https://medaxai.com/version.json",
)
_REQUEST_TIMEOUT_SEC = 3.0
_CHECK_INTERVAL_SEC  = 6 * 3600    # 6 hours
_STATE_PATH          = Path.home() / ".dbmigratepro" / "update_state.json"

# Imported lazily to avoid circular imports at module load
def _current_version() -> str:
    try:
        from .version import app_version

        return app_version()
    except Exception:
        return "0.0.0"


# ── Result ────────────────────────────────────────────────────────────────────

@dataclass
class UpdateInfo:
    """Result of a single update check."""
    current:           str   = ""
    latest:            str   = ""
    update_available:  bool  = False
    is_critical:       bool  = False    # current < min_supported in remote
    download_url:      str   = ""
    release_notes_url: str   = ""
    notes:             str   = ""
    channel:           str   = "stable"
    error:             str   = ""       # non-empty when the check failed


# ── Persistence ───────────────────────────────────────────────────────────────

def _load_state() -> dict:
    try:
        if _STATE_PATH.exists():
            return json.loads(_STATE_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug(f"update_checker: state read failed: {e}")
    return {}


def _save_state(state: dict) -> None:
    try:
        _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug(f"update_checker: state write failed: {e}")


# ── Version comparison ───────────────────────────────────────────────────────

def _parse_version(v: str) -> tuple[int, ...]:
    """
    Parse a SemVer-ish string into a comparable tuple.

    Tolerates pre-release suffixes (`1.0.0-rc1` → (1, 0, 0)) by stripping
    everything after the first `-`. Non-numeric segments become 0.
    """
    core = v.split("-", 1)[0].split("+", 1)[0]
    parts: list[int] = []
    for chunk in core.split("."):
        try:
            parts.append(int(chunk))
        except ValueError:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def _is_newer(latest: str, current: str) -> bool:
    """Return True iff `latest` is strictly newer than `current`."""
    return _parse_version(latest) > _parse_version(current)


# ── Plan helper (for User-Agent) ──────────────────────────────────────────────

def _plan_tag() -> str:
    """Best-effort plan label for the User-Agent string. Falls back gracefully."""
    try:
        from core.license import License
        return License.current().plan.value
    except Exception:
        return "unknown"


# ── Checker ───────────────────────────────────────────────────────────────────

class UpdateChecker:
    """
    Encapsulates one update check. Construct, call `check()` (synchronous)
    or `check_async(callback)` (background thread).

    Re-using the same instance across calls is safe but not required —
    each `check()` is independent and reads/writes the cache file fresh.
    """

    def __init__(
        self,
        version_url: str = _VERSION_URL,
        request_timeout_sec: float = _REQUEST_TIMEOUT_SEC,
        check_interval_sec: int = _CHECK_INTERVAL_SEC,
    ):
        self._url             = version_url
        self._timeout         = request_timeout_sec
        self._check_interval  = check_interval_sec

    # ── Synchronous ──────────────────────────────────────────────────────

    def check(self, force: bool = False) -> UpdateInfo:
        """
        Fetch version.json and return an UpdateInfo describing the result.

        `force=False` (default): respects the 6-hour cache. If the last
        successful check was within the interval, returns a cached
        UpdateInfo without hitting the network.

        `force=True`: bypasses the cache and re-fetches.
        """
        current = _current_version()
        info = UpdateInfo(current=current)

        if os.environ.get("DBMP_NO_UPDATE_CHECK") == "1":
            info.error = "disabled by DBMP_NO_UPDATE_CHECK=1"
            return info

        state = _load_state()

        # Cache hit?
        if not force:
            last = state.get("last_check_at", 0)
            cached = state.get("last_result")
            if cached and (time.time() - last) < self._check_interval:
                try:
                    return UpdateInfo(**cached)
                except Exception:
                    pass  # cache shape changed; fall through to fresh fetch

        # Fresh fetch
        try:
            req = urllib.request.Request(
                self._url,
                headers={
                    "User-Agent":
                        f"DBMigratePro/{current} (plan={_plan_tag()})",
                    "Accept": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                body = resp.read().decode("utf-8")
            payload = json.loads(body)
        except Exception as e:
            info.error = str(e)
            logger.debug(f"update_checker: fetch failed: {e}")
            return info

        latest        = str(payload.get("latest", "") or "")
        min_supported = str(payload.get("min_supported", "") or "")

        info.latest             = latest
        info.download_url       = str(payload.get("download_url", "") or "")
        info.release_notes_url  = str(payload.get("release_notes_url", "") or "")
        info.notes              = str(payload.get("notes", "") or "")
        info.channel            = str(payload.get("channel", "stable") or "stable")

        if latest:
            info.update_available = _is_newer(latest, current)
        if min_supported:
            info.is_critical = _is_newer(min_supported, current)

        # Cache
        state["last_check_at"] = time.time()
        state["last_result"]   = asdict(info)
        # Don't store skipped_version unless user dismisses; banner widget
        # owns that key independently.
        _save_state(state)

        return info

    # ── Asynchronous ─────────────────────────────────────────────────────

    def check_async(
        self,
        callback: Callable[[UpdateInfo], None],
        force: bool = False,
    ) -> threading.Thread:
        """
        Run `check()` on a background daemon thread. The callback fires
        once with the resulting UpdateInfo.

        Returns the thread object so the caller can join() in tests.
        """
        def _run():
            try:
                info = self.check(force=force)
                callback(info)
            except Exception as e:
                logger.debug(f"update_checker: async error: {e}")
                try:
                    callback(UpdateInfo(current=_current_version(), error=str(e)))
                except Exception:
                    pass

        t = threading.Thread(
            target=_run,
            name="DBMP-UpdateChecker",
            daemon=True,
        )
        t.start()
        return t


# ── Banner-dismiss helpers (used by the UI to remember dismissals) ───────────

def get_skipped_version() -> str:
    """Return the version the user has dismissed via the banner ✕, or ''."""
    return str(_load_state().get("skipped_version", "") or "")


def set_skipped_version(version: str) -> None:
    """Remember that the user dismissed the banner for this version."""
    state = _load_state()
    state["skipped_version"] = version
    _save_state(state)
