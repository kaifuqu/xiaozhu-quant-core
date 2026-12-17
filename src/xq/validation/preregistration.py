"""预注册登记：在跑新想法前先把假设、样本区间、评判标准写死并落盘。

纪律：没有预注册记录的实验，结果不得用于申请放行（门禁代码可据此拒绝）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class ExperimentRecord:
    experiment_id: str
    hypothesis: str
    strategy_name: str
    rule_version: str
    params: Dict[str, Any]
    sample_start: str
    sample_end: str
    criteria: Dict[str, Any]
    config_hash: str
    code_version: str = "xq-1.0.0"
    created_at: str = ""
    note: str = ""


class ExperimentRegistry:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> List[ExperimentRecord]:
        if not self.path.exists():
            return []
        out: List[ExperimentRecord] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                out.append(ExperimentRecord(**d))
            except Exception:
                continue
        return out

    def register(self, hypothesis: str, strategy_name: str, rule_version: str, params: Dict[str, Any],
                 sample_start: str, sample_end: str, criteria: Dict[str, Any], config_hash: str,
                 note: str = "") -> ExperimentRecord:
        if not hypothesis.strip():
            raise ValueError("hypothesis 不能为空")
        if not criteria:
            raise ValueError("必须提前写死评判标准 criteria，禁止事后补标准")
        created = datetime.now(timezone.utc).isoformat(timespec="seconds")
        seed = f"{hypothesis}|{strategy_name}|{rule_version}|{sample_start}|{sample_end}|{created}"
        eid = "exp_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        rec = ExperimentRecord(
            experiment_id=eid, hypothesis=hypothesis.strip(), strategy_name=strategy_name,
            rule_version=rule_version, params=dict(params), sample_start=sample_start,
            sample_end=sample_end, criteria=dict(criteria), config_hash=config_hash,
            created_at=created, note=note,
        )
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(asdict(rec), ensure_ascii=False, sort_keys=True) + "\n")
        return rec

    def find(self, experiment_id: str) -> Optional[ExperimentRecord]:
        for r in self.load():
            if r.experiment_id == experiment_id:
                return r
        return None

    def validate_for_backtest(self, rule_version: str, config_hash: str,
                              sample_start: str, sample_end: str,
                              criteria: Dict[str, Any],
                              run_at: Optional[str] = None) -> tuple[bool, str]:
        """校验预注册记录：创建时间早于回测、样本区间覆盖、criteria 一致。"""
        try:
            run_dt = datetime.fromisoformat(run_at) if run_at else datetime.now(timezone.utc)
            if run_dt.tzinfo is None:
                run_dt = run_dt.replace(tzinfo=timezone.utc)
        except Exception:
            return False, f"run_at 时间格式非法: {run_at}"
        for r in self.load():
            if r.rule_version != rule_version or r.config_hash != config_hash:
                continue
            try:
                created = datetime.fromisoformat(r.created_at)
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
            except Exception:
                continue
            if created > run_dt:
                continue
            if str(r.sample_start) > str(sample_start) or str(r.sample_end) < str(sample_end):
                continue
            mismatch = [k for k, v in criteria.items() if r.criteria.get(k) != v]
            if mismatch:
                continue
            return True, r.experiment_id
        return False, "没有覆盖当前策略/配置/样本区间且 criteria 一致的预注册记录"

    def count(self) -> int:
        return len(self.load())

    def count_family(self, strategy_name: str, rule_version: str, config_hash: str,
                     sample_start: str, sample_end: str) -> int:
        """同一策略/配置/样本区间的实验族尝试次数（用于 multiple_testing 折扣）。"""
        n = 0
        for r in self.load():
            if (r.strategy_name == strategy_name and r.rule_version == rule_version
                    and r.config_hash == config_hash
                    and str(r.sample_start) == str(sample_start)
                    and str(r.sample_end) == str(sample_end)):
                n += 1
        return n
