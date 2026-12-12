"""Exact cost math.

Costs are stored as integer pico-USD (1e-12 USD). Every price in the table is a
multiple of $0.01 per 1M tokens, i.e. 1e-8 USD per token, so integer pico-USD
is exact: no float drift when thousands of requests are summed.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Optional, Tuple

from .config import Price

PICO_PER_USD = Decimal(10) ** 12
_PER_MILLION = Decimal(1_000_000)


def cost_pico(price: Price, prompt_tokens: int, completion_tokens: int) -> int:
    usd = (Decimal(prompt_tokens) * price.input_per_1m
           + Decimal(completion_tokens) * price.output_per_1m) / _PER_MILLION
    return int((usd * PICO_PER_USD).to_integral_value(rounding=ROUND_HALF_UP))


def usd_to_pico(usd: Decimal) -> int:
    return int((Decimal(usd) * PICO_PER_USD).to_integral_value(rounding=ROUND_HALF_UP))


def pico_to_usd(pico: int) -> Decimal:
    return Decimal(pico) / PICO_PER_USD


def format_usd(pico: int) -> str:
    """Plain decimal string with no exponent, e.g. 13_500_000 pico -> '0.0000135'."""
    if pico == 0:
        return "0"
    text = format(pico_to_usd(pico), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def usage_tokens(usage) -> Optional[Tuple[int, int]]:
    """Validates a provider `usage` object. Returns (prompt, completion) or None."""
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not isinstance(prompt, int) or not isinstance(completion, int) or prompt < 0 or completion < 0:
        return None
    return prompt, completion
