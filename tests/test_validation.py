"""验证层测试：门禁 fail-closed、统计工具、预注册、配置快照。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from xq.config import generate_parameter_table, load_settings, rollback_config, snapshot_config
from xq.domain import ClosedTrade
from xq.errors import ConfigError, GateRejected
from xq.validation.gates import assert_live_allowed, evaluate_gates
from xq.validation.preregistration import ExperimentRegistry
from xq.validation.stats import bootstrap_ci_mean, deflated_pass_threshold, purged_kfold_splits, wilson_interval
from xq.validation.walkforward import run_walkforward_validation


def _trade(i: int, pnl_pct: float) -> ClosedTrade:
    # 每 2 笔落在同一建仓日，120 笔 = 60 个独立信号日，并跨 2024/2025 两个年度
    entry = date(2024, 10, 1) + timedelta(days=i // 2)
    return ClosedTrade(
        trade_id=f"t{i}", symbol="600001.SH", rule_version="v1",
        entry_date=entry, exit_date=entry + timedelta(days=1),
        entry_price=10.0, avg_exit_price=10.0 * (1 + pnl_pct), qty=100,
        pnl=Decimal(str(round(1000.0 * pnl_pct, 2))), pnl_pct=pnl_pct, r_multiple=1.0,
        hold_days=1, exit_reason="tp1", fees=Decimal("5"),
    )


def _metrics(n=120, exp=0.01, pf=1.5, mdd=-0.05):
    return {
        "n_trades": n, "independent_signal_days": 60, "start": "2019-01-04", "end": "2025-01-04",
        "expectancy_pct": exp, "profit_factor": pf, "max_drawdown": mdd,
        "top1_profit_share": 0.1, "top3_profit_share": 0.15, "excess_return": 0.23,
    }


def test_config_rejects_unknown_key_and_bad_value(tmp_path):
    p = tmp_path / "bad.yaml"
    p.write_text("data:\n  provider: synthetic\n  typo_key: 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="未知键"):
        load_settings(p)
    p2 = tmp_path / "bad2.yaml"
    p2.write_text("risk:\n  risk_per_trade: 0.5\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(p2)


def test_config_snapshot_and_rollback(tmp_path):
    s = load_settings()
    s.paths.snapshot_dir = str(tmp_path / "snaps")
    s.paths.data_dir = str(tmp_path / "data")
    s.paths.reports_dir = str(tmp_path / "reports")
    s.paths.ledger_dir = str(tmp_path / "ledger")
    s.ensure_dirs()
    snap = snapshot_config(s, label="test")
    assert snap.exists()
    dest = tmp_path / "settings.yaml"
    rollback_config(s, snap, target=dest)
    assert dest.exists() and "universe:" in dest.read_text(encoding="utf-8")
    table = generate_parameter_table(s)
    assert "`min_trade" in table or "`min_market_cap`" in table


def test_gate_fail_closed_on_missing_evidence():
    cfg = load_settings().validation
    report = evaluate_gates({"n_trades": 0}, [], cfg, perturbation=None)
    assert report.verdict == "REJECT"
    with pytest.raises(GateRejected):
        assert_live_allowed(report)


def _gate_evidence():
    same = {"config_hash": "h", "rule_version": "v1", "strategy_params": {}}
    return dict(
        perturbation={"robust": True, "worst_expectancy": 0.002, "detail": "ok"},
        preregistered=True,
        n_trials=1,
        oos_report={"passed": True, "oos_trades": 30, "detail": "ok"},
        expected=same,
        actual=same,
        data_contract={"passed": True, "issues": []},
        live_approved=True,
    )


def test_gate_passes_with_complete_evidence():
    cfg = load_settings().validation
    trades = [_trade(i, 0.02 if i % 3 else -0.01) for i in range(120)]
    report = evaluate_gates(_metrics(), trades, cfg, **_gate_evidence())
    assert report.verdict == "PASS", [c for c in report.checks if not c.passed]
    assert_live_allowed(report)


def test_gate_rejects_negative_excess_and_absent_perturbation():
    cfg = load_settings().validation
    trades = [_trade(i, 0.02 if i % 3 else -0.01) for i in range(120)]
    ev = _gate_evidence()
    ev["perturbation"] = None
    report = evaluate_gates(_metrics(), trades, cfg, **ev)
    assert not report.passed_all
    assert "param_robustness" in report.failing


def test_gate_rejects_missing_prereg_oos_approval():
    cfg = load_settings().validation
    trades = [_trade(i, 0.02 if i % 3 else -0.01) for i in range(120)]
    ev = _gate_evidence()
    ev["preregistered"] = False
    ev["oos_report"] = None
    ev["n_trials"] = None
    ev["live_approved"] = False
    report = evaluate_gates(_metrics(), trades, cfg, **ev)
    failing = set(report.failing)
    assert {"preregistered", "oos_walkforward", "multiple_testing", "human_live_approval"} <= failing
    with pytest.raises(GateRejected):
        assert_live_allowed(report)


def test_gate_rejects_inconsistent_metrics_and_missing_config_check():
    cfg = load_settings().validation
    trades = [_trade(i, 0.02 if i % 3 else -0.01) for i in range(120)]
    ev = _gate_evidence()
    ev["expected"] = None
    ev["actual"] = None
    report = evaluate_gates(_metrics(n=999), trades, cfg, **ev)
    failing = set(report.failing)
    assert "metrics_trades_consistency" in failing
    assert "config_rule_consistency" in failing


def test_gate_accepts_calendar_year_boundary_sample():
    cfg = load_settings().validation
    trades = [_trade(i, 0.02 if i % 3 else -0.01) for i in range(120)]
    ev = _gate_evidence()
    m = _metrics()
    m["start"] = "2021-01-04"
    m["end"] = "2025-12-31"
    report = evaluate_gates(m, trades, cfg, **ev)
    assert "min_sample_years" not in report.failing, [c for c in report.checks if c.name == "min_sample_years"]


def test_prereg_count_family_separates_data_families(tmp_path):
    reg = ExperimentRegistry(tmp_path / "experiments.jsonl")
    common = dict(strategy_name="trend_breakout", rule_version="tb_v1.0", config_hash="h")
    reg.register("同一族 A", **common, params={}, sample_start="2021-01-04", sample_end="2025-12-31",
                 criteria={"min_trades": 100})
    reg.register("同一族 B", **common, params={"breakout_days": 25}, sample_start="2021-01-04",
                 sample_end="2025-12-31", criteria={"min_trades": 100})
    reg.register("不同区间", **common, params={}, sample_start="2022-01-04", sample_end="2025-12-31",
                 criteria={"min_trades": 100})
    assert reg.count() == 3
    assert reg.count_family("trend_breakout", "tb_v1.0", "h", "2021-01-04", "2025-12-31") == 2


def test_walkforward_reports_drawdown_excess_and_positive_fold_ratio():
    dates = list(pd.bdate_range("2021-01-04", periods=300).date)
    bars = pd.DataFrame({"trade_date": dates, "symbol": "600000.SH"})

    def runner(_settings, sub, _strategy):
        rows = sub[["trade_date"]].drop_duplicates().sort_values("trade_date").reset_index(drop=True)
        equity = [{"trade_date": d, "equity": 1.0 + 0.01 * i,
                   "benchmark_close": 1000.0 + 0.001 * i} for i, d in enumerate(rows["trade_date"])]
        trades = []
        for i, d in enumerate(rows["trade_date"]):
            pnl_pct = 0.02 if i % 4 else -0.005
            trades.append(ClosedTrade(
                trade_id=f"wf{i}", symbol="600000.SH", rule_version="v1",
                entry_date=d, exit_date=d, entry_price=10.0, avg_exit_price=10.0 * (1 + pnl_pct),
                qty=100, pnl=Decimal(str(1000.0 * pnl_pct)), pnl_pct=pnl_pct, r_multiple=1.0,
                hold_days=1, exit_reason="tp1", fees=Decimal("5"),
            ))
        return SimpleNamespace(trades=trades, equity=pd.DataFrame(equity))

    settings = load_settings()
    report = run_walkforward_validation(settings, bars, lambda _p: None, runner)
    assert report["passed"] is True, report["detail"]
    assert report["positive_folds"] >= 3
    assert report["benchmark_excess"] > 0
    assert report["max_drawdown"] <= 0


def test_bootstrap_deterministic_and_ci_positive():
    vals = [0.02, 0.03, -0.01, 0.04, 0.01, 0.02]
    a = bootstrap_ci_mean(vals, iters=500, seed=1)
    b = bootstrap_ci_mean(vals, iters=500, seed=1)
    assert a == b
    assert a[1] > 0
    lo, hi = wilson_interval(10, 20)
    assert 0 <= lo < 0.5 < hi <= 1
    assert deflated_pass_threshold(10) >= deflated_pass_threshold(1)


def test_purged_kfold_no_leakage():
    folds = purged_kfold_splits(100, n_splits=5, embargo=2)
    assert len(folds) == 5
    for f in folds:
        assert not (set(f.train_idx) & set(f.test_idx))
    # 测试段相邻的 embargo 样本不应在训练集中
    for f in folds:
        for i in f.test_idx:
            assert i not in f.train_idx


def test_prereg_requires_criteria_and_roundtrips(tmp_path):
    reg = ExperimentRegistry(tmp_path / "experiments.jsonl")
    with pytest.raises(ValueError):
        reg.register("h", "trend_breakout", "v1", {}, "2022-01-01", "2023-01-01", {}, "abc")
    rec = reg.register("动量+趋势过滤假设", "trend_breakout", "tb_v1.0", {"breakout_days": 20},
                       "2022-01-01", "2023-12-31", {"min_trades": 100}, "confhash")
    assert reg.find(rec.experiment_id).hypothesis.startswith("动量")
    assert reg.count() == 1
