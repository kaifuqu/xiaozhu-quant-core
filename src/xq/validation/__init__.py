"""验证层：统计工具、放行门禁、walk-forward 与预注册。"""

from xq.validation.gates import GateCheck, GateReport, evaluate_gates, assert_live_allowed
from xq.validation.stats import bootstrap_ci_mean, wilson_interval, purged_kfold_splits

__all__ = [
    "GateCheck", "GateReport", "evaluate_gates", "assert_live_allowed",
    "bootstrap_ci_mean", "wilson_interval", "purged_kfold_splits",
]
