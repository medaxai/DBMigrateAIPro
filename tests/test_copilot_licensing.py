"""
Tests for ai/copilot/licensing.py — Copilot license gating (design §12).

Hobby = built-in offline assistant only; Pro+ = bring-your-own-key LLM mode.
The gate is graceful (falls back to the free provider, never refuses to start)
and the built-in/mock providers are always available.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

from ai.copilot import (
    ToolRouter,  # noqa: F401  (import surface sanity)
)
from ai.copilot.licensing import (
    FREE_PROVIDER,
    PREMIUM_PROVIDERS,
    can_use_provider,
    conversation_limit_exceeded,
    conversation_size_bytes,
    gated_provider,
    is_premium_provider,
    upgrade_message,
)


class _FakeLicense:
    """Stand-in for core.license.License with just the gates we need."""

    def __init__(self, llm: bool, conv_kb: int = 0):
        self._llm = llm
        self._conv_kb = conv_kb

    def can_use_copilot_llm(self) -> bool:
        return self._llm

    def copilot_conversation_limit_kb(self) -> int:
        return self._conv_kb


HOBBY = _FakeLicense(llm=False, conv_kb=50)
PRO = _FakeLicense(llm=True, conv_kb=0)


# ── Provider classification ───────────────────────────────────────────────────

class TestProviderClassification:
    def test_premium_set(self):
        assert PREMIUM_PROVIDERS == {"anthropic", "openai", "groq", "ollama"}

    def test_premium_detection_case_insensitive(self):
        assert is_premium_provider("Anthropic") is True
        assert is_premium_provider("OPENAI") is True

    def test_builtin_and_mock_are_free(self):
        assert is_premium_provider("dbmigrateai") is False
        assert is_premium_provider("mock") is False
        assert is_premium_provider("") is False


# ── Entitlement ───────────────────────────────────────────────────────────────

class TestEntitlement:
    def test_free_provider_allowed_on_hobby(self):
        assert can_use_provider("dbmigrateai", HOBBY) is True
        assert can_use_provider("mock", HOBBY) is True

    def test_premium_blocked_on_hobby(self):
        assert can_use_provider("anthropic", HOBBY) is False
        assert can_use_provider("openai", HOBBY) is False
        assert can_use_provider("ollama", HOBBY) is False

    def test_premium_allowed_on_pro(self):
        assert can_use_provider("anthropic", PRO) is True
        assert can_use_provider("groq", PRO) is True

    def test_gated_provider_falls_back_for_hobby(self):
        assert gated_provider("anthropic", HOBBY) == FREE_PROVIDER
        assert gated_provider("dbmigrateai", HOBBY) == "dbmigrateai"

    def test_gated_provider_keeps_premium_for_pro(self):
        assert gated_provider("openai", PRO) == "openai"

    def test_upgrade_message_names_provider_and_free_option(self):
        msg = upgrade_message("anthropic")
        assert "anthropic" in msg and FREE_PROVIDER in msg and "Pro" in msg


# ── Conversation size cap ─────────────────────────────────────────────────────

@dataclass
class _Turn:
    role: str = "user"
    user_message: str = ""
    _text: str = ""
    tool_results: List = field(default_factory=list)

    def assistant_text(self) -> str:
        return self._text


@dataclass
class _Session:
    system_prompt: str = ""
    turns: List[_Turn] = field(default_factory=list)


class TestConversationCap:
    def test_size_counts_prompt_and_turns(self):
        s = _Session(system_prompt="x" * 100, turns=[
            _Turn(role="user", user_message="y" * 50),
            _Turn(role="assistant", _text="z" * 25),
        ])
        assert conversation_size_bytes(s) == 175

    def test_pro_never_exceeds(self):
        big = _Session(system_prompt="x" * (200 * 1024))
        assert conversation_limit_exceeded(big, PRO) is False

    def test_hobby_within_limit(self):
        small = _Session(system_prompt="hello")
        assert conversation_limit_exceeded(small, HOBBY) is False

    def test_hobby_exceeds_limit(self):
        big = _Session(system_prompt="x" * (51 * 1024))  # > 50 KB
        assert conversation_limit_exceeded(big, HOBBY) is True

    def test_tool_result_content_counts(self):
        @dataclass
        class _Res:
            content: str = ""
        s = _Session(turns=[_Turn(role="tool", tool_results=[_Res(content="a" * 10)])])
        assert conversation_size_bytes(s) == 10


# ── core.license entitlements ─────────────────────────────────────────────────

class TestLicenseMethods:
    def test_llm_free_and_unlimited_for_everyone(self):
        # Licensing removed — LLM mode is available and conversations are
        # unlimited (cap 0) on every install.
        from core.license import License, Plan
        lic = License(plan=Plan.HOBBY)
        assert lic.can_use_copilot_llm() is True
        assert lic.copilot_conversation_limit_kb() == 0

    def test_pro_allows_llm_unlimited(self):
        from core.license import License, Plan
        lic = License(plan=Plan.PRO)
        assert lic.can_use_copilot_llm() is True
        assert lic.copilot_conversation_limit_kb() == 0

    def test_enterprise_allows_llm(self):
        from core.license import License, Plan
        assert License(plan=Plan.ENTERPRISE).can_use_copilot_llm() is True


# ── /model command gate wiring ────────────────────────────────────────────────

class _FakeProvider:
    name = "dbmigrateai"
    model = "dbmigrateai-local"


class _FakeSession:
    provider_name = "dbmigrateai"
    model = "dbmigrateai-local"


class _FakeEngine:
    def __init__(self):
        self.provider = _FakeProvider()
        self.session = _FakeSession()


class TestModelCommandGate:
    def test_switch_to_premium_not_license_blocked(self, monkeypatch):
        # Licensing removed — premium (BYO-key) providers are never blocked by a
        # plan gate. Without an API key the switch may fail, but not with a
        # licensing/upgrade prompt.
        import core.license as lic_mod
        monkeypatch.setattr(lic_mod.License, "current", classmethod(lambda cls: HOBBY))
        from ai.copilot.commands import handle_slash
        res = handle_slash(_FakeEngine(), "/model anthropic")
        assert res.handled is True
        assert "pricing" not in res.message.lower()
        assert "upgrade" not in res.message.lower()

    def test_switch_to_free_provider_allowed_on_hobby(self, monkeypatch):
        import core.license as lic_mod
        monkeypatch.setattr(lic_mod.License, "current", classmethod(lambda cls: HOBBY))
        from ai.copilot.commands import handle_slash
        # mock is free → not blocked by the gate (it builds + switches)
        res = handle_slash(_FakeEngine(), "/model mock")
        assert res.handled is True
        assert "Pro" not in res.message  # not an upgrade prompt
