"""股票池构建：市值门禁、ST、上市天数、价格、停牌过滤。

原版小杰系统最有价值的工程纪律之一：市值门槛取数层 + 写库层 + 体检三层保险。
这里把它收口为纯函数 + 显式日志，便于单测与复用。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pandas as pd

from xq.config import UniverseConfig


@dataclass
class UniverseStats:
    total: int
    passed: int
    rejected: dict


def filter_universe(day_bars: pd.DataFrame, cfg: UniverseConfig) -> tuple[pd.DataFrame, UniverseStats]:
    """对单日全市场行情应用股票池过滤，返回 (通过的数据, 统计)。"""
    if day_bars is None or day_bars.empty:
        return pd.DataFrame(columns=getattr(day_bars, "columns", [])), UniverseStats(0, 0, {})
    rejected = {"market_cap": 0, "st": 0, "listing_days": 0, "price": 0, "suspended": 0, "invalid": 0}
    df = day_bars.copy()
    n_total = len(df)

    mask_invalid = df[["open", "high", "low", "close"]].isna().any(axis=1) | (df["close"] <= 0)
    rejected["invalid"] = int(mask_invalid.sum())
    df = df[~mask_invalid]

    if "market_cap" in df.columns and cfg.min_market_cap > 0:
        bad = df["market_cap"].isna() | (df["market_cap"] < cfg.min_market_cap)
        rejected["market_cap"] = int(bad.sum())
        df = df[~bad]

    if cfg.exclude_st and "is_st" in df.columns:
        bad = df["is_st"].astype(bool)
        rejected["st"] = int(bad.sum())
        df = df[~bad]

    if cfg.min_listing_days > 0 and "listing_days" in df.columns:
        bad = df["listing_days"].astype(float) < cfg.min_listing_days
        rejected["listing_days"] = int(bad.sum())
        df = df[~bad]

    if cfg.min_price > 0:
        bad = df["close"] < cfg.min_price
        rejected["price"] = int(bad.sum())
        df = df[~bad]

    if cfg.exclude_suspended and "suspended" in df.columns:
        bad = df["suspended"].astype(bool) | (df["volume"] <= 0)
        rejected["suspended"] = int(bad.sum())
        df = df[~bad]

    stats = UniverseStats(total=n_total, passed=len(df), rejected=rejected)
    return df.reset_index(drop=True), stats


def apply_universe(day_bars: pd.DataFrame, cfg: UniverseConfig) -> pd.DataFrame:
    df, _ = filter_universe(day_bars, cfg)
    return df
