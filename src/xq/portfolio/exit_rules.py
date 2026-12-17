"""统一出场规则：ATR 风险预算 + 分批止盈 + 保本/移动止损 + 时间止损。

目标：把所有出场逻辑收口到一个模块，杜绝策略里各写一套止损。
支持“悲观模式”：当同一根 K 线同时触及止损与止盈时，按止损先成交处理（更保守）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Tuple

import pandas as pd

from xq.config import ExitConfig
from xq.domain import Bar, Position


@dataclass
class ExitIntent:
    symbol: str
    qty: int
    price: float
    reason: str
    limit_down_locked: bool = False


def make_initial_stop(entry_price: float, atr_value: float, cfg: ExitConfig,
                      structure_stop: Optional[float] = None) -> float:
    """初始止损 = max(entry - 1.2*ATR, structure_stop)，并夹逼在 [min_stop_pct, max_stop_pct] 距离内。"""
    raw = entry_price - float(cfg.stop_atr_mult) * max(float(atr_value), 0.0)
    if structure_stop is not None:
        raw = max(raw, float(structure_stop))
    dist = entry_price - raw
    dist = max(dist, entry_price * float(cfg.min_stop_pct))
    dist = min(dist, entry_price * float(cfg.max_stop_pct))
    return round(entry_price - dist, 2)


class ExitManager:
    def __init__(self, cfg: ExitConfig):
        self.cfg = cfg

    def intrabar_exits(self, pos: Position, bar: Bar, allow_sell: bool) -> List[ExitIntent]:
        """在持仓日（非买入当日）检查止损/止盈。

        处理顺序：
        1. 跳空低于止损 -> 开盘价卖；跌停封死 -> 挂起（不成交）。
        2. 盘中触及止损 -> 止损价卖全部剩余。
        3. 未触发止损时，盘中触及 +1R / +2R -> 按比例分批止盈（整数股，保底剩余 100 股）。
        4. 保本/移动止损只影响下一交易日的 current_stop。
        """
        out: List[ExitIntent] = []
        if pos.qty <= 0:
            return out
        r_unit = pos.entry_price - pos.initial_stop
        if r_unit <= 0:
            return out
        stop = pos.current_stop
        locked = bar.open <= bar.limit_down() + 0.005 and bar.low >= bar.limit_down() - 0.005

        # 1) 跳空低于止损
        if bar.open <= stop:
            if locked or not allow_sell:
                return out
            out.append(ExitIntent(pos.symbol, pos.qty, float(bar.open), "stop_gap"))
            return out
        # 2) 盘中触及止损（悲观：止损优先于止盈）
        if bar.low <= stop:
            if locked or not allow_sell:
                return out
            out.append(ExitIntent(pos.symbol, pos.qty, float(stop), "stop_loss"))
            return out

        # 3) 分批止盈
        remain = pos.qty
        if not pos.tp1_done and bar.high >= pos.entry_price + float(self.cfg.tp1_r) * r_unit:
            frac = float(self.cfg.tp1_fraction)
            sell_qty = int(pos.entry_qty * frac // 100) * 100
            sell_qty = min(sell_qty, max(remain - 100, 0))
            if sell_qty > 0 and allow_sell:
                target_px = pos.entry_price + float(self.cfg.tp1_r) * r_unit
                px = max(float(target_px), float(bar.open)) if bar.open > target_px else float(target_px)
                out.append(ExitIntent(pos.symbol, sell_qty, round(float(px), 2), "tp1"))
                remain -= sell_qty
        if not pos.tp2_done and bar.high >= pos.entry_price + float(self.cfg.tp2_r) * r_unit:
            frac = float(self.cfg.tp2_fraction)
            sell_qty = int(pos.entry_qty * frac // 100) * 100
            sell_qty = min(sell_qty, max(remain - 100, 0))
            if sell_qty > 0 and allow_sell:
                target_px = pos.entry_price + float(self.cfg.tp2_r) * r_unit
                px = max(float(target_px), float(bar.open)) if bar.open > target_px else float(target_px)
                out.append(ExitIntent(pos.symbol, sell_qty, round(float(px), 2), "tp2"))
        return out

    def time_exit(self, pos: Position, bar: Bar) -> Optional[ExitIntent]:
        limit = pos.max_hold_days if pos.max_hold_days is not None else self.cfg.max_hold_days
        if pos.hold_days >= int(limit) and pos.qty > 0 and pos.available_qty > 0:
            locked = bar.low >= bar.limit_down() - 0.005 and bar.close <= bar.limit_down() + 0.005
            if locked:
                return None
            return ExitIntent(pos.symbol, pos.qty, float(bar.close), "time_stop")
        return None

    def update_trailing(self, pos: Position, bar: Bar) -> None:
        """收盘后更新 high_water / 保本 / 移动止损，供下一交易日使用。"""
        pos.hold_days += 1
        pos.high_water = max(pos.high_water, float(bar.high))
        if pos.tp1_done:
            pos.current_stop = max(pos.current_stop, round(pos.entry_price, 2))
        if pos.tp2_done:
            trail = pos.high_water - float(self.cfg.trailing_atr_mult) * max(pos.atr, 0.0)
            pos.current_stop = max(pos.current_stop, round(trail, 2))
