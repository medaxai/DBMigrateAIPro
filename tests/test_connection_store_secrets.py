"""
Saved-connection password handling.

The dangerous path is the one where no OS keyring is installed. The provider
quietly became volatile, the migration stored each password into RAM, erased
the plaintext from connections.json on the strength of that, and dropped a
flag file so it would never retry. On the next launch the passwords were
gone — not insecure, gone.
"""

from __future__ import annotations

import json

import pytest

import ui.connection_store as store
from core.credentials import CredentialRef, InMemoryProvider, set_provider


class _DurableProvider(InMemoryProvider):
    """Same mechanics, but claims to survive a restart."""

    persistent = True


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STORE_PATH", tmp_path / "connections.json")
    monkeypatch.setattr(store, "_MIGRATION_FLAG", tmp_path / ".secrets_migrated")
    monkeypatch.setattr(store, "_warned_volatile", set())
    return tmp_path


def _write_plaintext(paths, password="hunter2"):
    (paths / "connections.json").write_text(
        json.dumps([{"name": "prod_oracle", "host": "db", "password": password}]),
        encoding="utf-8",
    )


class TestMigrationWithADurableStore:
    def test_password_moves_to_the_provider(self, paths):
        provider = _DurableProvider()
        set_provider(provider)
        _write_plaintext(paths)

        store.load_all()

        assert provider.get(CredentialRef("prod_oracle", "db_password")) == "hunter2"

    def test_plaintext_is_erased_from_disk(self, paths):
        set_provider(_DurableProvider())
        _write_plaintext(paths)

        store.load_all()

        on_disk = json.loads((paths / "connections.json").read_text(encoding="utf-8"))
        assert on_disk[0]["password"] == ""

    def test_password_is_hydrated_back_on_load(self, paths):
        set_provider(_DurableProvider())
        _write_plaintext(paths)
        store.load_all()

        again = store.load_all()
        assert again[0]["password"] == "hunter2"


class TestMigrationWithoutADurableStore:
    """The data-loss case."""

    def test_plaintext_is_left_alone(self, paths):
        set_provider(InMemoryProvider())          # persistent = False
        _write_plaintext(paths)

        store.load_all()

        on_disk = json.loads((paths / "connections.json").read_text(encoding="utf-8"))
        assert on_disk[0]["password"] == "hunter2", (
            "erasing the only copy into a volatile store destroys the password"
        )

    def test_migration_flag_is_not_set_so_it_can_retry(self, paths):
        """The flag would make the loss permanent."""
        set_provider(InMemoryProvider())
        _write_plaintext(paths)

        store.load_all()

        assert not (paths / ".secrets_migrated").exists()

    def test_migration_runs_later_once_a_durable_store_appears(self, paths):
        set_provider(InMemoryProvider())
        _write_plaintext(paths)
        store.load_all()

        durable = _DurableProvider()
        set_provider(durable)
        store.load_all()

        assert durable.get(CredentialRef("prod_oracle", "db_password")) == "hunter2"


class TestSaveNeverWritesPlaintext:
    def test_password_is_kept_out_of_the_file(self, paths):
        set_provider(_DurableProvider())
        store.save_all([{"name": "c1", "host": "h", "password": "s3cret"}])

        raw = (paths / "connections.json").read_text(encoding="utf-8")
        assert "s3cret" not in raw

    def test_still_kept_out_when_the_store_is_volatile(self, paths):
        """Losing the password is the accepted trade; writing plaintext is
        the vulnerability this store exists to close, so it is not
        reintroduced just because the keyring is missing."""
        set_provider(InMemoryProvider())
        store.save_all([{"name": "c1", "host": "h", "password": "s3cret"}])

        raw = (paths / "connections.json").read_text(encoding="utf-8")
        assert "s3cret" not in raw

    def test_caller_dict_is_not_mutated(self, paths):
        set_provider(_DurableProvider())
        original = {"name": "c1", "host": "h", "password": "s3cret"}
        store.save_all([original])
        assert original["password"] == "s3cret"


class TestDelete:
    def test_delete_purges_the_stored_password(self, paths):
        provider = _DurableProvider()
        set_provider(provider)
        store.save_all([{"name": "c1", "host": "h", "password": "s3cret"}])

        store.delete("c1")

        assert provider.get(CredentialRef("c1", "db_password")) is None
