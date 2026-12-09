"""
License gating for the Migration Copilot (design §12).

Two entitlements, both keyed off :class:`core.license.License`:

  * **LLM mode** (``can_use_copilot_llm``) — bring-your-own-key cloud models
    (Anthropic, OpenAI, Groq) and external local LLM runtimes (Ollama). Pro+
    only. The built-in ``dbmigrateai`` engine (local model + deterministic
    rules floor) and the ``mock`` test provider are *always* available, so the
    Copilot is never dead on the free Hobby tier — it just runs the offline
    assistant until the user upgrades.

  * **Conversation size cap** (``copilot_conversation_limit_kb``) — Hobby caps
    a single conversation at 50 KB; Pro+ is unlimited. Exposed here as pure
    helpers the CLI/GUI call to show an upgrade prompt; not enforced inside the
    streaming loop so a turn can never half-commit.

Gating is intentionally *graceful*: a saved Pro provider on a since-downgraded
license falls back to the built-in engine at startup rather than refusing to
launch (see :func:`gated_provider`).
"""

from __future__ import annotations

from typing import Any, Optional

# Providers that constitute paid "LLM mode". Everything else (the built-in
# ``dbmigrateai`` engine, the ``mock`` test provider) is free on every tier.
PREMIUM_PROVIDERS = frozenset({"anthropic", "openai", "groq", "ollama"})

# The free fallback the Copilot always has — local, private, no key.
FREE_PROVIDER = "dbmigrateai"


def is_premium_provider(provider_name: str) -> bool:
    """True if *provider_name* requires the Pro LLM-mode entitlement."""
    return (provider_name or "").lower() in PREMIUM_PROVIDERS


def _resolve_license(license: Any = None):
    if license is not None:
        return license
    from core.license import License
    return License.current()


def can_use_provider(provider_name: str, license: Any = None) -> bool:
    """Whether the current (or given) license may use *provider_name*."""
    if not is_premium_provider(provider_name):
        return True
    return bool(_resolve_license(license).can_use_copilot_llm())


def upgrade_message(provider_name: str) -> str:
    """User-facing message when a premium provider is blocked on Hobby."""
    return (
        f"'{provider_name}' is an LLM-mode provider — available on the Pro plan. "
        f"The free Hobby tier includes the built-in offline assistant "
        f"(provider '{FREE_PROVIDER}'): local, private, no API key required. "
        f"Upgrade for bring-your-own-key access to cloud models at "
        f"medaxai.com/pricing."
    )


def gated_provider(provider_name: str, license: Any = None) -> str:
    """Return *provider_name* if entitled, else the free fallback.

    For graceful startup: a saved Pro provider must not break launch when the
    license has lapsed — degrade to the built-in engine instead.
    """
    return provider_name if can_use_provider(provider_name, license) else FREE_PROVIDER


# ── Conversation size cap (design §12) ───────────────────────────────────────

def conversation_size_bytes(session: Any) -> int:
    """Approximate on-the-wire size of a session's conversation in bytes.

    Sums the system prompt and every turn's serialized text. Cheap and
    deterministic — good enough to enforce a coarse KB cap.
    """
    total = len((getattr(session, "system_prompt", "") or "").encode("utf-8"))
    for turn in getattr(session, "turns", []) or []:
        text = ""
        if getattr(turn, "user_message", None):
            text += turn.user_message
        # assistant turns expose their text via assistant_text(); tool turns via
        # their results' content. Be tolerant of shape.
        getter = getattr(turn, "assistant_text", None)
        if callable(getter):
            try:
                text += getter() or ""
            except Exception:
                pass
        for res in getattr(turn, "tool_results", []) or []:
            text += getattr(res, "content", "") or ""
        total += len(text.encode("utf-8"))
    return total


def conversation_limit_exceeded(session: Any, license: Any = None) -> bool:
    """True if *session* has grown past the license's conversation cap.

    Pro+ (cap ``0``) is always within limit.
    """
    cap_kb = _resolve_license(license).copilot_conversation_limit_kb()
    if cap_kb <= 0:
        return False
    return conversation_size_bytes(session) > cap_kb * 1024


def conversation_limit_message() -> str:
    return (
        "This conversation has reached the free-tier size limit. Start a fresh "
        "chat (/clear), or upgrade to Pro for unlimited conversations at "
        "medaxai.com/pricing."
    )
