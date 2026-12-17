"""策略 B：ETF 双动量轮动（研究/对照用，不在主引擎的个股流程里）。

假设：横截面动量 + 绝对动量过滤，在宽基/行业 ETF 上具有中长期正期望。
输入 symbols 视为 ETF 池；每月最后一个交易日产生“持有排序”，由调用方换算成调仓。
提供 generate_targets 供外部按月调仓回测使用。

rule_version: dm_v1.0
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Mapping, Optional

import pandas as pd

from xq.data.features import roc, sma
from xq.domain import Signal
from xq.strategies.base import Strategy, StrategyContext, StrategyMeta, register_strategy


@register_strategy("etf_dual_momentum")
class ETFDualMomentumStrategy(Strategy):
    meta = StrategyMeta(
        name="etf_dual_momentum",
        rule_version="dm_v1.0",
        hypothesis="ETF 横截面动量 + 绝对动量过滤（close > MA200）在年度尺度上具有正期望。",
        max_params=5,
        description="ETF 双动量轮动（月度调仓，持仓 1 只/等权 TopK）",
    )

    @classmethod
    def default_params(cls) -> Dict[str, Any]:
        return {
            "lookback": 120,
            "top_k": 1,
            "abs_ma": 200,
            "min_momentum": 0.0,
        }

    def generate_targets(self, as_of: date, history: Mapping[str, pd.DataFrame],
                         context: StrategyContext) -> List[Dict[str, Any]]:
        p = self.params
        lookback = int(p["lookback"])
        top_k = int(p["top_k"])
        abs_ma = int(p["abs_ma"])
        min_mom = float(p["min_momentum"])
        ranked: List[Dict[str, Any]] = []
        for sym in context.universe:
            df = history.get(sym)
            if df is None or len(df) < max(lookback, abs_ma) + 2:
                continue
            df = df.sort_values("trade_date")
            close = df["close"]
            mom = roc(close, lookback).iloc[-1]
            ma = sma(close, abs_ma).iloc[-1]
            if pd.isna(mom) or pd.isna(ma):
                continue
            if close.iloc[-1] <= ma or mom <= min_mom:
                continue
            ranked.append({"symbol": sym, "momentum": float(mom), "close": float(close.iloc[-1])})
        ranked.sort(key=lambda x: x["momentum"], reverse=True)
        return ranked[:top_k]

    def generate_signals(self, as_of: date, history: Mapping[str, pd.DataFrame],
                         context: StrategyContext) -> List[Signal]:
        targets = self.generate_targets(as_of, history, context)
        out: List[Signal] = []
        for t in targets:
            sym = t["symbol"]
            df = history[sym].sort_values("trade_date")
            out.append(Signal(
                symbol=sym, date=as_of, rule_version=self.rule_version,
                reason=f"etf_dual_momentum: lookback={self.params['lookback']} mom={t['momentum']:.2%}",
                close=t["close"], atr=0.0, stop_price=0.0, score=t["momentum"],
                industry=str(df["industry"].iloc[-1]) if "industry" in df.columns else "unknown",
                meta={"momentum": t["momentum"]},
            ))
        return out
