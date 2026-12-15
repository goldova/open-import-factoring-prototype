from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from pydantic import PlainSerializer, PlainValidator
from typing_extensions import Annotated

TWO_DP = Decimal("0.01")
ZERO = Decimal("0.00")


def _validate_money(value: Any) -> Decimal:
    if isinstance(value, float):
        raise ValueError("Float values are forbidden for monetary amounts; use Decimal or str")
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid monetary amount")
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if not dec.is_finite():
        raise ValueError("Monetary amount must be finite")
    return dec.quantize(TWO_DP, rounding=ROUND_HALF_UP)


Money = Annotated[
    Decimal,
    PlainValidator(_validate_money),
    PlainSerializer(lambda v: f"{v:.2f}", return_type=str, when_used="json"),
]


def quantize_money(value: Decimal) -> Decimal:
    if isinstance(value, float):
        raise ValueError("Float values are forbidden for monetary amounts")
    return Decimal(value).quantize(TWO_DP, rounding=ROUND_HALF_UP)


def calculate_commission(gross_amount: Decimal, commission_bps: int) -> Decimal:
    if commission_bps < 0:
        raise ValueError("commission_bps cannot be negative")
    raw = quantize_money(gross_amount) * Decimal(commission_bps) / Decimal(10000)
    return raw.quantize(TWO_DP, rounding=ROUND_HALF_UP)
