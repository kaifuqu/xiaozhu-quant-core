"""纯函数特征库。

纪律：
- 任何用到未来信息的滚动特征必须显式 shift(1)（本库中 rolling_max_prior / rolling_min_prior 已处理）。
- 输入必须是按日期升序、单标的 DataFrame（索引可为日期或含 trade_date 列）。
- 输出不修改入参。
"""

from __future__ import annotations

from typing import Tuple

import numpy as np
import pandas as pd


def sma(series: pd.Series, n: int) -> pd.Series:
    if n <= 0:
        raise ValueError("n must be positive")
    return series.rolling(n, min_periods=n).mean()


def ema(series: pd.Series, n: int) -> pd.Series:
    if n <= 0:
        raise ValueError("n must be positive")
    return series.ewm(span=n, adjust=False, min_periods=n).mean()


def roc(series: pd.Series, n: int) -> pd.Series:
    return series / series.shift(n) - 1.0


def rolling_max_prior(series: pd.Series, n: int) -> pd.Series:
    """前 n 日（不含当日）最高价/收盘价——经典防未来函数口径。"""
    return series.shift(1).rolling(n, min_periods=n).max()


def rolling_min_prior(series: pd.Series, n: int) -> pd.Series:
    return series.shift(1).rolling(n, min_periods=n).min()


def vol_sma(volume: pd.Series, n: int) -> pd.Series:
    """前 n 日（不含当日）均量。"""
    return volume.shift(1).rolling(n, min_periods=n).mean()


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    if "pre_close" in df.columns and df["pre_close"].notna().any():
        prev_close = df["pre_close"].astype(float)
    hi = df["high"]
    lo = df["low"]
    tr1 = hi - lo
    tr2 = (hi - prev_close).abs()
    tr3 = (lo - prev_close).abs()
    return pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    """Wilder ATR：前 n 日平均真实波幅；不足 n 根为 NaN。"""
    tr = true_range(df)
    return tr.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    up = delta.clip(lower=0.0)
    down = (-delta).clip(lower=0.0)
    roll_up = up.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    roll_down = down.ewm(alpha=1.0 / n, adjust=False, min_periods=n).mean()
    rs = roll_up / roll_down.replace(0.0, np.nan)
    return 100.0 - 100.0 / (1.0 + rs)


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> Tuple[pd.Series, pd.Series, pd.Series]:
    dif = ema(close, fast) - ema(close, slow)
    dea = dif.ewm(span=signal, adjust=False).mean()
    hist = (dif - dea) * 2.0
    return dif, dea, hist


def bollinger(close: pd.Series, n: int = 20, k: float = 2.0) -> Tuple[pd.Series, pd.Series, pd.Series]:
    mid = sma(close, n)
    std = close.rolling(n, min_periods=n).std(ddof=0)
    return mid + k * std, mid, mid - k * std


def max_drawdown_series(close: pd.Series) -> float:
    if close.empty:
        return 0.0
    running = close.cummax()
    dd = close / running - 1.0
    return float(dd.min())


def add_basic_features(df: pd.DataFrame, ma_windows=(5, 20, 60, 120), atr_n: int = 14) -> pd.DataFrame:
    """给单标的日线补常用特征（按 symbol 分组后调用）；不修改入参。"""
    out = df.copy()
    for n in ma_windows:
        out[f"ma{n}"] = sma(out["close"], n)
    out["atr14"] = atr(out, atr_n)
    out["roc20"] = roc(out["close"], 20)
    out["roc60"] = roc(out["close"], 60)
    out["hh20_prior"] = rolling_max_prior(out["high"], 20)
    out["vol_ma20_prior"] = vol_sma(out["volume"], 20)
    return out
