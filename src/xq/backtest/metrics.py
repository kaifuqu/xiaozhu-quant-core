"""绩效指标：全部从 equity 与 ClosedTrade 推导，纯函数、可单测。"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from xq.domain import ClosedTrade


@dataclass
class PerformanceMetrics:
    start: str
    end: str
    trading_days: int
    total_return: float
    cagr: float
    annual_vol: float
    sharpe: float
    max_drawdown: float
    calmar: float
    total_pnl: float
    n_trades: int
    independent_signal_days: int
    win_rate: float
    profit_factor: float
    expectancy_pct: float
    avg_win_pct: float
    avg_loss_pct: float
    avg_hold_days: float
    total_fees: float
    avg_r: float
    top1_profit_share: float
    top3_profit_share: float
    benchmark_total_return: Optional[float]
    excess_return: Optional[float]

    def to_dict(self) -> Dict:
        return asdict(self)


def _max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    running = equity.cummax()
    dd = equity / running - 1.0
    return float(dd.min())


def compute_metrics(equity: pd.DataFrame, trades: List[ClosedTrade],
                    benchmark: Optional[pd.Series] = None) -> PerformanceMetrics:
    """equity: columns = [trade_date, equity, twr_index]（按日期升序）。"""
    eq = equity.sort_values("trade_date").reset_index(drop=True)
    if eq.empty:
        raise ValueError("equity 为空")
    days = len(eq)
    start = str(eq["trade_date"].iloc[0])
    end = str(eq["trade_date"].iloc[-1])
    eq_series = eq["equity"].astype(float)
    curve = eq_series
    if "twr_index" in eq.columns and len(eq) > 1:
        twr_series = eq["twr_index"].astype(float)
        if twr_series.iloc[0] > 0 and twr_series.nunique() > 1:
            curve = twr_series
    total_return = float(curve.iloc[-1] / curve.iloc[0] - 1.0) if curve.iloc[0] > 0 else 0.0
    years = max((pd.Timestamp(eq["trade_date"].iloc[-1]) - pd.Timestamp(eq["trade_date"].iloc[0])).days / 365.25, 1e-9)
    cagr = float((1 + total_return) ** (1 / years) - 1) if total_return > -1 else -1.0
    daily = curve.pct_change().dropna()
    annual_vol = float(daily.std(ddof=1) * np.sqrt(252)) if len(daily) > 1 else 0.0
    sharpe = float(daily.mean() / daily.std(ddof=1) * np.sqrt(252)) if len(daily) > 1 and daily.std(ddof=1) > 0 else 0.0
    mdd = _max_drawdown(curve)
    calmar = float(cagr / abs(mdd)) if mdd < 0 else 0.0

    n = len(trades)
    pnls = [float(t.pnl) for t in trades]
    pcts = [float(t.pnl_pct) for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    pf = float(gross_profit / gross_loss) if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)
    win_rate = float(len(wins) / n) if n else 0.0
    expectancy = float(sum(pcts) / n) if n else 0.0
    avg_win = float(np.mean([p for p in pcts if p > 0])) if any(p > 0 for p in pcts) else 0.0
    avg_loss = float(np.mean([p for p in pcts if p < 0])) if any(p < 0 for p in pcts) else 0.0
    avg_hold = float(np.mean([t.hold_days for t in trades])) if n else 0.0
    total_fees = float(sum(float(t.fees) for t in trades))
    avg_r = float(np.mean([t.r_multiple for t in trades])) if n else 0.0
    independent_days = len({t.entry_date for t in trades})

    top1 = (max(pnls) / gross_profit) if gross_profit > 0 and pnls else 0.0
    top3 = (sum(sorted(pnls, reverse=True)[:3]) / gross_profit) if gross_profit > 0 and pnls else 0.0

    bench_total = None
    excess = None
    bench_src = benchmark
    if bench_src is None and "benchmark_close" in eq.columns:
        bench_src = eq.set_index("trade_date")["benchmark_close"]
    if bench_src is not None and len(bench_src.dropna()) > 1:
        b = bench_src.dropna().astype(float)
        bench_total = float(b.iloc[-1] / b.iloc[0] - 1.0)
        excess = total_return - bench_total

    return PerformanceMetrics(
        start=start, end=end, trading_days=days, total_return=total_return, cagr=cagr,
        annual_vol=annual_vol, sharpe=sharpe, max_drawdown=mdd, calmar=calmar,
        total_pnl=float(sum(pnls)), n_trades=n, independent_signal_days=independent_days,
        win_rate=win_rate, profit_factor=pf, expectancy_pct=expectancy,
        avg_win_pct=avg_win, avg_loss_pct=avg_loss, avg_hold_days=avg_hold,
        total_fees=total_fees, avg_r=avg_r, top1_profit_share=float(top1),
        top3_profit_share=float(top3), benchmark_total_return=bench_total, excess_return=excess,
    )
