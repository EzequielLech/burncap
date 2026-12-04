"""Model pricing table and token-usage extraction for OpenAI, Anthropic, and compatible APIs."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ModelRate:
    """USD price per 1,000,000 tokens."""

    input_per_m: float
    output_per_m: float
    cached_per_m: float = 0.0


# Conservative public API rates (USD per 1M tokens) used for local session ceiling accounting.
MODEL_RATES: list[tuple[str, ModelRate]] = [
    ("claude-opus-4", ModelRate(15.0, 75.0, 1.5)),
    ("claude-3-opus", ModelRate(15.0, 75.0, 1.5)),
    ("claude-sonnet-4", ModelRate(3.0, 15.0, 0.3)),
    ("claude-3-5-sonnet", ModelRate(3.0, 15.0, 0.3)),
    ("claude-3-7-sonnet", ModelRate(3.0, 15.0, 0.3)),
    ("claude-haiku-4", ModelRate(0.8, 4.0, 0.08)),
    ("claude-3-5-haiku", ModelRate(0.8, 4.0, 0.08)),
    ("gpt-5", ModelRate(5.0, 15.0, 1.25)),
    ("gpt-4.1-mini", ModelRate(0.4, 1.6, 0.1)),
    ("gpt-4.1-nano", ModelRate(0.1, 0.4, 0.025)),
    ("gpt-4.1", ModelRate(2.0, 8.0, 0.5)),
    ("gpt-4o-mini", ModelRate(0.15, 0.6, 0.075)),
    ("gpt-4o", ModelRate(2.5, 10.0, 1.25)),
    ("o3-mini", ModelRate(1.1, 4.4, 0.55)),
    ("o3", ModelRate(2.0, 8.0, 0.5)),
    ("o4-mini", ModelRate(1.1, 4.4, 0.275)),
    ("deepseek-reasoner", ModelRate(0.55, 2.19, 0.14)),
    ("deepseek-chat", ModelRate(0.27, 1.10, 0.07)),
    ("gemini-2.5-pro", ModelRate(1.25, 10.0, 0.31)),
    ("gemini-2.5-flash", ModelRate(0.15, 0.60, 0.0375)),
    ("ollama", ModelRate(0.0, 0.0, 0.0)),
    ("llama", ModelRate(0.0, 0.0, 0.0)),
    ("qwen", ModelRate(0.0, 0.0, 0.0)),
]

DEFAULT_FALLBACK_RATE = ModelRate(3.0, 15.0, 0.3)


def get_model_rate(model_name: str, custom_rates: dict[str, ModelRate] | None = None) -> ModelRate:
    """Resolve USD per-1M pricing by exact key or prefix match."""
    norm = (model_name or "").strip().lower()
    if "/" in norm:
        norm = norm.split("/")[-1]
    if custom_rates and norm in custom_rates:
        return custom_rates[norm]
    for prefix, rate in MODEL_RATES:
        if prefix in norm:
            return rate
    return DEFAULT_FALLBACK_RATE


def calculate_cost_usd(
    model_name: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    custom_rates: dict[str, ModelRate] | None = None,
) -> float:
    """Compute estimated USD cost from token counts."""
    rate = get_model_rate(model_name, custom_rates=custom_rates)
    billable_in = max(0, int(input_tokens))
    billable_out = max(0, int(output_tokens))
    billable_cache = max(0, int(cached_tokens))
    cost = (
        (billable_in / 1_000_000.0) * rate.input_per_m
        + (billable_out / 1_000_000.0) * rate.output_per_m
        + (billable_cache / 1_000_000.0) * rate.cached_per_m
    )
    return round(cost, 6)


def extract_usage_from_payload(payload: dict[str, Any]) -> tuple[str, int, int, int]:
    """
    Extract (model, input_tokens, output_tokens, cached_tokens) from OpenAI or Anthropic JSON.
    Supports both full responses and SSE chunk objects (`message_start`, `message_delta`, `usage`).
    """
    if not isinstance(payload, dict):
        return "", 0, 0, 0

    model = str(payload.get("model") or "")
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else None

    # Anthropic `message_start` wraps `message: {model, usage}`
    msg = payload.get("message")
    if isinstance(msg, dict):
        if not model:
            model = str(msg.get("model") or "")
        if usage is None and isinstance(msg.get("usage"), dict):
            usage = msg["usage"]

    if not usage:
        return model, 0, 0, 0

    # OpenAI style: prompt_tokens / completion_tokens / prompt_tokens_details.cached_tokens
    # Anthropic style: input_tokens / output_tokens / cache_read_input_tokens
    in_tok = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
    cached_tok = int(usage.get("cache_read_input_tokens") or 0)
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and cached_tok == 0:
        cached_tok = int(details.get("cached_tokens") or 0)

    # Subtract cached tokens from OpenAI prompt_tokens when details are provided to avoid double-billing.
    if "prompt_tokens" in usage and cached_tok > 0 and in_tok >= cached_tok:
        in_tok -= cached_tok

    return model, max(0, in_tok), max(0, out_tok), max(0, cached_tok)
