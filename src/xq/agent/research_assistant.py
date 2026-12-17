"""只读研究助手（Agent 层）。

本模块的职责仅限“把已经发生的事情讲清楚、把证据整理出来”：
1. 每日/每周复盘草稿（Postmortem）；
2. 逐笔交易证据审查卡（ReviewCard，带 JSON Schema 校验）；
3. 放行门禁自然语言解释（Gate Explainer，只解释、不替人决定）；
4. 预注册审计（提醒“无预注册的实验不得用于放行申请”）。

硬边界（与 xq 主系统一致）：
- 只读 reports/、ledger/、data/ 里的产物；只写 out_dir（默认 data/agent_reports）；
- 不导入撮合/策略/风控模块，不修改配置、参数、阈值、门禁；
- 默认完全确定性（模板生成，不联网、不调用 LLM）；
- 任何输出都带“草稿·非结论·不构成投资建议”水印。
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


DISCLAIMER = "草稿·非结论·不构成投资建议"


# ---------------------------------------------------------------------------
# 审查卡
# ---------------------------------------------------------------------------
@dataclass
class ReviewCard:
    trade_id: str
    symbol: str
    rule_version: str
    entry_date: str
    exit_date: str
    entry_price: float
    avg_exit_price: float
    pnl: str
    pnl_pct: float
    r_multiple: float
    hold_days: int
    exit_reason: str
    legs: List[Dict[str, Any]]
    evidence: Dict[str, Any]
    compliance: str = "unchecked"   # follows_rules | needs_review | unchecked
    compliance_notes: List[str] = field(default_factory=list)
    disclaimer: str = DISCLAIMER

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trade_id": self.trade_id, "symbol": self.symbol, "rule_version": self.rule_version,
            "entry_date": self.entry_date, "exit_date": self.exit_date,
            "entry_price": self.entry_price, "avg_exit_price": self.avg_exit_price,
            "pnl": self.pnl, "pnl_pct": self.pnl_pct, "r_multiple": self.r_multiple,
            "hold_days": self.hold_days, "exit_reason": self.exit_reason,
            "legs": self.legs, "evidence": self.evidence,
            "compliance": self.compliance, "compliance_notes": self.compliance_notes,
            "disclaimer": self.disclaimer,
        }


def validate_card(card: Any) -> List[str]:
    """对审查卡做结构校验，返回错误列表（空列表 = 合法）。

    这是给“可选 LLM 叙述层”准备的硬约束：结构字段缺失或数值异常时，
    上层不得接收该输出。
    """
    errors: List[str] = []
    data = card.to_dict() if hasattr(card, "to_dict") else dict(card or {})
    required = ["trade_id", "symbol", "rule_version", "entry_date", "exit_date", "entry_price",
                "avg_exit_price", "pnl", "pnl_pct", "r_multiple", "hold_days", "exit_reason", "legs"]
    for k in required:
        if k not in data:
            errors.append(f"missing field: {k}")
    if "pnl" in data:
        try:
            float(str(data["pnl"]))
        except (TypeError, ValueError):
            errors.append("pnl must be numeric string")
    for k in ("entry_price", "avg_exit_price"):
        if k in data:
            try:
                if float(data[k]) <= 0:
                    errors.append(f"{k} must be positive")
            except (TypeError, ValueError):
                errors.append(f"{k} must be numeric")
    if "legs" in data and not isinstance(data["legs"], list):
        errors.append("legs must be a list")
    if "exit_reason" in data and not isinstance(data["exit_reason"], str):
        errors.append("exit_reason must be a string")
    if "disclaimer" in data and "不构成投资建议" not in str(data["disclaimer"]):
        errors.append("disclaimer missing")
    return errors


def _classify_compliance(trade: Any) -> tuple[str, List[str]]:
    """根据交易自身携带的信息做保守的规则符合性判断（不做交易结论）。"""
    notes: List[str] = []
    reason = str(getattr(trade, "exit_reason", ""))
    hold = int(getattr(trade, "hold_days", 0) or 0)
    r_mult = float(getattr(trade, "r_multiple", 0.0) or 0.0)
    if not reason:
        notes.append("缺少 exit_reason")
    if hold < 0:
        notes.append("hold_days 为负")
    if abs(r_mult) > 50:
        notes.append(f"r_multiple 异常: {r_mult}")
    if notes:
        return "needs_review", notes
    return "follows_rules", notes


def build_review_card(trade: Any) -> ReviewCard:
    compliance, notes = _classify_compliance(trade)
    entry_meta = dict(getattr(trade, "entry_meta", {}) or {})

    def _num(v):
        if v is None:
            return None
        try:
            x = float(v)
        except (TypeError, ValueError):
            return None
        return None if x != x else x

    entry_price = float(trade.entry_price)
    stop = _num(getattr(trade, "entry_stop", None))
    risk_per_share = (entry_price - stop) if stop is not None else None
    atr_value = _num(getattr(trade, "entry_atr", None))
    regime = {k: entry_meta[k] for k in ("benchmark_close", "regime_ma", "regime_ok", "roc", "vol_ratio", "prior_high")
              if k in entry_meta}
    return ReviewCard(
        trade_id=str(trade.trade_id), symbol=str(trade.symbol), rule_version=str(trade.rule_version),
        entry_date=str(trade.entry_date), exit_date=str(trade.exit_date),
        entry_price=entry_price, avg_exit_price=float(trade.avg_exit_price),
        pnl=str(trade.pnl), pnl_pct=float(trade.pnl_pct), r_multiple=float(trade.r_multiple),
        hold_days=int(trade.hold_days), exit_reason=str(trade.exit_reason), legs=list(trade.legs),
        evidence={
            "pnl": str(trade.pnl), "fees": str(getattr(trade, "fees", "0")),
            "entry_date": str(trade.entry_date), "exit_reason": str(trade.exit_reason),
            "entry_reason": str(getattr(trade, "entry_reason", "") or ""),
            "initial_stop": stop, "stop_distance": risk_per_share,
            "stop_distance_pct": (risk_per_share / entry_price) if risk_per_share is not None and entry_price > 0 else None,
            "atr": atr_value, "industry": str(getattr(trade, "entry_industry", "") or ""),
            "max_hold_days": getattr(trade, "max_hold_days", None),
            "actual_r": float(trade.r_multiple), "expected_r": entry_meta.get("expected_r"),
            "market_regime": regime, "signal_meta": entry_meta,
        },
        compliance=compliance, compliance_notes=notes,
    )


# ---------------------------------------------------------------------------
# 研究助手
# ---------------------------------------------------------------------------
class ResearchAssistant:
    def __init__(self, out_dir: str | Path):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)

    # ---------- 文件解析 ----------
    def load_trades_csv(self, path: str | Path) -> List[Dict[str, Any]]:
        import csv
        p = Path(path)
        if not p.exists():
            return []
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        out: List[Dict[str, Any]] = []
        for r in rows:
            try:
                out.append({
                    "trade_id": r.get("trade_id", ""), "symbol": r.get("symbol", ""),
                    "rule_version": r.get("rule_version", ""), "entry_date": r.get("entry_date", ""),
                    "exit_date": r.get("exit_date", ""), "entry_price": float(r.get("entry_price", 0) or 0),
                    "avg_exit_price": float(r.get("avg_exit_price", 0) or 0),
                    "qty": int(float(r.get("qty", 0) or 0)),
                    "pnl": float(r.get("pnl", 0) or 0), "pnl_pct": float(r.get("pnl_pct", 0) or 0),
                    "r_multiple": float(r.get("r_multiple", 0) or 0),
                    "hold_days": int(float(r.get("hold_days", 0) or 0)),
                    "exit_reason": r.get("exit_reason", ""),
                })
            except (TypeError, ValueError):
                continue
        return out

    def load_equity_csv(self, path: str | Path) -> List[Dict[str, Any]]:
        import csv
        p = Path(path)
        if not p.exists():
            return []
        with p.open("r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def load_json(self, path: str | Path, default: Any = None) -> Any:
        p = Path(path)
        if not p.exists():
            return default
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return default

    # ---------- 归因统计（纯函数，可单测） ----------
    @staticmethod
    def attribute_trades(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        n = len(trades)
        if n == 0:
            return {"n": 0, "by_exit_reason": {}, "by_rule_version": {}, "by_month": {},
                    "best": None, "worst": None, "avg_hold_days": 0.0, "total_pnl": 0.0}
        by_reason: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        by_version: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        by_month: Dict[str, List[float]] = defaultdict(list)
        for t in trades:
            by_reason[t.get("exit_reason", "unknown")].append(t)
            by_version[t.get("rule_version", "unknown")].append(t)
            by_month[str(t.get("exit_date", ""))[:7]].append(float(t.get("pnl", 0.0) or 0.0))

        def _summ(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
            pnls = [float(r.get("pnl", 0.0) or 0.0) for r in rows]
            pcts = [float(r.get("pnl_pct", 0.0) or 0.0) for r in rows]
            wins = [x for x in pnls if x > 0]
            return {"n": len(rows), "pnl_sum": round(sum(pnls), 2),
                    "win_rate": round(len(wins) / len(rows), 4) if rows else 0.0,
                    "avg_pnl_pct": round(sum(pcts) / len(pcts), 6) if pcts else 0.0}

        sorted_trades = sorted(trades, key=lambda r: float(r.get("pnl", 0.0) or 0.0))
        return {
            "n": n,
            "total_pnl": round(sum(float(t.get("pnl", 0.0) or 0.0) for t in trades), 2),
            "avg_hold_days": round(sum(float(t.get("hold_days", 0) or 0) for t in trades) / n, 2),
            "by_exit_reason": {k: _summ(v) for k, v in sorted(by_reason.items())},
            "by_rule_version": {k: _summ(v) for k, v in sorted(by_version.items())},
            "by_month": {k: round(sum(v), 2) for k, v in sorted(by_month.items())},
            "best": max(sorted_trades, key=lambda r: float(r.get("pnl", 0.0) or 0.0)),
            "worst": min(sorted_trades, key=lambda r: float(r.get("pnl", 0.0) or 0.0)),
        }

    # ---------- 门禁解释 ----------
    @staticmethod
    def explain_gate(gate: Dict[str, Any]) -> List[str]:
        """把门禁 JSON 翻译成逐条“事实 + 下一步”说明。绝不建议放宽门槛。"""
        lines: List[str] = []
        if not gate or not gate.get("checks"):
            return ["缺少门禁报告：按 fail-closed 原则视为未通过，不得放行。"]
        verdict = gate.get("verdict", "REJECT")
        lines.append(f"门禁总结论：{verdict}。")
        for c in gate.get("checks", []):
            name = c.get("name", "?")
            if c.get("passed"):
                lines.append(f"[通过] {name}: 实测 {c.get('value')}，门槛 {c.get('threshold')}。{c.get('detail', '')}")
            else:
                lines.append(f"[未通过] {name}: 实测 {c.get('value')}，门槛 {c.get('threshold')}。{c.get('detail', '')}")
        failing = gate.get("failing") or [c.get("name") for c in gate.get("checks", []) if not c.get("passed")]
        if failing:
            lines.append("下一步（只能补证据或换策略，不能改门槛）：")
            for name in failing:
                lines.append(f"- {name}: 回测/模拟盘继续积累样本或重新审视策略假设；在证据补齐前不投真钱。")
        else:
            lines.append("全部门禁通过：仍需人工确认后才能考虑小资金验证；系统本身不自动下单。")
        return lines

    # ---------- 预注册审计 ----------
    def audit_preregistration(self, ledger_dir: str | Path) -> Dict[str, Any]:
        p = Path(ledger_dir) / "experiments.jsonl"
        if not p.exists():
            return {"registered": 0, "experiments": [], "note": "无预注册记录：任何回测结论不得用于申请放行。"}
        rows: List[Dict[str, Any]] = []
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
        return {"registered": len(rows), "experiments": rows,
                "note": "已找到预注册记录；请核对样本区间、策略版本与判据是否与实际回测一致。"}

    # ---------- 产出物 ----------
    def daily_postmortem(self, as_of: date, trades: List[Any], metrics: Optional[Any] = None,
                         equity_tail: Optional[List[Dict[str, Any]]] = None,
                         gate: Optional[Dict[str, Any]] = None) -> Path:
        cards = [build_review_card(t) for t in trades]
        lines = [f"# 每日复盘草稿 {as_of}", "", f"> {DISCLAIMER}；本文件由只读研究助手生成。", ""]
        if metrics is not None:
            m = metrics.to_dict() if hasattr(metrics, "to_dict") else dict(metrics)
            lines.append("## 关键指标")
            for k in ("n_trades", "win_rate", "expectancy_pct", "profit_factor", "max_drawdown",
                      "benchmark_total_return", "excess_return"):
                if k in m:
                    lines.append(f"- {k}: {m[k]}")
            lines.append("")
        lines.append(f"## 今日平仓 {len(trades)} 笔")
        if cards:
            lines.append("| 标的 | 建仓 | 平仓 | 收益% | R | 持有 | 出场原因 | 规则符合性 |")
            lines.append("|---|---|---|---|---|---|---|---|")
            for c in cards:
                lines.append(f"| {c.symbol} | {c.entry_date} | {c.exit_date} | {c.pnl_pct:.2%} | "
                             f"{c.r_multiple:.2f} | {c.hold_days} | {c.exit_reason} | {c.compliance} |")
        else:
            lines.append("- 无平仓交易。")
        lines.append("")
        if gate:
            lines.append("## 门禁解释")
            for ln in self.explain_gate(gate):
                lines.append(f"- {ln}")
            lines.append("")
        if equity_tail:
            lines.append("## 最近净值")
            for row in equity_tail[-5:]:
                lines.append(f"- {row.get('trade_date')}: equity={row.get('equity')}")
            lines.append("")
        path = self.out_dir / f"daily_review_{as_of.strftime('%Y%m%d')}.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def trade_cards(self, as_of: date, trades: List[Any]) -> Path:
        cards = [build_review_card(t).to_dict() for t in trades]
        for c in cards:
            errs = validate_card(c)
            if errs:
                raise ValueError(f"审查卡结构非法: {errs}")
        path = self.out_dir / f"review_cards_{as_of.strftime('%Y%m%d')}.json"
        path.write_text(json.dumps({"date": str(as_of), "cards": cards, "count": len(cards),
                                    "disclaimer": DISCLAIMER}, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def weekly_brief(self, as_of: date, trades: Sequence[Dict[str, Any]],
                     gate: Optional[Dict[str, Any]] = None,
                     prereg: Optional[Dict[str, Any]] = None) -> Path:
        attr = self.attribute_trades(trades)
        lines = [f"# 每周研究简报 {as_of}", "", f"> {DISCLAIMER}；只读研究助手生成。", ""]
        lines.append(f"- 样本交易数: {attr['n']}")
        lines.append(f"- 累计 PnL(元): {attr['total_pnl']}")
        lines.append(f"- 平均持有天数: {attr['avg_hold_days']}")
        if attr.get("best"):
            b = attr["best"]
            lines.append(f"- 最佳交易: {b.get('symbol')} {b.get('pnl')} ({float(b.get('pnl_pct', 0)):.2%})")
        if attr.get("worst"):
            w = attr["worst"]
            lines.append(f"- 最差交易: {w.get('symbol')} {w.get('pnl')} ({float(w.get('pnl_pct', 0)):.2%})")
        lines.append("")
        lines.append("## 按出场原因归因")
        lines.append("| 出场原因 | 笔数 | PnL合计 | 胜率 | 平均收益% |")
        lines.append("|---|---|---|---|---|")
        for k, v in attr["by_exit_reason"].items():
            lines.append(f"| {k} | {v['n']} | {v['pnl_sum']} | {v['win_rate']:.2%} | {v['avg_pnl_pct']:.4%} |")
        lines.append("")
        lines.append("## 按规则版本归因")
        for k, v in attr["by_rule_version"].items():
            lines.append(f"- {k}: {v['n']} 笔, PnL={v['pnl_sum']}, 胜率={v['win_rate']:.2%}, 平均={v['avg_pnl_pct']:.4%}")
        lines.append("")
        if gate:
            lines.append("## 门禁")
            for ln in self.explain_gate(gate):
                lines.append(f"- {ln}")
            lines.append("")
        if prereg is not None:
            lines.append("## 预注册审计")
            lines.append(f"- 已注册实验: {prereg.get('registered', 0)}；{prereg.get('note', '')}")
            lines.append("")
        path = self.out_dir / f"weekly_brief_{as_of.strftime('%Y%m%d')}.md"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def brief_from_reports(self, reports_dir: str | Path, ledger_dir: str | Path,
                           stem: str = "demo", as_of: Optional[date] = None) -> Dict[str, Path]:
        """从既有报告产物生成一份综合简报（只读）。"""
        rd = Path(reports_dir)
        as_of = as_of or date.today()
        metrics = self.load_json(rd / f"{stem}_metrics.json", {}) or {}
        gate = self.load_json(rd / f"{stem}_gate_report.json", None)
        trades = self.load_trades_csv(rd / f"{stem}_trades.csv")
        prereg = self.audit_preregistration(ledger_dir)
        attr = self.attribute_trades(trades)
        payload = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "as_of": str(as_of), "stem": stem, "disclaimer": DISCLAIMER,
            "metrics": metrics, "gate": gate, "attribution": {k: v for k, v in attr.items()
                                                              if k not in ("best", "worst")},
            "best": attr.get("best"), "worst": attr.get("worst"), "prereg": prereg,
        }
        json_path = self.out_dir / f"agent_brief_{as_of.strftime('%Y%m%d')}_{stem}.json"
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        md_path = self.weekly_brief(as_of, trades, gate=gate, prereg=prereg)
        # 审查卡也从 CSV 生成，cards 中保留合规判断
        cards = []
        for t in trades:
            dummy = _TradeView(t)
            card = build_review_card(dummy)
            cards.append(card.to_dict())
        cards_path = self.out_dir / f"review_cards_{as_of.strftime('%Y%m%d')}_{stem}.json"
        cards_path.write_text(json.dumps({"as_of": str(as_of), "stem": stem, "count": len(cards),
                                          "cards": cards, "disclaimer": DISCLAIMER},
                                         ensure_ascii=False, indent=2), encoding="utf-8")
        return {"brief_md": md_path, "brief_json": json_path, "cards": cards_path}


@dataclass
class _TradeView:
    """把 CSV 行包装成 build_review_card 需要的属性形状。"""
    row: Dict[str, Any]

    def __getattr__(self, item: str) -> Any:
        if item == "pnl":
            return str(self.row.get("pnl", "0"))
        if item == "legs":
            return [{"side": "entry", "date": self.row.get("entry_date")},
                    {"side": "exit", "date": self.row.get("exit_date"),
                     "reason": self.row.get("exit_reason")}]
        if item == "fees":
            return "0"
        return self.row.get(item, "")
