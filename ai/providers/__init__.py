"""
ai.providers — pluggable LLM backends for Migration Copilot (v1.2).

Public surface:

    from ai.providers import (
        Provider, ProviderConfig, ProviderCapabilities,
        ProviderMessage, ToolCall, ToolSchema,
        StreamEvent, StreamEventKind, CancelToken, StreamCancelled,
        build_provider, available_providers, resolve_api_key, ProviderError,
        MockProvider, text_response, tool_response,
    )

Concrete network adapters (AnthropicProvider, OpenAIProvider, GroqProvider,
OllamaProvider) are intentionally NOT imported here — they're built on demand
via ``build_provider`` so importing this package never pulls in an LLM SDK.
"""

from __future__ import annotations

from .base import (
    BaseProvider,
    CancelToken,
    Provider,
    ProviderCapabilities,
    ProviderConfig,
    ProviderMessage,
    StreamCancelled,
    StreamEvent,
    StreamEventKind,
    ToolCall,
    ToolSchema,
)
from .mock_provider import MockProvider, text_response, tool_response
from .pricing import PRICING_VERSION, cost_for, is_known_model
from .registry import (
    DEFAULT_PROVIDER,
    ProviderError,
    available_providers,
    build_provider,
    default_config,
    resolve_api_key,
)

__all__ = [
    # core types
    "Provider",
    "BaseProvider",
    "ProviderConfig",
    "ProviderCapabilities",
    "ProviderMessage",
    "ToolCall",
    "ToolSchema",
    "StreamEvent",
    "StreamEventKind",
    "CancelToken",
    "StreamCancelled",
    # factory
    "build_provider",
    "available_providers",
    "resolve_api_key",
    "default_config",
    "DEFAULT_PROVIDER",
    "ProviderError",
    # mock + helpers
    "MockProvider",
    "text_response",
    "tool_response",
    # pricing
    "cost_for",
    "is_known_model",
    "PRICING_VERSION",
]
