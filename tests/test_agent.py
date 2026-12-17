"""Agent 层测试：只读边界、审查卡校验、门禁解释、归因与简报产物。"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from xq.agent import ResearchAssistant, build_review_card, validate_card
from xq.domain import ClosedTrade


def _trades_rows():
    rows = []
    for i, (reason, pnl_pct) in enumerate([("tp1", 0.04), ("stop_loss", -0.02), ("time_stop", 0.01),
                                           ("stop_gap", -0.03), ("tp2", 0.06)]):
        rows.append({
            "trade_id": f"t{i}", "symbol": f"60000{i}.SH", "rule_version": "tb_v1.0",
            "entry_date": str(date(2024, 1, 2) + timedelta(days=i)),
            "exit_date": str(date(2024, 1, 9) + timedelta(days=i)),
            "entry_price": 10.0, "avg_exit_price": 10.0 * (1 + pnl_pct), "qty": 100,
            "pnl": 1000.0 * pnl_pct, "pnl_pct": pnl_pct, "r_multiple": pnl_pct / 0.02,
            "hold_days": 5, "exit_reason": reason,
        })
    return rows


def test_review_card_validate_and_compliance():
    t = ClosedTrade(
        "t1", "600001.SH", "tb_v1.0", date(2024, 1, 2), date(2024, 1, 9),
        10.0, 10.4, 100, Decimal("38.0"), 0.04, 2.0, 5, "tp1", Decimal("5.0"),
        legs=[{"date": "2024-01-02", "side": "buy", "qty": 100, "price": 10.0}],
    )
    card = build_review_card(t)
    assert card.compliance == "follows_rules"
    assert validate_card(card) == []
    bad = card.to_dict()
    bad["pnl"] = "not-a-number"
    bad["disclaimer"] = ""
    errs = validate_card(bad)
    assert any("pnl" in e for e in errs)
    assert any("disclaimer" in e for e in errs)


def test_review_card_includes_entry_evidence():
    t = ClosedTrade(
        "t-evidence", "600001.SH", "tb_v1.0", date(2024, 1, 2), date(2024, 1, 9),
        10.0, 10.4, 100, Decimal("38.0"), 0.04, 2.0, 5, "tp1", Decimal("5.0"),
        entry_reason="trend_breakout: close>MA20>MA60", entry_stop=9.0, entry_atr=0.4,
        entry_industry="tech", max_hold_days=20,
        entry_meta={"benchmark_close": 3800.0, "regime_ma": 3700.0, "regime_ok": True,
                    "roc": 0.12, "vol_ratio": 1.8, "prior_high": 9.8},
    )
    card = build_review_card(t)
    ev = card.evidence
    assert ev["entry_reason"] == "trend_breakout: close>MA20>MA60"
    assert ev["initial_stop"] == 9.0
    assert ev["stop_distance"] == 1.0
    assert ev["stop_distance_pct"] == 0.1
    assert ev["atr"] == 0.4
    assert ev["industry"] == "tech"
    assert ev["market_regime"]["benchmark_close"] == 3800.0
    assert ev["signal_meta"]["vol_ratio"] == 1.8
    assert ev["actual_r"] == 2.0


def test_attribute_trades_summary():
    rows = _trades_rows()
    attr = ResearchAssistant.attribute_trades(rows)
    assert attr["n"] == 5
    assert set(attr["by_exit_reason"]) == {"tp1", "stop_loss", "time_stop", "stop_gap", "tp2"}
    assert attr["by_exit_reason"]["stop_loss"]["win_rate"] == 0.0
    assert attr["best"]["exit_reason"] == "tp2"
    assert attr["worst"]["exit_reason"] == "stop_gap"
    empty = ResearchAssistant.attribute_trades([])
    assert empty["n"] == 0


def test_explain_gate_fail_closed_and_never_suggests_relaxing():
    gate = {
        "verdict": "REJECT",
        "checks": [
            {"name": "min_trades", "passed": True, "value": 228, "threshold": 100, "detail": ""},
            {"name": "benchmark_excess>0", "passed": False, "value": -0.54, "threshold": 0.0,
             "detail": "相对基准超额"},
        ],
        "failing": ["benchmark_excess>0"],
    }
    lines = ResearchAssistant.explain_gate(gate)
    text = "\n".join(lines)
    assert "REJECT" in text
    assert "benchmark_excess>0" in text
    assert "不能改门槛" in text
    assert "视为未通过" in "\n".join(ResearchAssistant.explain_gate({}))


def test_daily_postmortem_and_cards_are_written_and_read_only(tmp_path: Path):
    out = tmp_path / "agent_reports"
    ra = ResearchAssistant(out)
    rows = _trades_rows()

    class _Obj:
        def __init__(self, r):
            self.__dict__.update(r)
            self.pnl = str(r["pnl"])
            self.legs = [{"side": "buy"}, {"side": "sell"}]
            self.fees = "5"

    trades = [_Obj(r) for r in rows]
    p = ra.daily_postmortem(date(2024, 1, 31), trades, {"n_trades": 5, "win_rate": 0.6},
                            gate={"verdict": "REJECT", "checks": [], "failing": []})
    text = p.read_text(encoding="utf-8")
    assert "不构成投资建议" in text and "门禁解释" in text
    cards_path = ra.trade_cards(date(2024, 1, 31), trades)
    payload = json.loads(cards_path.read_text(encoding="utf-8"))
    assert payload["count"] == 5 and payload["disclaimer"]
    for c in payload["cards"]:
        assert validate_card(c) == []


def test_brief_from_reports_reads_only_and_writes_agent_dir(tmp_path: Path):
    reports = tmp_path / "reports"
    ledger = tmp_path / "ledger"
    reports.mkdir(); ledger.mkdir()
    (reports / "demo_metrics.json").write_text(json.dumps({"n_trades": 5, "win_rate": 0.6}), encoding="utf-8")
    gate = {"verdict": "REJECT", "checks": [{"name": "x", "passed": False, "value": 1, "threshold": 2}],
            "failing": ["x"]}
    (reports / "demo_gate_report.json").write_text(json.dumps(gate), encoding="utf-8")
    header = "trade_id,symbol,rule_version,entry_date,exit_date,entry_price,avg_exit_price,qty,pnl,pnl_pct,r_multiple,hold_days,exit_reason\n"
    lines = [header]
    for r in _trades_rows():
        lines.append("{trade_id},{symbol},{rule_version},{entry_date},{exit_date},{entry_price},{avg_exit_price},"
                     "{qty},{pnl},{pnl_pct},{r_multiple},{hold_days},{exit_reason}\n".format(**r))
    (reports / "demo_trades.csv").write_text("".join(lines), encoding="utf-8")
    before = {p.name: p.read_bytes() for p in reports.iterdir()}

    out = tmp_path / "agent_out"
    ra = ResearchAssistant(out)
    paths = ra.brief_from_reports(reports, ledger, stem="demo", as_of=date(2024, 2, 1))
    assert paths["brief_md"].exists() and paths["brief_json"].exists() and paths["cards"].exists()
    md = paths["brief_md"].read_text(encoding="utf-8")
    assert "每周研究简报" in md and "无预注册记录" in md and "不能改门槛" in md
    data = json.loads(paths["brief_json"].read_text(encoding="utf-8"))
    assert data["attribution"]["n"] == 5
    assert data["prereg"]["registered"] == 0
    # 输入文件一个字节都不能变
    after = {p.name: p.read_bytes() for p in reports.iterdir()}
    assert before == after
    # 输出全部在 out 目录
    assert all(Path(p).parent == out for p in paths.values())
