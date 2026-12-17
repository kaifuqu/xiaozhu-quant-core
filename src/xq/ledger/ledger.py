"""追加式账本：所有决策、成交、门禁结论落盘为 JSONL，可重放、可审计。"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


def _json_default(obj: Any) -> Any:
    if is_dataclass(obj):
        return asdict(obj)
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if hasattr(obj, "item"):
        try:
            return obj.item()
        except Exception:
            pass
    if isinstance(obj, (set, tuple)):
        return list(obj)
    return str(obj)


class JsonlLedger:
    """单文件追加账本。每条记录带 ts、seq、prev_digest、type、payload 与 payload 摘要。

    .head 锚点记录最后一条 seq/digest，用于检测尾部截断。
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.head_path = Path(str(self.path) + ".head")

    def _last_seq(self) -> int:
        if not self.path.exists():
            return 0
        last = 0
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    last = max(last, int(json.loads(line).get("seq", 0)))
                except Exception:
                    continue
        return last

    def _last_meta(self) -> tuple[int, str]:
        if not self.path.exists():
            return 0, ""
        last_seq, last_digest = 0, ""
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    last_seq = int(rec.get("seq", last_seq))
                    last_digest = str(rec.get("digest", last_digest))
                except Exception:
                    continue
        return last_seq, last_digest

    def _chain_matches_anchor(self, anchor_seq: int, anchor_digest: str) -> bool:
        """校验整条链，并确认 anchor 指向链上的历史节点。"""
        prev_seq, prev_digest = 0, ""
        captured = None
        if anchor_seq == 0:
            captured = ""
        for rec in self.read_all():
            if int(rec.get("seq", 0)) != prev_seq + 1:
                return False
            payload = rec.get("payload")
            digest = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False, default=_json_default).encode("utf-8")
            ).hexdigest()[:16]
            if digest != rec.get("digest"):
                return False
            if "prev_digest" in rec and str(rec.get("prev_digest", "")) != prev_digest:
                return False
            prev_seq = int(rec["seq"])
            prev_digest = digest
            if prev_seq == anchor_seq:
                captured = digest
        return prev_seq >= anchor_seq and captured == anchor_digest

    def append(self, kind: str, payload: Any) -> Dict[str, Any]:
        rec_payload = payload.to_dict() if hasattr(payload, "to_dict") else payload
        digest = hashlib.sha256(
            json.dumps(rec_payload, sort_keys=True, ensure_ascii=False, default=_json_default).encode("utf-8")
        ).hexdigest()[:16]
        last_seq, last_digest = self._last_meta()
        if self.head_path.exists():
            try:
                anchor = json.loads(self.head_path.read_text(encoding="utf-8"))
                anchor_seq = int(anchor.get("seq", 0))
                anchor_digest = str(anchor.get("digest", ""))
                if anchor_seq != last_seq or anchor_digest != last_digest:
                    # 允许“记录已 fsync、anchor 尚未推进”的崩溃窗口继续追写；
                    # anchor 超前或链校验失败则视为截断/篡改，拒绝追加。
                    if not (anchor_seq < last_seq and self._chain_matches_anchor(anchor_seq, anchor_digest)):
                        raise ValueError("ledger 尾部截断或 .head 锚点不匹配，拒绝继续追加")
            except ValueError:
                raise
            except Exception:
                raise ValueError("ledger .head 锚点损坏，拒绝继续追加")
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "seq": last_seq + 1,
            "type": kind,
            "prev_digest": last_digest,
            "digest": digest,
            "payload": rec_payload,
        }
        line = json.dumps(record, ensure_ascii=False, default=_json_default)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())
        tmp = self.head_path.with_suffix(".head.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            f.write(json.dumps({"seq": record["seq"], "digest": digest}, ensure_ascii=False))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.head_path)
        return record

    def read_all(self, kind: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        out: List[Dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if kind is None or rec.get("type") == kind:
                    out.append(rec)
        return out

    def verify_chain(self) -> bool:
        """校验 seq 连续、prev_digest 链接、digest 与 payload 一致，以及尾部 anchor。"""
        prev_seq = 0
        prev_digest = ""
        for rec in self.read_all():
            if rec.get("seq") != prev_seq + 1:
                return False
            payload = rec.get("payload")
            digest = hashlib.sha256(
                json.dumps(payload, sort_keys=True, ensure_ascii=False, default=_json_default).encode("utf-8")
            ).hexdigest()[:16]
            if digest != rec.get("digest"):
                return False
            if "prev_digest" in rec and str(rec.get("prev_digest", "")) != prev_digest:
                return False
            prev_seq = int(rec["seq"])
            prev_digest = digest
        if self.head_path.exists():
            try:
                anchor = json.loads(self.head_path.read_text(encoding="utf-8"))
            except Exception:
                return False
            if int(anchor.get("seq", 0)) != prev_seq or str(anchor.get("digest", "")) != prev_digest:
                return False
        return True
