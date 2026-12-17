"""统计工具：bootstrap 置信区间、Wilson 区间、purged K-Fold 切分。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import List, Sequence, Tuple

import numpy as np


def bootstrap_ci_mean(values: Sequence[float], iters: int = 2000, seed: int = 42,
                      alpha: float = 0.05) -> Tuple[float, float, float]:
    """返回 (mean, ci_low, ci_high)。空输入返回 (0, 0, 0)。"""
    arr = np.asarray(list(values), dtype=float)
    if arr.size == 0:
        return 0.0, 0.0, 0.0
    mean = float(arr.mean())
    if arr.size == 1:
        return mean, mean, mean
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, arr.size, size=(max(int(iters), 100), arr.size))
    means = arr[idx].mean(axis=1)
    lo = float(np.quantile(means, alpha / 2.0))
    hi = float(np.quantile(means, 1.0 - alpha / 2.0))
    return mean, lo, hi


def bootstrap_ci_mean_clustered(values: Sequence[float], clusters: Sequence[object],
                                iters: int = 2000, seed: int = 42,
                                alpha: float = 0.05) -> Tuple[float, float, float]:
    """按独立信号日（cluster）重抽样的 bootstrap CI。

    同一建仓日的多笔交易/重叠持仓不能被当作独立样本，否则 CI 会偏窄。
    """
    vals = [float(v) for v in values]
    cl = list(clusters)
    if not vals or len(vals) != len(cl):
        return bootstrap_ci_mean(vals, iters=iters, seed=seed, alpha=alpha)
    groups: dict[object, list[float]] = {}
    for v, c in zip(vals, cl):
        groups.setdefault(c, []).append(v)
    keys = list(groups.keys())
    if len(keys) < 2:
        return bootstrap_ci_mean(vals, iters=iters, seed=seed, alpha=alpha)
    rng = np.random.default_rng(seed)
    means = []
    for _ in range(max(int(iters), 100)):
        picks = rng.integers(0, len(keys), size=len(keys))
        sample = [x for k in picks for x in groups[keys[k]]]
        means.append(float(np.mean(sample)))
    mean = float(np.mean(vals))
    lo = float(np.quantile(means, alpha / 2.0))
    hi = float(np.quantile(means, 1.0 - alpha / 2.0))
    return mean, lo, hi


def wilson_interval(wins: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    """胜率的 Wilson 置信区间（小样本比正态近似稳）。"""
    if n <= 0:
        return 0.0, 0.0
    p = wins / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


@dataclass(frozen=True)
class PurgedFold:
    fold: int
    train_idx: Tuple[int, ...]
    test_idx: Tuple[int, ...]


def purged_kfold_splits(n_samples: int, n_splits: int = 5, embargo: int = 1) -> List[PurgedFold]:
    """Purged K-Fold：在训练集与测试集之间挖掉 embargo 个样本，避免时序近邻泄漏。

    用于信号收益序列的样本外评估。样本按时间升序编号 0..n-1。
    """
    if n_splits < 2:
        raise ValueError("n_splits 必须 >= 2")
    if n_samples <= n_splits:
        raise ValueError("样本数必须大于折数")
    folds: List[PurgedFold] = []
    fold_sizes = [n_samples // n_splits] * n_splits
    for i in range(n_samples % n_splits):
        fold_sizes[i] += 1
    start = 0
    bounds: List[Tuple[int, int]] = []
    for size in fold_sizes:
        bounds.append((start, start + size))
        start += size
    for k, (lo, hi) in enumerate(bounds):
        test = set(range(lo, hi))
        purge_lo = max(0, lo - embargo)
        purge_hi = min(n_samples, hi + embargo)
        banned = set(range(purge_lo, purge_hi))
        train = [i for i in range(n_samples) if i not in banned]
        folds.append(PurgedFold(fold=k, train_idx=tuple(train), test_idx=tuple(sorted(test))))
    return folds


def deflated_pass_threshold(n_trials: int, base_threshold: float = 1.96) -> float:
    """多重检验的保守门槛：尝试次数越多，要求的 t 统计量越高（Bonferroni 近似）。"""
    if n_trials <= 1:
        return base_threshold
    # 近似：Phi^{-1}(1 - alpha/(2*n_trials))，用 Cornish-Fisher 展开
    p = 0.05 / max(n_trials, 1)
    # 用正态分位近似（对常见尝试次数足够）
    approx = math.sqrt(max(2.0 * math.log(1.0 / p) - math.log(math.pi * math.log(1.0 / p)), 0.0))
    return max(base_threshold, approx)
