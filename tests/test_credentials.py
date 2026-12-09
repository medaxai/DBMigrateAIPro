"""
Credential storage.

This ships without tests in its original form, which for code that handles
secrets and deletes the only plaintext copy of them is the wrong way round.
The case that matters most is the one where no OS keyring is installed: the
provider silently became volatile, and the migration then erased the
passwords from disk on the strength of a put() that only reached RAM — with
a flag file to stop it ever retrying.
"""

from __future__ import annotations

import json

import pytest

from core.credentials import (
    CredentialRef,
    InMemoryProvider,
    get_provider,
    reset_provider,
    set_provider,
)


@pytest.fixture(autouse=True)
def _clean_provider():
    reset_provider()
    yield
    reset_provider()


class TestCredentialRef:
    def test_key_includes_kind_scope_and_version(self):
        ref = CredentialRef(scope="prod_oracle", kind="db_password")
        assert ref.key() == "db_password:prod_oracle:v1"

    def test_versions_produce_distinct_keys(self):
        """Rotation relies on old and new coexisting during a grace window."""
        a = CredentialRef("s", "db_password", 1)
        b = CredentialRef("s", "db_password", 2)
        assert a.key() != b.key()

    def test_ref_is_hashable_and_frozen(self):
        ref = CredentialRef("s", "db_password")
        assert {ref: 1}[ref] == 1
        with pytest.raises(Exception):
            ref.scope = "other"       # type: ignore[misc]


class TestInMemoryProvider:
    def test_round_trip(self):
        p = InMemoryProvider()
        ref = CredentialRef("conn", "db_password")
        p.put(ref, "s3cret")
        assert p.get(ref) == "s3cret"

    def test_missing_returns_none(self):
        assert InMemoryProvider().get(CredentialRef("nope", "db_password")) is None

    def test_delete_removes_and_is_idempotent(self):
        p = InMemoryProvider()
        ref = CredentialRef("conn", "db_password")
        p.put(ref, "x")
        p.delete(ref)
        p.delete(ref)                 # must not raise
        assert p.get(ref) is None

    def test_overwrite_replaces(self):
        p = InMemoryProvider()
        ref = CredentialRef("conn", "db_password")
        p.put(ref, "old")
        p.put(ref, "new")
        assert p.get(ref) == "new"


class TestRotation:
    def test_rotate_bumps_version_and_keeps_the_old_value(self):
        p = InMemoryProvider()
        old = CredentialRef("conn", "db_password")
        p.put(old, "old-secret")
        new = p.rotate(old, "new-secret")
        assert new.version == old.version + 1
        assert p.get(new) == "new-secret"
        assert p.get(old) == "old-secret", "grace window must keep the old value"


class TestPersistenceFlag:
    """The flag that stops a caller erasing its only copy of a secret."""

    def test_in_memory_declares_itself_volatile(self):
        assert InMemoryProvider().persistent is False

    def test_fallback_provider_is_volatile(self):
        """With no keyring installed the default must not claim durability."""
        provider = get_provider()
        if type(provider) is InMemoryProvider:
            assert provider.persistent is False


class TestProviderOverride:
    def test_set_provider_is_honoured(self):
        mine = InMemoryProvider()
        set_provider(mine)
        assert get_provider() is mine

    def test_reset_clears_the_cached_provider(self):
        mine = InMemoryProvider()
        set_provider(mine)
        reset_provider()
        assert get_provider() is not mine


class TestAuditLogNeverHoldsTheSecret:
    def test_written_entry_excludes_the_value(self, tmp_path, monkeypatch):
        import core.credentials as creds

        log = tmp_path / "audit.log"
        monkeypatch.setattr(creds, "_AUDIT_LOG_PATH", log)

        p = InMemoryProvider()
        p.put(CredentialRef("conn", "db_password"), "hunter2")

        text = log.read_text(encoding="utf-8")
        assert "hunter2" not in text, "the audit log must never carry the value"
        entry = json.loads(text.strip().splitlines()[0])
        assert entry["scope"] == "conn" and entry["kind"] == "db_password"

    def test_audit_failure_does_not_break_the_caller(self, monkeypatch):
        import core.credentials as creds

        monkeypatch.setattr(creds, "_AUDIT_LOG_PATH",
                            creds.pathlib.Path("/nonexistent/dir/audit.log"))
        p = InMemoryProvider()
        p.put(CredentialRef("conn", "db_password"), "x")   # must not raise
        assert p.get(CredentialRef("conn", "db_password")) == "x"
