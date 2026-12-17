"""金额与价格工具：统一使用 Decimal + ROUND_HALF_UP，避免浮点误差。"""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

ZERO = Decimal("0")
CENT = Decimal("0.01")


def D(value) -> Decimal:
    """把 int / float / str / Decimal 转成 Decimal（float 走 str 避免二进制误差）。"""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def round_money(value: Decimal) -> Decimal:
    """金额保留 2 位，ROUND_HALF_UP。"""
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)


def round_price(value: Decimal) -> Decimal:
    """价格保留 2 位，ROUND_HALF_UP。"""
    return D(value).quantize(CENT, rounding=ROUND_HALF_UP)
