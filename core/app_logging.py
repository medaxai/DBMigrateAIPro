"""
The tool's own log file.

Until now loguru wrote only to the console, so a run started by double-click
(pythonw, no console) left no trace at all. Every run — desktop app or CLI —
now also writes to::

    ~/.dbmigratepro/logs/dbmigratepro_<YYYY-MM-DD>.log

next to the Copilot audit log (``~/.dbmigratepro/audit/``). Override the
folder with ``DBMIGRATE_LOG_DIR``. Files rotate at 10 MB and are kept for
30 days.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Optional

from loguru import logger

LOG_DIR_ENV = "DBMIGRATE_LOG_DIR"
_sink_id: Optional[int] = None
_log_path: Optional[Path] = None


def log_dir() -> Path:
    override = os.environ.get(LOG_DIR_ENV, "").strip()
    return Path(override) if override else Path.home() / ".dbmigratepro" / "logs"


def setup_file_logging(app_version: str = "") -> Optional[Path]:
    """Add the file sink once per process. Returns the log folder, or None if
    it could not be created — logging must never stop the tool starting."""
    global _sink_id, _log_path
    if _sink_id is not None:
        return _log_path
    folder = log_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _sink_id = logger.add(
            str(folder / "dbmigratepro_{time:YYYY-MM-DD}.log"),
            level="DEBUG",
            rotation="10 MB",
            retention="30 days",
            encoding="utf-8",
            enqueue=True,          # safe from the GUI's worker threads
            backtrace=False,
            diagnose=False,        # no local variables (passwords) in tracebacks
            format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | {name}:{line} | {message}",
        )
    except Exception as exc:       # read-only home, permissions, …
        logger.warning(f"file logging disabled: {exc}")
        return None
    _log_path = folder
    logger.info(f"DBMigrate Pro {app_version} started: "
                f"{' '.join(mask_argv(sys.argv[1:])) or '(desktop app)'}")
    return folder


_SECRET_FLAG = re.compile(r"^--?[\w-]*(pass|pwd|secret|token|api-?key)[\w-]*$", re.I)
_URL_PASSWORD = re.compile(r"(://[^:/@\s]+:)[^@\s]+@")


def mask_argv(argv: list) -> list:
    """Command line safe to log: the value after a password/secret/token flag
    (`--source-pass X` or `--source-pass=X`) and any password inside a
    connection URL become ***. The startup line wrote them in clear text."""
    out, hide_next = [], False
    for arg in argv:
        a = str(arg)
        if hide_next:
            out.append("***")
            hide_next = False
            continue
        flag, eq, _ = a.partition("=")
        if _SECRET_FLAG.match(flag):
            if eq:
                out.append(f"{flag}=***")
            else:
                out.append(a)
                hide_next = True
            continue
        out.append(_URL_PASSWORD.sub(r"\1***@", a))
    return out
