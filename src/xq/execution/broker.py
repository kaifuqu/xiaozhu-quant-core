"""模拟撮合引擎：T+1、涨跌停、停牌、整手、费用全部内置。

关键口径（与真实 A 股一致）：
- 订单在 T 日收盘生成，T+1 开盘撮合；
- 买入向上滑点、卖出向下滑点；
- 涨停开盘买不进、跌停开盘卖不出、停牌不成交；
- 买入按整手（默认 100 股）；卖出可卖零股；
- T+1：当日买入的股票当日不可卖（available_qty 次日释放）；
- 现金不足时按可负担整手缩量，不够 1 手则拒单。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional

from xq.config import ExecutionConfig
from xq.domain import Bar, Fill, Order, Position, Side
from xq.errors import BrokerError
from xq.execution.costs import FeeModel
from xq.util.money import D, round_money

ZERO = Decimal("0.00")


@dataclass
class BrokerResult:
    fills: List[Fill] = field(default_factory=list)
    rejected: List[Dict[str, str]] = field(default_factory=list)


class SimBroker:
    def __init__(self, cfg: ExecutionConfig, fee_model: Optional[FeeModel] = None):
        self.cfg = cfg
        self.fee = fee_model or FeeModel(cfg)
        self.cash: Decimal = round_money(D(cfg.initial_cash))
        self.positions: Dict[str, Position] = {}

    # ---------- T+1 释放 ----------
    def start_of_day(self) -> None:
        """新交易日开始：把昨日买入的持仓全部变为可卖。"""
        for pos in self.positions.values():
            pos.available_qty = pos.qty

    # ---------- 可成交性 ----------
    def is_limit_up_open(self, bar: Bar) -> bool:
        return bar.open >= bar.limit_up() - 0.005 and bar.high <= bar.limit_up() + 0.005

    def is_limit_down_open(self, bar: Bar) -> bool:
        return bar.open <= bar.limit_down() + 0.005

    def is_limit_down_locked(self, bar: Bar) -> bool:
        return bar.low >= bar.limit_down() - 0.005 and bar.close <= bar.limit_down() + 0.005

    @staticmethod
    def is_tradable(bar: Bar) -> bool:
        return (not bar.suspended) and bar.volume > 0 and bar.open > 0

    # ---------- 订单执行 ----------
    def execute_open(self, order: Order, bar: Bar) -> Optional[Fill]:
        """在开盘价撮合订单。返回 Fill 或 None（拒单原因写入 order.meta['reject']）。"""
        if not self.is_tradable(bar):
            order.meta["reject"] = "停牌或无成交"
            return None

        if order.side is Side.BUY:
            if self.is_limit_up_open(bar):
                order.meta["reject"] = "一字涨停买不进"
                return None
            base = bar.open
            px = self.fee.slippage_price(Side.BUY, base)
            px = min(max(px, bar.limit_down()), bar.limit_up())
            px = float(round(D(px), 2))
            lot = max(1, int(self.cfg.board_lot))
            qty = (int(order.qty) // lot) * lot
            # 现金约束：逐手缩量
            while qty > 0:
                fb = self.fee.compute(Side.BUY, px, qty, order.execute_date)
                cost = round_money(D(px) * qty) + fb.total
                if cost <= self.cash + Decimal("0.00"):
                    break
                qty -= lot
            if qty <= 0:
                order.meta["reject"] = "现金不足一手"
                return None
            fb = self.fee.compute(Side.BUY, px, qty, order.execute_date)
            gross = round_money(D(px) * qty)
            self.cash = round_money(self.cash - gross - fb.total)
            fill = Fill(order_id=order.order_id, symbol=order.symbol, side=Side.BUY, qty=qty,
                        price=px, date=order.execute_date, commission=fb.commission,
                        stamp_tax=fb.stamp_tax, transfer_fee=fb.transfer_fee, reason=order.reason)
            self._apply_buy_fill(order, fill)
            return fill

        if order.side is Side.SELL:
            pos = self.positions.get(order.symbol)
            if pos is None or pos.qty <= 0:
                order.meta["reject"] = "无持仓可卖"
                return None
            if self.is_limit_down_locked(bar):
                order.meta["reject"] = "跌停封死卖不出"
                return None
            qty = min(int(order.qty), pos.qty, pos.available_qty)
            if qty <= 0:
                order.meta["reject"] = "T+1 可卖数量为 0"
                return None
            px = self.fee.slippage_price(Side.SELL, bar.open)
            px = min(max(px, bar.limit_down()), bar.limit_up())
            px = float(round(D(px), 2))
            if px <= 0:
                order.meta["reject"] = "价格异常"
                return None
            fb = self.fee.compute(Side.SELL, px, qty, order.execute_date)
            gross = round_money(D(px) * qty)
            self.cash = round_money(self.cash + gross - fb.total)
            fill = Fill(order_id=order.order_id, symbol=order.symbol, side=Side.SELL, qty=qty,
                        price=px, date=order.execute_date, commission=fb.commission,
                        stamp_tax=fb.stamp_tax, transfer_fee=fb.transfer_fee, reason=order.reason)
            pos.qty -= qty
            pos.available_qty -= qty
            pos.realized_fees += fb.total
            pos.sell_fills.append(fill)
            pos.legs.append({"date": str(fill.date), "side": "sell", "qty": qty, "price": px,
                             "reason": order.reason})
            if pos.qty == 0:
                del self.positions[order.symbol]
            return fill
        raise BrokerError(f"未知方向: {order.side}")

    def _apply_buy_fill(self, order: Order, fill: Fill) -> None:
        pos = self.positions.get(order.symbol)
        if pos is None:
            pos = Position(
                symbol=order.symbol, qty=fill.qty, available_qty=0,
                entry_date=order.execute_date, entry_price=fill.price,
                initial_stop=float(order.stop_price or 0.0), current_stop=float(order.stop_price or 0.0),
                atr=float(order.meta.get("atr", 0.0) or 0.0), rule_version=order.rule_version,
                entry_reason=order.reason, entry_fees=fill.total_fee,
                high_water=fill.price, entry_qty=fill.qty,
                max_hold_days=order.meta.get("max_hold_days"),
                industry=str(order.meta.get("industry", "unknown")),
                entry_meta=dict(order.meta.get("signal_meta", {}) or {}),
                legs=[{"date": str(fill.date), "side": "buy", "qty": fill.qty, "price": fill.price}],
            )
            self.positions[order.symbol] = pos
        else:
            # 加仓（引擎默认不开启加仓，这里做保守处理）
            total_cost = pos.entry_price * pos.qty + fill.price * fill.qty
            pos.qty += fill.qty
            pos.entry_qty += fill.qty
            pos.entry_price = total_cost / pos.qty
            pos.entry_fees += fill.total_fee
            pos.legs.append({"date": str(fill.date), "side": "buy", "qty": fill.qty, "price": fill.price})

    # ---------- 按指定价卖出（用于出场：止损/止盈/时间止损） ----------
    def sell_at(self, symbol: str, qty: int, price: float, d: date, reason: str,
                limit_down_locked: bool = False, bar: Optional[Bar] = None) -> Optional[Fill]:
        pos = self.positions.get(symbol)
        if pos is None or pos.qty <= 0:
            return None
        if pos.available_qty <= 0:
            return None  # T+1 未释放
        if limit_down_locked:
            return None
        qty = min(int(qty), pos.qty, pos.available_qty)
        if qty <= 0:
            return None
        px = self.fee.slippage_price(Side.SELL, float(price))
        if bar is not None:
            px = min(max(px, bar.limit_down()), bar.limit_up())
        px = float(round(D(px), 2))
        if px <= 0:
            return None
        fb = self.fee.compute(Side.SELL, px, qty, d)
        gross = round_money(D(px) * qty)
        self.cash = round_money(self.cash + gross - fb.total)
        fill = Fill(order_id=f"exit:{symbol}:{d}:{reason}", symbol=symbol, side=Side.SELL, qty=qty,
                    price=px, date=d, commission=fb.commission, stamp_tax=fb.stamp_tax,
                    transfer_fee=fb.transfer_fee, reason=reason)
        pos.qty -= qty
        pos.available_qty -= qty
        pos.realized_fees += fb.total
        pos.sell_fills.append(fill)
        pos.legs.append({"date": str(d), "side": "sell", "qty": qty, "price": px, "reason": reason})
        if pos.qty == 0:
            del self.positions[symbol]
        return fill

    # ---------- 估值 ----------
    def market_value(self, closes: Dict[str, float]) -> Decimal:
        total = Decimal("0.00")
        for sym, pos in self.positions.items():
            px = closes.get(sym, pos.entry_price)
            total += D(px) * pos.qty
        return round_money(total)

    def equity(self, closes: Dict[str, float]) -> Decimal:
        return round_money(self.cash + self.market_value(closes))
