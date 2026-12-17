"""严格配置系统：YAML 加载、未知键报错、类型校验、快照与回滚。"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import typing
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

from xq.errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "settings.yaml"


@dataclass
class PathsConfig:
    data_dir: str = "data"
    reports_dir: str = "reports"
    ledger_dir: str = "ledger"
    snapshot_dir: str = "data/config_snapshots"


@dataclass
class DataConfig:
    provider: str = "synthetic"
    benchmark: str = "000300.SH"
    benchmark_secondary: str = "000905.SH"
    adj_policy: str = "qfq"
    tushare_calls_per_min: int = 400
    csv_dir: str = "data/csv"
    min_history_days: int = 60
    start_date: str = "2021-01-04"
    end_date: str = "2025-12-31"


@dataclass
class UniverseConfig:
    min_market_cap: float = 12_000_000_000.0
    exclude_st: bool = True
    min_listing_days: int = 120
    min_price: float = 2.0
    exclude_suspended: bool = True


@dataclass
class StrategyConfig:
    name: str = "trend_breakout"
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutionConfig:
    initial_cash: float = 1_000_000.0
    commission_rate: float = 0.0003
    min_commission: float = 5.0
    stamp_tax_rate: float = 0.0005
    transfer_fee_rate: float = 0.00001
    slippage_bps: float = 10.0
    board_lot: int = 100


@dataclass
class RiskConfig:
    risk_per_trade: float = 0.005
    max_single_weight: float = 0.10
    max_total_exposure: float = 0.80
    max_positions: int = 5
    max_daily_loss: float = 0.02
    max_drawdown_stop: float = 0.20
    halt_resume_after_days: int = 10
    max_industry_positions: int = 3
    cooldown_after_losses: int = 2
    cooldown_days: int = 3


@dataclass
class ExitConfig:
    stop_atr_mult: float = 1.2
    min_stop_pct: float = 0.010
    max_stop_pct: float = 0.045
    tp1_r: float = 1.0
    tp1_fraction: float = 0.3333
    tp2_r: float = 2.0
    tp2_fraction: float = 0.3333
    trailing_atr_mult: float = 1.5
    max_hold_days: int = 15


@dataclass
class ValidationConfig:
    min_trades: int = 100
    min_independent_days: int = 30
    min_sample_years: float = 5.0
    yearly_min_trades: int = 10
    yearly_min_expectancy: float = 0.0
    clustered_bootstrap: bool = True
    min_oos_trades: int = 100
    min_oos_positive_fold_ratio: float = 0.60
    require_oos_benchmark_excess: bool = True
    min_profit_factor: float = 1.30
    pessimistic_extra_cost_pct: float = 0.003
    bootstrap_iters: int = 2000
    bootstrap_seed: int = 42
    max_drawdown: float = 0.25
    top1_profit_share_max: float = 0.40
    top3_profit_share_max: float = 0.70
    require_benchmark_excess: bool = True
    param_perturbation_pct: float = 0.20
    require_param_robust: bool = True


@dataclass
class PaperConfig:
    enabled: bool = False


@dataclass
class Settings:
    paths: PathsConfig = field(default_factory=PathsConfig)
    data: DataConfig = field(default_factory=DataConfig)
    universe: UniverseConfig = field(default_factory=UniverseConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    exit: ExitConfig = field(default_factory=ExitConfig)
    validation: ValidationConfig = field(default_factory=ValidationConfig)
    paper: PaperConfig = field(default_factory=PaperConfig)
    _source_path: Optional[str] = field(default=None, repr=False, compare=False)

    # ---------- 序列化 ----------
    def to_dict(self) -> Dict[str, Any]:
        d = dataclasses.asdict(self)
        d.pop("_source_path", None)
        return d

    def config_hash(self) -> str:
        # 路径不进 hash：移动数据目录不应改变 rule_version 口径
        d = self.to_dict()
        d.pop("paths", None)
        payload = json.dumps(d, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def resolve(self, relative: str) -> Path:
        p = Path(relative)
        return p if p.is_absolute() else (self.root / p)

    @property
    def root(self) -> Path:
        return Path(self._source_path).resolve().parent.parent if self._source_path else PROJECT_ROOT

    @property
    def data_dir(self) -> Path:
        return self.resolve(self.paths.data_dir)

    @property
    def reports_dir(self) -> Path:
        return self.resolve(self.paths.reports_dir)

    @property
    def ledger_dir(self) -> Path:
        return self.resolve(self.paths.ledger_dir)

    @property
    def snapshot_dir(self) -> Path:
        return self.resolve(self.paths.snapshot_dir)

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.reports_dir, self.ledger_dir, self.snapshot_dir):
            p.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 严格构建
# ---------------------------------------------------------------------------
def _type_name(tp: Any) -> str:
    return getattr(tp, "__name__", str(tp))


def _build_dataclass(cls: Any, raw: Any, path: str) -> Any:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"配置节 {path} 必须是映射，实际为 {type(raw).__name__}")
    known = {f.name: f for f in fields(cls)}
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ConfigError(f"配置节 {path} 含未知键: {unknown}（拼写错误或未声明）")
    hints = typing.get_type_hints(cls)
    kwargs: Dict[str, Any] = {}
    for name, f in known.items():
        if name not in raw:
            continue
        kwargs[name] = _coerce(hints.get(name, Any), raw[name], f"{path}.{name}")
    obj = cls(**kwargs)
    if cls is Settings:
        _validate_business_rules(obj, path)
    return obj


def _coerce(tp: Any, value: Any, path: str) -> Any:
    if is_dataclass(tp):
        return _build_dataclass(tp, value, path)
    origin = typing.get_origin(tp)
    if origin is dict:
        if not isinstance(value, dict):
            raise ConfigError(f"{path} 必须是映射")
        return dict(value)
    if tp is bool:
        if not isinstance(value, bool):
            raise ConfigError(f"{path} 必须是布尔值，实际为 {value!r}")
        return value
    if tp is int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{path} 必须是整数，实际为 {value!r}")
        return value
    if tp is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{path} 必须是数值，实际为 {value!r}")
        return float(value)
    if tp is str:
        if not isinstance(value, str):
            raise ConfigError(f"{path} 必须是字符串，实际为 {value!r}")
        return value
    return value


def _validate_business_rules(s: Settings, path: str = "settings") -> None:
    def _bad(msg: str) -> None:
        raise ConfigError(f"{path}: {msg}")

    if s.universe.min_market_cap < 0:
        _bad("universe.min_market_cap 不能为负")
    if not (0 < s.risk.risk_per_trade <= 0.05):
        _bad("risk.risk_per_trade 必须在 (0, 5%] 之间")
    if not (0 < s.risk.max_single_weight <= 1):
        _bad("risk.max_single_weight 必须在 (0, 1] 之间")
    if not (0 <= s.risk.max_total_exposure <= 1):
        _bad("risk.max_total_exposure 必须在 [0, 1] 之间")
    if not (0 < s.exit.tp1_fraction < 1) or not (0 < s.exit.tp2_fraction < 1):
        _bad("exit.tp1_fraction/tp2_fraction 必须在 (0, 1) 之间")
    if s.exit.tp1_fraction + s.exit.tp2_fraction >= 1:
        _bad("exit.tp1_fraction + tp2_fraction 必须 < 1（保留底仓）")
    if not (0 < s.exit.min_stop_pct <= s.exit.max_stop_pct):
        _bad("exit.min_stop_pct 必须 > 0 且 <= max_stop_pct")
    if s.validation.min_trades <= 0 or s.validation.min_independent_days <= 0:
        _bad("validation 的样本门槛必须为正")
    if s.execution.initial_cash <= 0:
        _bad("execution.initial_cash 必须为正")
    if s.execution.board_lot <= 0:
        _bad("execution.board_lot 必须为正")
    if not (0 < s.execution.commission_rate < 0.01):
        _bad("execution.commission_rate 取值异常")
    if s.data.provider not in {"synthetic", "csv", "tushare", "akshare"}:
        _bad(f"data.provider 不支持: {s.data.provider}")


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_settings(path: Optional[str | Path] = None, overrides: Optional[Dict[str, Any]] = None) -> Settings:
    """加载配置。path 为 None 时使用项目默认 config/settings.yaml。未知键立即报错。"""
    cfg_path: Optional[Path] = None
    raw: Dict[str, Any] = {}
    if path is not None:
        cfg_path = Path(path)
    elif DEFAULT_CONFIG.exists():
        cfg_path = DEFAULT_CONFIG
    if cfg_path is not None:
        if not cfg_path.exists():
            raise ConfigError(f"配置文件不存在: {cfg_path}")
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ConfigError(f"配置文件顶层必须是映射: {cfg_path}")
        raw = loaded
    if overrides:
        raw = _deep_merge(raw, overrides)
    defaults = dataclasses.asdict(Settings())
    merged = _deep_merge(defaults, raw)
    settings = _build_dataclass(Settings, merged, "settings")
    object.__setattr__(settings, "_source_path", str(cfg_path) if cfg_path else str(DEFAULT_CONFIG))
    if cfg_path is None:
        object.__setattr__(settings, "_source_path", str(PROJECT_ROOT / "config" / "settings.yaml"))
    return settings


# ---------------------------------------------------------------------------
# 快照与回滚
# ---------------------------------------------------------------------------
def snapshot_config(settings: Settings, label: str = "") -> Path:
    sdir = settings.snapshot_dir
    sdir.mkdir(parents=True, exist_ok=True)
    h = settings.config_hash()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = sdir / f"settings_{ts}_{h}.yaml"
    text = yaml.safe_dump(settings.to_dict(), allow_unicode=True, sort_keys=False)
    header = f"# snapshot hash={h} label={label} ts={ts}\n"
    target.write_text(header + text, encoding="utf-8")
    return target


def list_snapshots(settings: Settings) -> list[Path]:
    sdir = settings.snapshot_dir
    if not sdir.exists():
        return []
    return sorted(sdir.glob("settings_*.yaml"))


def rollback_config(settings: Settings, snapshot: str | Path, target: Optional[Path] = None) -> Path:
    """用快照覆盖当前配置（默认覆盖 default config），返回写入路径。"""
    sp = Path(snapshot)
    if not sp.is_absolute():
        candidates = list(settings.snapshot_dir.glob(f"*{snapshot}*"))
        if not candidates:
            raise ConfigError(f"找不到快照: {snapshot}")
        sp = candidates[-1]
    if not sp.exists():
        raise ConfigError(f"快照不存在: {sp}")
    dest = target or (settings.root / "config" / "settings.yaml")
    shutil.copyfile(sp, dest)
    return dest


def generate_parameter_table(settings: Settings) -> str:
    """从配置自动生成 Markdown 参数表，杜绝手册与代码漂移。"""
    lines = ["| 配置节 | 键 | 值 |", "|---|---|---|"]
    for section, values in settings.to_dict().items():
        if not isinstance(values, dict):
            continue
        for k, v in values.items():
            lines.append(f"| {section} | `{k}` | `{v}` |")
    return "\n".join(lines) + "\n"
