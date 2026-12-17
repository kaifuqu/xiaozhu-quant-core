"""净值核算：TWR（时间加权收益率）与 trade 级聚合。

核心口径：
- 外部出入金（flow）不进收益：r_t = (equity_t - flow_t) / equity_{t-1} - 1；
- 同一持仓的多笔分批卖出合并成一笔 ClosedTrade（避免把 3 条腿算成 3 笔交易放大样本）；
- pnl 为 Decimal，pnl_pct 以该笔建仓总成本为分母；
- r_multiple = pnl / (初始每股风险 * 持仓股数)。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional

from xq.domain import ClosedTrade, Fill, Position, Side
from xq.util.money import D, round_money


@dataclass
class TWRCalculator:
    index: float = 1.0
    prev_equity: Optional[Decimal] = None
    _returns: List[float] = None  # type: ignore

    def __post_init__(self) -> None:
        if self._returns is None:
            self._returns = []

    def update(self, equity: Decimal, flow: Decimal = Decimal("0.00")) -> float:
        eq = D(equity)
        fl = D(flow)
        if self.prev_equity is None:
            self.prev_equity = eq
            return 0.0
        base = self.prev_equity
        if base != 0:
            r = float((eq - fl) / base - 1)
        else:
            r = 0.0
        self._returns.append(r)
        self.index *= (1.0 + r)
        self.prev_equity = eq
        return r

    @property
    def returns(self) -> List[float]:
        return list(self._returns)

    def max_drawdown(self) -> float:
        if not self._returns:
            return 0.0
        peak = 1.0
        cur = 1.0
        mdd = 0.0
        for r in self._returns:
            cur *= (1.0 + r)
            peak = max(peak, cur)
            mdd = min(mdd, cur / peak - 1.0)
        return mdd


def close_trade_record(position_before_close: Position, fills: List[Fill], exit_reason: str,
                       exit_date: date) -> ClosedTrade:
    """用一笔已完全平仓的持仓（pos 对象在删除前快照）+ 卖出成交列表构造 ClosedTrade。"""
    qty = sum(f.qty for f in fills)
    total_proceeds = sum(f.gross for f in fills)
    avg_exit = float(total_proceeds / max(qty, 1))
    total_fees = position_before_close.entry_fees + sum(f.total_fee for f in fills)
    entry_cost = round_money(D(position_before_close.entry_price) * position_before_close.entry_qty)
    pnl = round_money(total_proceeds - entry_cost - total_fees)
    pnl_pct = float(pnl / entry_cost) if entry_cost > 0 else 0.0
    risk_per_share = position_before_close.entry_price - position_before_close.initial_stop
    r_mult = float(pnl / (D(risk_per_share) * position_before_close.entry_qty)) if risk_per_share > 0 else 0.0
    hold = max(int(position_before_close.hold_days), 1)
    calendar_days = max((exit_date - position_before_close.entry_date).days, 0)
    return ClosedTrade(
        trade_id=f"{position_before_close.symbol}:{position_before_close.entry_date.isoformat()}",
        symbol=position_before_close.symbol,
        rule_version=position_before_close.rule_version,
        entry_date=position_before_close.entry_date,
        exit_date=exit_date,
        entry_price=position_before_close.entry_price,
        avg_exit_price=avg_exit,
        qty=qty,
        pnl=pnl,
        pnl_pct=pnl_pct,
        r_multiple=r_mult,
        hold_days=hold,
        exit_reason=exit_reason,
        fees=round_money(total_fees),
        legs=list(position_before_close.legs),
        entry_reason=position_before_close.entry_reason,
        entry_stop=float(position_before_close.initial_stop),
        entry_atr=float(position_before_close.atr),
        entry_industry=position_before_close.industry,
        max_hold_days=position_before_close.max_hold_days,
        entry_meta=dict(position_before_close.entry_meta),
    )


def aggregate_trade(fills: List[Fill], entry_price: float, initial_stop: float,
                    entry_date: date, position_qty: int) -> Dict[str, float]:
    """给定全部成交（含买入腿与卖出腿）聚合出单笔交易的统计（用于对账测试）。"""
    if not fills:
        return {"qty": 0, "pnl": 0.0, "pnl_pct": 0.0, "avg_exit": 0.0, "fees": 0.0}
    buys = [f for f in fills if f.side is Side.BUY]
    sells = [f for f in fills if f.side is Side.SELL]
    sell_qty = sum(f.qty for f in sells)
    if sell_qty <= 0:
        return {"qty": 0, "pnl": 0.0, "pnl_pct": 0.0, "avg_exit": 0.0, "fees": 0.0}
    cost_basis = sum(f.gross + f.total_fee for f in buys)
    proceeds = sum(f.gross - f.total_fee for f in sells)
    pnl = proceeds - cost_basis
    pct = float(pnl / cost_basis) if cost_basis > 0 else 0.0
    return {
        "qty": sell_qty,
        "pnl": float(round_money(pnl)),
        "pnl_pct": pct,
        "avg_exit": float(sum(f.gross for f in sells) / sell_qty),
        "fees": float(sum(f.total_fee for f in fills)),
    }
