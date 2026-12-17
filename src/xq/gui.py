"""本地 Web GUI：单页查看总览、运行命令、查看报告与预注册。

只监听本机；不提供远程访问。命令通过 subprocess 走现有 CLI，不复制交易逻辑。
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from xq.config import DEFAULT_CONFIG, PROJECT_ROOT, Settings, load_settings
from xq.errors import ConfigError, DataError
from xq.monitor import run_health_checks
from xq.validation.preregistration import ExperimentRegistry

UI_FILE = PROJECT_ROOT / "ui" / "index.html"
MAX_JOBS = 2
ARTIFACT_ROOTS = ("reports", "docs", "ledger", "data/paper", "data/agent_reports")
PUBLIC_SETTINGS_KEYS = ("data", "strategy", "validation", "execution", "exit", "universe", "risk", "paper")


def _iso_mtime(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec="seconds")


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(PROJECT_ROOT))
    except Exception:
        return str(path)


def _config_path(raw: Any) -> Path:
    return Path(str(raw)).resolve() if raw else DEFAULT_CONFIG


def _settings(raw: Any = None) -> Settings:
    return load_settings(_config_path(raw))


def _settings_summary(settings: Settings) -> Dict[str, Any]:
    raw = settings.to_dict()
    return {k: raw[k] for k in PUBLIC_SETTINGS_KEYS if k in raw}


def _artifact_index(settings: Settings) -> List[Dict[str, Any]]:
    roots = [("reports", settings.reports_dir), ("docs", PROJECT_ROOT / "docs"),
             ("ledger", settings.ledger_dir), ("paper", settings.data_dir / "paper"),
             ("agent", settings.data_dir / "agent_reports")]
    files: List[Dict[str, Any]] = []
    for label, root in roots:
        if not root.exists():
            continue
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            try:
                files.append({
                    "path": _rel(p),
                    "root": label,
                    "name": p.name,
                    "size": p.stat().st_size,
                    "mtime": _iso_mtime(p),
                    "ext": p.suffix.lower(),
                })
            except OSError:
                continue
    files.sort(key=lambda x: x["mtime"], reverse=True)
    return files[:400]


def _latest_json(pattern: str, reports_dir: Path) -> Optional[Dict[str, Any]]:
    candidates = sorted(reports_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            data["_file"] = _rel(p)
            data["_mtime"] = _iso_mtime(p)
            return data
        except Exception:
            continue
    return None


def _latest_report(reports_dir: Path, pattern: str) -> Optional[Dict[str, Any]]:
    candidates = sorted(reports_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    if not candidates:
        return None
    p = candidates[0]
    return {"path": _rel(p), "name": p.name, "mtime": _iso_mtime(p), "size": p.stat().st_size}


def _tushare_symbols() -> str:
    candidates = [PROJECT_ROOT / "config" / "tushare_judge_symbols.txt",
                  PROJECT_ROOT / "reports" / "tushare_judge_symbols.txt"]
    for p in candidates:
        try:
            if p.exists():
                return p.read_text(encoding="utf-8").strip()
        except Exception:
            continue
    return ""


def _paper_state(settings: Settings) -> Optional[Dict[str, Any]]:
    p = settings.data_dir / "paper" / "paper_state.json"
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    except Exception:
        return None


def overview(raw_config: Any = None) -> Dict[str, Any]:
    settings = _settings(raw_config)
    reports = settings.reports_dir
    latest_gate = _latest_json("*_gate_report.json", reports)
    latest_metrics = _latest_json("*_metrics.json", reports)
    latest_report = _latest_report(reports, "*_report.md")
    prereg = []
    try:
        reg = ExperimentRegistry(settings.ledger_dir / "experiments.jsonl")
        for r in reg.load():
            prereg.append({
                "experiment_id": r.experiment_id, "hypothesis": r.hypothesis,
                "strategy_name": r.strategy_name, "rule_version": r.rule_version,
                "sample_start": r.sample_start, "sample_end": r.sample_end,
                "criteria": r.criteria, "created_at": r.created_at,
            })
    except Exception:
        pass
    try:
        health = run_health_checks(settings).to_dict()
    except Exception as exc:
        health = {"ok": False, "checks": [{"name": "health", "status": "FAIL", "detail": str(exc)}]}
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config_path": _rel(_config_path(raw_config)),
        "config_hash": settings.config_hash(),
        "settings": _settings_summary(settings),
        "latest_gate": latest_gate,
        "latest_metrics": latest_metrics,
        "latest_report": latest_report,
        "health": health,
        "prereg": prereg,
        "symbols": _tushare_symbols(),
        "paper_state": _paper_state(settings),
        "artifacts": _artifact_index(settings),
    }


def _resolve_artifact(raw: str, settings: Settings) -> Path:
    if not raw:
        raise ValueError("缺少文件路径")
    p = Path(raw)
    candidate = p.resolve() if p.is_absolute() else (PROJECT_ROOT / p).resolve()
    allowed = [settings.reports_dir.resolve(), (PROJECT_ROOT / "docs").resolve(),
               settings.ledger_dir.resolve(), (settings.data_dir / "paper").resolve(),
               (settings.data_dir / "agent_reports").resolve()]
    if not any(candidate == root or root in candidate.parents for root in allowed):
        raise ValueError("该路径不在允许查看的目录内")
    if not candidate.is_file():
        raise ValueError("文件不存在")
    return candidate


def _build_command(action: str, params: Dict[str, Any]) -> List[str]:
    action = str(action or "")
    cmd: List[str] = [sys.executable, "-m", "xq"]
    config = str(params.get("config") or "").strip()
    if config:
        cmd += ["--config", config]

    def add_common() -> None:
        for key, flag in (("start", "--start"), ("end", "--end"), ("strategy", "--strategy"),
                          ("provider", "--provider"), ("symbols", "--symbols"), ("csv_dir", "--csv-dir")):
            value = str(params.get(key) or "").strip()
            if value:
                cmd.extend([flag, value])

    def add_validation_flags() -> None:
        for key, flag in (("with_perturbation", "--with-perturbation"),
                          ("with_walkforward", "--with-walkforward"),
                          ("live_approved", "--live-approved")):
            if bool(params.get(key)):
                cmd.append(flag)

    if action in ("test",):
        return [sys.executable, "-m", "pytest", "-q"]
    if action == "demo":
        cmd.append("demo")
        add_common()
        add_validation_flags()
        if bool(params.get("report")):
            cmd.append("--report")
    elif action == "backtest":
        cmd.append("backtest")
        add_common()
        if bool(params.get("report")):
            cmd.append("--report")
    elif action == "validate":
        cmd.append("validate")
        add_common()
        add_validation_flags()
        if params.get("stem"):
            cmd += ["--stem", str(params["stem"])]
    elif action == "paper":
        cmd.append("paper")
        add_common()
        if bool(params.get("enable", True)):
            cmd.append("--enable")
    elif action == "doctor":
        return [sys.executable, "-m", "xq", "doctor"]
    elif action == "config_snapshot":
        cmd += ["config", "snapshot"]
        if params.get("label"):
            cmd += ["--label", str(params["label"])]
    elif action in ("config_list", "config_table"):
        cmd += ["config", action.split("_", 1)[1]]
    elif action == "prereg_list":
        cmd += ["prereg", "list"]
    elif action == "prereg_add":
        cmd += ["prereg", "add"]
        if params.get("hypothesis"):
            cmd += ["--hypothesis", str(params["hypothesis"])]
        if params.get("criteria"):
            cmd += ["--criteria", str(params["criteria"])]
        if params.get("sample_start"):
            cmd += ["--sample-start", str(params["sample_start"])]
        if params.get("sample_end"):
            cmd += ["--sample-end", str(params["sample_end"])]
        if params.get("name"):
            cmd += ["--name", str(params["name"])]
        if params.get("rule_version"):
            cmd += ["--rule-version", str(params["rule_version"])]
    elif action == "agent_brief":
        cmd += ["agent", "brief"]
        stem = str(params.get("stem") or params.get("label") or "").strip()
        if stem:
            cmd += ["--stem", stem]
    elif action == "agent_prereg_audit":
        cmd.append("agent")
        cmd.append("prereg-audit")
    else:
        raise ValueError(f"未知动作: {action}")
    return cmd


def _is_write_action(action: str) -> bool:
    """观察模式默认只允许读动作；所有会生成报告/账本/模拟账户的动作都需要显式操作模式。"""
    return str(action or "") not in {
        "test", "doctor", "config_list", "config_table", "prereg_list", "agent_prereg_audit",
    }


class Job:
    def __init__(self, action: str, command: List[str]):
        self.job_id = uuid.uuid4().hex[:10]
        self.action = action
        self.command = command
        self.lines: deque[str] = deque(maxlen=4000)
        self.status = "running"
        self.exit_code: Optional[int] = None
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.finished_at: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None
        self.lock = threading.Lock()

    def add(self, line: str) -> None:
        with self.lock:
            self.lines.append(line.rstrip("\r\n"))

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            return {
                "job_id": self.job_id, "action": self.action, "command": self.command,
                "status": self.status, "exit_code": self.exit_code,
                "started_at": self.started_at, "finished_at": self.finished_at,
                "output": "\n".join(self.lines), "line_count": len(self.lines),
            }


class JobStore:
    def __init__(self):
        self._jobs: Dict[str, Job] = {}
        self._lock = threading.Lock()

    def start(self, action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        command = _build_command(action, params)
        with self._lock:
            active = sum(1 for j in self._jobs.values() if j.status == "running")
            if active >= MAX_JOBS:
                raise RuntimeError(f"同时最多运行 {MAX_JOBS} 个任务，请等待当前任务结束")
            job = Job(action, command)
            self._jobs[job.job_id] = job
        thread = threading.Thread(target=self._run, args=(job,), daemon=True)
        thread.start()
        return job.snapshot()

    def _run(self, job: Job) -> None:
        env = os.environ.copy()
        src = str(PROJECT_ROOT / "src")
        old = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = src + (os.pathsep + old if old else "")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        job.add("$ " + " ".join(job.command))
        try:
            job.proc = subprocess.Popen(
                job.command, cwd=str(PROJECT_ROOT), stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                bufsize=1, env=env,
            )
            if job.proc.stdout is not None:
                for line in job.proc.stdout:
                    job.add(line)
            code = job.proc.wait()
            with job.lock:
                job.exit_code = code
                job.status = "success" if code == 0 else ("cancelled" if job.status == "cancelled" else "failed")
                job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            job.add(f"[进程结束] exit_code={code}")
        except Exception as exc:
            with job.lock:
                job.status = "failed"
                job.exit_code = -1
                job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
            job.add(f"[启动失败] {type(exc).__name__}: {exc}")

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [j.snapshot() for j in sorted(self._jobs.values(), key=lambda x: x.started_at, reverse=True)]

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job.proc is None or job.status != "running":
            return False
        job.status = "cancelled"
        try:
            job.proc.terminate()
        except Exception:
            pass
        return True


JOBS = JobStore()


class ApiHandler(BaseHTTPRequestHandler):
    server_version = "XQGui/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[gui] {self.address_string()} {fmt % args}", flush=True)

    def _send(self, status: int, body: bytes, content_type: str,
              headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"ok": False, "error": message})

    def _settings(self) -> Settings:
        return _settings(parse_qs(urlparse(self.path).query).get("config", [None])[0])

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path in ("/", "/index.html"):
                if not UI_FILE.exists():
                    self._error(503, "ui/index.html 不存在")
                    return
                self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
                return
            if path == "/favicon.ico":
                self._send(204, b"", "image/x-icon")
                return
            if path == "/api/overview":
                self._json(200, overview(query.get("config", [None])[0]))
                return
            if path == "/api/health":
                settings = self._settings()
                self._json(200, run_health_checks(settings).to_dict())
                return
            if path == "/api/prereg":
                settings = self._settings()
                reg = ExperimentRegistry(settings.ledger_dir / "experiments.jsonl")
                self._json(200, [{
                    "experiment_id": r.experiment_id, "hypothesis": r.hypothesis,
                    "strategy_name": r.strategy_name, "rule_version": r.rule_version,
                    "sample_start": r.sample_start, "sample_end": r.sample_end,
                    "criteria": r.criteria, "created_at": r.created_at,
                } for r in reg.load()])
                return
            if path == "/api/tushare-symbols":
                self._json(200, {"symbols": _tushare_symbols()})
                return
            if path == "/api/jobs":
                self._json(200, {"jobs": JOBS.list()})
                return
            if path.startswith("/api/jobs/"):
                job = JOBS.get(path.rsplit("/", 1)[-1])
                if job is None:
                    self._error(404, "任务不存在")
                else:
                    self._json(200, job.snapshot())
                return
            if path == "/api/file":
                raw = query.get("path", [""])[0]
                download = query.get("download", ["0"])[0] == "1"
                try:
                    target = _resolve_artifact(raw, self._settings())
                    body = target.read_bytes()
                    ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                    if target.suffix.lower() in (".md", ".json", ".csv", ".txt", ".yaml", ".yml", ".log"):
                        ctype = ctype + "; charset=utf-8" if "charset" not in ctype else ctype
                    headers = {"Content-Disposition": f'attachment; filename="{target.name}"'} if download else {}
                    self._send(200, body, ctype, headers)
                except Exception as exc:
                    self._error(400, str(exc))
                return
            self._error(404, "未知路径")
        except Exception as exc:
            self._error(500, f"{type(exc).__name__}: {exc}")

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/api/run":
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8") if length else "{}"
                data = json.loads(body or "{}")
                action = str(data.get("action") or "")
                params = data.get("params") or {}
                if not isinstance(params, dict):
                    raise ValueError("params 必须是对象")
                if _is_write_action(action) and not bool(data.get("operate")):
                    self._error(403, "当前是观察模式；开启操作模式后才能执行会写入报告/账本/模拟账户的动作")
                    return
                self._json(200, {"ok": True, "job": JOBS.start(action, params)})
                return
            if parsed.path.startswith("/api/jobs/") and parsed.path.endswith("/cancel"):
                job_id = parsed.path.split("/")[-2]
                ok = JOBS.cancel(job_id)
                self._json(200, {"ok": ok})
                return
            if parsed.path == "/api/refresh":
                self._json(200, overview())
                return
            self._error(404, "未知路径")
        except (ConfigError, DataError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
            self._error(400, str(exc))
        except Exception as exc:
            self._error(500, f"{type(exc).__name__}: {exc}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="XQ 本地图形界面")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args(argv)
    server = ThreadingHTTPServer((args.host, args.port), ApiHandler)
    url = f"http://{args.host}:{server.server_address[1]}"
    print(f"XQ GUI 已启动: {url}", flush=True)
    print("关闭此窗口或按 Ctrl+C 停止服务。", flush=True)
    if not args.no_browser:
        threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在停止 XQ GUI...", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
