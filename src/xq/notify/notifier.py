"""通知层：只推已过门禁的信号/复盘摘要；支持去重、脱敏、无网络时降级为控制台。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


def mask_webhook(url: str) -> str:
    return re.sub(r"(key|token|access_token)=([^&]+)", r"\1=***", str(url))


def mask_text(text: str) -> str:
    return re.sub(r"(?i)(token|secret|password|api[_-]?key|webhook)\s*[=:]\s*([^\s&,;\"']+)", r"\1=***",
                  str(text))


class DedupStore:
    """基于 key 的推送去重账本（JSON 文件），防止同一内容重复刷屏。"""

    def __init__(self, path: str | Path, window_seconds: int = 12 * 3600):
        self.path = Path(path)
        self.window = int(window_seconds)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> Dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def allow(self, key: str) -> bool:
        now = datetime.now(timezone.utc).timestamp()
        data = self._load()
        ts = data.get(key)
        if ts is not None:
            try:
                if now - float(ts) < self.window:
                    return False
            except ValueError:
                pass
        data[key] = str(now)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return True


@dataclass
class Notifier:
    webhook_url: str = ""
    dedup: Optional[DedupStore] = None
    sink: Callable[[str], None] = print
    sent: List[str] = field(default_factory=list)

    def send_markdown(self, title: str, content: str, dedup_key: Optional[str] = None) -> bool:
        text = mask_text(f"## {title}\n{content}")
        key = dedup_key or hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        if self.dedup is not None and not self.dedup.allow(key):
            return False
        if self.webhook_url:
            try:
                payload = {"msgtype": "markdown", "markdown": {"content": text}}
                req = urllib.request.Request(
                    self.webhook_url, data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    resp.read()
                self.sent.append(key)
                return True
            except Exception:
                # 网络失败时降级到本地 sink，不丢消息、不把异常抛给交易链路
                pass
        self.sink(text)
        self.sent.append(key)
        return True
