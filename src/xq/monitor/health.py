"""运行体检：关键、少量、可执行的检查项。"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from xq.calendar import TradingCalendar
from xq.config import Settings, load_settings


@dataclass
class HealthCheck:
    name: str
    status: str  # OK | WARN | FAIL
    detail: str

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class HealthReport:
    checks: List[HealthCheck]
    generated_at: str

    @property
    def ok(self) -> bool:
        return not any(c.status == "FAIL" for c in self.checks)

    def to_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "generated_at": self.generated_at,
                "checks": [c.to_dict() for c in self.checks]}


def run_health_checks(settings: Settings, as_of: Optional[date] = None,
                      heartbeat_path: Optional[str | Path] = None,
                      max_heartbeat_hours: float = 24.0,
                      min_free_gb: float = 1.0,
                      max_data_lag_sessions: int = 2) -> HealthReport:
    checks: List[HealthCheck] = []
    d = as_of or date.today()

    # 1) 配置可加载 + hash（必须检查传入的 settings，而不是默认配置）
    try:
        checks.append(HealthCheck("config", "OK", f"config_hash={settings.config_hash()}"))
    except Exception as exc:
        checks.append(HealthCheck("config", "FAIL", f"配置校验失败: {exc}"))

    # 2) 交易日历锚定
    cal: Optional[TradingCalendar] = None
    try:
        cal = TradingCalendar()
        chk = cal.prev_trading_day(d + timedelta(days=1))
        checks.append(HealthCheck("calendar", "OK", f"is_trading_day({d})={cal.is_trading_day(d)}, last_session={chk}"))
    except Exception as exc:
        checks.append(HealthCheck("calendar", "FAIL", str(exc)))

    # 3) 数据新鲜度：最新分区必须接近最近交易日，而不是“存在分区就 OK”
    roots = [("data_freshness", settings.data_dir)]
    provider_root = settings.data_dir / settings.data.provider
    if settings.data.provider != "synthetic" and provider_root.exists():
        roots.append((f"data_freshness_{settings.data.provider}", provider_root))
    for name, root in roots:
        try:
            manifest = root / "bars_manifest.json"
            if not manifest.exists():
                checks.append(HealthCheck(name, "WARN", f"尚未写入任何行情分区（预期 {root}）"))
                continue
            parts = json.loads(manifest.read_text(encoding="utf-8")).get("partitions", {})
            if not parts:
                checks.append(HealthCheck(name, "WARN", f"manifest 分区为空（{root}）"))
                continue
            latest_s = max(parts.keys())
            latest = date.fromisoformat(str(latest_s)[:10])
            if cal is None:
                checks.append(HealthCheck(name, "WARN", f"最新分区 {latest_s}，但交易日历不可用"))
                continue
            last_session = cal.prev_trading_day(d + timedelta(days=1))
            if latest > last_session:
                checks.append(HealthCheck(name, "WARN", f"最新分区 {latest_s} 晚于最近交易日 {last_session}"))
                continue
            lag = max(len(cal.sessions(latest, last_session)) - 1, 0)
            status = "FAIL" if lag > max_data_lag_sessions else ("WARN" if lag > 0 else "OK")
            checks.append(HealthCheck(
                name, status,
                f"最新分区 {latest_s}，最近交易日 {last_session}，落后 {lag} 个交易日"
                f"（阈值 {max_data_lag_sessions}）"))
        except Exception as exc:
            checks.append(HealthCheck(name, "FAIL", str(exc)))

    # 4) 磁盘剩余空间
    try:
        usage = shutil.disk_usage(str(settings.root))
        free_gb = usage.free / (1024 ** 3)
        status = "OK" if free_gb >= min_free_gb else "WARN"
        checks.append(HealthCheck("disk_space", status, f"剩余 {free_gb:.2f} GiB"))
    except Exception as exc:
        checks.append(HealthCheck("disk_space", "WARN", str(exc)))

    # 5) 配置快照存在性
    snaps = list(settings.snapshot_dir.glob("settings_*.yaml")) if settings.snapshot_dir.exists() else []
    checks.append(HealthCheck("config_snapshot", "OK" if snaps else "WARN",
                              f"{len(snaps)} 个快照" if snaps else "尚未创建配置快照（xq config snapshot）"))

    # 6) 心跳新鲜度
    if heartbeat_path is not None:
        hp = Path(heartbeat_path)
        if not hp.exists():
            checks.append(HealthCheck("heartbeat", "WARN", f"心跳文件不存在: {hp}"))
        else:
            age_h = (datetime.now().timestamp() - hp.stat().st_mtime) / 3600.0
            checks.append(HealthCheck("heartbeat", "OK" if age_h <= max_heartbeat_hours else "FAIL",
                                      f"心跳年龄 {age_h:.2f} 小时"))

    return HealthReport(checks=checks, generated_at=datetime.now().isoformat(timespec="seconds"))
