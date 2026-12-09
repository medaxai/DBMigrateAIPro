"""
DBMigratePro license compatibility layer
========================================

DBMigrateAIPro is free: no license key, no paid tiers, every feature enabled.
This module is kept so the existing call sites (engine, UI, Copilot) keep
working: every plan value, and no license file at all, resolves to unlimited
limits, and every ``can_*()`` gate returns True.

Usage::

    from core.license import License

    lic = License.current()
    lic.can_use_cdc()      # True
    lic.max_workers()      # 64
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from loguru import logger

# ── Secret ────────────────────────────────────────────────────────────────────
# In production this should come from an env var / compiled constant.
# Change this secret before shipping — any key generated with the old secret
# will be invalidated.
_SECRET = os.environ.get(
    "DBMP_LICENSE_SECRET",
    "dbmigratepro-v2-license-secret-do-not-share-2026",
).encode()

# ── Config dir ────────────────────────────────────────────────────────────────
_CONFIG_DIR = Path.home() / ".dbmigratepro"
_LICENSE_FILE = _CONFIG_DIR / "license.json"


# ── Plan enum ─────────────────────────────────────────────────────────────────

class Plan(str, Enum):
    HOBBY      = "hobby"
    PRO        = "pro"
    ENTERPRISE = "enterprise"

    @classmethod
    def from_str(cls, s: str) -> "Plan":
        try:
            return cls(s.lower())
        except ValueError:
            return cls.HOBBY


# ── Feature limits by plan ────────────────────────────────────────────────────

# Licensing was removed — the tool is free, with every feature unlocked and no
# license key required. A single unlimited entitlement set is shared by all
# plan values so that any historical license file (or none at all) still
# resolves to a fully-featured install. The Plan enum and the per-feature
# gate methods are retained as a permissive no-op compatibility layer so the
# ~12 call sites across the engine/UI/copilot keep working untouched.
_UNLIMITED: dict = {
    "max_tables":          999_999,
    "max_workers":         64,
    "max_projects":        999_999,
    "cdc":                 True,
    "full_plsql":          True,
    "checksum_validation": True,
    "merkle_validation":   True,
    "email_notify":        True,
    "scheduler":           True,
    "ai_advisor":          True,
    "ddl_export_bundle":   True,
    "migration_history_days": 36500,   # ~100 years
    "connectors": "*",
    "copilot_llm":         True,    # BYO-key cloud models available to everyone
    "copilot_conv_kb":     0,       # 0 = unlimited conversation
    "copilot_token_allowance": 0,   # 0 = unmetered
}

_LIMITS: dict[Plan, dict] = {
    Plan.HOBBY:      _UNLIMITED,
    Plan.PRO:        _UNLIMITED,
    Plan.ENTERPRISE: _UNLIMITED,
}


# ── License dataclass ─────────────────────────────────────────────────────────

@dataclass
class License:
    plan:       Plan    = Plan.HOBBY
    email:      str     = ""
    expires:    float   = 0.0    # Unix timestamp; 0 = never expires (free tier)
    key:        str     = ""
    valid:      bool    = True   # False if key tampered / expired
    _singleton: "Optional[License]" = field(default=None, init=False, repr=False, compare=False)

    # ── Singleton ─────────────────────────────────────────────────────────────

    _instance: "Optional[License]" = None   # class-level cache

    @classmethod
    def current(cls) -> "License":
        """Return the cached license, loading from disk on first call."""
        if cls._instance is None:
            cls._instance = cls.load()
        return cls._instance

    @classmethod
    def reload(cls) -> "License":
        """Force reload from disk (call after user enters a new key)."""
        cls._instance = cls.load()
        return cls._instance

    # ── Persistence ───────────────────────────────────────────────────────────

    @classmethod
    def load(cls) -> "License":
        """Load license from ~/.dbmigratepro/license.json.
        Returns a Hobby license if no file exists or key is invalid.
        """
        if not _LICENSE_FILE.exists():
            logger.debug("No license file found — starting in Hobby mode")
            return cls()

        try:
            data = json.loads(_LICENSE_FILE.read_text(encoding="utf-8"))
            key  = data.get("key", "")
            lic  = cls._from_key(key)
            if lic.valid:
                logger.info(f"License loaded: plan={lic.plan} email={lic.email}")
            else:
                logger.warning("Stored license key is invalid — falling back to Hobby")
            return lic
        except Exception as e:
            logger.warning(f"Could not read license file: {e}")
            return cls()

    def save(self) -> None:
        """Persist the license key to disk."""
        _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _LICENSE_FILE.write_text(
            json.dumps({"key": self.key, "email": self.email, "plan": self.plan}, indent=2),
            encoding="utf-8",
        )
        logger.info(f"License saved: plan={self.plan}")

    @classmethod
    def clear(cls) -> None:
        """Remove license file (revert to Hobby)."""
        if _LICENSE_FILE.exists():
            _LICENSE_FILE.unlink()
        cls._instance = None
        logger.info("License cleared — reverted to Hobby")

    # ── Key parsing ───────────────────────────────────────────────────────────

    @classmethod
    def _from_key(cls, key: str) -> "License":
        """Parse and validate a license key string."""
        # Default: invalid hobby
        fallback = cls(valid=False)

        if not key or not isinstance(key, str):
            return fallback

        key = key.strip().upper()
        parts = key.split("-")
        # Format: DBMP-<B32_PAYLOAD>-<HMAC8>
        if len(parts) < 3 or parts[0] != "DBMP":
            return fallback

        # Last segment is hmac, everything in between is the payload
        hmac_provided = parts[-1].lower()
        payload_b32   = "-".join(parts[1:-1])

        # Verify HMAC
        expected_hmac = cls._sign(payload_b32)
        if not hmac.compare_digest(expected_hmac, hmac_provided):
            logger.warning("License HMAC mismatch — key may be tampered")
            return fallback

        # Decode payload (base32 is case-insensitive — works after .upper())
        try:
            padding = "=" * (-len(payload_b32) % 8)
            raw     = base64.b32decode(payload_b32 + padding)
            payload = json.loads(raw)
        except Exception as e:
            logger.warning(f"License payload decode error: {e}")
            return fallback

        plan    = Plan.from_str(payload.get("plan", "hobby"))
        email   = payload.get("email", "")
        expires = float(payload.get("expires", 0))

        # Check expiry (0 = never)
        if expires > 0 and time.time() > expires:
            logger.warning(f"License expired at {expires}")
            return cls(plan=Plan.HOBBY, email=email, expires=expires, key=key, valid=False)

        return cls(plan=plan, email=email, expires=expires, key=key, valid=True)

    # ── Key generation (server-side / admin use) ──────────────────────────────

    @staticmethod
    def generate_key(
        email: str,
        plan: Plan = Plan.PRO,
        days: int = 365,
        nonce: Optional[str] = None,
    ) -> str:
        """
        Generate a signed license key.

        Args:
            email: Purchaser email address
            plan:  Plan enum value
            days:  License validity in days (0 = never expires)
            nonce: Optional nonce for uniqueness (auto-generated if None)

        Returns:
            License key string, e.g. DBMP-ABCD1234-EFGH5678
        """
        import secrets as _secrets
        expires = time.time() + days * 86400 if days > 0 else 0
        payload = json.dumps({
            "email":   email.lower().strip(),
            "plan":    plan.value,
            "expires": int(expires),
            "nonce":   nonce or _secrets.token_hex(8),
        }, separators=(",", ":")).encode()

        payload_b32 = base64.b32encode(payload).decode().rstrip("=")
        hmac_tag    = License._sign(payload_b32)
        key         = f"DBMP-{payload_b32}-{hmac_tag}".upper()
        logger.debug(f"Generated license key for {email} plan={plan} days={days}")
        return key

    @staticmethod
    def _sign(payload_b64: str) -> str:
        """Return first 16 hex chars of HMAC-SHA256 over the payload."""
        sig = hmac.new(_SECRET, payload_b64.lower().encode(), hashlib.sha256).hexdigest()
        return sig[:16]

    # ── Feature gates ─────────────────────────────────────────────────────────

    def _limit(self, key: str):
        return _LIMITS[self.plan][key]

    def is_pro_or_above(self) -> bool:
        # Licensing removed — every install has full entitlements.
        return True

    # ── Table / worker limits ──────────────────────────────────────────────────
    def max_tables(self) -> int:
        return self._limit("max_tables")

    def max_workers(self) -> int:
        return self._limit("max_workers")

    def max_projects(self) -> int:
        return self._limit("max_projects")

    # ── Feature flags ─────────────────────────────────────────────────────────
    def can_use_cdc(self) -> bool:
        return self._limit("cdc")

    def can_use_full_plsql(self) -> bool:
        return self._limit("full_plsql")

    def can_use_checksum_validation(self) -> bool:
        return self._limit("checksum_validation")

    def can_use_email_notify(self) -> bool:
        return self._limit("email_notify")

    def can_use_scheduler(self) -> bool:
        return self._limit("scheduler")

    def can_use_ai_advisor(self) -> bool:
        return self._limit("ai_advisor")

    def can_use_copilot_llm(self) -> bool:
        """Migration Copilot LLM mode (v1.2, design §12).

        Pro+ only — bring-your-own-key cloud models (and external local LLM
        runtimes like Ollama). Hobby uses the built-in offline assistant
        (``dbmigrateai``: local model + rules floor), which is always available
        so the Copilot is never dead on the free tier.
        """
        return self._limit("copilot_llm")

    def copilot_conversation_limit_kb(self) -> int:
        """Max Copilot conversation size in KB before an upgrade is required
        (v1.2, design §12). ``0`` means unlimited (Pro+)."""
        return self._limit("copilot_conv_kb")

    def copilot_token_allowance(self) -> int:
        """Bundled Copilot LLM tokens included per month (v1.2, design §12).

        Enterprise ships a metered monthly allowance; Hobby and Pro return
        ``0`` (unmetered — Hobby is offline-only, Pro is bring-your-own-key and
        pays its own provider). Accounting lives in ``ai.copilot.allowance``."""
        return self._limit("copilot_token_allowance")

    def can_use_merkle_validation(self) -> bool:
        """
        Merkle-tree per-partition validation (v1.1).
        Pro+ only — this is the headline differentiator for plan upgrades.
        Hobby tier falls back to COUNT-only validation.
        """
        return self._limit("merkle_validation")

    def can_export_ddl_bundle(self) -> bool:
        return self._limit("ddl_export_bundle")

    def migration_history_days(self) -> int:
        return self._limit("migration_history_days")

    def can_use_connector(self, connector_name: str) -> bool:
        allowed = self._limit("connectors")
        if allowed == "*":
            return True
        return connector_name.lower() in allowed

    # ── Display helpers ────────────────────────────────────────────────────────
    def plan_label(self) -> str:
        # Licensing removed — a single free, fully-featured edition.
        return "Free"

    def expires_label(self) -> str:
        if self.expires == 0:
            return "Never" if self.plan == Plan.HOBBY else "Lifetime"
        from datetime import datetime
        dt = datetime.fromtimestamp(self.expires)
        return dt.strftime("%b %d, %Y")

    def is_expired(self) -> bool:
        return self.expires > 0 and time.time() > self.expires

    def days_remaining(self) -> Optional[int]:
        if self.expires == 0:
            return None
        remaining = int((self.expires - time.time()) / 86400)
        return max(0, remaining)

    def __repr__(self) -> str:
        return f"License(plan={self.plan}, email={self.email!r}, valid={self.valid})"


# ── Convenience singleton shortcuts ──────────────────────────────────────────

def current_plan() -> Plan:
    return License.current().plan

def require_pro(feature_name: str) -> bool:
    """
    Returns True if the user has Pro or above.
    Call this before enabling a Pro feature, show upgrade dialog if False.
    """
    lic = License.current()
    if lic.is_pro_or_above():
        return True
    logger.info(f"Feature '{feature_name}' blocked — requires Pro plan")
    return False
