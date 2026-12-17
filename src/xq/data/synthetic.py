"""确定性合成市场生成器。

用途：离线演示、测试、验证逻辑。它人为嵌入市场 regime、个股趋势与波动，
**不代表真实市场，任何回测结果都不能当作真实收益预期**。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import List

import numpy as np
import pandas as pd

from xq.calendar import TradingCalendar
from xq.data.provider import BAR_COLUMNS


def _symbols(n: int) -> List[str]:
    out: List[str] = []
    boards = [("60", "SH"), ("00", "SZ"), ("30", "SZ"), ("688", "SH")]
    for i in range(n):
        prefix, exch = boards[i % len(boards)]
        code = f"{prefix}{1000 + i:04d}" if prefix in ("60", "00") else f"{prefix}{1000 + i:04d}"
        out.append(f"{code}.{exch}")
    return out


def generate_market(start: date, end: date, n_symbols: int = 36, seed: int = 20260101,
                    calendar: TradingCalendar | None = None) -> pd.DataFrame:
    cal = calendar or TradingCalendar()
    dates = cal.sessions(start, end)
    if len(dates) < 80:
        raise ValueError("合成市场至少需要 80 个交易日")
    rng = np.random.default_rng(seed)
    syms = _symbols(n_symbols)
    T = len(dates)

    # 市场 regime：缓慢变化的漂移 + 两段明显回撤周期
    t = np.arange(T)
    market_drift = 0.00035 + 0.00055 * np.sin(t / 55.0) + 0.00025 * np.sign(np.sin(t / 130.0))
    bear = np.zeros(T)
    for i in range(T):
        if 260 <= i < 310 or 520 <= i < 570:
            bear[i] = -0.0012
    market_ret = market_drift + bear + rng.normal(0, 0.009, size=T)

    industries = ["tech", "finance", "consumer", "health", "energy"]
    rows = []
    for idx, sym in enumerate(syms):
        ind = industries[idx % len(industries)]
        beta = rng.uniform(0.75, 1.35)
        alpha = rng.normal(0.00025, 0.0004)
        idio = rng.normal(0, rng.uniform(0.011, 0.022), size=T)
        # 部分股票带有一段中期趋势（用于让趋势策略有可检验结构）
        trend_wave = np.zeros(T)
        if idx % 3 == 0:
            phase = rng.integers(60, max(61, T - 180))
            trend_wave[phase:phase + 120] = rng.uniform(0.0012, 0.0024)
        elif idx % 3 == 1:
            phase = rng.integers(100, max(101, T - 200))
            trend_wave[phase:phase + 90] = rng.uniform(-0.0015, -0.0004)
        raw_ret = beta * market_ret + alpha + idio + trend_wave
        raw_ret = np.clip(raw_ret, -0.098, 0.098)
        # 主板 ±10% 幅度（合成标的统一按 10% 处理）
        price = float(rng.uniform(8.0, 60.0))
        shares = float(rng.uniform(2.5e8, 8.0e9))
        # 市值门禁：少数小市值票会被 universe 过滤掉
        if idx % 11 == 0:
            shares *= 0.2
        streak_up = np.zeros(T, dtype=bool)
        streak_dn = np.zeros(T, dtype=bool)
        # 构造几个连续涨停（停牌/涨跌停边界测试）
        for _ in range(rng.integers(1, 3)):
            p = int(rng.integers(60, T - 10))
            streak_up[p:p + 2] = True

        prev_close = price
        for i, d in enumerate(dates):
            r = raw_ret[i]
            if streak_up[i]:
                r = 0.10
            r = float(np.clip(r, -0.10, 0.10))
            open_p = prev_close * (1.0 + rng.normal(0, 0.006))
            close_p = prev_close * (1.0 + r)
            high_p = max(open_p, close_p) * (1.0 + abs(rng.normal(0, 0.008)))
            low_p = min(open_p, close_p) * (1.0 - abs(rng.normal(0, 0.008)))
            # 对齐涨停/跌停
            up_lim = round(prev_close * 1.10, 2)
            dn_lim = round(prev_close * 0.90, 2)
            close_p = min(max(close_p, dn_lim), up_lim)
            high_p = min(max(high_p, max(open_p, close_p)), up_lim)
            low_p = max(min(low_p, min(open_p, close_p)), dn_lim)
            open_p = min(max(open_p, dn_lim), up_lim)
            volume = float(rng.uniform(2e6, 2e7)) * (1.0 + (abs(r) > 0.04) * rng.uniform(0.2, 1.0))
            turnover = float(volume / shares * 100.0)
            suspended = bool(rng.random() < 0.002)
            if suspended:
                open_p = high_p = low_p = close_p = prev_close
                volume = 0.0
                turnover = 0.0
            rows.append({
                "symbol": sym, "trade_date": d,
                "open": round(open_p, 2), "high": round(high_p, 2), "low": round(low_p, 2),
                "close": round(close_p, 2), "pre_close": round(prev_close, 2),
                "volume": volume, "amount": volume * close_p,
                "turnover_rate": round(turnover, 4),
                "market_cap": close_p * shares,
                "is_st": bool(rng.random() < 0.004),
                "suspended": suspended,
                "listing_days": int(rng.integers(30, 4000)),
                "industry": ind,
                "adj_factor": 1.0,
        "adj_scale": 1.0,
            })
            prev_close = close_p

    df = pd.DataFrame(rows)

    # 基准指数（000300.SH）作为特殊 symbol 写入同一张表
    idx_price = 3800.0
    idx_rows = []
    for i, d in enumerate(dates):
        prev = idx_price
        idx_price = max(500.0, idx_price * (1.0 + market_ret[i]))
        o = prev * (1.0 + rng.normal(0, 0.003))
        c = idx_price
        hi = max(o, c) * 1.004
        lo = min(o, c) * 0.996
        idx_rows.append({
            "symbol": "000300.SH", "trade_date": d,
            "open": round(o, 2), "high": round(hi, 2), "low": round(lo, 2),
            "close": round(c, 2), "pre_close": round(prev, 2),
            "volume": 1e9, "amount": 1e11, "turnover_rate": 1.0,
            "market_cap": 4.0e12, "is_st": False, "suspended": False,
            "listing_days": 5000, "industry": "index",
        })
    df = pd.concat([df, pd.DataFrame(idx_rows)], ignore_index=True)
    return df[BAR_COLUMNS].sort_values(["trade_date", "symbol"]).reset_index(drop=True)
