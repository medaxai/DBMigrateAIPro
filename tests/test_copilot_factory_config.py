"""
Tests for build_live_copilot honoring the saved copilot.toml provider (Step 2).
"""

from __future__ import annotations

import pytest

from ai.copilot import build_live_copilot
from ai.copilot.config import save_copilot_config
from ai.providers.base import ProviderConfig


class TestFactoryHonorsConfig:
    def test_saved_keyless_provider_is_used(self, tmp_path, monkeypatch):
        # Save a keyless provider (mock) as the default; factory should pick it.
        cfg_path = tmp_path / "copilot.toml"
        save_copilot_config(ProviderConfig(provider="mock", model="mock-1"), cfg_path)
        monkeypatch.setattr("ai.copilot.config.DEFAULT_CONFIG_PATH", cfg_path)

        engine = build_live_copilot(autosave=False)
        assert engine.provider.name == "mock"

    def test_saved_provider_missing_key_falls_back_to_local(self, tmp_path, monkeypatch):
        cfg_path = tmp_path / "copilot.toml"
        save_copilot_config(
            ProviderConfig(provider="anthropic", model="claude-sonnet-4-5",
                           api_key_env="ANTHROPIC_API_KEY"),
            cfg_path,
        )
        monkeypatch.setattr("ai.copilot.config.DEFAULT_CONFIG_PATH", cfg_path)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.setattr("ai.providers.registry.resolve_api_key", lambda c: None)

        engine = build_live_copilot(autosave=False)
        # Falls back to the local model rather than failing to start.
        assert engine.provider.name == "dbmigrateai"

    def test_no_config_uses_local_default(self, tmp_path, monkeypatch):
        monkeypatch.setattr("ai.copilot.config.DEFAULT_CONFIG_PATH", tmp_path / "absent.toml")
        engine = build_live_copilot(autosave=False)
        assert engine.provider.name == "dbmigrateai"
