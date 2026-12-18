"""Tushare 适配器离线测试：QFQ、字段、状态覆盖、限流构造与基准补齐。"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from xq.config import UniverseConfig
from xq.data.contract import evaluate_data_contract
from xq.data.provider import TushareProvider
from xq.data.universe import attach_index_membership, filter_universe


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

    def index_weight(self, **kwargs):
        self._record("index_weight", kwargs)
        if "202401" in str(kwargs.get("start_date", "")):
            return pd.DataFrame([
                {"trade_date": "20240131", "con_code": "000001.SZ", "weight": 1.0},
                {"trade_date": "20240131", "con_code": "600000.SH", "weight": 2.0},
            ])
        if "202402" in str(kwargs.get("start_date", "")):
            return pd.DataFrame([
                {"trade_date": "20240229", "con_code": "000001.SZ", "weight": 1.0},
            ])
        return pd.DataFrame()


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


def test_tushare_pit_membership_monthly_and_next_trading_day():
    pro = _FakePro()
    provider = TushareProvider(token="test", index_code="000300.SH", adj_policy="qfq",
                               calls_per_minute=10**9, pro=pro)
    snaps = provider.fetch_index_members("000300.SH", date(2024, 1, 2), date(2024, 2, 29))
    assert {d for d in snaps["as_of"]} == {date(2024, 1, 31), date(2024, 2, 29)}
    index_calls = [kw for name, kw in pro.calls if name == "index_weight"]
    assert len(index_calls) == 2
    assert all(kw.get("index_code") == "399300.SZ" for kw in index_calls)

    rows = []
    for d in (date(2024, 1, 31), date(2024, 2, 1), date(2024, 3, 1)):
        for sym in ("000001.SZ", "600000.SH"):
            rows.append({"trade_date": d, "symbol": sym, "open": 10.0, "high": 10.5,
                         "low": 9.8, "close": 10.0})
    mapped = attach_index_membership(pd.DataFrame(rows), snaps)
    jan = mapped[mapped["trade_date"] == date(2024, 1, 31)]
    feb = mapped[mapped["trade_date"] == date(2024, 2, 1)]
    mar = mapped[mapped["trade_date"] == date(2024, 3, 1)]
    assert not jan["in_index"].any()
    assert feb.set_index("symbol")["in_index"].to_dict() == {"000001.SZ": True, "600000.SH": True}
    assert mar.set_index("symbol")["in_index"].to_dict() == {"000001.SZ": True, "600000.SH": False}
    cfg = UniverseConfig(min_market_cap=0, min_listing_days=0, min_price=0,
                         exclude_st=False, exclude_suspended=False)
    filtered, stats = filter_universe(mar, cfg)
    assert filtered["symbol"].tolist() == ["000001.SZ"]
    assert stats.rejected["index_membership"] == 1


def test_tushare_historical_st_and_industry_are_asof():
    pro = _FakePro()
    pro.namechange = lambda **kwargs: pd.DataFrame([
        {"ts_code": "000001.SZ", "name": "*ST测试", "start_date": "20240101", "end_date": "20240102"},
        {"ts_code": "000001.SZ", "name": "平安银行", "start_date": "20240103", "end_date": None},
    ])
    pro.index_member_all = lambda **kwargs: pd.DataFrame([
        {"ts_code": "000001.SZ", "l1_name": "旧行业", "in_date": "20200101", "out_date": "20240102"},
        {"ts_code": "000001.SZ", "l1_name": "银行", "in_date": "20240103", "out_date": None},
    ])
    provider = TushareProvider(token="test", index_code="000300.SH", adj_policy="qfq",
                               calls_per_minute=10**9, pro=pro)
    df = provider.fetch(date(2024, 1, 2), date(2024, 1, 3), ["000001.SZ"])
    stock = df[df["symbol"] == "000001.SZ"].sort_values("trade_date")
    assert stock["is_st"].tolist() == [True, False]
    assert stock["industry"].tolist() == ["旧行业", "银行"]
    prov = df.attrs["provenance"]
    assert prov["st_source"] == "historical_pit"
    assert prov["industry_source"] == "historical_pit"
    contract = evaluate_data_contract(df, "tushare", "000300.SH", adj_policy="qfq", provenance=prov)
    assert not any("ST 状态来源" in w for w in contract["warnings"])
    assert not any("行业分类来源" in w for w in contract["warnings"])


def test_tushare_data_contract_passes_with_stock_and_benchmark():
    pro = _FakePro()
    provider = TushareProvider(token="test", index_code="000300.SH", adj_policy="qfq",
                               calls_per_minute=10**9, pro=pro)
    df = provider.fetch(date(2024, 1, 2), date(2024, 1, 3), ["000001.SZ"])
    contract = evaluate_data_contract(df, "tushare", "000300.SH", adj_policy="qfq")
    assert contract["passed"], contract["issues"]
    assert contract["benchmark_days"] == 2
