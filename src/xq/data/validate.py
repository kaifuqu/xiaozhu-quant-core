"""数据质量校验：宁可缺数据报错，绝不静默补 0。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import List, Optional

import pandas as pd

BAR_REQUIRED = ["symbol", "trade_date", "open", "high", "low", "close", "pre_close", "volume"]


@dataclass
class QualityIssue:
    code: str
    severity: str  # ERROR | WARN
    message: str
    rows: int = 0


@dataclass
class QualityReport:
    issues: List[QualityIssue] = field(default_factory=list)

    @property
    def errors(self) -> List[QualityIssue]:
        return [i for i in self.issues if i.severity == "ERROR"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def raise_if_errors(self) -> None:
        from xq.errors import DataError
        if self.errors:
            msg = "; ".join(f"{i.code}: {i.message}" for i in self.errors[:5])
            raise DataError(f"数据质量校验未通过: {msg}")


def validate_bars(df: pd.DataFrame, min_rows: int = 1, max_missing_ratio: float = 0.02,
                  check_calendar: bool = True) -> QualityReport:
    report = QualityReport()
    if df is None or df.empty:
        report.issues.append(QualityIssue("EMPTY", "ERROR", "数据为空"))
        return report
    missing_cols = [c for c in BAR_REQUIRED if c not in df.columns]
    if missing_cols:
        report.issues.append(QualityIssue("MISSING_COLUMNS", "ERROR", f"缺少列 {missing_cols}"))
        return report
    if len(df) < min_rows:
        report.issues.append(QualityIssue("TOO_FEW_ROWS", "ERROR", f"行数 {len(df)} < {min_rows}"))

    null_ratio = df[["symbol", "trade_date", "open", "high", "low", "close"]].isna().mean().max()
    if null_ratio > 0:
        n_bad = int(df[["symbol", "trade_date", "open", "high", "low", "close"]].isna().any(axis=1).sum())
        report.issues.append(QualityIssue("NULL_OHLC", "ERROR" if null_ratio > max_missing_ratio else "WARN",
                                          f"OHLC 空值比例 {null_ratio:.4%}", n_bad))

    dup = int(df.duplicated(subset=["symbol", "trade_date"]).sum())
    if dup:
        report.issues.append(QualityIssue("DUPLICATE_KEYS", "ERROR", f"(symbol, trade_date) 重复 {dup} 行", dup))

    price_cols = ["open", "high", "low", "close"]
    neg = int((df[price_cols] <= 0).any(axis=1).sum())
    if neg:
        report.issues.append(QualityIssue("NON_POSITIVE_PRICE", "ERROR", f"非正价格 {neg} 行", neg))
    bad_hl = int((df["high"] < df["low"]).sum())
    if bad_hl:
        report.issues.append(QualityIssue("HIGH_LT_LOW", "ERROR", f"high < low {bad_hl} 行", bad_hl))
    out_range = int(((df["high"] < df[["open", "close"]].max(axis=1)) |
                     (df["low"] > df[["open", "close"]].min(axis=1))).sum())
    if out_range:
        report.issues.append(QualityIssue("OHLC_OUT_OF_RANGE", "WARN", f"OHLC 逻辑异常 {out_range} 行", out_range))
    neg_vol = int((df["volume"] < 0).sum())
    if neg_vol:
        report.issues.append(QualityIssue("NEGATIVE_VOLUME", "ERROR", f"负成交量 {neg_vol} 行", neg_vol))

    # 交易日历校验（可选）
    if check_calendar and "trade_date" in df.columns:
        from xq.calendar import TradingCalendar
        cal = TradingCalendar()
        dates = pd.to_datetime(df["trade_date"]).dt.date.unique().tolist()
        non_trading = [d for d in dates if not cal.is_trading_day(d)]
        if non_trading:
            report.issues.append(QualityIssue("NON_TRADING_DAY", "ERROR",
                                              f"包含非交易日 {len(non_trading)} 天，例如 {non_trading[:3]}"))
        out_of_range = [d for d in dates if cal.is_out_of_range(d)]
        if out_of_range:
            report.issues.append(QualityIssue("OUT_OF_CALENDAR_RANGE", "WARN",
                                              f"日期超出内置日历范围，仅按工作日近似 {len(out_of_range)} 天，"
                                              f"例如 {out_of_range[:3]}"))
    # 每只股票连续性问题（停牌除外）
    return report


def validate_symbol_coverage(df: pd.DataFrame, start: date, end: date,
                             calendar_expected_days: Optional[int] = None) -> QualityReport:
    """检查数据日期覆盖与重复；用于日增量同步后的门禁。"""
    report = QualityReport()
    if df is None or df.empty:
        report.issues.append(QualityIssue("EMPTY", "ERROR", "数据为空"))
        return report
    dates = pd.to_datetime(df["trade_date"]).dt.date
    if dates.min() < start or dates.max() > end:
        report.issues.append(QualityIssue("DATE_RANGE", "WARN",
                                          f"数据日期范围 {dates.min()}~{dates.max()} 超出请求 {start}~{end}"))
    n_days = dates.nunique()
    if calendar_expected_days is not None and n_days < calendar_expected_days:
        report.issues.append(QualityIssue("MISSING_DAYS", "ERROR",
                                          f"覆盖交易日 {n_days} < 期望 {calendar_expected_days}"))
    return report
