"""核心单元测试：费用、撮合、T+1、涨跌停、出场、TWR、指标。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pandas as pd
import pytest

from xq.config import ExitConfig, ExecutionConfig, Settings
from xq.domain import Bar, Order, Side
from xq.execution.broker import SimBroker
from xq.execution.costs import FeeModel
from xq.portfolio.accounting import TWRCalculator, aggregate_trade, close_trade_record
from xq.portfolio.exit_rules import ExitManager, ExitIntent, make_initial_stop
from xq.backtest.metrics import compute_metrics


def _bar(symbol="600001.SH", d=date(2024, 1, 2), o=10.0, h=10.5, l=9.8, c=10.2,
         pre=10.0, vol=1_000_000.0, st=False, susp=False):
    return Bar(symbol=symbol, date=d, open=o, high=h, low=l, close=c, pre_close=pre,
               volume=vol, is_st=st, suspended=susp)


def test_fee_model_commission_min_and_stamp_side():
    cfg = ExecutionConfig()
    fm = FeeModel(cfg)
    # 小额成交：佣金最低 5 元，印花税买入为 0
    b = fm.compute(Side.BUY, 10.0, 100)
    assert b.commission == Decimal("5.00")
    assert b.stamp_tax == Decimal("0.00")
    # 卖出含印花税
    s = fm.compute(Side.SELL, 10.0, 100)
    assert s.stamp_tax == Decimal("0.50")
    assert s.commission == Decimal("5.00")


def test_broker_buy_lot_and_t1_sell_block_then_release():
    cfg = ExecutionConfig(initial_cash=100_000.0, slippage_bps=0.0)
    b = SimBroker(cfg)
    bar = _bar()
    order = Order("o1", "600001.SH", Side.BUY, 150, date(2024, 1, 2), date(2024, 1, 2), stop_price=9.0)
    f = b.execute_open(order, bar)
    assert f is not None and f.qty == 100  # 整手向下取整
    pos = b.positions["600001.SH"]
    assert pos.available_qty == 0  # T+1：当日不可卖
    assert b.sell_at("600001.SH", 100, 10.3, date(2024, 1, 2), "test") is None
    b.start_of_day()  # 次日释放
    f2 = b.sell_at("600001.SH", 100, 10.3, date(2024, 1, 3), "test")
    assert f2 is not None and "600001.SH" not in b.positions


def test_limit_price_uses_raw_pre_close_in_adjusted_space():
    # 复权 pre_close=5.015，adj_scale=0.5 => 原始 pre_close=10.03
    b = _bar(o=5.015, h=5.2, l=4.95, c=5.015, pre=5.015)
    b = Bar(symbol=b.symbol, date=b.date, open=b.open, high=b.high, low=b.low, close=b.close,
            pre_close=b.pre_close, volume=b.volume, adj_scale=0.5)
    assert b.limit_up() == pytest.approx(5.515, abs=1e-6)
    assert b.limit_down() == pytest.approx(4.515, abs=1e-6)


def test_broker_limit_up_buy_rejected_and_limit_down_sell_blocked():
    cfg = ExecutionConfig(initial_cash=100_000.0, slippage_bps=0.0)
    b = SimBroker(cfg)
    # 主板一字涨停：开盘=high=11.00，买不进
    up = _bar(o=11.0, h=11.0, l=11.0, c=11.0, pre=10.0)
    order = Order("o2", "600001.SH", Side.BUY, 100, date(2024, 1, 2), date(2024, 1, 2), stop_price=10.0)
    assert b.execute_open(order, up) is None
    # 正常买入
    ok = b.execute_open(Order("o3", "600001.SH", Side.BUY, 100, date(2024, 1, 2), date(2024, 1, 2), stop_price=9.0),
                        _bar(d=date(2024, 1, 2)))
    assert ok is not None
    b.start_of_day()
    # 跌停封死：卖不出
    dn = _bar(d=date(2024, 1, 3), o=9.0, h=9.0, l=9.0, c=9.0, pre=10.0)
    assert b.execute_open(Order("o4", "600001.SH", Side.SELL, 100, date(2024, 1, 3), date(2024, 1, 3)), dn) is None
    assert "600001.SH" in b.positions


def test_make_initial_stop_clamped():
    cfg = ExitConfig(min_stop_pct=0.01, max_stop_pct=0.045, stop_atr_mult=1.2)
    # ATR 很小 -> 止损距离被下限 1% 夹住
    assert make_initial_stop(10.0, 0.01, cfg) == pytest.approx(9.90, abs=1e-9)
    # ATR 很大 -> 止损距离被上限 4.5% 夹住
    assert make_initial_stop(10.0, 1.0, cfg) == pytest.approx(9.55, abs=1e-9)


def test_exit_manager_stop_priority_over_target():
    cfg = ExitConfig(min_stop_pct=0.01, max_stop_pct=0.045, stop_atr_mult=1.2, tp1_r=1.0, tp2_r=2.0)
    from xq.domain import Position
    pos = Position(symbol="600001.SH", qty=300, available_qty=100, entry_date=date(2024, 1, 2),
                   entry_price=10.0, initial_stop=9.6, current_stop=9.6, atr=0.3,
                   rule_version="t", entry_reason="t", entry_fees=Decimal("0"), entry_qty=300)
    em = ExitManager(cfg)
    # 同一天既触及止损又触及止盈：保守按止损
    bar = _bar(o=10.0, h=11.0, l=9.5, c=10.8, pre=10.0)
    intents = em.intrabar_exits(pos, bar, allow_sell=True)
    assert intents and intents[0].reason == "stop_loss" and intents[0].qty == 300


def test_twr_ignores_external_flow():
    twr = TWRCalculator()
    assert twr.update(Decimal("100"), Decimal("0")) == 0.0
    r = twr.update(Decimal("110"), Decimal("0"))
    assert r == pytest.approx(0.10)
    r2 = twr.update(Decimal("120"), Decimal("10"))  # 前日 110 + 入金 10 = 120，不应算收益
    assert r2 == pytest.approx(0.0)
    assert twr.index == pytest.approx(1.10)


def test_metrics_from_small_equity_and_trades():
    from xq.domain import ClosedTrade
    rows = []
    eq = 100000.0
    for i, r in enumerate([0.01, -0.005, 0.02, 0.0]):
        eq *= 1 + r
        rows.append({"trade_date": date(2024, 1, 2) + timedelta(days=i), "equity": eq, "cash": eq,
                     "market_value": 0.0, "twr_index": 1.0, "benchmark_close": 100.0 * (1 + 0.001 * (i + 1))})
    trades = [
        ClosedTrade("t1", "A", "v1", date(2024, 1, 2), date(2024, 1, 3), 10.0, 10.5, 100,
                    Decimal("50"), 0.05, 1.0, 1, "tp1", Decimal("5")),
        ClosedTrade("t2", "B", "v1", date(2024, 1, 2), date(2024, 1, 4), 10.0, 9.8, 100,
                    Decimal("-20"), -0.02, -0.5, 2, "stop_loss", Decimal("5")),
    ]
    m = compute_metrics(pd.DataFrame(rows), trades)
    assert m.n_trades == 2
    assert m.win_rate == 0.5
    assert m.profit_factor == pytest.approx(50 / 20)
    assert m.independent_signal_days == 1
    assert m.benchmark_total_return == pytest.approx(100.4 / 100.1 - 1, abs=1e-9)
    assert m.excess_return is not None
