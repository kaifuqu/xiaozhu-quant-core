"""模拟盘增量与幂等测试：只处理新交易日，重复运行不重复追加。"""

from __future__ import annotations

import json
from datetime import date

import pytest

from xq.config import load_settings
from xq.data.provider import SyntheticProvider
from xq.paper import PaperEngine
from xq.strategies import StrategyRegistry


def _settings(tmp_path):
    s = load_settings()
    s.paths.data_dir = str(tmp_path / "data")
    s.paths.reports_dir = str(tmp_path / "reports")
    s.paths.ledger_dir = str(tmp_path / "ledger")
    s.paths.snapshot_dir = str(tmp_path / "snaps")
    s.paper.enabled = True
    s.ensure_dirs()
    return s


def test_paper_incremental_and_idempotent(tmp_path):
    s = _settings(tmp_path)
    bars1 = SyntheticProvider(n_symbols=5, seed=11).fetch(date(2022, 1, 4), date(2022, 6, 30))
    cls = StrategyRegistry.get("trend_breakout")
    strat = cls(s.strategy.params)
    engine = PaperEngine(s, strat)
    st1 = engine.run_and_persist(bars1)
    assert st1.last_date == str(bars1["trade_date"].max())
    eq_path = s.data_dir / "paper" / "paper_equity.jsonl"
    n1 = len(eq_path.read_text(encoding="utf-8").splitlines())

    # 同一批数据再跑：不应该重复追加净值
    st2 = engine.run_and_persist(bars1)
    assert st2.last_date == st1.last_date
    n2 = len(eq_path.read_text(encoding="utf-8").splitlines())
    assert n2 == n1

    # 追加新数据：只处理新增交易日，行数增加但不重复
    bars2 = SyntheticProvider(n_symbols=5, seed=11).fetch(date(2022, 1, 4), date(2022, 12, 31))
    st3 = engine.run_and_persist(bars2)
    assert st3.last_date == str(bars2["trade_date"].max())
    n3 = len(eq_path.read_text(encoding="utf-8").splitlines())
    assert n3 > n2
    dates = [json.loads(line)["trade_date"] for line in eq_path.read_text(encoding="utf-8").splitlines()]
    assert len(dates) == len(set(dates)), "净值账本出现重复交易日"

    # 状态文件可读，且持仓/挂单/风控状态在结构中
    state = json.loads((s.data_dir / "paper" / "paper_state.json").read_text(encoding="utf-8"))
    for key in ("positions", "pending_orders", "risk", "last_date", "cash"):
        assert key in state
    assert state["metrics"], "paper 状态必须包含滚动指标"
    assert "n_trades" in state["metrics"]
