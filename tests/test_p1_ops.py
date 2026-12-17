"""P1 回归：预注册时间/区间/criteria、health 新鲜度、ledger 链式摘要。"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from xq.config import DataConfig, PathsConfig, Settings
from xq.ledger import JsonlLedger
from xq.monitor import health as health_mod
from xq.monitor import run_health_checks
from xq.strategies.trend_breakout import TrendBreakoutStrategy
from xq.validation.preregistration import ExperimentRegistry


def _criteria():
    return {"min_trades": 100, "min_independent_days": 30,
            "min_sample_years": 5.0, "min_profit_factor": 1.3,
            "yearly_min_trades": 10}


def test_preregistration_requires_time_interval_and_criteria(tmp_path):
    reg = ExperimentRegistry(tmp_path / "experiments.jsonl")
    rec = reg.register("test hypothesis", "trend_breakout", "tb_v1.0", {},
                       "2021-01-04", "2025-12-31", _criteria(), "confighash")
    future = (datetime.fromisoformat(rec.created_at) + timedelta(seconds=1)).isoformat()
    ok, detail = reg.validate_for_backtest("tb_v1.0", "confighash", "2021-01-04", "2025-12-31",
                                           _criteria(), run_at=future)
    assert ok, detail
    assert not reg.validate_for_backtest(
        "tb_v1.0", "confighash", "2020-01-01", "2025-12-31", _criteria(), run_at=future)[0]
    assert not reg.validate_for_backtest(
        "tb_v1.0", "confighash", "2021-01-04", "2025-12-31",
        {**_criteria(), "min_trades": 50}, run_at=future)[0]
    past = (datetime.fromisoformat(rec.created_at) - timedelta(seconds=1)).isoformat()
    assert not reg.validate_for_backtest(
        "tb_v1.0", "confighash", "2021-01-04", "2025-12-31", _criteria(), run_at=past)[0]


def _tmp_settings(tmp_path, provider="synthetic"):
    return Settings(
        paths=PathsConfig(data_dir=str(tmp_path / "data"), reports_dir=str(tmp_path / "reports"),
                          ledger_dir=str(tmp_path / "ledger"), snapshot_dir=str(tmp_path / "snap")),
        data=DataConfig(provider=provider),
    )


def test_health_freshness_uses_latest_trading_day_and_passed_settings(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("不应读取默认配置")
    monkeypatch.setattr(health_mod, "load_settings", _boom)

    settings = _tmp_settings(tmp_path)
    settings.ensure_dirs()
    (settings.data_dir / "bars_manifest.json").write_text(
        json.dumps({"partitions": {"2024-01-02": {"rows": 1}}}), encoding="utf-8")

    report = run_health_checks(settings, as_of=date(2024, 3, 1))
    config_check = next(c for c in report.checks if c.name == "config")
    fresh = next(c for c in report.checks if c.name == "data_freshness")
    assert config_check.status == "OK"
    assert fresh.status == "FAIL"  # 2024-01-02 距 2024-03-01 已远超 2 个交易日
    assert "最新分区 2024-01-02" in fresh.detail


def test_ledger_detects_tail_truncation(tmp_path):
    ledger = JsonlLedger(tmp_path / "audit.jsonl")
    ledger.append("a", {"x": 1})
    ledger.append("b", {"y": 2})
    assert ledger.verify_chain()
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    ledger.path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    assert not ledger.verify_chain()
    with pytest.raises(ValueError):
        ledger.append("c", {"z": 3})


def test_ledger_recovers_anchor_lag_after_crash(tmp_path):
    ledger = JsonlLedger(tmp_path / "audit.jsonl")
    first = ledger.append("a", {"x": 1})
    ledger.append("b", {"y": 2})
    # 模拟：记录已落盘，但进程在推进 .head 前崩溃
    ledger.head_path.write_text(json.dumps({"seq": first["seq"], "digest": first["digest"]}),
                                encoding="utf-8")
    third = ledger.append("c", {"z": 3})
    assert third["seq"] == 3
    assert ledger.verify_chain()


def test_trend_precompute_features_are_causal():
    dates = pd.bdate_range("2022-01-04", periods=180).date
    close = [10.0 + i * 0.02 for i in range(len(dates))]
    base = pd.DataFrame({
        "trade_date": dates,
        "close": close,
        "open": [x * 0.999 for x in close],
        "high": [x * 1.01 for x in close],
        "low": [x * 0.99 for x in close],
        "volume": [1_000_000.0 + i * 1000 for i in range(len(dates))],
    })
    strategy = TrendBreakoutStrategy()
    prepared = strategy.prepare_history({"600000.SH": base})["600000.SH"]
    mutated = base.copy()
    mutated.loc[150:, ["open", "high", "low", "close"]] *= 10.0
    mutated.loc[150:, "volume"] *= 50.0
    prepared_mutated = strategy.prepare_history({"600000.SH": mutated})["600000.SH"]
    cols = ["tb_ma20", "tb_ma60", "tb_roc", "tb_prior_high", "tb_vol_ma20",
            "tb_atr14", "tb_regime_ma", "tb_regime_ma_prev4"]
    pd.testing.assert_frame_equal(prepared.loc[:149, cols].reset_index(drop=True),
                                  prepared_mutated.loc[:149, cols].reset_index(drop=True))
    assert pd.notna(prepared["tb_ma60"].iloc[100])
    assert pd.notna(prepared["tb_atr14"].iloc[100])
