"""核心数据契约：所有层之间只通过这些不可变/半不可变对象交互。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, List, Optional


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True)
class Bar:
    """日线行情（唯一行情口径）。价格单位：元；成交额：元。"""

    symbol: str
    date: date
    open: float
    high: float
    low: float
    close: float
    pre_close: float
    volume: float = 0.0
    amount: float = 0.0
    turnover_rate: float = 0.0
    market_cap: float = 0.0
    is_st: bool = False
    suspended: bool = False
    listing_days: int = 9999
    industry: str = "unknown"
    adj_scale: float = 1.0

    def limit_pct(self) -> float:
        """按板块与 ST 状态给出涨跌停幅度。"""
        s = self.symbol.upper()
        if self.is_st:
            # 科创/创业板 ST 仍按 20% 注册制幅度
            if s.startswith("688") or s.startswith("300") or s.startswith("301"):
                return 0.20
            if s.startswith("8") or s.startswith("4"):
                return 0.30
            return 0.05
        if s.startswith("688") or s.startswith("300") or s.startswith("301"):
            return 0.20
        if s.startswith("8") or s.startswith("4"):
            return 0.30
        return 0.10

    def _raw_limit_price(self, direction: float) -> float:
        """先按不复权价计算交易所涨跌停，再换算回复权价格。"""
        scale = self.adj_scale if self.adj_scale and self.adj_scale > 0 else 1.0
        raw_pre_close = self.pre_close / scale
        raw_limit = round(raw_pre_close * (1.0 + direction * self.limit_pct()), 2)
        return round(raw_limit * scale, 4)

    def limit_up(self) -> float:
        return self._raw_limit_price(1.0)

    def limit_down(self) -> float:
        return self._raw_limit_price(-1.0)


@dataclass(frozen=True)
class Signal:
    """策略输出：仅表达“开仓意图”，出场由统一的 ExitManager 负责。"""

    symbol: str
    date: date
    rule_version: str
    reason: str
    close: float
    atr: float
    stop_price: float
    score: float = 0.0
    max_hold_days: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)
    industry: str = ""


@dataclass(frozen=True)
class Evidence:
    """可审计的证据：信号/决策必须携带，事后可对账。"""

    rule_version: str
    config_hash: str
    code_version: str
    features: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Order:
    order_id: str
    symbol: str
    side: Side
    qty: int
    created_date: date
    execute_date: date
    reason: str = ""
    rule_version: str = ""
    stop_price: float = 0.0
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Fill:
    order_id: str
    symbol: str
    side: Side
    qty: int
    price: float
    date: date
    commission: Decimal = Decimal("0")
    stamp_tax: Decimal = Decimal("0")
    transfer_fee: Decimal = Decimal("0")
    reason: str = ""

    @property
    def gross(self) -> Decimal:
        return Decimal(str(self.price)) * self.qty

    @property
    def total_fee(self) -> Decimal:
        return self.commission + self.stamp_tax + self.transfer_fee

    @property
    def cash_delta(self) -> Decimal:
        """对现金的影响：买入为负，卖出为正（已扣费）。"""
        if self.side is Side.BUY:
            return -(self.gross + self.total_fee)
        return self.gross - self.total_fee


@dataclass
class Position:
    symbol: str
    qty: int
    available_qty: int
    entry_date: date
    entry_price: float
    initial_stop: float
    current_stop: float
    atr: float
    rule_version: str
    entry_reason: str
    entry_fees: Decimal = Decimal("0")
    realized_pnl: Decimal = Decimal("0")
    realized_fees: Decimal = Decimal("0")
    high_water: float = 0.0
    tp1_done: bool = False
    tp2_done: bool = False
    entry_qty: int = 0
    legs: List[Dict[str, Any]] = field(default_factory=list)
    hold_days: int = 0
    max_hold_days: Optional[int] = None
    sell_fills: List[Any] = field(default_factory=list)
    industry: str = "unknown"
    entry_meta: Dict[str, Any] = field(default_factory=dict)

    @property
    def r_unit(self) -> float:
        return max(self.entry_price - self.initial_stop, 1e-9)

    @property
    def weight_basis(self) -> float:
        return self.entry_price * self.entry_qty


@dataclass
class ClosedTrade:
    trade_id: str
    symbol: str
    rule_version: str
    entry_date: date
    exit_date: date
    entry_price: float
    avg_exit_price: float
    qty: int
    pnl: Decimal
    pnl_pct: float
    r_multiple: float
    hold_days: int
    exit_reason: str
    fees: Decimal
    legs: List[Dict[str, Any]] = field(default_factory=list)
    entry_reason: str = ""
    entry_stop: Optional[float] = None
    entry_atr: Optional[float] = None
    entry_industry: str = ""
    max_hold_days: Optional[int] = None
    entry_meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class EquityPoint:
    date: date
    cash: Decimal
    market_value: Decimal
    equity: Decimal
    benchmark_close: Optional[float] = None
    flow: Decimal = Decimal("0")
    twr_index: float = 1.0
