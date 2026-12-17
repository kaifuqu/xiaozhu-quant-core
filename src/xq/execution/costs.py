"""A 股真实费用模型：佣金（含最低 5 元）+ 印花税（卖出单边，按日期生效）+ 过户费，Decimal 精确计算。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Optional

from xq.config import ExecutionConfig
from xq.domain import Side
from xq.util.money import D, round_money

# 印花税历史：2023-08-28 起卖出单边由 0.1% 下调至 0.05%
_STAMP_CUTOVER = date(2023, 8, 28)
_STAMP_RATE_BEFORE = Decimal("0.001")


@dataclass(frozen=True)
class FeeBreakdown:
    commission: Decimal
    stamp_tax: Decimal
    transfer_fee: Decimal

    @property
    def total(self) -> Decimal:
        return round_money(self.commission + self.stamp_tax + self.transfer_fee)


class FeeModel:
    """费用模型。所有金额先按成交额（Decimal）计算再逐项 ROUND_HALF_UP 到分。"""

    def __init__(self, cfg: ExecutionConfig):
        self.cfg = cfg

    def stamp_rate(self, trade_date: Optional[date]) -> Decimal:
        if trade_date is not None and trade_date < _STAMP_CUTOVER:
            return _STAMP_RATE_BEFORE
        return D(self.cfg.stamp_tax_rate)

    def compute(self, side: Side, price: float, qty: int, trade_date: Optional[date] = None) -> FeeBreakdown:
        amount = round_money(D(price) * int(qty))
        commission = round_money(amount * D(self.cfg.commission_rate))
        min_comm = round_money(D(self.cfg.min_commission))
        if commission < min_comm:
            commission = min_comm
        stamp = round_money(amount * self.stamp_rate(trade_date)) if side is Side.SELL else Decimal("0.00")
        transfer = round_money(amount * D(self.cfg.transfer_fee_rate))
        return FeeBreakdown(commission=commission, stamp_tax=stamp, transfer_fee=transfer)

    def slippage_price(self, side: Side, base_price: float, qty: int | None = None) -> float:
        """滑点：买入向上、卖出向下，bps 单位。价格保留 2 位。"""
        adj = float(self.cfg.slippage_bps) / 10000.0
        px = base_price * (1.0 + adj) if side is Side.BUY else base_price * (1.0 - adj)
        return float(round_money(D(px)))
