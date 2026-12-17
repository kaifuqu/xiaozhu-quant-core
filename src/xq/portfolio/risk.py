"""组合层风控：仓位上限、总仓位上限、持仓数、集中度、熔断与冷却。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Dict, List, Optional, Any


@dataclass
class RiskDecision:
    allowed: bool
    qty: int = 0
    reason: str = ""


@dataclass
class RiskState:
    peak_equity: Decimal = Decimal("0")
    day_start_equity: Decimal = Decimal("0")
    consecutive_losses: int = 0
    cooldown_until: Optional[date] = None
    halted: bool = False
    halt_reason: str = ""
    halt_days: int = 0
    halt_count: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "peak_equity": str(self.peak_equity), "day_start_equity": str(self.day_start_equity),
            "consecutive_losses": self.consecutive_losses,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "halted": self.halted, "halt_reason": self.halt_reason,
            "halt_days": self.halt_days, "halt_count": self.halt_count,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "RiskState":
        cu = d.get("cooldown_until")
        return cls(
            peak_equity=Decimal(str(d.get("peak_equity", "0"))),
            day_start_equity=Decimal(str(d.get("day_start_equity", "0"))),
            consecutive_losses=int(d.get("consecutive_losses", 0)),
            cooldown_until=date.fromisoformat(cu) if cu else None,
            halted=bool(d.get("halted", False)), halt_reason=str(d.get("halt_reason", "")),
            halt_days=int(d.get("halt_days", 0)), halt_count=int(d.get("halt_count", 0)),
        )


class RiskEngine:
    def __init__(self, cfg, initial_cash: float, calendar=None, min_stop_pct: float = 0.0):
        self.cfg = cfg
        self.calendar = calendar
        self.min_stop_pct = max(float(min_stop_pct), 0.0)
        self.state = RiskState(peak_equity=Decimal(str(initial_cash)),
                               day_start_equity=Decimal(str(initial_cash)))

    # ---------- 组合熔断 ----------
    def on_new_day(self, d: date, equity: Decimal) -> None:
        self.state.day_start_equity = equity
        # 熔断恢复：停机 N 个交易日后，以当前权益重置峰值，重新开始
        if self.state.halted:
            self.state.halt_days += 1
            resume_after = int(getattr(self.cfg, "halt_resume_after_days", 10))
            if self.state.halt_days >= resume_after:
                self.state.halted = False
                self.state.halt_days = 0
                self.state.halt_reason = ""
                self.state.consecutive_losses = 0
                self.state.peak_equity = equity
                return
            return
        if equity > self.state.peak_equity:
            self.state.peak_equity = equity
        if self.state.peak_equity > 0:
            dd = 1 - equity / self.state.peak_equity
            if dd >= Decimal(str(self.cfg.max_drawdown_stop)):
                self.halt(f"组合回撤 {dd:.2%} 触及熔断线 {self.cfg.max_drawdown_stop:.2%}")

    def halt(self, reason: str) -> None:
        if not self.state.halted:
            self.state.halted = True
            self.state.halt_days = 0
            self.state.halt_count += 1
            self.state.halt_reason = reason

    def check_day_loss(self, equity: Decimal) -> RiskDecision:
        if self.state.halted:
            return RiskDecision(False, 0, self.state.halt_reason or "组合已熔断")
        if self.state.day_start_equity > 0:
            loss = 1 - equity / self.state.day_start_equity
            if loss >= Decimal(str(self.cfg.max_daily_loss)):
                return RiskDecision(False, 0, f"单日亏损 {loss:.2%} 触及熔断")
        return RiskDecision(True, 0, "ok")

    def on_trade_closed(self, pnl: Decimal, d: date) -> None:
        if pnl < 0:
            self.state.consecutive_losses += 1
            if self.state.consecutive_losses >= self.cfg.cooldown_after_losses:
                days = int(self.cfg.cooldown_days)
                if self.calendar is not None:
                    self.state.cooldown_until = self.calendar.shift(d, days)
                else:
                    self.state.cooldown_until = d + timedelta(days=days)
        else:
            self.state.consecutive_losses = 0
            self.state.cooldown_until = None

    def in_cooldown(self, d: date) -> bool:
        return self.state.cooldown_until is not None and d <= self.state.cooldown_until

    # ---------- 单笔仓位 ----------
    def size_position(self, equity: Decimal, cash: Decimal, price: float, stop_price: float,
                      lot: int = 100, existing_market_value: Optional[Dict[str, Decimal]] = None,
                      industry: str = "", existing_industries: Optional[Dict[str, int]] = None) -> RiskDecision:
        """按 ATR 风险预算计算整手数量，并受单票/总仓位/现金/行业集中度约束。"""
        if self.state.halted:
            return RiskDecision(False, 0, self.state.halt_reason or "组合已熔断")
        price = float(price)
        stop_price = float(stop_price)
        if price <= 0:
            return RiskDecision(False, 0, "价格非法")
        industry = str(industry or "").strip()
        if industry and industry not in ("unknown", "index"):
            held = int((existing_industries or {}).get(industry, 0))
            if held >= int(self.cfg.max_industry_positions):
                return RiskDecision(False, 0, f"行业集中度上限拦截: {industry} 已持有 {held} 只")
        risk_per_share = max(price - stop_price, price * float(self.cfg_effective_min_stop()))
        risk_budget = float(equity) * float(self.cfg.risk_per_trade)
        qty = int(risk_budget // max(risk_per_share, 1e-9))
        # 单票上限
        max_value = float(equity) * float(self.cfg.max_single_weight)
        qty = min(qty, int(max_value // price))
        # 现金
        qty = min(qty, int(float(cash) // price))
        qty = (qty // lot) * lot
        if qty < lot:
            return RiskDecision(False, 0, "风险预算/资金不足一手")
        # 总仓位
        mv = sum((existing_market_value or {}).values(), Decimal("0.00"))
        total_after = float(mv) + qty * price
        limit = float(equity) * float(self.cfg.max_total_exposure)
        if total_after > limit:
            remain = max(limit - float(mv), 0.0)
            qty = int(remain // price) // lot * lot
            if qty < lot:
                return RiskDecision(False, 0, "总仓位上限拦截")
        return RiskDecision(True, qty, "ok")

    def cfg_effective_min_stop(self) -> float:
        return float(self.min_stop_pct)
