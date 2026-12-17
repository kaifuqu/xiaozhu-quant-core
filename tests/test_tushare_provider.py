"""Tushare 适配器离线测试：QFQ、字段、状态覆盖、限流构造与基准补齐。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from xq.data.contract import evaluate_data_contract
from xq.data.provider import TushareProvider


class _FakePro:
    def __init__(self):
        self.calls = []

    def _record(self, name, kwargs):
        self.calls.append((name, kwargs))

    def stock_basic(self, **kwargs):
        self._record("stock_basic", kwargs)
        status = kwargs.get("list_status")
        if status == "L":
            return pd.DataFrame([{
                "ts_code": "000001.SZ", "symbol": "000001", "name": "平安银行",
                "area": "深圳", "industry": "银行", "market": "主板", "exchange": "SZSE",
                "list_date": "19910403", "delist_date": None, "list_status": "L", "is_hs": "N",
            }])
        return pd.DataFrame(columns=["ts_code", "symbol", "name", "area", "industry",
                                     "market", "exchange", "list_date", "delist_date",
                                     "list_status", "is_hs"])

    def daily(self, **kwargs):
        self._record("daily", kwargs)
        if kwargs.get("ts_code") != "000001.SZ":
            return pd.DataFrame()
        return pd.DataFrame([
            {"ts_code": "000001.SZ", "trade_date": "20240102", "open": 10.0, "high": 10.5,
             "low": 9.8, "close": 10.0, "pre_close": 9.8, "change": 0.2, "pct_chg": 2.0,
             "vol": 1000.0, "amount": 1000.0},
            {"ts_code": "000001.SZ", "trade_date": "20240103", "open": 10.0, "high": 10.6,
             "low": 9.9, "close": 10.0, "pre_close": 10.0, "change": 0.0, "pct_chg": 0.0,
             "vol": 1200.0, "amount": 1200.0},
        ])

    def adj_factor(self, **kwargs):
        self._record("adj_factor", kwargs)
        if kwargs.get("ts_code") not in (None, "000001.SZ"):
            return pd.DataFrame()
        return pd.DataFrame([
            {"ts_code": "000001.SZ", "trade_date": "20240102", "adj_factor": 1.0},
            {"ts_code": "000001.SZ", "trade_date": "20240103", "adj_factor": 2.0},
        ])

    def daily_basic(self, **kwargs):
        self._record("daily_basic", kwargs)
        if kwargs.get("ts_code") not in (None, "000001.SZ"):
            return pd.DataFrame()
        return pd.DataFrame([
            {"ts_code": "000001.SZ", "trade_date": "20240102", "total_mv": 100000.0,
             "circ_mv": 80000.0, "turnover_rate": 1.5, "turnover_rate_f": 1.8,
             "volume_ratio": 1.1, "limit_status": 0},
            {"ts_code": "000001.SZ", "trade_date": "20240103", "total_mv": 200000.0,
             "circ_mv": 160000.0, "turnover_rate": 2.0, "turnover_rate_f": 2.4,
             "volume_ratio": 1.2, "limit_status": 1},
        ])

    def index_daily(self, **kwargs):
        self._record("index_daily", kwargs)
        return pd.DataFrame([
            {"ts_code": "000300.SH", "trade_date": "20240102", "open": 3000.0, "high": 3010.0,
             "low": 2990.0, "close": 3000.0, "pre_close": 2990.0, "change": 10.0,
             "pct_chg": 0.33, "vol": 1.0, "amount": 1.0},
            {"ts_code": "000300.SH", "trade_date": "20240103", "open": 3000.0, "high": 3020.0,
             "low": 2995.0, "close": 3010.0, "pre_close": 3000.0, "change": 10.0,
             "pct_chg": 0.33, "vol": 1.0, "amount": 1.0},
        ])

    def trade_cal(self, **kwargs):
        self._record("trade_cal", kwargs)
        return pd.DataFrame([{"cal_date": "20240102", "is_open": 1},
                             {"cal_date": "20240103", "is_open": 1}])


def test_tushare_qfq_fields_and_benchmark():
    pro = _FakePro()
    provider = TushareProvider(token="test", index_code="000300.SH", adj_policy="qfq",
                               calls_per_minute=10**9, pro=pro)
    df = provider.fetch(date(2024, 1, 2), date(2024, 1, 3), ["000001.SZ"])
    stock = df[df["symbol"] == "000001.SZ"].sort_values("trade_date")
    assert len(stock) == 2
    assert stock["close"].tolist() == [5.0, 10.0]  # qfq 以区间最新因子归一
    assert stock["pre_close"].tolist() == [4.9, 5.0]
    assert stock["adj_factor"].tolist() == [1.0, 2.0]
    assert stock["market_cap"].tolist() == [1_000_000_000.0, 2_000_000_000.0]
    assert stock["is_st"].tolist() == [False, False]
    assert stock["industry"].tolist() == ["银行", "银行"]
    assert (stock["listing_days"] > 10000).all()
    assert "000300.SH" in set(df["symbol"])
    assert set(["symbol", "trade_date", "open", "high", "low", "close", "pre_close",
                "volume", "amount", "turnover_rate", "market_cap", "is_st", "suspended",
                "listing_days", "industry", "adj_factor"]).issubset(df.columns)


def test_tushare_stock_basic_covers_all_statuses():
    pro = _FakePro()
    provider = TushareProvider(token="test", index_code="000300.SH", adj_policy="qfq",
                               calls_per_minute=10**9, pro=pro)
    provider.fetch(date(2024, 1, 2), date(2024, 1, 3), ["000001.SZ"])
    statuses = {kw.get("list_status") for name, kw in pro.calls if name == "stock_basic"}
    assert statuses == {"L", "P", "D", "G", "UN"}


def test_tushare_data_contract_passes_with_stock_and_benchmark():
    pro = _FakePro()
    provider = TushareProvider(token="test", index_code="000300.SH", adj_policy="qfq",
                               calls_per_minute=10**9, pro=pro)
    df = provider.fetch(date(2024, 1, 2), date(2024, 1, 3), ["000001.SZ"])
    contract = evaluate_data_contract(df, "tushare", "000300.SH", adj_policy="qfq")
    assert contract["passed"], contract["issues"]
    assert contract["benchmark_days"] == 2
