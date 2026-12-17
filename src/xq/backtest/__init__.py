"""回测层：事件驱动引擎、绩效指标、向量化校验。"""

from xq.backtest.engine import BacktestEngine, BacktestResult
from xq.backtest.runner import run_backtest
from xq.backtest.metrics import compute_metrics

__all__ = ["BacktestEngine", "BacktestResult", "run_backtest", "compute_metrics"]
