"""walk-forward 切分与参数扰动稳健性检查。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Dict, Iterable, List, Mapping, Tuple

import numpy as np
import pandas as pd

from xq.config import Settings


@dataclass(frozen=True)
class WalkForwardFold:
    fold: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date


def make_walkforward_folds(dates: Iterable[date], n_folds: int = 5, train_ratio: float = 0.6,
                           anchored: bool = False) -> List[WalkForwardFold]:
    """把交易日序列切成 n_folds 个滚动（或锚定）样本外折。

    - 每个折的 train 段严格早于 test 段，且 test 段之后不与训练重叠；
    - anchored=True 时训练起点固定，训练窗逐折扩张；否则为滚动训练窗。
    """
    ds = sorted(set(dates))
    if n_folds < 2 or len(ds) < n_folds * 3:
        raise ValueError("日期数量不足，无法生成 walk-forward 折")
    if not (0.1 <= train_ratio < 1.0):
        raise ValueError("train_ratio 必须在 [0.1, 1) 之间")
    total = len(ds)
    # 先切出初始训练段，剩余等分给各折测试段
    first_test_start = int(total * train_ratio)
    if first_test_start < 10:
        first_test_start = max(10, total // 2)
    remaining = total - first_test_start
    if remaining < n_folds:
        n_folds = max(1, remaining)
    fold_size = max(1, remaining // n_folds)
    folds: List[WalkForwardFold] = []
    for k in range(n_folds):
        t0 = first_test_start + k * fold_size
        t1 = total if k == n_folds - 1 else min(total, t0 + fold_size)
        if t1 <= t0:
            continue
        tr0 = 0 if anchored else max(0, min(t0 - max(20, int(total * (1 - train_ratio))), t0 - 1)) if not anchored else 0
        if anchored:
            tr0 = 0
        else:
            # 滚动窗：使用测试段之前的固定长度窗口（若可能），保证与测试段不重叠
            win = max(20, int(total * train_ratio))
            tr0 = max(0, t0 - win)
        tr1 = t0 - 1
        if tr1 <= tr0:
            tr0 = 0
        folds.append(WalkForwardFold(k, ds[tr0], ds[tr1], ds[t0], ds[t1 - 1]))
    return folds


def perturb_params(params: Mapping[str, Any], pct: float = 0.20) -> Dict[str, Dict[str, Any]]:
    """对数值型参数做 ±pct 扰动（整数四舍五入且至少为 1，浮点按比例），生成变体表。"""
    out: Dict[str, Dict[str, Any]] = {}
    for key, val in params.items():
        if isinstance(val, bool):
            continue
        if isinstance(val, int):
            delta = max(1, int(round(abs(val) * pct)))
            out[f"{key}+"] = {**params, key: val + delta}
            out[f"{key}-"] = {**params, key: max(1, val - delta)}
        elif isinstance(val, float):
            if val == 0.0:
                continue  # 0 参数扰动无意义（两变体相同）
            out[f"{key}+"] = {**params, key: val * (1 + pct)}
            out[f"{key}-"] = {**params, key: val * (1 - pct)}
    return out


def check_param_robustness(settings: Settings, bars: pd.DataFrame, strategy_cls,
                           base_metrics_dict: Dict[str, Any],
                           runner: Callable[[Settings, pd.DataFrame, Any], Any]) -> Dict[str, Any]:
    """参数扰动稳健性：±pct% 扰动后，策略核心指标（期望、PF）不能崩塌。

    简易判定：所有扰动变体的悲观期望（expectancy - extra_cost）必须仍为正，
    且最差变体的 expectancy 不低于基准的 50%。
    """
    cfg = settings.validation
    base_exp = float(base_metrics_dict.get("expectancy_pct", 0.0) or 0.0)
    worst_exp = base_exp
    details: List[str] = []
    variants = perturb_params(settings.strategy.params, cfg.param_perturbation_pct)
    if not variants:
        return {"robust": False, "worst_expectancy": base_exp, "detail": "没有可扰动的数值参数"}
    for name, p in variants.items():
        s2 = Settings(
            paths=settings.paths, data=settings.data, universe=settings.universe,
            strategy=type(settings.strategy)(name=settings.strategy.name, params=dict(p)),
            execution=settings.execution, risk=settings.risk, exit=settings.exit,
            validation=settings.validation, paper=settings.paper,
            _source_path=settings._source_path,
        )
        try:
            strat = strategy_cls(p)
            res = runner(s2, bars, strat)
            exp = float(res.metrics.expectancy_pct)
        except Exception as exc:  # pragma: no cover - 单策略异常不应炸掉稳健性检查
            details.append(f"{name}: 运行失败({type(exc).__name__})")
            exp = float("-inf")
        worst_exp = min(worst_exp, exp)
        details.append(f"{name}={exp:.4%}")
    robust = bool(np.isfinite(worst_exp) and worst_exp - cfg.pessimistic_extra_cost_pct > 0 and
                  (base_exp <= 0 or worst_exp >= base_exp * 0.5))
    return {
        "robust": robust,
        "worst_expectancy": None if not np.isfinite(worst_exp) else float(worst_exp),
        "detail": "; ".join(details),
        "variants": len(variants),
    }


def run_walkforward_validation(settings: Settings, bars: pd.DataFrame, strategy_cls,
                               runner: Callable[[Settings, pd.DataFrame, Any], Any],
                               n_folds: int = 5, train_ratio: float = 0.6) -> Dict[str, Any]:
    """在 walk-forward 各测试段上独立回测并汇总样本外表现。"""
    dates = sorted(pd.to_datetime(bars["trade_date"]).dt.date.unique().tolist())
    try:
        folds = make_walkforward_folds(dates, n_folds=n_folds, train_ratio=train_ratio)
    except ValueError as exc:
        return {"passed": False, "oos_trades": 0, "detail": f"无法生成折: {exc}", "folds": []}
    all_oos = []
    fold_reports = []
    for f in folds:
        sub = bars[(pd.to_datetime(bars["trade_date"]).dt.date >= f.train_start) &
                   (pd.to_datetime(bars["trade_date"]).dt.date <= f.test_end)].copy()
        try:
            strat = strategy_cls(dict(settings.strategy.params))
            res = runner(settings, sub, strat)
            oos = [tr for tr in res.trades
                   if f.test_start <= tr.entry_date and tr.exit_date <= f.test_end]
            fold_dd = 0.0
            fold_excess = 0.0
            if not res.equity.empty:
                eq_dates = pd.to_datetime(res.equity["trade_date"]).dt.date
                eq = res.equity[(eq_dates >= f.test_start) & (eq_dates <= f.test_end)].copy()
                if len(eq) >= 2:
                    values = pd.to_numeric(eq["equity"], errors="coerce").dropna().astype(float)
                    if len(values) >= 2:
                        peak = np.maximum.accumulate(values.to_numpy())
                        fold_dd = float(np.nanmin(values.to_numpy() / peak - 1.0))
                        strategy_ret = float(values.iloc[-1] / values.iloc[0] - 1.0)
                        bench_ret = 0.0
                        if "benchmark_close" in eq.columns:
                            bench = pd.to_numeric(eq["benchmark_close"], errors="coerce").dropna()
                            if len(bench) >= 2:
                                bench_ret = float(bench.iloc[-1] / bench.iloc[0] - 1.0)
                        fold_excess = strategy_ret - bench_ret
        except Exception as exc:
            fold_reports.append({"fold": f.fold, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            continue
        all_oos.extend(oos)
        exp = (sum(tr.pnl_pct for tr in oos) / len(oos)) if oos else 0.0
        fold_reports.append({"fold": f.fold, "ok": True, "test_start": str(f.test_start),
                             "test_end": str(f.test_end), "n": len(oos), "expectancy_pct": exp,
                             "max_drawdown": fold_dd, "benchmark_excess": fold_excess})
    n_oos = len(all_oos)
    cfg = settings.validation
    valid_folds = sum(1 for fr in fold_reports if fr.get("ok"))
    positive_folds = sum(1 for fr in fold_reports if fr.get("ok") and fr.get("n", 0) > 0
                         and fr.get("expectancy_pct", 0) > 0)
    positive_fold_ratio = positive_folds / valid_folds if valid_folds else 0.0
    worst_drawdown = min((float(fr.get("max_drawdown", 0.0)) for fr in fold_reports
                          if fr.get("ok")), default=0.0)
    valid_excess = [float(fr.get("benchmark_excess", 0.0)) for fr in fold_reports
                    if fr.get("ok") and "benchmark_excess" in fr]
    benchmark_excess = sum(valid_excess) / len(valid_excess) if valid_excess else 0.0
    if n_oos:
        pnls = [float(tr.pnl) for tr in all_oos]
        pcts = [float(tr.pnl_pct) for tr in all_oos]
        exp = sum(pcts) / n_oos
        gp = sum(x for x in pnls if x > 0)
        gl = abs(sum(x for x in pnls if x < 0))
        pf = gp / gl if gl > 0 else float("inf")
        min_trades = max(int(getattr(cfg, "min_oos_trades", 100)), 100)
        min_positive = max(1, math.ceil(valid_folds * float(cfg.min_oos_positive_fold_ratio)))
        require_excess = bool(cfg.require_oos_benchmark_excess)
        passed = (
            n_oos >= min_trades
            and exp - cfg.pessimistic_extra_cost_pct > 0
            and gl > 0
            and pf >= cfg.min_profit_factor
            and positive_folds >= min_positive
            and worst_drawdown >= -cfg.max_drawdown
            and (benchmark_excess > 0 or not require_excess)
        )
        detail = (f"OOS {n_oos} 笔, 期望 {exp:.4%}, PF {pf:.3f}, "
                  f"正期望折 {positive_folds}/{valid_folds} ({positive_fold_ratio:.0%}), "
                  f"最差折回撤 {worst_drawdown:.2%}, 折均超额 {benchmark_excess:.2%}, "
                  f"门槛 min_trades={min_trades}, min_positive_folds={min_positive}")
    else:
        pf = 0.0
        exp = 0.0
        passed = False
        detail = "样本外无交易"
    return {"passed": bool(passed), "oos_trades": n_oos, "expectancy_pct": exp,
            "profit_factor": pf, "detail": detail, "folds": fold_reports,
            "positive_folds": positive_folds, "valid_folds": valid_folds,
            "positive_fold_ratio": positive_fold_ratio, "max_drawdown": worst_drawdown,
            "benchmark_excess": benchmark_excess}
