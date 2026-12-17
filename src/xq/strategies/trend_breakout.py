"""策略 A：趋势突破 + 相对强度 + 放量确认（日线，低换手）。

假设（必须先用样本外数据证明，而不是相信）：
- 市场处于中期趋势向上（基准站上 regime MA）；
- 个股自身处于上升趋势（close > MA20 > MA60）；
- 个股相对强度为正（60 日涨幅 > 阈值）；
- 当日放量突破近 N 日（不含当日）最高价。
交易：次日开盘买入，出场交给统一的 ATR 风险预算 ExitManager。

rule_version: tb_v1.0
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Mapping

import pandas as pd

from xq.data.features import atr, roc, rolling_max_prior, sma, vol_sma
from xq.domain import Signal
from xq.strategies.base import Strategy, StrategyContext, StrategyMeta, register_strategy


@register_strategy("trend_breakout")
class TrendBreakoutStrategy(Strategy):
    meta = StrategyMeta(
        name="trend_breakout",
        rule_version="tb_v1.0",
        hypothesis="中期趋势向上 + 相对强度 + 放量突破的个股，在未来 5-15 个交易日内有正期望（需样本外验证）。",
        max_params=5,
        description="日线趋势突破策略（低频、长仓、次日开盘成交）",
    )

    @classmethod
    def default_params(cls) -> Dict[str, Any]:
        return {
            "breakout_days": 20,
            "vol_mult": 1.5,
            "roc_days": 60,
            "min_roc": 0.0,
            "regime_ma_days": 60,
        }

    def generate_signals(self, as_of: date, history: Mapping[str, pd.DataFrame],
                         context: StrategyContext) -> List[Signal]:
        p = self.params
        n_break = int(p["breakout_days"])
        vol_mult = float(p["vol_mult"])
        roc_days = int(p["roc_days"])
        min_roc = float(p["min_roc"])
        regime_ma = int(p["regime_ma_days"])

        # 1) 市场 regime：基准站上均线且均线不向下
        bench = history.get(context.index_symbol)
        if bench is None or len(bench) < regime_ma + 5:
            return []
        bench = bench.sort_values("trade_date")
        b_close = bench["close"]
        ma = sma(b_close, regime_ma)
        if pd.isna(ma.iloc[-1]) or b_close.iloc[-1] < ma.iloc[-1]:
            return []
        if ma.iloc[-1] < ma.iloc[-5]:
            return []

        # 2) 个股筛选
        signals: List[Signal] = []
        for sym in context.universe:
            df = history.get(sym)
            if df is None or len(df) < max(n_break, roc_days, regime_ma) + 20:
                continue
            df = df.sort_values("trade_date")
            if str(df["trade_date"].iloc[-1]) != str(as_of):
                continue
            close = df["close"]
            vol = df["volume"]
            if close.iloc[-1] <= sma(close, 20).iloc[-1] or sma(close, 20).iloc[-1] <= sma(close, 60).iloc[-1]:
                continue
            r = roc(close, roc_days).iloc[-1]
            if pd.isna(r) or r < min_roc:
                continue
            prior_high = rolling_max_prior(df["high"], n_break).iloc[-1]
            avg_vol = vol_sma(vol, 20).iloc[-1]
            if pd.isna(prior_high) or pd.isna(avg_vol) or avg_vol <= 0:
                continue
            if close.iloc[-1] < prior_high:
                continue
            if vol.iloc[-1] < vol_mult * avg_vol:
                continue
            a = atr(df, 14).iloc[-1]
            if pd.isna(a) or a <= 0:
                continue
            score = float(r) + (float(close.iloc[-1] / prior_high) - 1.0) * 10.0
            signals.append(Signal(
                symbol=sym,
                date=as_of,
                rule_version=self.rule_version,
                reason=f"trend_breakout: close>MA20>MA60, roc{roc_days}={r:.2%}, vol={vol.iloc[-1]/avg_vol:.2f}x, breakout>{n_break}d high",
                close=float(close.iloc[-1]),
                atr=float(a),
                stop_price=float(close.iloc[-1]) - 1.2 * float(a),  # 上限/下限由 ExitManager 统一夹逼
                score=score,
                industry=str(df["industry"].iloc[-1]) if "industry" in df.columns else "unknown",
                meta={"roc": float(r), "atr": float(a), "vol_ratio": float(vol.iloc[-1] / avg_vol),
                      "prior_high": float(prior_high)},
            ))

        # 信号按分数降序，由引擎负责仓位约束与名额控制
        signals.sort(key=lambda s: s.score, reverse=True)
        return signals
