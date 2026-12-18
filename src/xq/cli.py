"""xq 命令行：demo / backtest / validate / paper / doctor / config / prereg。"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd

from xq.agent import ResearchAssistant
from xq.backtest.metrics import compute_metrics
from xq.backtest.runner import run_backtest
from xq.calendar import TradingCalendar
from xq.config import (Settings, generate_parameter_table, list_snapshots, load_settings,
                       rollback_config, snapshot_config)
from xq.data.contract import evaluate_data_contract
from xq.data.provider import CSVProvider, DataProvider, SyntheticProvider
from xq.data.store import ParquetStore
from xq.data.universe import attach_index_membership, filter_universe
from xq.data.validate import validate_bars
from xq.errors import ConfigError, DataError
from xq.ledger import JsonlLedger
from xq.monitor import run_health_checks
from xq.paper import PaperEngine
from xq.strategies import StrategyRegistry, get_strategy
from xq.validation.gates import assert_live_allowed, evaluate_gates
from xq.validation.preregistration import ExperimentRegistry
from xq.validation.walkforward import check_param_robustness, run_walkforward_validation


def _out(text: str = "") -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(text)


def _choose_provider(settings: Settings, provider_override: Optional[str] = None,
                     csv_dir: Optional[str] = None) -> DataProvider:
    name = provider_override or settings.data.provider
    if name == "synthetic":
        return SyntheticProvider()
    if name == "csv":
        return CSVProvider(csv_dir or settings.resolve(settings.data.csv_dir))
    if name == "tushare":
        from xq.data.provider import TushareProvider
        return TushareProvider(
            index_code=settings.data.benchmark,
            secondary_index_code=settings.data.benchmark_secondary,
            adj_policy=settings.data.adj_policy,
            calls_per_minute=settings.data.tushare_calls_per_min,
        )
    if name == "akshare":
        from xq.data.provider import AkshareProvider
        return AkshareProvider()
    raise ConfigError(f"未知 provider: {name}")


def _load_bars(settings: Settings, provider_override: Optional[str] = None,
               csv_dir: Optional[str] = None, symbols: Optional[str] = None,
               pit_index: Optional[str] = None) -> pd.DataFrame:
    provider = _choose_provider(settings, provider_override, csv_dir)
    start = date.fromisoformat(settings.data.start_date)
    end = date.fromisoformat(settings.data.end_date)
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()] if symbols else None
    pit_index = (pit_index or "").strip().upper()
    if provider.name == "tushare" and not syms and not pit_index:
        raise ConfigError("Tushare 必须用 --symbols 或 --pit-index 指定标的/时点股票池，避免全市场逐票拉取")
    if pit_index and provider.name != "tushare":
        raise ConfigError("--pit-index 历史时点股票池目前仅支持 Tushare provider")
    if provider.name in ("synthetic", "csv"):
        df = provider.fetch(start, end, symbols=syms)
        store = ParquetStore(settings.data_dir)
        written = store.write_bars(df, mode="append")
        return df if not written else store.read_bars(start, end)
    # 在线数据源使用独立的 provider 目录，避免和 synthetic 的 raw 分区混用。
    # 缓存必须同时满足：区间完全一致、symbols 覆盖、adj_policy 一致、交易日分区完整；
    # 否则整段重建，避免“117 天冒充 4 年”和 qfq 基准拼接。
    online_root = settings.data_dir / provider.name
    store = ParquetStore(online_root)
    meta_path = online_root / "cache_meta.json"
    pit_path = online_root / "pit_members.csv"
    expected_sessions = set(TradingCalendar().sessions(start, end))
    meta: Dict[str, Any] = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    base_cache_ok = (
        meta.get("start") == start.isoformat()
        and meta.get("end") == end.isoformat()
        and meta.get("adj_policy") == settings.data.adj_policy
        and meta.get("price_basis_version") == 2
        and meta.get("field_basis_version") == 2
        and meta.get("pit_index", "") == pit_index
    )
    pit_snaps: Optional[pd.DataFrame] = None
    if base_cache_ok and pit_index and pit_path.exists():
        try:
            snap = pd.read_csv(pit_path)
            snap["as_of"] = pd.to_datetime(snap["as_of"]).dt.date
            snap["symbol"] = snap["symbol"].astype(str)
            pit_snaps = snap
        except Exception:
            pit_snaps = None
    if pit_index and pit_snaps is not None and not pit_snaps.empty:
        allowed_members = set(pit_snaps["symbol"].astype(str))
        if syms:
            allowed_members &= set(syms)
        needed = allowed_members | {settings.data.benchmark}
    else:
        needed = set(syms or []) | {settings.data.benchmark}
    cache_ok = (
        base_cache_ok
        and needed.issubset(set(meta.get("symbols", [])))
        and expected_sessions.issubset(set(store.list_partitions()))
    )
    if cache_ok:
        existing = store.read_bars(start, end)
        if not existing.empty:
            existing.attrs["provenance"] = dict(meta.get("provenance", {}) or {})
            result = attach_index_membership(existing, pit_snaps) if pit_index and pit_snaps is not None else existing
            result.attrs.update(existing.attrs)
            return result
    if online_root.exists():
        shutil.rmtree(online_root, ignore_errors=True)
    store = ParquetStore(online_root)
    if provider.name == "tushare" and pit_index:
        if pit_snaps is None:
            pit_snaps = provider.fetch_index_members(pit_index, start, end)
            if not pit_snaps.empty and syms:
                pit_snaps = pit_snaps[pit_snaps["symbol"].astype(str).isin(set(syms))].reset_index(drop=True)
        if pit_snaps.empty:
            raise DataError(f"PIT 指数 {pit_index} 在样本区间内没有成分快照")
        syms = sorted(set(pit_snaps["symbol"].astype(str)))
    df = provider.fetch(start, end, symbols=syms)
    provenance = dict(getattr(provider, "last_provenance", {}) or
                      getattr(df, "attrs", {}).get("provenance", {}) or {})
    if pit_index:
        provenance["universe_source"] = f"pit_index:{pit_index}"
    elif provider.name == "tushare":
        provenance.setdefault("universe_source", "fixed_symbols")
    df.attrs["provenance"] = provenance
    if pit_index and pit_snaps is not None:
        pit_snaps.to_csv(pit_path, index=False)
    store.write_bars(df, mode="append")
    meta_path.write_text(json.dumps({
        "provider": provider.name,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "symbols": sorted(df["symbol"].astype(str).unique()),
        "adj_policy": settings.data.adj_policy,
        "price_basis_version": 2,
        "field_basis_version": 2,
        "pit_index": pit_index,
        "provenance": provenance,
        "sessions": len(expected_sessions),
        "rows": int(len(df)),
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    result = attach_index_membership(df, pit_snaps) if pit_index and pit_snaps is not None else df
    result.attrs.update(df.attrs)
    return result


def _prepare(settings: Settings) -> None:
    settings.ensure_dirs()


def _run_backtest(settings: Settings, provider_override: Optional[str], csv_dir: Optional[str],
                  symbols: Optional[str] = None, pit_index: Optional[str] = None):
    df = _load_bars(settings, provider_override, csv_dir, symbols, pit_index=pit_index)
    quality = validate_bars(df)
    quality.raise_if_errors()
    cls = StrategyRegistry.get(settings.strategy.name)
    strategy = cls(settings.strategy.params)
    result = run_backtest(settings, df, strategy, benchmark_symbol=settings.data.benchmark)
    return df, quality, strategy, result


def cmd_backtest(args) -> int:
    settings = load_settings(args.config, overrides=_cli_overrides(args))
    _prepare(settings)
    df, quality, strategy, result = _run_backtest(settings, args.provider, args.csv_dir,
                                                  getattr(args, "symbols", None),
                                                  pit_index=getattr(args, "pit_index", None))
    m = result.metrics
    _out(f"策略: {result.strategy_name} / {result.rule_version}  config={result.config_hash}")
    _out(f"数据: {len(df)} 行, {df['symbol'].nunique()} 标的, {df['trade_date'].min()} ~ {df['trade_date'].max()}")
    _out(f"交易: {m.n_trades} 笔 | 胜率 {m.win_rate:.2%} | 期望 {m.expectancy_pct:.4%}/笔 | PF {m.profit_factor:.3f}")
    _out(f"收益: 总 {m.total_return:.2%} | CAGR {m.cagr:.2%} | 回撤 {m.max_drawdown:.2%} | 基准 {m.benchmark_total_return}")
    _out(f"超额: {m.excess_return if m.excess_return is None else format(m.excess_return, '.2%')}")
    if args.report:
        _write_report(settings, result, None, args.report,
                      provider_name=getattr(args, "provider", None) or settings.data.provider)
    return 0


def _report_data_declaration(provider_name: str) -> str:
    if provider_name == "synthetic":
        return "1. 合成数据只用于演示整个验证闭环，不代表真实市场，结果的数值没有预测意义。"
    return (f"1. 数据来源：{provider_name}；本报告基于真实/本地数据回测，仍需注意数据质量、"
            "样本选择偏差和复权口径，结果不代表未来收益。")


def _write_report(settings: Settings, result, gate_report, stem: str,
                  provider_name: str = "synthetic") -> Dict[str, Path]:
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    m = result.metrics
    metrics_path = settings.reports_dir / f"{stem}_metrics.json"
    metrics_path.write_text(json.dumps(m.to_dict(), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    equity_path = settings.reports_dir / f"{stem}_equity.csv"
    result.equity.to_csv(equity_path, index=False)
    trades_path = settings.reports_dir / f"{stem}_trades.csv"
    if result.trades:
        pd.DataFrame([{
            "trade_id": t.trade_id, "symbol": t.symbol, "rule_version": t.rule_version,
            "entry_date": str(t.entry_date), "exit_date": str(t.exit_date),
            "entry_price": t.entry_price, "avg_exit_price": t.avg_exit_price, "qty": t.qty,
            "pnl": str(t.pnl), "pnl_pct": t.pnl_pct, "r_multiple": t.r_multiple,
            "hold_days": t.hold_days, "exit_reason": t.exit_reason,
        } for t in result.trades]).to_csv(trades_path, index=False)
    else:
        pd.DataFrame().to_csv(trades_path, index=False)
    if gate_report is not None:
        (settings.reports_dir / f"{stem}_gate_report.md").write_text(gate_report.to_markdown(), encoding="utf-8")
        (settings.reports_dir / f"{stem}_gate_report.json").write_text(gate_report.to_json(), encoding="utf-8")
    data_declaration = _report_data_declaration(provider_name)
    md = [
        f"# 回测报告 · {result.strategy_name} {result.rule_version}",
        "",
        "> 本报告由 xq 生成；结果仅用于验证策略，不构成投资建议。",
        "",
        f"- 配置哈希: `{result.config_hash}`",
        f"- 策略参数: `{json.dumps(result.strategy_params, ensure_ascii=False)}`",
        f"- 样本区间: {m.start} ~ {m.end}（{m.trading_days} 个交易日）",
        "",
        "## 关键指标",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 总收益 | {m.total_return:.2%} |",
        f"| 年化收益(CAGR) | {m.cagr:.2%} |",
        f"| 年化波动 | {m.annual_vol:.2%} |",
        f"| 夏普(无风险利率按0) | {m.sharpe:.3f} |",
        f"| 最大回撤 | {m.max_drawdown:.2%} |",
        f"| Calmar | {m.calmar:.3f} |",
        f"| 平仓交易数 | {m.n_trades} |",
        f"| 独立信号日 | {m.independent_signal_days} |",
        f"| 胜率 | {m.win_rate:.2%} |",
        f"| 盈亏比 PF | {m.profit_factor:.3f} |",
        f"| 期望收益/笔 | {m.expectancy_pct:.4%} |",
        f"| 平均 R | {m.avg_r:.3f} |",
        f"| 平均持有天数 | {m.avg_hold_days:.1f} |",
        f"| 总费用 | {m.total_fees:.2f} |",
        f"| 基准收益 | {m.benchmark_total_return} |",
        f"| 超额收益 | {m.excess_return} |",
        "",
        "## 声明",
        "",
        data_declaration,
        "2. 门禁未全部通过时，系统拒绝放行（assert_live_allowed 会抛异常）。",
    ]
    if gate_report is not None:
        md += ["", "## 放行门禁", "", gate_report.to_markdown()]
    (settings.reports_dir / f"{stem}_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return {"metrics": metrics_path, "equity": equity_path, "trades": trades_path,
            "report": settings.reports_dir / f"{stem}_report.md"}


def _cli_overrides(args) -> Dict[str, Any]:
    ov: Dict[str, Any] = {}
    if getattr(args, "start", None):
        ov.setdefault("data", {})["start_date"] = args.start
    if getattr(args, "end", None):
        ov.setdefault("data", {})["end_date"] = args.end
    if getattr(args, "strategy", None):
        ov.setdefault("strategy", {})["name"] = args.strategy
    return ov


def _gate_evidence(settings, strategy, result, df, registry, perturbation, args):
    actual = {"config_hash": result.config_hash, "rule_version": result.rule_version,
              "strategy_params": result.strategy_params}
    expected = {"config_hash": settings.config_hash(), "rule_version": strategy.rule_version,
                "strategy_params": dict(strategy.params)}
    recs = registry.load()
    criteria = {
        "min_trades": settings.validation.min_trades,
        "min_independent_days": settings.validation.min_independent_days,
        "min_sample_years": settings.validation.min_sample_years,
        "min_profit_factor": settings.validation.min_profit_factor,
        "yearly_min_trades": settings.validation.yearly_min_trades,
    }
    preregistered, prereg_detail = registry.validate_for_backtest(
        strategy.rule_version, settings.config_hash(), settings.data.start_date, settings.data.end_date,
        criteria, run_at=getattr(args, "_run_started_at", None))
    n_trials = registry.count_family(result.strategy_name, result.rule_version, settings.config_hash(),
                                     settings.data.start_date, settings.data.end_date) or None
    oos_report = None
    if getattr(args, "with_walkforward", False):
        oos_report = run_walkforward_validation(settings, df, type(strategy), run_backtest)
    provider_name = getattr(args, "provider", None) or settings.data.provider
    base_prov = dict((getattr(df, "attrs", {}) or {}).get("provenance", {}) or {})
    pit_arg = str(getattr(args, "pit_index", None) or "").strip().upper()
    provenance = {
        "st_source": base_prov.get("st_source", "current_name" if provider_name == "tushare" else "not_applicable"),
        "industry_source": base_prov.get("industry_source",
                                          "current_classification" if provider_name == "tushare" else "not_applicable"),
        "price_source": base_prov.get("price_source",
                                       "qfq_adjusted" if settings.data.adj_policy in {"qfq", "hfq"} else "unadjusted"),
        "universe_source": f"pit_index:{pit_arg}" if pit_arg else base_prov.get("universe_source", "fixed_symbols"),
    }
    data_contract = evaluate_data_contract(df, provider_name, settings.data.benchmark,
                                           adj_policy=settings.data.adj_policy,
                                           data_hash=result.config_hash, provenance=provenance)
    return dict(perturbation=perturbation, preregistered=preregistered,
                preregistered_detail=prereg_detail, n_trials=n_trials,
                oos_report=oos_report, expected=expected, actual=actual,
                data_contract=data_contract,
                live_approved=bool(getattr(args, "live_approved", False)))


def cmd_validate(args) -> int:
    settings = load_settings(args.config, overrides=_cli_overrides(args))
    _prepare(settings)
    args._run_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    df, quality, strategy, result = _run_backtest(settings, args.provider, args.csv_dir,
                                                  getattr(args, "symbols", None),
                                                  pit_index=getattr(args, "pit_index", None))
    perturbation = None
    if args.with_perturbation:
        _out("正在运行参数扰动测试（±20%，需要数次回测）...")
        perturbation = check_param_robustness(settings, df, type(strategy),
                                              result.metrics.to_dict(), run_backtest)
    registry = ExperimentRegistry(settings.ledger_dir / "experiments.jsonl")
    ev = _gate_evidence(settings, strategy, result, df, registry, perturbation, args)
    gate = evaluate_gates(result.metrics, result.trades, settings.validation, **ev)
    provider_name = getattr(args, "provider", None) or settings.data.provider
    paths = _write_report(settings, result, gate, args.stem or "validate",
                          provider_name=provider_name)
    # 账本
    ledger = JsonlLedger(settings.ledger_dir / "backtest_ledger.jsonl")
    ledger.append("gate_report", gate.to_dict())
    ledger.append("metrics", result.metrics.to_dict())
    _out(gate.to_markdown())
    _out(f"报告已写入: {paths['report']}")
    try:
        assert_live_allowed(gate)
        _out("门禁通过：满足放行条件（仍需人工确认，系统不自动下单）。")
        return 0
    except Exception as exc:
        _out(f"门禁未通过（正确行为：不投真钱）：{exc}")
        return 2


def cmd_demo(args) -> int:
    settings = load_settings(args.config, overrides=_cli_overrides(args))
    _prepare(settings)
    snapshot_config(settings, label="demo-start")
    args._run_started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    df, quality, strategy, result = _run_backtest(settings, "synthetic", None,
                                                  getattr(args, "symbols", None))
    m = result.metrics
    perturbation = None
    if args.with_perturbation:
        _out("正在运行参数扰动测试（±20%，需要数次回测）...")
        perturbation = check_param_robustness(settings, df, type(strategy),
                                              m.to_dict(), run_backtest)
    registry = ExperimentRegistry(settings.ledger_dir / "experiments.jsonl")
    ev = _gate_evidence(settings, strategy, result, df, registry, perturbation, args)
    gate = evaluate_gates(m, result.trades, settings.validation, **ev)
    paths = _write_report(settings, result, gate, "demo", provider_name="synthetic")
    # 账本与审计
    ledger = JsonlLedger(settings.ledger_dir / "demo_ledger.jsonl")
    ledger.append("config", settings.to_dict())
    ledger.append("metrics", m.to_dict())
    ledger.append("gate_report", gate.to_dict())
    # 研究助手：复盘草稿（只读，不参与交易）
    ra = ResearchAssistant(settings.data_dir / "agent_reports")
    last_date = result.equity["trade_date"].iloc[-1] if not result.equity.empty else df["trade_date"].max()
    day_trades = [t for t in result.trades if t.exit_date == last_date]
    review = ra.daily_postmortem(last_date, day_trades, m,
                                 result.equity.tail(5).to_dict("records"), gate=gate.to_dict())
    ra.trade_cards(last_date, day_trades)
    # 数据质量与股票池样例
    sample_day = df[df["trade_date"] == df["trade_date"].max()].copy()
    sample_day["is_st"] = sample_day["is_st"].fillna(False)
    _, stats = filter_universe(sample_day, settings.universe)
    _out("=" * 68)
    _out("Xiaozhu Quant Core (xq) 演示报告")
    _out("=" * 68)
    _out(f"数据: {len(df)} 行 / {df['symbol'].nunique()} 标的 / {df['trade_date'].min()} ~ {df['trade_date'].max()}")
    _out(f"数据质量: {'OK' if quality.ok else 'ERRORS'} | 最新日股票池通过 {stats.passed}/{stats.total}")
    _out(f"策略: {result.strategy_name} {result.rule_version} | params={result.strategy_params}")
    _out(f"交易: {m.n_trades} 笔 | 胜率 {m.win_rate:.2%} | 期望 {m.expectancy_pct:.4%} | PF {m.profit_factor:.3f} | 独立信号日 {m.independent_signal_days}")
    _out(f"收益: 总 {m.total_return:.2%} | 最大回撤 {m.max_drawdown:.2%} | 基准 {m.benchmark_total_return} | 超额 {m.excess_return}")
    _out("-" * 68)
    _out(f"门禁结论: {gate.verdict}" + (f"（未通过: {', '.join(gate.failing)}）" if gate.failing else ""))
    _out(f"报告: {paths['report']}")
    _out(f"复盘草稿: {review}")
    _out("说明: 演示使用合成数据，仅验证系统闭环，不代表真实收益；门禁未通过时系统拒绝放行。")
    try:
        assert_live_allowed(gate)
    except Exception:
        pass
    return 0


def cmd_paper(args) -> int:
    settings = load_settings(args.config, overrides=_cli_overrides(args))
    if args.enable:
        settings.paper.enabled = True
    _prepare(settings)
    df = _load_bars(settings, args.provider, args.csv_dir,
                    getattr(args, "symbols", None), pit_index=getattr(args, "pit_index", None))
    cls = StrategyRegistry.get(settings.strategy.name)
    strategy = cls(settings.strategy.params)
    engine = PaperEngine(settings, strategy)
    state = engine.run_and_persist(df)
    _out(f"模拟盘已更新: equity={float(state.equity):.2f} cash={float(state.cash):.2f} trades={state.n_trades} "
         f"date={state.last_date} rule={state.rule_version}")
    _out(f"状态文件: {settings.data_dir / 'paper' / 'paper_state.json'}")
    return 0


def cmd_doctor(args) -> int:
    settings = load_settings(args.config)
    report = run_health_checks(settings)
    _out(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def cmd_config(args) -> int:
    settings = load_settings(args.config)
    if args.action == "snapshot":
        p = snapshot_config(settings, label=args.label or "")
        _out(f"快照已写入: {p}")
        return 0
    if args.action == "list":
        snaps = list_snapshots(settings)
        _out("\n".join(str(s) for s in snaps) if snaps else "（暂无快照）")
        return 0
    if args.action == "rollback":
        if not args.snapshot:
            raise ConfigError("rollback 需要指定快照名称/哈希")
        p = rollback_config(settings, args.snapshot)
        _out(f"已回滚配置到: {p}")
        return 0
    if args.action == "table":
        _out(generate_parameter_table(settings))
        return 0
    raise ConfigError("未知 config 子命令")


def cmd_prereg(args) -> int:
    settings = load_settings(args.config)
    reg = ExperimentRegistry(settings.ledger_dir / "experiments.jsonl")
    if args.action == "list":
        for r in reg.load():
            _out(f"{r.experiment_id} | {r.strategy_name} {r.rule_version} | {r.sample_start}~{r.sample_end} | {r.hypothesis[:60]}")
        return 0
    if args.action == "add":
        if not args.hypothesis:
            raise ConfigError("prereg add 需要 --hypothesis")
        if not args.criteria:
            raise ConfigError("prereg add 必须显式提供 --criteria（禁止默认判据，防止事后改标准）")
        criteria = json.loads(args.criteria)
        rec = reg.register(args.hypothesis, args.name or settings.strategy.name, args.rule_version or "tb_v1.0",
                           settings.strategy.params, args.sample_start or settings.data.start_date,
                           args.sample_end or settings.data.end_date, criteria, settings.config_hash())
        _out(f"已预注册: {rec.experiment_id}")
        return 0
    raise ConfigError("未知 prereg 子命令")


def cmd_agent(args) -> int:
    """只读研究助理入口：读 reports/ 与 ledger/，写 data/agent_reports/，不碰交易与配置。"""
    settings = load_settings(args.config)
    out_dir = settings.data_dir / "agent_reports"
    ra = ResearchAssistant(out_dir)
    if args.action == "brief":
        paths = ra.brief_from_reports(settings.reports_dir, settings.ledger_dir, stem=args.stem)
        _out(f"每周简报: {paths['brief_md']}")
        _out(f"结构化数据: {paths['brief_json']}")
        _out(f"审查卡: {paths['cards']}")
        return 0
    if args.action == "prereg-audit":
        res = ra.audit_preregistration(settings.ledger_dir)
        _out(json.dumps({"registered": res["registered"], "note": res["note"]}, ensure_ascii=False, indent=2))
        return 0
    raise ConfigError("未知 agent 子命令")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="xq", description="Xiaozhu Quant Core：诚实、可证伪的 A 股量化验证系统")
    p.add_argument("--config", default=None, help="settings.yaml 路径")
    p.add_argument("--verbose-errors", action="store_true", help="打印完整异常栈")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("--config", default=argparse.SUPPRESS)
        sp.add_argument("--start", default=None)
        sp.add_argument("--end", default=None)
        sp.add_argument("--strategy", default=None)
        sp.add_argument("--provider", default=None)
        sp.add_argument("--symbols", default=None, help="逗号分隔的标的列表，例如 000001.SZ,600000.SH")
        sp.add_argument("--pit-index", dest="pit_index", default=None,
                        help="可选：历史时点指数成分池，例如 000300.SH（使用月度 index_weight 快照）")
        sp.add_argument("--csv-dir", default=None)

    sp = sub.add_parser("demo", help="合成数据端到端演示：回测 + 门禁 + 报告")
    common(sp)
    sp.add_argument("--with-perturbation", action="store_true", help="运行 ±20% 参数扰动稳健性（较慢）")
    sp.add_argument("--with-walkforward", action="store_true", help="运行 walk-forward 样本外验证（较慢）")
    sp.add_argument("--live-approved", action="store_true", help="人工显式批准放行（默认 False）")
    sp.add_argument("--report", action="store_true", default=False)
    sp.set_defaults(func=cmd_demo)

    sp = sub.add_parser("backtest", help="回测并打印指标")
    common(sp)
    sp.add_argument("--report", action="store_true")
    sp.set_defaults(func=cmd_backtest)

    sp = sub.add_parser("validate", help="回测 + 门禁 + 报告")
    common(sp)
    sp.add_argument("--with-perturbation", action="store_true")
    sp.add_argument("--with-walkforward", action="store_true")
    sp.add_argument("--live-approved", action="store_true")
    sp.add_argument("--stem", default="validate")
    sp.set_defaults(func=cmd_validate)

    sp = sub.add_parser("paper", help="模拟盘（复用回测引擎，只落盘）")
    common(sp)
    sp.add_argument("--enable", action="store_true", help="显式开启 paper.enabled")
    sp.set_defaults(func=cmd_paper)

    sp = sub.add_parser("doctor", help="运行体检")
    sp.add_argument("--config", default=argparse.SUPPRESS)
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("config", help="配置快照/回滚/参数表")
    sp.add_argument("action", choices=["snapshot", "rollback", "list", "table"])
    sp.add_argument("--label", default="")
    sp.add_argument("--snapshot", default=None)
    sp.add_argument("--config", default=argparse.SUPPRESS)
    sp.set_defaults(func=cmd_config)

    sp = sub.add_parser("prereg", help="预注册实验")
    sp.add_argument("action", choices=["add", "list"])
    sp.add_argument("--hypothesis", default=None)
    sp.add_argument("--name", default=None)
    sp.add_argument("--rule-version", dest="rule_version", default=None)
    sp.add_argument("--sample-start", dest="sample_start", default=None)
    sp.add_argument("--sample-end", dest="sample_end", default=None)
    sp.add_argument("--criteria", default=None)
    sp.add_argument("--config", default=argparse.SUPPRESS)
    sp.set_defaults(func=cmd_prereg)

    sp = sub.add_parser("agent", help="只读研究助理：复盘简报 / 审查卡 / 预注册审计")
    sp.add_argument("action", choices=["brief", "prereg-audit"])
    sp.add_argument("--stem", default="demo", help="读取 reports/<stem>_*.json|csv 的前缀")
    sp.add_argument("--config", default=argparse.SUPPRESS)
    sp.set_defaults(func=cmd_agent)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        _out(f"[配置错误] {exc}")
        return 1
    except DataError as exc:
        _out(f"[数据错误] {exc}")
        return 1
    except Exception as exc:
        _out(f"[异常] {type(exc).__name__}: {exc}")
        if getattr(args, "verbose_errors", False):
            raise
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
