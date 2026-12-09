"""
Credential management for DBMigrateAIPro.

Stores DB passwords and API tokens in the OS-native keyring (macOS Keychain,
Windows Credential Manager, libsecret on Linux) — never on disk as plaintext.

Layered design:

    ┌──────────────────────────────────────────────────────────────┐
    │  Caller (UI panel, connector, API route)                     │
    │  -- only ever sees CredentialRef, never a raw password --    │
    └──────────────────────────────────────────────────────────────┘
                                │
                                ▼
    ┌──────────────────────────────────────────────────────────────┐
    │  CredentialProvider (interface)                              │
    │  get / put / delete / rotate                                 │
    └──────────────────────────────────────────────────────────────┘
                                │
          ┌─────────────────────┴────────────────────────┐
          ▼                                              ▼
    ┌──────────────────┐                    ┌──────────────────────┐
    │ KeyringProvider  │                    │ VaultProvider (fut)  │
    │ (default)        │                    │ AWS SM / GCP SM /    │
    │ OS keychain      │                    │ Azure KV — plug in   │
    └──────────────────┘                    │ with same interface  │
                                            └──────────────────────┘

The audit log writes one JSON line per credential event to
~/.dbmigrate_pro/audit.log and **never includes the credential value**.
"""
from __future__ import annotations

import datetime
import json
import pathlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

try:
    import keyring  # type: ignore

    _KEYRING_AVAILABLE = True
except ImportError:
    _KEYRING_AVAILABLE = False


_AUDIT_LOG_PATH = pathlib.Path.home() / ".dbmigrate_pro" / "audit.log"


# ─── Reference type (points at a credential; never holds the value) ────────
@dataclass(frozen=True)
class CredentialRef:
    """Opaque pointer at a credential.

    `scope` identifies the owner (e.g. a connection name or an API user id).
    `kind` identifies the type (`db_password` | `api_key` | …).
    `version` bumps on rotation so old and new can coexist during grace windows.
    """

    scope: str
    kind: str
    version: int = 1

    def key(self) -> str:
        return f"{self.kind}:{self.scope}:v{self.version}"


# ─── Audit log (never logs the secret value) ──────────────────────────────
def audit_log(event: str, ref: CredentialRef, detail: str = "") -> None:
    """Append a single audit entry. Values of secrets are never written."""
    try:
        _AUDIT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "event": event,
            "scope": ref.scope,
            "kind": ref.kind,
            "version": ref.version,
            "detail": detail,
        }
        with _AUDIT_LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        # An audit-log failure must never take down the caller. Swallow quietly.
        pass


# ─── Provider interface ───────────────────────────────────────────────────
class CredentialProvider(ABC):
    #: Whether a value handed to put() survives process restart. Callers that
    #: are about to erase their only other copy of a secret must check this:
    #: a volatile provider plus a delete-the-plaintext step is data loss.
    persistent: bool = True

    @abstractmethod
    def get(self, ref: CredentialRef) -> Optional[str]:
        """Return the stored value, or None if absent."""

    @abstractmethod
    def put(self, ref: CredentialRef, value: str) -> None:
        """Store (or overwrite) the credential."""

    @abstractmethod
    def delete(self, ref: CredentialRef) -> None:
        """Remove the credential. No-op if absent."""

    def rotate(self, ref: CredentialRef, new_value: str) -> CredentialRef:
        """
        Store the new value under ``ref.version + 1`` and return the new ref.
        The old version stays in place for a grace window; callers decide when
        to `delete()` it.
        """
        new_ref = CredentialRef(scope=ref.scope, kind=ref.kind, version=ref.version + 1)
        self.put(new_ref, new_value)
        audit_log("cred.rotate", new_ref)
        return new_ref


# ─── OS keyring implementation (default) ──────────────────────────────────
class KeyringProvider(CredentialProvider):
    """Default provider — stores in the OS-native keychain."""

    SERVICE = "dbmigrateaipro"

    def __init__(self) -> None:
        if not _KEYRING_AVAILABLE:
            raise RuntimeError(
                "The 'keyring' package is required for secure credential storage. "
                "Install it with:   pip install keyring"
            )

    def get(self, ref: CredentialRef) -> Optional[str]:
        val = keyring.get_password(self.SERVICE, ref.key())
        if val is not None:
            audit_log("cred.read", ref)
        return val

    def put(self, ref: CredentialRef, value: str) -> None:
        keyring.set_password(self.SERVICE, ref.key(), value)
        audit_log("cred.write", ref)

    def delete(self, ref: CredentialRef) -> None:
        try:
            keyring.delete_password(self.SERVICE, ref.key())
            audit_log("cred.delete", ref)
        except keyring.errors.PasswordDeleteError:
            # Already gone — not a real failure from the caller's POV.
            audit_log("cred.delete.miss", ref)
        except Exception as exc:
            audit_log("cred.delete.error", ref, detail=type(exc).__name__)


# ─── In-memory provider (tests, CI, systems without a keychain) ───────────
class InMemoryProvider(CredentialProvider):
    """Volatile provider for tests and headless CI runs. Never persists."""

    persistent = False

    def __init__(self) -> None:
        self._store: dict[str, str] = {}

    def get(self, ref: CredentialRef) -> Optional[str]:
        val = self._store.get(ref.key())
        if val is not None:
            audit_log("cred.read", ref, detail="in_memory")
        return val

    def put(self, ref: CredentialRef, value: str) -> None:
        self._store[ref.key()] = value
        audit_log("cred.write", ref, detail="in_memory")

    def delete(self, ref: CredentialRef) -> None:
        if self._store.pop(ref.key(), None) is not None:
            audit_log("cred.delete", ref, detail="in_memory")


# ─── Module-level default provider ────────────────────────────────────────
_default_provider: Optional[CredentialProvider] = None


def get_provider() -> CredentialProvider:
    """Return the default provider. Falls back to in-memory if keyring is absent."""
    global _default_provider
    if _default_provider is not None:
        return _default_provider
    try:
        _default_provider = KeyringProvider()
    except RuntimeError:
        # Keyring not installed. Fall back so the app still runs, but say so:
        # this provider forgets everything on exit, and a caller that erases
        # its plaintext copy on the strength of a successful put() would
        # destroy the secret. Hence `persistent = False` and this warning,
        # rather than a silent swap.
        from loguru import logger

        logger.warning(
            "[credentials] the 'keyring' package is not installed, so saved "
            "passwords are held in memory only and will be lost when the app "
            "exits. Install it with 'pip install keyring' for secure, "
            "persistent storage."
        )
        _default_provider = InMemoryProvider()
    return _default_provider


def set_provider(provider: CredentialProvider) -> None:
    """Override the default provider. Used by tests and enterprise deployments."""
    global _default_provider
    _default_provider = provider


def reset_provider() -> None:
    """Clear the cached default provider (used by tests)."""
    global _default_provider
    _default_provider = None
