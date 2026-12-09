"""
Enterprise token-allowance accounting for the Migration Copilot (design §12).

The Enterprise tier ships with a **bundled monthly token allowance** (vs. the
Pro tier, which is bring-your-own-key and bills the customer's own provider, so
it is never metered here). This module is the local accounting primitive for
that allowance:

  * a JSON ledger at ``~/.dbmigratepro/copilot_allowance.json`` holding the
    current calendar-month period and tokens consumed in it,
  * monthly auto-rollover (a new month resets the counter),
  * record / remaining / exceeded helpers the engine and UI call.

Scope note — this is **per-install** accounting. True cross-seat *pooling*
(one org allowance shared across many installs) needs a backend the desktop
tool doesn't have yet, and the allowance size itself is still a working guess
pending alpha usage (spec §15, open question 1). This primitive is the honest,
shippable foundation: the gate works today and the pooling backend can replace
the persistence layer without changing callers.

Metering is keyed off the license: ``copilot_token_allowance()`` returns ``0``
for unmetered plans (Hobby/Pro), so every helper here is a no-op outside
Enterprise. Like the conversation cap, the gate is checked *between* turns so a
turn never half-commits.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Tuple


def _ledger_path() -> Path:
    return Path.home() / ".dbmigratepro" / "copilot_allowance.json"


def _current_period() -> str:
    """The accounting period for 'now' — calendar month as ``YYYY-MM`` (UTC)."""
    return datetime.now(timezone.utc).strftime("%Y-%m")


def _resolve_license(license: Any = None):
    if license is not None:
        return license
    from core.license import License
    return License.current()


def monthly_allowance(license: Any = None) -> int:
    """Tokens included per month for the current plan. ``0`` = unmetered."""
    lic = _resolve_license(license)
    getter = getattr(lic, "copilot_token_allowance", None)
    return int(getter()) if callable(getter) else 0


@dataclass
class AllowanceState:
    period: str
    used_tokens: int

    def to_dict(self) -> dict:
        return {"period": self.period, "used_tokens": self.used_tokens}


def _load(path: Optional[Path] = None) -> Optional[AllowanceState]:
    p = path or _ledger_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return AllowanceState(period=str(d["period"]), used_tokens=int(d["used_tokens"]))
    except Exception:
        # Missing / unreadable / malformed ledger → treat as a fresh period.
        return None


def _save(state: AllowanceState, path: Optional[Path] = None) -> None:
    p = path or _ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state.to_dict()), encoding="utf-8")


def _state_for_period(period: str, path: Optional[Path]) -> AllowanceState:
    """Load the ledger, rolling over to a zeroed counter if the month changed."""
    existing = _load(path)
    if existing is None or existing.period != period:
        return AllowanceState(period=period, used_tokens=0)
    return existing


def used_tokens(license: Any = None, *, period: Optional[str] = None,
                path: Optional[Path] = None) -> int:
    """Tokens consumed in the current period (0 on unmetered plans)."""
    if monthly_allowance(license) <= 0:
        return 0
    return _state_for_period(period or _current_period(), path).used_tokens


def remaining_tokens(license: Any = None, *, period: Optional[str] = None,
                     path: Optional[Path] = None) -> int:
    """Tokens left this period. Unmetered plans report effectively unlimited."""
    allowance = monthly_allowance(license)
    if allowance <= 0:
        return 0x7FFFFFFF  # sentinel "unlimited" for unmetered plans
    return max(0, allowance - used_tokens(license, period=period, path=path))


def allowance_exceeded(license: Any = None, *, period: Optional[str] = None,
                       path: Optional[Path] = None) -> bool:
    """True only when a metered plan has spent its whole monthly allowance."""
    allowance = monthly_allowance(license)
    if allowance <= 0:
        return False
    return used_tokens(license, period=period, path=path) >= allowance


def record_usage(tokens: int, license: Any = None, *, period: Optional[str] = None,
                 path: Optional[Path] = None) -> int:
    """Add *tokens* to this period's tally (rolling over months). Returns the new
    remaining balance. No-op (and effectively unlimited) on unmetered plans."""
    allowance = monthly_allowance(license)
    if allowance <= 0 or tokens <= 0:
        return remaining_tokens(license, period=period, path=path)
    per = period or _current_period()
    state = _state_for_period(per, path)
    state.used_tokens += int(tokens)
    _save(state, path)
    return max(0, allowance - state.used_tokens)


def allowance_status(license: Any = None, *, period: Optional[str] = None,
                     path: Optional[Path] = None) -> Tuple[int, int, int]:
    """``(used, allowance, remaining)`` for display. Allowance ``0`` = unmetered."""
    allowance = monthly_allowance(license)
    if allowance <= 0:
        return (0, 0, 0x7FFFFFFF)
    used = used_tokens(license, period=period, path=path)
    return (used, allowance, max(0, allowance - used))


def allowance_message(license: Any = None, *, period: Optional[str] = None,
                      path: Optional[Path] = None) -> str:
    """User-facing message when the monthly Enterprise allowance is spent."""
    _, allowance, _ = allowance_status(license, period=period, path=path)
    return (
        f"Your organization's monthly Copilot token allowance "
        f"({allowance:,} tokens) is used up for this period. It resets at the "
        f"start of next month. Contact your account team to raise the allowance."
    )
