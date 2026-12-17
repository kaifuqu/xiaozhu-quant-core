"""GUI 回归：命令构造与可查看文件边界。"""

from __future__ import annotations

import pytest

from xq.config import PathsConfig, Settings
from xq.cli import _report_data_declaration
from xq.gui import _build_command, _is_write_action, _resolve_artifact


def test_gui_command_builder_validate_flags():
    cmd = _build_command("validate", {
        "provider": "tushare", "symbols": "000001.SZ,600000.SH",
        "start": "2021-01-04", "end": "2025-12-31", "stem": "check",
        "with_perturbation": True, "with_walkforward": True, "live_approved": True,
    })
    assert cmd[:3] == [__import__("sys").executable, "-m", "xq"]
    assert cmd[3:5] == ["validate", "--start"]
    for item in ("--provider", "tushare", "--symbols", "000001.SZ,600000.SH"):
        assert item in cmd
    assert "--with-perturbation" in cmd
    assert "--with-walkforward" in cmd
    assert "--live-approved" in cmd
    assert cmd[-2:] == ["--stem", "check"]


def test_gui_artifact_guard(tmp_path):
    settings = Settings(paths=PathsConfig(
        data_dir=str(tmp_path / "data"), reports_dir=str(tmp_path / "reports"),
        ledger_dir=str(tmp_path / "ledger"), snapshot_dir=str(tmp_path / "snap")))
    reports = tmp_path / "reports"
    reports.mkdir(parents=True)
    allowed = reports / "ok.md"
    allowed.write_text("ok", encoding="utf-8")
    assert _resolve_artifact(str(allowed), settings) == allowed.resolve()

    outside = tmp_path / "secret.json"
    outside.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        _resolve_artifact(str(outside), settings)


def test_gui_unknown_action_rejected():
    with pytest.raises(ValueError):
        _build_command("rm -rf", {})


def test_gui_write_action_boundary():
    assert not _is_write_action("test")
    assert not _is_write_action("doctor")
    assert not _is_write_action("prereg_list")
    assert _is_write_action("paper")
    assert _is_write_action("prereg_add")
    assert _is_write_action("validate")


def test_report_declaration_uses_provider():
    assert "合成数据" in _report_data_declaration("synthetic")
    assert "真实/本地数据" in _report_data_declaration("tushare")
    assert "合成数据" not in _report_data_declaration("tushare")
