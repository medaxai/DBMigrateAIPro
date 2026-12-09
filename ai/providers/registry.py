"""
Provider registry + factory (spec §5).

Turns a :class:`ProviderConfig` into a live :class:`Provider`, resolving the
BYOK API key with the spec's priority: **env var → OS keyring → none**. We
never read keys from the config file by default and never log a key value.

Local providers (Ollama) need no key. The ``mock`` provider is always
available for tests and offline demos.
"""

from __future__ import annotations

import os
from typing import Callable, Dict, Optional

from loguru import logger

from .base import Provider, ProviderConfig

# Keyring service name under which Copilot stores provider keys (opt-in).
_KEYRING_SERVICE = "dbmigratepro-copilot"

# DBMigrateAIPro's own local engine is the default identity. Cloud adapters
# (anthropic/openai/groq) are opt-in "bring your own key" upgrades, never
# required. ``ollama`` and ``mock`` are also key-free.
DEFAULT_PROVIDER = "dbmigrateai"


class ProviderError(RuntimeError):
    """Raised when a provider cannot be constructed (e.g. missing key)."""


def resolve_api_key(config: ProviderConfig) -> Optional[str]:
    """Resolve the provider key: env var → OS keyring → None.

    The env var *name* comes from ``config.api_key_env`` (BYOK — the customer
    controls which env var holds their key). If unset, we try the OS keyring
    under a per-provider entry. Never falls back to the config file.
    """
    # 1. Environment variable (the documented default path).
    if config.api_key_env:
        val = os.environ.get(config.api_key_env)
        if val:
            return val

    # 2. OS keyring (optional dependency; opt-in storage).
    try:
        import keyring  # lazy — not a hard dependency

        stored = keyring.get_password(_KEYRING_SERVICE, config.provider)
        if stored:
            return stored
    except ImportError:
        logger.debug("[Copilot] keyring not installed — skipping keyring key lookup")
    except Exception as exc:  # keyring backend errors must not crash provider build
        logger.debug(f"[Copilot] keyring lookup failed: {exc}")

    return None


# Builders take (config, resolved_key) and return a Provider. Registered lazily
# so importing this module doesn't import every adapter (or its SDK).

def _build_anthropic(config: ProviderConfig, key: Optional[str]) -> Provider:
    if not key:
        raise ProviderError(
            f"No API key for Anthropic. Set ${config.api_key_env or 'ANTHROPIC_API_KEY'}."
        )
    from .anthropic_provider import AnthropicProvider

    return AnthropicProvider(config.model, key, prompt_caching=config.prompt_caching)


def _build_openai(config: ProviderConfig, key: Optional[str]) -> Provider:
    if not key:
        raise ProviderError(
            f"No API key for OpenAI. Set ${config.api_key_env or 'OPENAI_API_KEY'}."
        )
    from .openai_provider import OpenAIProvider

    return OpenAIProvider(config.model, key, base_url=config.endpoint or None)


def _build_groq(config: ProviderConfig, key: Optional[str]) -> Provider:
    if not key:
        raise ProviderError(
            f"No API key for Groq. Set ${config.api_key_env or 'GROQ_API_KEY'}."
        )
    from .openai_provider import GroqProvider

    return GroqProvider(config.model, key, base_url=config.endpoint or None)


def _build_ollama(config: ProviderConfig, key: Optional[str]) -> Provider:
    from .openai_provider import OllamaProvider

    return OllamaProvider(config.model, key or "ollama", base_url=config.endpoint or None)


def _build_mock(config: ProviderConfig, key: Optional[str]) -> Provider:
    from .mock_provider import MockProvider

    return MockProvider(model=config.model or "mock-1")


def _build_dbmigrateai(config: ProviderConfig, key: Optional[str]) -> Provider:
    # Our own in-process engine: no key, local model + built-in knowledge floor.
    from ai.local import DBMigrateAIProvider

    return DBMigrateAIProvider(model_path=config.endpoint or None)


_BUILDERS: Dict[str, Callable[[ProviderConfig, Optional[str]], Provider]] = {
    "dbmigrateai": _build_dbmigrateai,   # default — owned, self-contained
    "anthropic": _build_anthropic,       # optional BYO-key
    "openai": _build_openai,             # optional BYO-key
    "groq": _build_groq,                 # optional BYO-key
    "ollama": _build_ollama,             # optional local
    "mock": _build_mock,                 # tests
}


def default_config(model: str = "") -> ProviderConfig:
    """The out-of-the-box config: DBMigrateAIPro's own local engine, no key."""
    from ai.local.dbmigrateai import LOCAL_MODEL_ID

    return ProviderConfig(provider=DEFAULT_PROVIDER, model=model or LOCAL_MODEL_ID)


def available_providers() -> list[str]:
    return sorted(_BUILDERS)


def build_provider(config: ProviderConfig) -> Provider:
    """Construct a live provider from config, resolving the key as needed.

    Raises :class:`ProviderError` for an unknown provider name or a missing key
    on a provider that requires one.
    """
    builder = _BUILDERS.get(config.provider)
    if builder is None:
        raise ProviderError(
            f"Unknown provider '{config.provider}'. "
            f"Available: {', '.join(available_providers())}."
        )
    key = resolve_api_key(config)
    return builder(config, key)
