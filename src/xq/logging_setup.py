"""xq 日志与脱敏。"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

_SECRET_PATTERNS = [
    re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key|webhook)\s*[=:]\s*([^\s&,;\"']+)"),
    re.compile(r"https?://[^\s\"']*(key|token|access_token)=([^&\s\"']+)", re.IGNORECASE),
]


def scrub_secrets(text: str) -> str:
    """把日志中的密钥打码，避免凭据泄漏。"""
    if not text:
        return text
    out = text
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: m.group(0).split(m.group(2))[0] + "***", out)
    return out


class SecretScrubFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            record.msg = scrub_secrets(msg)
            record.args = ()
        except Exception:
            pass
        return True


def setup_logging(level: int = logging.INFO, log_file: str | Path | None = None) -> logging.Logger:
    logger = logging.getLogger("xq")
    if logger.handlers:
        return logger
    logger.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(SecretScrubFilter())
    logger.addHandler(sh)
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        fh.addFilter(SecretScrubFilter())
        logger.addHandler(fh)
    logger.propagate = False
    return logger


def json_log(event: str, **fields: Any) -> str:
    payload: Dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "event": event,
        **fields,
    }
    return scrub_secrets(json.dumps(payload, ensure_ascii=False, default=str))
