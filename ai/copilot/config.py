"""
Copilot configuration — persists the chosen AI provider (design §5).

Stores the *default* provider in ``~/.dbmigratepro/copilot.toml`` so a `/model`
switch sticks across launches. Schema:

    [copilot]
    provider    = "anthropic"
    model       = "claude-sonnet-4-5"
    api_key_env = "ANTHROPIC_API_KEY"   # the NAME of the env var, never the key
    endpoint    = ""                      # optional (ollama / custom gateways)

Security: the API key itself is NEVER written here — only the name of the
environment variable that holds it. Resolution still goes env → keyring → none.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from loguru import logger

from ai.providers.base import ProviderConfig

DEFAULT_CONFIG_PATH = Path.home() / ".dbmigratepro" / "copilot.toml"


def config_path(path: Optional[str | Path] = None) -> Path:
    return Path(path) if path else DEFAULT_CONFIG_PATH


def load_copilot_config(path: Optional[str | Path] = None) -> Optional[ProviderConfig]:
    """Return the saved provider config, or None if absent/unreadable."""
    p = config_path(path)
    if not p.is_file():
        return None
    try:
        import tomllib  # stdlib (Python 3.11+)
        data = tomllib.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:  # malformed file must not crash the app
        logger.debug(f"[Copilot] could not read {p}: {exc}")
        return None
    c = data.get("copilot") or {}
    provider = c.get("provider")
    if not provider:
        return None
    return ProviderConfig(
        provider=str(provider),
        model=str(c.get("model", "")),
        api_key_env=str(c.get("api_key_env", "")),
        endpoint=str(c.get("endpoint", "")),
    )


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def save_copilot_config(cfg: ProviderConfig, path: Optional[str | Path] = None) -> Path:
    """Write the provider config. Never writes the key — only its env-var name."""
    p = config_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# DBMigrateAIPro Copilot configuration",
        "# Selects the default AI provider for Migration Copilot.",
        "# The API key is NEVER stored here — only the name of the environment",
        "# variable that holds it. Resolution: env var -> OS keyring -> none.",
        "",
        "[copilot]",
        f'provider = "{_toml_escape(cfg.provider)}"',
        f'model = "{_toml_escape(cfg.model)}"',
    ]
    if cfg.api_key_env:
        lines.append(f'api_key_env = "{_toml_escape(cfg.api_key_env)}"')
    if cfg.endpoint:
        lines.append(f'endpoint = "{_toml_escape(cfg.endpoint)}"')
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info(f"[Copilot] saved default provider '{cfg.provider}' to {p}")
    return p
