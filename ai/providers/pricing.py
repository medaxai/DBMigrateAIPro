"""
Versioned LLM pricing tables (spec §8).

BYOK means the customer pays their provider directly — but we surface the
*estimated* cost per session as a courtesy, since it's the same number their
provider will bill. Prices are USD per 1,000,000 tokens.

Out-of-date tables degrade gracefully: an unknown model returns a zero cost
and :func:`is_known_model` returns ``False`` so the UI can mark the estimate
"stale" rather than show a wrong number with false confidence.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict

# Bump whenever any price below changes. The UI shows this so a user can tell
# whether their estimate reflects current provider pricing.
PRICING_VERSION = "2026-06-01"


@dataclass(frozen=True)
class ModelPricing:
    """Per-1M-token prices. ``cached_input`` is the discounted prompt-cache rate."""

    input_per_mtok: Decimal
    cached_input_per_mtok: Decimal
    output_per_mtok: Decimal


def _p(inp: str, cached: str, out: str) -> ModelPricing:
    return ModelPricing(Decimal(inp), Decimal(cached), Decimal(out))


# Representative public list prices (USD / 1M tokens). Approximate — the point
# is order-of-magnitude session-cost visibility, not invoicing.
PRICING: Dict[str, ModelPricing] = {
    # ── Anthropic ────────────────────────────────────────────────────────
    "claude-opus-4-5":     _p("15.00", "1.50", "75.00"),
    "claude-sonnet-4-5":   _p("3.00",  "0.30", "15.00"),
    "claude-haiku-4-5":    _p("0.80",  "0.08", "4.00"),
    # ── OpenAI ───────────────────────────────────────────────────────────
    "gpt-4o":              _p("2.50",  "1.25", "10.00"),
    "gpt-4o-mini":         _p("0.15",  "0.075", "0.60"),
    # ── Groq (very low cost; pay-per-token on hosted OSS models) ──────────
    "llama-3.1-70b":       _p("0.59",  "0.59", "0.79"),
    "llama-3.1-8b":        _p("0.05",  "0.05", "0.08"),
    "mixtral-8x7b":        _p("0.24",  "0.24", "0.24"),
    # ── DBMigrateAIPro's own local model — runs in-process, no token cost ─
    "dbmigrateai-local":   _p("0",     "0",    "0"),
    # ── Local (Ollama) — no marginal token cost ──────────────────────────
    "ollama-local":        _p("0",     "0",    "0"),
    # ── Test double ──────────────────────────────────────────────────────
    "mock-1":              _p("0",     "0",    "0"),
}


def is_known_model(model: str) -> bool:
    return model in PRICING


def cost_for(
    model: str, input_tokens: int, output_tokens: int, cached_tokens: int = 0
) -> Decimal:
    """Estimate cost in USD. Unknown model → Decimal('0').

    ``cached_tokens`` are billed at the discounted cache rate and are assumed
    to be a subset already excluded from ``input_tokens`` (callers pass the
    *fresh* input-token count separately, matching :class:`TokenUsage`).
    """
    pricing = PRICING.get(model)
    if pricing is None:
        return Decimal("0")

    million = Decimal(1_000_000)
    cost = (
        (Decimal(input_tokens) * pricing.input_per_mtok)
        + (Decimal(cached_tokens) * pricing.cached_input_per_mtok)
        + (Decimal(output_tokens) * pricing.output_per_mtok)
    ) / million
    # Round to 6 dp — sub-cent sessions are common and we don't want to floor
    # them to $0.00.
    return cost.quantize(Decimal("0.000001"))
