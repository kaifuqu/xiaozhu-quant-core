"""共享测试夹具：把 src 加入 sys.path、构造小样本合成数据与 Settings。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from xq.config import Settings, load_settings
from xq.data.provider import SyntheticProvider


@pytest.fixture(scope="session")
def project_root() -> Path:
    return ROOT


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    s = load_settings(ROOT / "config" / "settings.yaml")
    # 所有输出写入临时目录，避免污染仓库
    s.paths.data_dir = str(tmp_path / "data")
    s.paths.reports_dir = str(tmp_path / "reports")
    s.paths.ledger_dir = str(tmp_path / "ledger")
    s.paths.snapshot_dir = str(tmp_path / "data" / "config_snapshots")
    s.ensure_dirs()
    return s


@pytest.fixture(scope="session")
def small_market():
    from datetime import date
    return SyntheticProvider(n_symbols=6, seed=7).fetch(date(2022, 1, 4), date(2023, 6, 30))
