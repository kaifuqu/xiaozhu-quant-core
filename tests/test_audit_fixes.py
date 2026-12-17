"""审计修复回归测试：交易日历、非交易日数据、印花税分界、股票池接入引擎、store 全列校验。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pandas as pd
import pytest

from xq.calendar import TradingCalendar
from xq.config import ExitConfig, ExecutionConfig, Settings, load_settings
from xq.data.store import ParquetStore
from xq.data.validate import validate_bars
from xq.domain import Side, Signal
from xq.errors import DataError
from xq.execution.costs import FeeModel
from xq.backtest.runner import run_backtest
from xq.strategies.base import Strategy, StrategyContext


def test_calendar_covers_2022_and_2024_spring_festival():
    cal = TradingCalendar()
    for d in ("2022-01-31", "2022-02-01", "2022-10-03", "2022-10-04", "2024-02-09"):
        assert not cal.is_trading_day(d), d
    assert cal.is_trading_day("2022-01-04")
    assert cal.is_out_of_range(date(2027, 1, 1)) is True
    assert cal.is_out_of_range(date(2022, 1, 4)) is False


def test_validate_flags_non_trading_day_as_error():
    rows = [{
        "symbol": "600001.SH", "trade_date": date(2022, 2, 1),
        "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2,
        "pre_close": 10.0, "volume": 1000.0,
    }]
    report = validate_bars(pd.DataFrame(rows))
    assert not report.ok
    assert any(i.code == "NON_TRADING_DAY" and i.severity == "ERROR" for i in report.issues)


def test_stamp_tax_rate_changes_on_2023_08_28():
    fm = FeeModel(ExecutionConfig())
    old = fm.compute(Side.SELL, 10.0, 1000, trade_date=date(2022, 1, 4))
    new = fm.compute(Side.SELL, 10.0, 1000, trade_date=date(2023, 9, 1))
    assert old.stamp_tax == Decimal("10.00")
    assert new.stamp_tax == Decimal("5.00")


def test_store_checksum_covers_all_columns(tmp_path):
    store = ParquetStore(tmp_path / "data")
    day = pd.DataFrame([{
        "symbol": "600001.SH", "trade_date": date(2024, 1, 2), "open": 10.0, "high": 10.5,
        "low": 9.8, "close": 10.2, "pre_close": 10.0, "volume": 1000.0, "amount": 10200.0,
        "turnover_rate": 1.0, "market_cap": 1.3e10, "is_st": False, "suspended": False,
        "listing_days": 500, "industry": "tech",
    }])
    store.write_bars(day)
    changed = day.copy()
    changed.loc[0, "open"] = 10.01  # 只改 open，旧实现会误判为同数据
    with pytest.raises(DataError):
        store.write_bars(changed)


class _AllUniverseStrategy(Strategy):
    """把当日股票池里每个标的都发一个信号，用于验证引擎是否真的接入股票池。"""

    from xq.strategies.base import StrategyMeta
    meta = StrategyMeta(name="all_universe", rule_version="au_v1", hypothesis="test", max_params=0)

    @classmethod
    def default_params(cls):
        return {}

    def generate_signals(self, as_of, history, context):
        return [Signal(symbol=s, date=as_of, rule_version=self.rule_version, reason="test",
                       close=float(history[s]["close"].iloc[-1]), atr=0.2, stop_price=0.0)
                for s in context.universe]


def _make_bars() -> pd.DataFrame:
    symbols = ["600001.SH", "600002.SH", "600003.SH", "600004.SH", "000300.SH"]
    rows = []
    for i, d in enumerate([date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)]):
        for s in symbols:
            close = 10.0
            rows.append({
                "symbol": s, "trade_date": d, "open": close, "high": close + 0.2,
                "low": close - 0.2, "close": close, "pre_close": close, "volume": 1e6,
                "amount": 1e7, "turnover_rate": 1.0,
                "market_cap": 5e10 if s != "600003.SH" else 1e8,
                "is_st": s == "600002.SH", "suspended": s == "600004.SH",
                "listing_days": 500, "industry": "tech",
            })
    return pd.DataFrame(rows)


def test_engine_applies_universe_filter_to_signals():
    settings = load_settings()
    settings.paths.data_dir = str(Path_temp := __import__("tempfile").mkdtemp())
    settings.execution = ExecutionConfig(initial_cash=1_000_000.0, slippage_bps=0.0)
    settings.risk.max_positions = 5
    result = run_backtest(settings, _make_bars(), _AllUniverseStrategy(), "000300.SH")
    signal_symbols = {s.symbol for s in result.signals}
    assert "600001.SH" in signal_symbols
    assert "600002.SH" not in signal_symbols  # ST
    assert "600003.SH" not in signal_symbols  # 小市值
    assert "600004.SH" not in signal_symbols  # 停牌
