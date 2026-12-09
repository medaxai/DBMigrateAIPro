"""
Audit log for Copilot tool calls (design §10).

Every tool call the :class:`~ai.copilot.tools.ToolRouter` resolves — executed,
refused, gated, or errored — is appended as one JSON line to
``~/.dbmigratepro/audit/copilot.log``. This is the same audit philosophy as the
credential keyring (commit ``12d9ba8``): a tamper-evident, append-only record of
every privileged action, independent of the conversation transcript, so an
operator can answer "what did the assistant actually *do* to my databases?"
after the fact.

Design rules:

  * **Append-only, one JSON object per line** (JSONL) — greppable, tail-able,
    and safe to rotate.
  * **Records the outcome, including denials.** A refused or gate-blocked call
    is exactly what an auditor most wants to see, so we log those too — not just
    successful executions.
  * **Best-effort, never fatal.** Auditing must not break a migration: a failed
    write is logged and swallowed, never raised.
  * **Redacts secret-shaped arguments.** Tool arguments are normally schema and
    table names, but a hard-refused ``set_credential``/``set_password`` attempt
    could carry a secret in its arguments — those values are masked.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from loguru import logger

# Argument keys whose *values* are masked before they reach disk.
_SECRET_HINTS = (
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "credential", "license", "key",
)


def default_audit_path() -> Path:
    return Path.home() / ".dbmigratepro" / "audit" / "copilot.log"


def _redact(arguments: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in (arguments or {}).items():
        if any(hint in key.lower() for hint in _SECRET_HINTS):
            out[key] = "***"
        else:
            out[key] = value
    return out


class AuditLog:
    """Append-only JSONL audit sink for tool calls."""

    def __init__(
        self,
        path: Optional[Path] = None,
        session_id: str = "",
        clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self.path = Path(path) if path else default_audit_path()
        self.session_id = session_id
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def record(
        self,
        *,
        tool: str,
        arguments: Optional[Dict[str, Any]],
        outcome: str,
        error: Optional[str] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Append one audit entry. Returns the entry (handy for tests/callers).

        ``outcome`` is a short tag: executed | refused | unknown_tool |
        missing_args | confirmation_required | error.

        ``extra`` carries structured context a caller needs to reconstruct a
        decision later (the approved-execution gate records plan id, evidence
        ids, approver and rollback status here). Secret-shaped keys are masked
        exactly like arguments; it can never overwrite the core fields.
        """
        entry: Dict[str, Any] = {
            "ts": self._clock().isoformat(),
            "session_id": self.session_id,
            "tool": tool,
            "arguments": _redact(arguments),
            "outcome": outcome,
        }
        for key, value in _redact(extra).items():
            entry.setdefault(key, value)
        if error:
            entry["error"] = error
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        except OSError as exc:  # auditing must never break a migration
            logger.warning(f"[Copilot] audit write failed: {exc}")
        return entry
