"""
Connection Store — persist saved DB connections.

Non-secret fields (host, port, database, username, schema) live in
``~/.dbmigrate_pro/connections.json``. **Passwords never touch that file.**
They are stored in the OS-native keyring via ``core.credentials`` and
pulled back transparently on ``load_all()`` — so callers don't need to
change how they use this module.

On first use after upgrade, any plaintext passwords still sitting in the
JSON file are migrated into the keyring and blanked out on disk.
"""
from __future__ import annotations

import json
import pathlib

from core.credentials import CredentialRef, get_provider

STORE_PATH = pathlib.Path.home() / ".dbmigrate_pro" / "connections.json"
_MIGRATION_FLAG = pathlib.Path.home() / ".dbmigrate_pro" / ".secrets_migrated"


def _password_ref(name: str) -> CredentialRef:
    return CredentialRef(scope=name, kind="db_password")


def _warn_volatile(name: str) -> None:
    """Say that a password will not survive — once per connection name.

    The password is deliberately still kept off disk; the user simply has to
    know they will be re-entering it, instead of meeting an empty field after
    the next restart and assuming the save failed.
    """
    if name in _warned_volatile:
        return
    _warned_volatile.add(name)
    from loguru import logger

    logger.warning(
        f"[connections] password for '{name}' was not stored durably — no "
        f"persistent credential store is available, so it will need "
        f"re-entering after a restart. Install 'keyring' to keep it."
    )


_warned_volatile: set = set()


def _maybe_migrate_plaintext() -> None:
    """One-time migration: move plaintext passwords into the keyring."""
    if _MIGRATION_FLAG.exists() or not STORE_PATH.exists():
        return
    try:
        data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return
        provider = get_provider()
        if not getattr(provider, "persistent", True):
            # The migration's second step erases the plaintext from disk. Doing
            # that after storing into a provider that forgets on exit destroys
            # the password outright, and the migration flag would stop us ever
            # retrying. Leave the file alone until there is somewhere durable
            # to put it.
            from loguru import logger

            logger.warning(
                "[connections] not migrating saved passwords: no persistent "
                "credential store is available, and moving them now would "
                "lose them. Install 'keyring' and restart."
            )
            return
        changed = False
        for conn in data:
            if not isinstance(conn, dict):
                continue
            pw = conn.get("password", "")
            name = (conn.get("name") or "").strip()
            if pw and name:
                provider.put(_password_ref(name), pw)
                conn["password"] = ""
                changed = True
        if changed:
            STORE_PATH.write_text(
                json.dumps(data, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        _MIGRATION_FLAG.parent.mkdir(parents=True, exist_ok=True)
        _MIGRATION_FLAG.touch()
    except Exception:
        # Don't crash the app on a migration hiccup — it'll retry next start.
        pass


def load_all() -> list[dict]:
    """Load all saved connections. Passwords are hydrated from the keyring."""
    _maybe_migrate_plaintext()
    if not STORE_PATH.exists():
        return []
    try:
        data = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        provider = get_provider()
        for conn in data:
            if not isinstance(conn, dict):
                continue
            name = (conn.get("name") or "").strip()
            if not name:
                continue
            # Only hydrate if the JSON didn't have a password (it shouldn't).
            if not conn.get("password"):
                try:
                    conn["password"] = provider.get(_password_ref(name)) or ""
                except Exception:
                    conn["password"] = ""
        return data
    except Exception:
        return []


def save_all(connections: list[dict]) -> None:
    """Write the list to disk. Passwords go to the keyring, not the JSON file."""
    STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    provider = get_provider()
    sanitized: list[dict] = []
    for conn in connections:
        if not isinstance(conn, dict):
            continue
        conn_copy = dict(conn)  # don't mutate the caller's dict
        pw = conn_copy.get("password", "")
        name = (conn_copy.get("name") or "").strip()
        if pw and name:
            try:
                provider.put(_password_ref(name), pw)
                if not getattr(provider, "persistent", True):
                    # The password is still blanked below — writing plaintext
                    # to disk is the vulnerability this store exists to close,
                    # and it is not reintroduced just because the keyring is
                    # missing. But the user has to be told the password will
                    # not come back, rather than finding an empty field later.
                    _warn_volatile(name)
            except Exception:
                # Keyring unavailable: prefer losing the password over
                # silently writing plaintext to disk.
                _warn_volatile(name)
        conn_copy["password"] = ""
        sanitized.append(conn_copy)
    STORE_PATH.write_text(
        json.dumps(sanitized, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    # Mark migration flag now that we've written a clean file.
    try:
        _MIGRATION_FLAG.parent.mkdir(parents=True, exist_ok=True)
        _MIGRATION_FLAG.touch()
    except Exception:
        pass


def upsert(conn: dict) -> list[dict]:
    """Add or update by name. Password goes to the keyring transparently."""
    conns = load_all()
    name = (conn.get("name") or "").strip()
    for i, c in enumerate(conns):
        if (c.get("name") or "") == name:
            conns[i] = conn
            break
    else:
        conns.append(conn)
    save_all(conns)
    return load_all()  # fresh list, passwords hydrated from keyring


def delete(name: str) -> list[dict]:
    """Remove a connection. Also purges its password from the keyring."""
    remaining = [c for c in load_all() if (c.get("name") or "") != name]
    try:
        get_provider().delete(_password_ref(name))
    except Exception:
        pass
    save_all(remaining)
    return load_all()


def to_node_config(conn: dict) -> dict:
    """Extract the node-config dict (host/port/…) from a saved connection dict."""
    return {
        "host":     conn.get("host", ""),
        "port":     conn.get("port", ""),
        "database": conn.get("database", ""),
        "username": conn.get("username", ""),
        "password": conn.get("password", ""),
        "schema":   conn.get("schema", ""),
    }
