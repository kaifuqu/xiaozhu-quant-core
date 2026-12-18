"""数据契约检查：来源、复权口径、关键字段覆盖率、基准完整性。

门禁使用该结果判断“数据是否足以支撑一次判决”。合成数据与缺字段数据一律不通过。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

import pandas as pd

CRITICAL_FIELDS = ["adj_factor", "market_cap", "is_st", "listing_days", "industry"]


def _coverage(df: pd.DataFrame, col: str) -> float:
    if col not in df.columns or len(df) == 0:
        return 0.0
    return float(df[col].notna().mean())


def evaluate_data_contract(df: pd.DataFrame, provider: str, benchmark: str,
                           adj_policy: str = "unadjusted", min_coverage: float = 0.95,
                           data_hash: Optional[str] = None,
                           provenance: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    issues: list[str] = []
    warnings: list[str] = []
    provenance = provenance or {}
    if provider == "synthetic":
        issues.append("synthetic 数据仅用于演示/测试，不能作为放行依据")
    if provider not in {"tushare", "akshare", "csv"}:
        issues.append(f"未知数据来源: {provider}")
    if adj_policy in {"", "unadjusted", "unknown"}:
        issues.append(f"复权口径必须明确（当前: {adj_policy}）")
    if provider == "tushare":
        st_source = str(provenance.get("st_source", "current_name"))
        industry_source = str(provenance.get("industry_source", "current_classification"))
        if st_source != "historical_pit":
            warnings.append(f"ST 状态来源为 {st_source}，不是历史逐日 PIT；股票池与涨跌停判定存在前视风险")
        if industry_source != "historical_pit":
            warnings.append(f"行业分类来源为 {industry_source}，不是历史时点 PIT；行业集中度存在前视风险")
        universe_source = str(provenance.get("universe_source", "fixed_symbols"))
        if universe_source == "fixed_symbols":
            warnings.append("股票池来源为固定标的列表，不是历史时点指数成分；存在选择偏差")

    coverage_base = df
    if "symbol" in df.columns:
        coverage_base = df[df["symbol"] != benchmark]
    if "industry" in coverage_base.columns:
        coverage_base = coverage_base[
            coverage_base["industry"].astype(str).str.lower() != "index"
        ]
    if len(coverage_base) == 0:
        issues.append("没有可用于覆盖率检查的个股行情")
    coverage = {c: round(_coverage(coverage_base, c), 4) for c in CRITICAL_FIELDS}
    for col, cov in coverage.items():
        if cov < min_coverage:
            issues.append(f"关键字段 {col} 覆盖率 {cov:.2%} < {min_coverage:.0%}")
    if "adj_factor" in coverage_base.columns and len(coverage_base):
        if (pd.to_numeric(coverage_base["adj_factor"], errors="coerce").dropna() <= 0).any():
            issues.append("adj_factor 存在非正值")

    bench_rows = df[df["symbol"] == benchmark] if "symbol" in df.columns else pd.DataFrame()
    benchmark_days = int(bench_rows["trade_date"].nunique()) if len(bench_rows) else 0
    stock_days = set(coverage_base["trade_date"].astype(str)) if len(coverage_base) else set()
    bench_days = set(bench_rows["trade_date"].astype(str)) if len(bench_rows) else set()
    benchmark_coverage = (len(bench_days & stock_days) / len(stock_days)) if stock_days else 0.0
    if benchmark_days < 2 or benchmark_coverage < 0.95:
        issues.append(
            f"基准 {benchmark} 覆盖不足（{benchmark_days} 天，覆盖个股交易日 {benchmark_coverage:.2%}）")

    return {
        "passed": not issues,
        "provider": provider,
        "benchmark": benchmark,
        "adj_policy": adj_policy,
        "fields": coverage,
        "benchmark_days": benchmark_days,
        "benchmark_coverage": round(float(benchmark_coverage), 4),
        "rows": int(len(df)),
        "symbols": int(df["symbol"].nunique()) if "symbol" in df.columns else 0,
        "data_hash": data_hash,
        "provenance": provenance,
        "issues": issues,
        "warnings": warnings,
    }
