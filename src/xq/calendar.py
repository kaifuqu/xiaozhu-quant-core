"""交易日历（唯一真相源）。

默认使用"A 股工作日 + 内置节假日表"的近似日历；可通过 holidays.txt 覆盖/追加
（每行一个 YYYY-MM-DD）。所有模块（数据、回测、模拟盘）必须共用同一个 Calendar 实例。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Set

# 官方节假日（休市日），用于离线演示与测试；真实生产可由数据源日历覆盖。
_CN_HOLIDAYS_2021 = {
    "2021-01-01", "2021-02-11", "2021-02-12", "2021-02-15", "2021-02-16", "2021-02-17",
    "2021-04-05", "2021-05-03", "2021-05-04", "2021-05-05", "2021-06-14", "2021-09-20",
    "2021-09-21", "2021-10-01", "2021-10-04", "2021-10-05", "2021-10-06", "2021-10-07",
}
_CN_HOLIDAYS_2022 = {
    "2022-01-03", "2022-01-31", "2022-02-01", "2022-02-02", "2022-02-03", "2022-02-04",
    "2022-04-04", "2022-04-05", "2022-05-02", "2022-05-03", "2022-05-04", "2022-06-03",
    "2022-09-12", "2022-10-03", "2022-10-04", "2022-10-05", "2022-10-06", "2022-10-07",
}
_CN_HOLIDAYS_2023 = {
    "2023-01-02", "2023-01-23", "2023-01-24", "2023-01-25", "2023-01-26", "2023-01-27",
    "2023-04-05", "2023-05-01", "2023-05-02", "2023-05-03", "2023-06-22", "2023-06-23",
    "2023-09-29", "2023-10-02", "2023-10-03", "2023-10-04", "2023-10-05", "2023-10-06",
}
_CN_HOLIDAYS_2024 = {
    "2024-01-01", "2024-02-09", "2024-02-12", "2024-02-13", "2024-02-14", "2024-02-15",
    "2024-02-16", "2024-04-04", "2024-04-05", "2024-05-01", "2024-05-02", "2024-05-03",
    "2024-06-10", "2024-09-16", "2024-09-17", "2024-10-01", "2024-10-02", "2024-10-03",
    "2024-10-04", "2024-10-07",
}
_CN_HOLIDAYS_2025 = {
    "2025-01-01", "2025-01-28", "2025-01-29", "2025-01-30", "2025-01-31", "2025-02-03",
    "2025-02-04", "2025-04-04", "2025-05-01", "2025-05-02", "2025-05-05", "2025-06-02",
    "2025-10-01", "2025-10-02", "2025-10-03", "2025-10-06", "2025-10-07", "2025-10-08",
}
_CN_HOLIDAYS_2026 = {
    "2026-01-01", "2026-01-02", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
    "2026-02-20", "2026-04-06", "2026-05-01", "2026-05-04", "2026-05-05", "2026-06-19",
    "2026-09-25", "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",
    "2026-10-08",
}
DEFAULT_HOLIDAYS: Set[date] = {
    date.fromisoformat(d) for d in (
        _CN_HOLIDAYS_2021 | _CN_HOLIDAYS_2022 | _CN_HOLIDAYS_2023 |
        _CN_HOLIDAYS_2024 | _CN_HOLIDAYS_2025 | _CN_HOLIDAYS_2026
    )
}


@dataclass
class TradingCalendar:
    holidays: Set[date] = field(default_factory=lambda: set(DEFAULT_HOLIDAYS))
    extra_closed: Set[date] = field(default_factory=set)

    @classmethod
    def load(cls, path: Optional[str | Path] = None) -> "TradingCalendar":
        cal = cls()
        if path is not None and Path(path).exists():
            for line in Path(path).read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    cal.holidays.add(date.fromisoformat(line[:10]))
                except ValueError:
                    continue
        return cal

    def is_trading_day(self, d: date | str) -> bool:
        if isinstance(d, str):
            d = date.fromisoformat(d)
        if d in self.extra_closed or d in self.holidays:
            return False
        return d.weekday() < 5

    def next_trading_day(self, d: date | str, include_self: bool = False) -> date:
        if isinstance(d, str):
            d = date.fromisoformat(d)
        cur = d if include_self else d + timedelta(days=1)
        for _ in range(30):
            if self.is_trading_day(cur):
                return cur
            cur += timedelta(days=1)
        raise ValueError(f"找不到 {d} 之后的交易日")

    def prev_trading_day(self, d: date | str, include_self: bool = False) -> date:
        if isinstance(d, str):
            d = date.fromisoformat(d)
        cur = d if include_self else d - timedelta(days=1)
        for _ in range(30):
            if self.is_trading_day(cur):
                return cur
            cur -= timedelta(days=1)
        raise ValueError(f"找不到 {d} 之前的交易日")

    def sessions(self, start: date | str, end: date | str) -> List[date]:
        if isinstance(start, str):
            start = date.fromisoformat(start)
        if isinstance(end, str):
            end = date.fromisoformat(end)
        out: List[date] = []
        cur = start
        while cur <= end:
            if self.is_trading_day(cur):
                out.append(cur)
            cur += timedelta(days=1)
        return out

    def count_sessions(self, start: date | str, end: date | str) -> int:
        return len(self.sessions(start, end))

    def shift(self, d: date, n: int) -> date:
        """向后/向前移动 n 个交易日。"""
        cur = d
        step = 1 if n >= 0 else -1
        for _ in range(abs(n)):
            cur = self.next_trading_day(cur) if step > 0 else self.prev_trading_day(cur)
        return cur

    def is_out_of_range(self, d: date) -> bool:
        """内置节假日表覆盖 2021-2026；之外的日期只能按工作日近似。"""
        return not (date(2021, 1, 1) <= d <= date(2026, 12, 31))
