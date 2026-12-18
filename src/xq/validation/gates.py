"""放行门禁：代码强制、fail-closed、缺证据一律拒绝。

修订（审计后）：
- 能从 trades 重算的指标（笔数/独立信号日/期望/PF/集中度）一律重算，并校验与 metrics 一致；
- 新增：预注册核验、多重检验折扣（n_trials）、walk-forward 样本外结果、
  配置/规则版本一致性、人工批准（live_approved）；
- 无亏损样本（PF 无穷大）按样本不足处理，不视作通过。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from xq.config import ValidationConfig
from xq.domain import ClosedTrade
from xq.errors import GateRejected
from xq.validation.stats import bootstrap_ci_mean, bootstrap_ci_mean_clustered, deflated_pass_threshold


@dataclass
class GateCheck:
    name: str
    passed: bool
    value: Any
    threshold: Any
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GateReport:
    verdict: str                     # PASS | REJECT
    checks: List[GateCheck] = field(default_factory=list)
    generated_at: str = ""
    live_approved: bool = False
    note: str = "只允许通过全部门禁的策略进入实盘；任何一项失败或数据缺失都必须拒绝。"

    @property
    def passed_all(self) -> bool:
        return bool(self.checks) and all(c.passed for c in self.checks)

    @property
    def failing(self) -> List[str]:
        return [c.name for c in self.checks if not c.passed]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict,
            "checks": [c.to_dict() for c in self.checks],
            "failing": self.failing,
            "generated_at": self.generated_at,
            "live_approved": self.live_approved,
            "note": self.note,
        }

    def to_markdown(self) -> str:
        lines = [f"# 放行门禁报告：{self.verdict}", "", f"生成时间：{self.generated_at}", ""]
        lines.append("| 门禁 | 结果 | 实测值 | 阈值 | 说明 |")
        lines.append("|---|---|---|---|---|")
        for c in self.checks:
            mark = "PASS" if c.passed else "FAIL"
            lines.append(f"| {c.name} | {mark} | {c.value} | {c.threshold} | {c.detail} |")
        lines.append("")
        if self.passed_all:
            lines.append("结论：全部通过（仍不代表保证盈利，只代表满足放行条件）。")
        else:
            lines.append(f"结论：拒绝放行。未通过项：{', '.join(self.failing)}")
        return "\n".join(lines) + "\n"

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2, default=str)


def _check(name: str, passed: bool, value: Any, threshold: Any, detail: str = "") -> GateCheck:
    return GateCheck(name=name, passed=bool(passed), value=value, threshold=threshold, detail=detail)


def _finite(x: float) -> bool:
    return isinstance(x, (int, float)) and math.isfinite(float(x))


def evaluate_gates(metrics: Any, trades: List[ClosedTrade], cfg: ValidationConfig,
                   perturbation: Optional[Dict[str, Any]] = None,
                   benchmark_excess: Optional[float] = None,
                   top1_share: Optional[float] = None,
                   top3_share: Optional[float] = None,
                   live_approved: bool = False,
                   preregistered: bool = False,
                   preregistered_detail: Optional[str] = None,
                   n_trials: Optional[int] = None,
                   oos_report: Optional[Dict[str, Any]] = None,
                   expected: Optional[Dict[str, Any]] = None,
                   actual: Optional[Dict[str, Any]] = None,
                   data_contract: Optional[Dict[str, Any]] = None) -> GateReport:
    """评估放行门禁。缺字段/缺样本/缺证据 = 失败（fail-closed）。"""
    m = metrics.to_dict() if hasattr(metrics, "to_dict") else dict(metrics or {})
    checks: List[GateCheck] = []

    # ---------- 从 trades 重算（不信任自报 metrics） ----------
    trades = list(trades or [])
    n_trades = len(trades)
    pnls = [float(t.pnl) for t in trades]
    pcts = [float(t.pnl_pct) for t in trades]
    ind_days = len({t.entry_date for t in trades})
    gross_profit = sum(p for p in pnls if p > 0)
    gross_loss = abs(sum(p for p in pnls if p < 0))
    n_losses = sum(1 for p in pnls if p < 0)
    pf = (gross_profit / gross_loss) if gross_loss > 0 else float("inf")
    exp = (sum(pcts) / n_trades) if n_trades else 0.0
    t1 = (max(pnls) / gross_profit) if gross_profit > 0 and pnls else 0.0
    t3 = (sum(sorted(pnls, reverse=True)[:3]) / gross_profit) if gross_profit > 0 and pnls else 0.0
    total_pnl = sum(pnls)

    # 与 metrics 交叉校验（若 metrics 给了值就必须一致）
    consistency_errors: List[str] = []
    if "n_trades" in m and int(m.get("n_trades") or 0) != n_trades:
        consistency_errors.append(f"n_trades metrics={m.get('n_trades')} vs trades={n_trades}")
    if "independent_signal_days" in m and int(m.get("independent_signal_days") or 0) != ind_days:
        consistency_errors.append(f"independent_signal_days metrics={m.get('independent_signal_days')} vs trades={ind_days}")
    if "total_pnl" in m and abs(float(m.get("total_pnl") or 0.0) - total_pnl) > max(1.0, 0.01 * abs(total_pnl) + 1.0):
        consistency_errors.append(f"total_pnl metrics={m.get('total_pnl')} vs trades={total_pnl:.2f}")
    checks.append(_check("metrics_trades_consistency", not consistency_errors,
                         "OK" if not consistency_errors else "; ".join(consistency_errors)[:150],
                         "一致", "所有可重算指标必须与交易明细一致"))

    # ---------- 数据契约（来源 / 复权 / 字段完备性 / 基准） ----------
    contract_ok = bool(data_contract and data_contract.get("passed") is True)
    if not data_contract:
        contract_detail = "缺少 data_contract 证据"
    else:
        issues = [str(x) for x in data_contract.get("issues", [])[:5]]
        warnings = [str(x) for x in data_contract.get("warnings", [])[:5]]
        parts: list[str] = []
        if issues:
            parts.append("issues: " + "; ".join(issues))
        if warnings:
            parts.append("warnings: " + "; ".join(warnings))
        contract_detail = "; ".join(parts)
    checks.append(_check("data_contract", contract_ok,
                         "passed" if contract_ok else contract_detail, "provider+adj+字段+基准",
                         "合成数据或关键字段缺失时不允许放行"
                         + (f"；{contract_detail}" if contract_ok and contract_detail else "")))

    # ---------- 样本与收益 ----------
    checks.append(_check("min_trades", n_trades >= cfg.min_trades, n_trades, cfg.min_trades,
                         "平仓样本数（由 trades 重算）"))
    checks.append(_check("min_independent_days", ind_days >= cfg.min_independent_days, ind_days,
                         cfg.min_independent_days, "独立信号日（按建仓日去重，由 trades 重算）"))

    start, end = m.get("start"), m.get("end")
    years = 0.0
    if start and end:
        try:
            years = (datetime.fromisoformat(str(end)[:10]) - datetime.fromisoformat(str(start)[:10])).days / 365.25
        except Exception:
            years = 0.0
    tolerance = 0.02
    years_ok = years >= float(cfg.min_sample_years) - tolerance
    sample_detail = f"样本跨度 {years:.4f} 年（允许 {tolerance:.2f} 年取整误差）"
    checks.append(_check("min_sample_years", years_ok, round(years, 4), float(cfg.min_sample_years),
                         sample_detail))

    # ---------- 分年度稳定性：不允许靠某一年贡献全部收益 ----------
    yearly: Dict[int, List[float]] = {}
    for t in trades:
        yearly.setdefault(t.entry_date.year, []).append(float(t.pnl_pct))
    yearly_detail: List[str] = []
    yearly_ok = True
    for y, vals in sorted(yearly.items()):
        y_exp = sum(vals) / len(vals)
        yearly_detail.append(f"{y}: {y_exp:.4%}/{len(vals)}笔")
        if len(vals) < int(cfg.yearly_min_trades):
            yearly_ok = False
            continue
        if y_exp - float(cfg.pessimistic_extra_cost_pct) <= float(cfg.yearly_min_expectancy):
            yearly_ok = False
    if not yearly:
        yearly_ok = False
        yearly_detail.append("没有交易")
    checks.append(_check("yearly_stability", yearly_ok, "; ".join(yearly_detail),
                          f"每年 ≥{cfg.yearly_min_trades} 笔且悲观期望 > {cfg.yearly_min_expectancy}",
                          "分年度稳定性：有交易但笔数不足或悲观期望不达标即拒绝"))

    pess = exp - float(cfg.pessimistic_extra_cost_pct)
    checks.append(_check("pessimistic_expectancy>0", pess > 0.0, round(pess, 6), 0.0,
                         f"期望 {exp:.4%} - 额外保守成本 {cfg.pessimistic_extra_cost_pct:.2%}（由 trades 重算）"))

    pf_ok = bool(_finite(pf) and gross_loss > 0 and pf >= cfg.min_profit_factor)
    checks.append(_check("profit_factor", pf_ok,
                         round(pf, 4) if _finite(pf) else "inf（无亏损样本）",
                         cfg.min_profit_factor,
                         "总盈利/总亏损（由 trades 重算；无亏损样本视为样本不足，不通过）"))

    if len(pcts) >= 2:
        if bool(getattr(cfg, "clustered_bootstrap", False)):
            _, lo, hi = bootstrap_ci_mean_clustered(
                pcts, [t.entry_date for t in trades],
                iters=cfg.bootstrap_iters, seed=cfg.bootstrap_seed)
            ci_detail = f"95% CI(按信号日聚类) [{lo:.4%}, {hi:.4%}]"
        else:
            _, lo, hi = bootstrap_ci_mean(pcts, iters=cfg.bootstrap_iters, seed=cfg.bootstrap_seed)
            ci_detail = f"95% CI [{lo:.4%}, {hi:.4%}]"
        ci_ok = lo > 0.0
    else:
        lo = 0.0
        ci_ok = False
        ci_detail = "样本不足，无法计算置信区间"
    checks.append(_check("bootstrap_ci_lower>0", ci_ok, round(lo, 6), 0.0, ci_detail))

    mdd = float(m.get("max_drawdown", 0.0) or 0.0)
    checks.append(_check("max_drawdown", abs(mdd) <= float(cfg.max_drawdown), round(mdd, 6),
                         -abs(cfg.max_drawdown), "组合最大回撤不超过上限"))

    checks.append(_check("top1_concentration", 0.0 <= t1 <= cfg.top1_profit_share_max, round(t1, 4),
                         cfg.top1_profit_share_max, "最大单笔利润占比（由 trades 重算）"))
    checks.append(_check("top3_concentration", 0.0 <= t3 <= cfg.top3_profit_share_max, round(t3, 4),
                         cfg.top3_profit_share_max, "前三笔利润占比（由 trades 重算）"))

    excess = benchmark_excess if benchmark_excess is not None else m.get("excess_return")
    if excess is None:
        if cfg.require_benchmark_excess:
            checks.append(_check("benchmark_excess>0", False, None, 0.0, "缺少基准对比数据"))
        else:
            checks.append(_check("benchmark_excess", True, None, "not required", "未要求基准对比"))
    else:
        ex = float(excess)
        if cfg.require_benchmark_excess:
            checks.append(_check("benchmark_excess>0", ex > 0.0, round(ex, 6), 0.0,
                                 "相对基准（买入持有）的超额收益"))
        else:
            checks.append(_check("benchmark_excess", True, round(ex, 6), "not required", "未要求基准对比"))

    # ---------- 操作风险证据 ----------
    checks.append(_check("param_robustness",
                         bool(perturbation is not None and perturbation.get("robust", False)),
                         None if perturbation is None else perturbation.get("worst_expectancy"),
                         "±20% 参数扰动仍可接受",
                         "未提供参数扰动测试结果" if perturbation is None else str(perturbation.get("detail", ""))))

    checks.append(_check("preregistered", bool(preregistered), bool(preregistered), True,
                         preregistered_detail or ("必须存在覆盖本策略/配置/样本区间且 criteria 一致的预注册记录"
                                                  if not preregistered else "已预注册")))

    if n_trials is None or int(n_trials) < 1:
        checks.append(_check("multiple_testing", False, n_trials, ">=1", "未提供尝试次数/实验登记数"))
    else:
        series: List[float] = list(pcts)
        if bool(getattr(cfg, "clustered_bootstrap", False)):
            by_day: Dict[Any, List[float]] = {}
            for t, v in zip(trades, pcts):
                by_day.setdefault(t.entry_date, []).append(float(v))
            series = [sum(v) / len(v) for v in by_day.values()]
        n = len(series)
        if n >= 2:
            mean = sum(series) / n
            var = sum((x - mean) ** 2 for x in series) / (n - 1)
            sd = math.sqrt(var)
            t_stat = (mean / (sd / math.sqrt(n))) if sd > 0 else 0.0
        else:
            t_stat = 0.0
        threshold = deflated_pass_threshold(int(n_trials))
        checks.append(_check("multiple_testing", t_stat >= threshold, round(t_stat, 3), round(threshold, 3),
                             f"t 统计量需超过多重检验折扣门槛（尝试 {n_trials} 次；"
                             f"{'按独立信号日聚类' if bool(getattr(cfg, 'clustered_bootstrap', False)) else '按单笔'}）"))

    if oos_report is None:
        checks.append(_check("oos_walkforward", False, None, "required", "未提供 walk-forward 样本外验证结果"))
    else:
        oos_ok = bool(oos_report.get("passed", False))
        checks.append(_check("oos_walkforward", oos_ok, oos_report.get("oos_trades"),
                             "样本外通过", str(oos_report.get("detail", ""))))

    expected = expected or {}
    actual = actual or {}
    if not expected or not actual:
        checks.append(_check("config_rule_consistency", False, None, "required",
                             "缺少预期/实际的 config_hash、rule_version 或 strategy_params"))
    else:
        fields = ["config_hash", "rule_version", "strategy_params"]
        mism = [f for f in fields if expected.get(f) != actual.get(f)]
        checks.append(_check("config_rule_consistency", not mism, "OK" if not mism else f"不一致: {mism}",
                             "一致", "回测结果必须对应当前配置与规则版本"))

    checks.append(_check("human_live_approval", bool(live_approved), bool(live_approved), True,
                         "需要人工显式批准（--live-approved）；系统不会自动放行"))

    verdict = "PASS" if checks and all(c.passed for c in checks) else "REJECT"
    return GateReport(
        verdict=verdict, checks=checks,
        generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        live_approved=bool(live_approved),
        note="本报告只评估策略是否满足放行条件，不构成盈利保证。",
    )


def metrics_share(explicit: Optional[float], fallback: Any) -> float:
    if explicit is not None:
        return float(explicit)
    try:
        return float(fallback or 0.0)
    except (TypeError, ValueError):
        return 0.0


def assert_live_allowed(report: GateReport) -> None:
    """fail-closed：门禁未过、报告缺失或未经人工批准，一律抛 GateRejected。"""
    if report is None or not getattr(report, "checks", None):
        raise GateRejected("缺少门禁报告，拒绝实盘")
    if not report.passed_all:
        raise GateRejected("门禁未通过，拒绝实盘；未通过项: " + ", ".join(report.failing))
    if not getattr(report, "live_approved", False):
        raise GateRejected("未经人工批准（live_approved=False），拒绝实盘")
