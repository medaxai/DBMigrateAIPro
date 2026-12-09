"""Tests for ai/copilot/config.py — copilot.toml read/write."""

from __future__ import annotations

from ai.copilot.config import load_copilot_config, save_copilot_config
from ai.providers.base import ProviderConfig


class TestCopilotConfig:
    def test_missing_file_returns_none(self, tmp_path):
        assert load_copilot_config(tmp_path / "nope.toml") is None

    def test_roundtrip(self, tmp_path):
        p = tmp_path / "copilot.toml"
        cfg = ProviderConfig(
            provider="anthropic", model="claude-sonnet-4-5",
            api_key_env="ANTHROPIC_API_KEY",
        )
        save_copilot_config(cfg, p)
        loaded = load_copilot_config(p)
        assert loaded is not None
        assert loaded.provider == "anthropic"
        assert loaded.model == "claude-sonnet-4-5"
        assert loaded.api_key_env == "ANTHROPIC_API_KEY"

    def test_never_writes_a_key_value(self, tmp_path):
        # Only the env-var NAME is stored, never a key.
        p = tmp_path / "copilot.toml"
        save_copilot_config(ProviderConfig(provider="openai", model="gpt-4o-mini",
                                           api_key_env="OPENAI_API_KEY"), p)
        text = p.read_text(encoding="utf-8")
        assert "OPENAI_API_KEY" in text
        assert "sk-" not in text  # no literal key material

    def test_malformed_file_returns_none(self, tmp_path):
        p = tmp_path / "copilot.toml"
        p.write_text("this is not = valid = toml = [", encoding="utf-8")
        assert load_copilot_config(p) is None
