"""策略基类、元数据与注册表。

策略约定（硬约束）：
1. 策略是纯函数式：generate_signals(as_of, history, context) 只读历史，返回 Signal 列表。
2. history 中每只标的的 DataFrame 仅包含 trade_date <= as_of 的数据。
3. 策略只表达“开仓意图”，不直接下单、不读写数据库、不修改传入数据。
4. 任何规则改动必须变更 rule_version；不同版本样本禁止混算。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Callable, Dict, List, Mapping, Optional, Type

import pandas as pd

from xq.domain import Signal
from xq.errors import StrategyError


@dataclass(frozen=True)
class StrategyMeta:
    name: str
    rule_version: str
    hypothesis: str
    max_params: int = 5
    description: str = ""


@dataclass
class StrategyContext:
    """策略运行上下文：只读环境信息。"""

    index_symbol: str = "000300.SH"
    universe: List[str] = field(default_factory=list)
    equity: float = 0.0
    open_positions: int = 0
    max_positions: int = 5
    config_hash: str = ""
    code_version: str = ""
    as_of: date | None = None


class Strategy(ABC):
    meta: StrategyMeta

    def __init__(self, params: Optional[Dict[str, Any]] = None):
        self.params: Dict[str, Any] = dict(self.default_params())
        if params:
            unknown = set(params) - set(self.default_params())
            if unknown:
                raise StrategyError(f"策略 {self.meta.name} 收到未知参数: {sorted(unknown)}")
            self.params.update(params)
        if len(self.params) > self.meta.max_params:
            raise StrategyError(
                f"策略 {self.meta.name} 参数数量 {len(self.params)} 超过上限 {self.meta.max_params}（防过拟合）"
            )

    @classmethod
    @abstractmethod
    def default_params(cls) -> Dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def generate_signals(self, as_of: date, history: Mapping[str, pd.DataFrame],
                         context: StrategyContext) -> List[Signal]:
        raise NotImplementedError

    def prepare_history(self, frames_by_symbol: Mapping[str, pd.DataFrame]) -> Mapping[str, pd.DataFrame]:
        """可选：一次性因果特征预计算；默认原样返回。实现必须只用当日及以前数据。"""
        return frames_by_symbol

    @property
    def rule_version(self) -> str:
        return self.meta.rule_version


_REGISTRY: Dict[str, Type[Strategy]] = {}


def register_strategy(name: str) -> Callable[[Type[Strategy]], Type[Strategy]]:
    def deco(cls: Type[Strategy]) -> Type[Strategy]:
        if not getattr(cls, "meta", None):
            raise StrategyError(f"策略 {cls.__name__} 缺少 meta")
        _REGISTRY[name] = cls
        return cls

    return deco


class StrategyRegistry:
    @staticmethod
    def names() -> List[str]:
        return sorted(_REGISTRY)

    @staticmethod
    def get(name: str) -> Type[Strategy]:
        if name not in _REGISTRY:
            raise StrategyError(f"未注册的策略: {name}，可用: {StrategyRegistry.names()}")
        return _REGISTRY[name]


def get_strategy(name: str, params: Optional[Dict[str, Any]] = None) -> Strategy:
    return StrategyRegistry.get(name)(params)


# 导入以完成注册（放在文件末尾避免循环导入）
from xq.strategies import etf_dual_momentum as _etf_mod  # noqa: E402,F401
from xq.strategies import trend_breakout as _tb_mod  # noqa: E402,F401
