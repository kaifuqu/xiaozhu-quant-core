"""便捷入口：run_backtest(settings, bars, strategy) -> BacktestResult（带 metrics）。"""

from __future__ import annotations

from typing import Optional

import pandas as pd

from xq.backtest.engine import BacktestEngine, BacktestResult
from xq.backtest.metrics import compute_metrics
from xq.config import Settings
from xq.strategies.base import Strategy


def run_backtest(settings: Settings, bars: pd.DataFrame, strategy: Strategy,
                 benchmark_symbol: Optional[str] = None) -> BacktestResult:
    engine = BacktestEngine(settings, bars, strategy, benchmark_symbol=benchmark_symbol)
    result = engine.run()
    bench = None
    if not result.equity.empty and "benchmark_close" in result.equity.columns:
        bench = result.equity.set_index("trade_date")["benchmark_close"].dropna()
    result.metrics = compute_metrics(result.equity, result.trades, bench)
    return result
