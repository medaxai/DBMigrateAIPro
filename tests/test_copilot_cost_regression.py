"""
Cost-regression suite for the Migration Copilot (design §14).

Runs the 50-utterance fixture conversation against the **offline path** (the
built-in ``dbmigrateai`` engine — no network, no model file, no API key) and
asserts the invariants that keep the offline experience free and bounded:

* Per-turn prompt tokens never exceed the 5k budget — context-window truncation
  must hold the line as the conversation grows (a system-prompt bloat or a
  truncation regression would trip this).
* The offline path costs **nothing** — it must never touch a paid provider.
* Truncation actually engages on a long conversation (the provider sees a
  compressed view, not the full transcript).

If any of these fail in CI, a change has regressed the cost profile.
"""

from __future__ import annotations

from typing import List

from ai.copilot import build_live_copilot
from ai.copilot.context import conversation_tokens
from ai.providers.base import ProviderMessage
from tests.fixtures.copilot_utterances import UTTERANCES

# Per-turn prompt-token budget for the offline path (design §14).
OFFLINE_TURN_TOKEN_BUDGET = 5_000


class _RecordingProvider:
    """Transparently wraps a real provider, recording the prompt-token size of
    every completion it's asked to stream. Delegates everything else."""

    def __init__(self, inner):
        object.__setattr__(self, "inner", inner)
        object.__setattr__(self, "sent_input_tokens", [])
        object.__setattr__(self, "sent_message_counts", [])

    def __getattr__(self, item):  # name, model, capabilities, estimate_tokens, …
        return getattr(self.inner, item)

    def stream_completion(self, system, messages: List[ProviderMessage], tools, **kw):
        self.sent_input_tokens.append(
            conversation_tokens(system, messages, self.inner.estimate_tokens)
        )
        self.sent_message_counts.append(len(messages))
        return self.inner.stream_completion(system, messages, tools, **kw)


def _run_fixture_conversation():
    """Drive all 50 utterances through one offline engine; return (engine, provider)."""
    base = build_live_copilot(autosave=False)
    assert base.provider.name == "dbmigrateai", "fixture must exercise the offline path"
    provider = _RecordingProvider(base.provider)
    base.provider = provider
    for utterance in UTTERANCES:
        # Consume the generator fully so each turn commits to the session.
        for _ in base.converse(utterance):
            pass
    return base, provider


class TestOfflineCostRegression:
    def test_per_turn_tokens_under_budget(self):
        _, provider = _run_fixture_conversation()
        assert len(provider.sent_input_tokens) >= len(UTTERANCES)
        worst = max(provider.sent_input_tokens)
        assert worst <= OFFLINE_TURN_TOKEN_BUDGET, (
            f"offline per-turn prompt hit {worst} tokens, over the "
            f"{OFFLINE_TURN_TOKEN_BUDGET} budget — context truncation or the "
            f"system prompt likely regressed"
        )

    def test_offline_path_is_free(self):
        engine, _ = _run_fixture_conversation()
        cost = float(engine.session.metadata.total_estimated_cost_usd)
        assert cost == 0.0, f"offline path incurred ${cost} — it must never cost anything"

    def test_truncation_engages_on_long_conversation(self):
        engine, provider = _run_fixture_conversation()
        # On-disk history is whole (append-only): 50 user + 50 assistant turns.
        assert sum(1 for t in engine.session.turns if t.role == "user") == 50
        # But the provider's later views are compressed well below the full count.
        assert min(provider.sent_message_counts) < len(engine.session.turns)
        # A late turn must have been sent a SUMMARY-led, bounded window.
        late_view = engine._fit(engine.session.to_provider_messages())
        assert late_view[0].text.startswith("SUMMARY of earlier conversation")
        assert len(late_view) <= engine.context_keep_recent + 1

    def test_truncation_caps_growth_vs_raw_transcript(self):
        """Truncation — not a short conversation — is what bounds the cost."""
        engine, provider = _run_fixture_conversation()
        raw_tokens = conversation_tokens(
            engine.session.system_prompt,
            engine.session.to_provider_messages(),
            engine.provider.estimate_tokens,
        )
        worst_fitted = max(provider.sent_input_tokens)
        # The full untruncated transcript blows past the budget…
        assert raw_tokens > OFFLINE_TURN_TOKEN_BUDGET
        # …yet every turn the provider actually saw stayed under it.
        assert worst_fitted <= OFFLINE_TURN_TOKEN_BUDGET
