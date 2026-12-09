"""
Single accessor for the application version.

``APP_VERSION`` in ``main.py`` is the source of truth — it is what
``--version`` prints, what ``scripts/release.py`` bumps, and what the update
checker compares against ``website/public/version.json``.

Anything that displays a version must read it from here rather than hardcode
it. The window title and the header badge each carried their own literal, and
they drifted: the title said "v1.0" while the badge said "v2.0", neither
matching the actual 1.0.0. A release bump moved none of them.

We parse the constant instead of importing ``main`` because importing it has
side effects — the Click decorators at module scope register CLI commands.
"""

from __future__ import annotations

import re
from pathlib import Path

_MAIN_PY = Path(__file__).resolve().parent.parent / "main.py"
_UNKNOWN = "0.0.0"

_PATTERN = re.compile(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']')


def app_version(main_py: Path | None = None) -> str:
    """Return ``APP_VERSION`` from main.py, or ``0.0.0`` if unreadable.

    Never raises: a missing or malformed main.py must not stop the GUI from
    opening or the update check from running.
    """
    try:
        text = (main_py or _MAIN_PY).read_text(encoding="utf-8")
    except OSError:
        return _UNKNOWN
    match = _PATTERN.search(text)
    return match.group(1) if match else _UNKNOWN


def display_version(main_py: Path | None = None) -> str:
    """Version prefixed with ``v``, for window titles and badges."""
    return f"v{app_version(main_py)}"
