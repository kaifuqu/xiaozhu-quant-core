"""模拟盘：按交易日增量推进的前向状态机（非全量重放）。

状态只保存在 data/paper/paper_state.json；净值与交易以 JSONL 追加，重复运行同一批
数据不会重复写入。paper.enabled 必须显式开启；系统不接实盘接口。
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from collections import Counter

from xq.calendar import TradingCalendar
from xq.backtest.metrics import compute_metrics
from xq.config import Settings
from xq.data.universe import filter_universe
from xq.domain import Bar, ClosedTrade, Fill, Order, Position, Side, Signal
from xq.errors import StrategyError
from xq.execution.broker import SimBroker
from xq.portfolio.accounting import TWRCalculator, close_trade_record
from xq.portfolio.exit_rules import ExitIntent, ExitManager, make_initial_stop
from xq.portfolio.risk import RiskEngine, RiskState
from xq.strategies.base import Strategy, StrategyContext


@dataclass
class PaperState:
    updated_at: str = ""
    strategy: str = ""
    rule_version: str = ""
    config_hash: str = ""
    initial_cash: float = 0.0
    equity: float = 0.0
    cash: float = 0.0
    last_date: str = ""
    n_trades: int = 0
    n_signals: int = 0
    metrics: Dict[str, Any] = field(default_factory=dict)
    open_positions: List[Dict[str, Any]] = field(default_factory=list)
    positions: List[Dict[str, Any]] = field(default_factory=list)
    pending_orders: List[Dict[str, Any]] = field(default_factory=list)
    risk: Dict[str, Any] = field(default_factory=dict)
    twr_index: float = 1.0
    prev_equity: Optional[str] = None
    gate_verdict: str = ""
    experiment_id: str = ""


def _fill_to_dict(f: Fill) -> Dict[str, Any]:
    return {"order_id": f.order_id, "symbol": f.symbol, "side": f.side.value, "qty": f.qty,
            "price": f.price, "date": f.date.isoformat(), "commission": str(f.commission),
            "stamp_tax": str(f.stamp_tax), "transfer_fee": str(f.transfer_fee), "reason": f.reason}


def _fill_from_dict(d: Dict[str, Any]) -> Fill:
    return Fill(order_id=d["order_id"], symbol=d["symbol"], side=Side(d["side"]), qty=int(d["qty"]),
                price=float(d["price"]), date=date.fromisoformat(d["date"]),
                commission=Decimal(str(d.get("commission", "0"))),
                stamp_tax=Decimal(str(d.get("stamp_tax", "0"))),
                transfer_fee=Decimal(str(d.get("transfer_fee", "0"))), reason=d.get("reason", ""))


def _pos_to_dict(p: Position) -> Dict[str, Any]:
    d = asdict(p)
    d["entry_date"] = p.entry_date.isoformat()
    d["entry_fees"] = str(p.entry_fees); d["realized_pnl"] = str(p.realized_pnl)
    d["realized_fees"] = str(p.realized_fees)
    d["sell_fills"] = [_fill_to_dict(f) for f in p.sell_fills]
    return d


def _pos_from_dict(d: Dict[str, Any]) -> Position:
    return Position(
        symbol=d["symbol"], qty=int(d["qty"]), available_qty=int(d["available_qty"]),
        entry_date=date.fromisoformat(d["entry_date"]), entry_price=float(d["entry_price"]),
        initial_stop=float(d["initial_stop"]), current_stop=float(d["current_stop"]),
        atr=float(d["atr"]), rule_version=d["rule_version"], entry_reason=d["entry_reason"],
        entry_fees=Decimal(str(d.get("entry_fees", "0"))),
        realized_pnl=Decimal(str(d.get("realized_pnl", "0"))),
        realized_fees=Decimal(str(d.get("realized_fees", "0"))),
        high_water=float(d.get("high_water", 0.0)), tp1_done=bool(d.get("tp1_done", False)),
        tp2_done=bool(d.get("tp2_done", False)), entry_qty=int(d.get("entry_qty", d["qty"])),
        legs=list(d.get("legs", [])), hold_days=int(d.get("hold_days", 0)),
        max_hold_days=d.get("max_hold_days"),
        sell_fills=[_fill_from_dict(x) for x in d.get("sell_fills", [])],
        industry=str(d.get("industry", "unknown")),
    )


def _order_to_dict(o: Order) -> Dict[str, Any]:
    return {"order_id": o.order_id, "symbol": o.symbol, "side": o.side.value, "qty": o.qty,
            "created_date": o.created_date.isoformat(), "execute_date": o.execute_date.isoformat(),
            "reason": o.reason, "rule_version": o.rule_version, "stop_price": o.stop_price,
            "meta": {k: v for k, v in o.meta.items() if k != "signal"}}


def _order_from_dict(d: Dict[str, Any]) -> Order:
    return Order(order_id=d["order_id"], symbol=d["symbol"], side=Side(d["side"]), qty=int(d["qty"]),
                 created_date=date.fromisoformat(d["created_date"]),
                 execute_date=date.fromisoformat(d["execute_date"]),
                 reason=d.get("reason", ""), rule_version=d.get("rule_version", ""),
                 stop_price=float(d.get("stop_price", 0.0)), meta=dict(d.get("meta", {})))


class PaperEngine:
    def __init__(self, settings: Settings, strategy: Strategy):
        self.settings = settings
        self.strategy = strategy
        self.out_dir = settings.data_dir / "paper"

    def _state_path(self) -> Path:
        return self.out_dir / "paper_state.json"

    def _load_state(self) -> Optional[PaperState]:
        p = self._state_path()
        if not p.exists():
            return None
        try:
            return PaperState(**json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            return None

    def _save_state(self, state: PaperState) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        tmp.replace(self._state_path())

    def _append(self, name: str, rows: List[Dict[str, Any]], key: Optional[str] = None) -> None:
        if not rows:
            return
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / name
        existing_keys: set[str] = set()
        if key and path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                    if key in rec:
                        existing_keys.add(str(rec[key]))
                except Exception:
                    continue
        with path.open("a", encoding="utf-8") as f:
            for r in rows:
                if key and str(r.get(key, "")) in existing_keys:
                    continue
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                if key:
                    existing_keys.add(str(r.get(key, "")))
            f.flush()

    def _compute_paper_metrics(self, prev: Optional[PaperState]) -> Dict[str, Any]:
        eq_path = self.out_dir / "paper_equity.jsonl"
        trade_path = self.out_dir / "paper_trades.jsonl"
        if not eq_path.exists():
            return prev.metrics if prev else {}
        rows: List[Dict[str, Any]] = []
        for line in eq_path.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
        if not rows:
            return prev.metrics if prev else {}
        trades: List[ClosedTrade] = []
        if trade_path.exists():
            for line in trade_path.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                    trades.append(ClosedTrade(
                        trade_id=str(r["trade_id"]), symbol=str(r["symbol"]),
                        rule_version=str(r.get("rule_version", "")),
                        entry_date=date.fromisoformat(str(r["entry_date"])),
                        exit_date=date.fromisoformat(str(r["exit_date"])),
                        entry_price=float(r["entry_price"]), avg_exit_price=float(r["avg_exit_price"]),
                        qty=int(r["qty"]), pnl=Decimal(str(r.get("pnl", "0"))),
                        pnl_pct=float(r.get("pnl_pct", 0.0)), r_multiple=float(r.get("r_multiple", 0.0)),
                        hold_days=int(r.get("hold_days", 0)), exit_reason=str(r.get("exit_reason", "")),
                        fees=Decimal(str(r.get("fees", "0"))),
                    ))
                except Exception:
                    continue
        try:
            return compute_metrics(pd.DataFrame(rows), trades).to_dict()
        except Exception:
            return prev.metrics if prev else {}

    def run_and_persist(self, bars: pd.DataFrame, gate_report: Optional[Dict[str, Any]] = None,
                        experiment_id: str = "") -> PaperState:
        if not self.settings.paper.enabled:
            raise RuntimeError("paper.enabled=false：模拟盘未开启（需在配置中显式开启）")
        if bars is None or bars.empty:
            raise RuntimeError("模拟盘没有行情数据")
        s = self.settings
        bars = bars.copy()
        bars["trade_date"] = pd.to_datetime(bars["trade_date"]).dt.date
        all_dates = sorted(bars["trade_date"].unique().tolist())
        state = self._load_state()
        last_date = date.fromisoformat(state.last_date) if state and state.last_date else None
        new_dates = [d for d in all_dates if last_date is None or d > last_date]
        if not new_dates:
            return state  # 幂等：没有新交易日，不重复写

        calendar = TradingCalendar()
        broker = SimBroker(s.execution)
        risk = RiskEngine(s.risk, s.execution.initial_cash, calendar=calendar,
                          min_stop_pct=s.exit.min_stop_pct)
        exits = ExitManager(s.exit)
        twr = TWRCalculator()
        pending: List[Order] = []
        n_trades = 0
        n_signals = 0
        if state:
            broker.cash = Decimal(str(state.cash))
            broker.positions = {d["symbol"]: _pos_from_dict(d) for d in state.positions}
            risk.state = RiskState.from_dict(state.risk)
            twr.index = float(state.twr_index)
            twr.prev_equity = Decimal(str(state.prev_equity)) if state.prev_equity else None
            pending = [_order_from_dict(d) for d in state.pending_orders]
            n_trades = int(state.n_trades); n_signals = int(state.n_signals)

        day_bars: Dict[date, Dict[str, Bar]] = {}
        day_frames: Dict[date, pd.DataFrame] = {}
        for d, g in bars.groupby("trade_date", sort=True):
            dd = d if isinstance(d, date) else pd.Timestamp(d).date()
            day_frames[dd] = g.reset_index(drop=True)
            day_bars[dd] = {}
            for r in g.itertuples(index=False):
                day_bars[dd][str(r.symbol)] = Bar(
                    symbol=str(r.symbol), date=dd, open=float(r.open), high=float(r.high),
                    low=float(r.low), close=float(r.close), pre_close=float(r.pre_close),
                    volume=float(r.volume), amount=float(r.amount), turnover_rate=float(r.turnover_rate),
                    market_cap=float(r.market_cap), is_st=bool(r.is_st), suspended=bool(r.suspended),
                    listing_days=int(r.listing_days), industry=str(r.industry),
                )

        last_close: Dict[str, float] = {}
        if last_date is not None:
            hist_until = bars[bars["trade_date"] <= last_date]
            for sym, g in hist_until.groupby("symbol"):
                last_close[str(sym)] = float(g.sort_values("trade_date")["close"].iloc[-1])
        trades_out: List[Dict[str, Any]] = []
        equity_out: List[Dict[str, Any]] = []
        order_seq = 0

        for d in new_dates:
            today = day_bars.get(d, {})
            prev_closes = dict(last_close)
            for sym, b in today.items():
                last_close[sym] = b.close
            broker.start_of_day()
            prev_equity = broker.equity(prev_closes)
            risk.on_new_day(d, prev_equity)
            new_today: List[str] = []
            if pending:
                for order in pending:
                    bar = today.get(order.symbol)
                    if bar is None:
                        continue
                    fill = broker.execute_open(order, bar)
                    if fill is None:
                        continue
                    if order.meta.get("kind") == "entry":
                        new_today.append(order.symbol)
                        pos = broker.positions.get(order.symbol)
                        if pos:
                            atr_v = float(order.meta.get("atr", 0.0) or 0.0)
                            stop = make_initial_stop(fill.price, atr_v, s.exit, pos.initial_stop)
                            pos.initial_stop = stop; pos.current_stop = stop; pos.atr = atr_v
                            pos.entry_price = fill.price; pos.high_water = fill.price
                pending = []

            for sym in sorted(list(broker.positions.keys())):
                pos = broker.positions.get(sym)
                bar = today.get(sym)
                if pos is None:
                    continue
                if sym in new_today:
                    if bar is not None:
                        exits.update_trailing(pos, bar)
                    continue
                if bar is None:
                    pos.hold_days += 1
                    continue
                if not bar.suspended and bar.volume > 0:
                    for intent in exits.intrabar_exits(pos, bar, allow_sell=True):
                        fill = broker.sell_at(pos.symbol, intent.qty, intent.price, d, intent.reason,
                                              limit_down_locked=intent.limit_down_locked or
                                              (bar.open <= bar.limit_down() + 0.005 and bar.low >= bar.limit_down() - 0.005),
                                              bar=bar)
                        if fill is None:
                            continue
                        if intent.qty >= pos.qty:
                            snapshot = Position(**{**asdict(pos), "entry_date": pos.entry_date,
                                                    "entry_fees": pos.entry_fees,
                                                    "realized_pnl": pos.realized_pnl,
                                                    "realized_fees": pos.realized_fees,
                                                    "legs": list(pos.legs), "sell_fills": list(pos.sell_fills)})
                            if sym not in broker.positions:
                                trade = close_trade_record(snapshot, list(pos.sell_fills), intent.reason, d)
                                trade.legs = list(pos.legs)
                                trades_out.append({k: str(v) if k in ("pnl", "fees") else v
                                                   for k, v in asdict(trade).items()
                                                   if k in ("trade_id", "symbol", "rule_version", "entry_date",
                                                            "exit_date", "entry_price", "avg_exit_price", "qty",
                                                            "pnl", "pnl_pct", "r_multiple", "hold_days", "exit_reason")})
                                risk.on_trade_closed(trade.pnl, d)
                                break
                        pos = broker.positions.get(sym)
                        if pos is None:
                            break
                        if intent.reason == "tp1":
                            pos.tp1_done = True; pos.current_stop = max(pos.current_stop, round(pos.entry_price, 2))
                        elif intent.reason == "tp2":
                            pos.tp2_done = True
                    if sym in broker.positions:
                        exits.update_trailing(broker.positions[sym], bar)
                else:
                    pos.hold_days += 1

            for sym in sorted(list(broker.positions.keys())):
                pos = broker.positions.get(sym)
                bar = today.get(sym)
                if pos is None or bar is None or sym in new_today:
                    continue
                intent = exits.time_exit(pos, bar)
                if intent is None:
                    continue
                fill = broker.sell_at(pos.symbol, intent.qty, intent.price, d, intent.reason, bar=bar)
                if fill is None or sym in broker.positions:
                    continue
                snapshot = Position(**{**asdict(pos), "entry_date": pos.entry_date,
                                       "entry_fees": pos.entry_fees, "realized_pnl": pos.realized_pnl,
                                       "realized_fees": pos.realized_fees, "legs": list(pos.legs),
                                       "sell_fills": list(pos.sell_fills)})
                trade = close_trade_record(snapshot, list(pos.sell_fills), intent.reason, d)
                trade.legs = list(pos.legs)
                trades_out.append({k: str(v) if k in ("pnl", "fees") else v
                                   for k, v in asdict(trade).items()
                                   if k in ("trade_id", "symbol", "rule_version", "entry_date", "exit_date",
                                            "entry_price", "avg_exit_price", "qty", "pnl", "pnl_pct",
                                            "r_multiple", "hold_days", "exit_reason")})
                risk.on_trade_closed(trade.pnl, d)

            closes = {sym: last_close.get(sym, p.entry_price) for sym, p in broker.positions.items()}
            equity = broker.equity(closes)
            twr.update(equity, Decimal("0"))
            b_close = today[s.data.benchmark].close if s.data.benchmark in today else None
            equity_out.append({"trade_date": str(d), "cash": str(broker.cash),
                               "market_value": str(broker.market_value(closes)),
                               "equity": str(equity), "twr_index": twr.index,
                               "benchmark_close": b_close})
            day_check = risk.check_day_loss(equity)
            if not day_check.allowed:
                risk.halt(day_check.reason)
            if risk.state.halted or risk.in_cooldown(d):
                continue

            filtered, _ = filter_universe(day_frames[d], s.universe)
            allowed = set(filtered["symbol"].astype(str).tolist())
            history = {sym: bars[(bars["symbol"] == sym) & (bars["trade_date"] <= d)].sort_values("trade_date")
                      for sym in set(allowed) | {s.data.benchmark}}
            ctx = StrategyContext(index_symbol=s.data.benchmark, universe=sorted(allowed),
                                  equity=float(equity), open_positions=len(broker.positions),
                                  max_positions=s.risk.max_positions, config_hash=s.config_hash(), as_of=d)
            try:
                signals = self.strategy.generate_signals(d, history, ctx)
            except Exception as exc:
                raise StrategyError(f"策略 {self.strategy.meta.name} 在 {d} 执行失败: {exc}") from exc
            existing = set(broker.positions.keys())
            slots = max(s.risk.max_positions - len(existing), 0)
            accepted: List[Signal] = []
            for sig in signals:
                if sig.symbol in existing:
                    continue
                accepted.append(sig)
                if len(accepted) >= slots:
                    break
            reserved_mv: Dict[str, Decimal] = {}
            reserved_cash = Decimal("0.00")
            reserved_industries: Counter[str] = Counter()
            n_signals += len(accepted)
            for sig in accepted:
                est_price = sig.close
                stop_ref = make_initial_stop(est_price, sig.atr, s.exit)
                mv = {sym: Decimal(str(last_close.get(sym, p.entry_price))) * p.qty
                      for sym, p in broker.positions.items()}
                mv.update(reserved_mv)
                avail = max(broker.cash - reserved_cash, Decimal("0.00"))
                industries = Counter(p.industry for p in broker.positions.values())
                industries.update(reserved_industries)
                dec = risk.size_position(equity, avail, est_price, stop_ref,
                                         s.execution.board_lot, mv,
                                         industry=sig.industry,
                                         existing_industries=dict(industries))
                if not dec.allowed or dec.qty <= 0:
                    continue
                order_seq += 1
                val = Decimal(str(est_price)) * dec.qty
                reserved_mv[f"p{order_seq}"] = val
                reserved_cash += val * Decimal("1.001")
                if sig.industry:
                    reserved_industries[sig.industry] += 1
                next_date = calendar.next_trading_day(d)
                pending.append(Order(f"p{order_seq}", sig.symbol, Side.BUY, dec.qty, d, next_date,
                                     sig.reason, sig.rule_version, stop_ref,
                                     {"kind": "entry", "atr": sig.atr, "max_hold_days": sig.max_hold_days,
                                      "signal": sig, "signal_meta": dict(sig.meta), "industry": sig.industry}))

        n_trades += len(trades_out)
        last = equity_out[-1] if equity_out else None
        self._append("paper_equity.jsonl", equity_out, key="trade_date")
        self._append("paper_trades.jsonl", trades_out, key="trade_id")
        metrics = self._compute_paper_metrics(state)
        gate_verdict = str((gate_report or {}).get("verdict", "") or (state.gate_verdict if state else ""))
        state = PaperState(
            updated_at=datetime.now().isoformat(timespec="seconds"), strategy=self.strategy.meta.name,
            rule_version=self.strategy.rule_version, config_hash=s.config_hash(),
            initial_cash=s.execution.initial_cash, equity=float(last["equity"]) if last else 0.0,
            cash=float(broker.cash), last_date=str(new_dates[-1]), n_trades=n_trades, n_signals=n_signals,
            metrics=metrics,
            open_positions=[{"symbol": sym, "qty": p.qty} for sym, p in broker.positions.items()],
            positions=[_pos_to_dict(p) for p in broker.positions.values()],
            pending_orders=[_order_to_dict(o) for o in pending], risk=risk.state.to_dict(),
            twr_index=twr.index,
            prev_equity=str(twr.prev_equity) if twr.prev_equity is not None else None,
            gate_verdict=gate_verdict,
            experiment_id=experiment_id or (state.experiment_id if state else ""),
        )
        self._save_state(state)
        # 供人工查看的快照（覆盖，不影响追加账本）
        if equity_out:
            all_rows = []
            p = self.out_dir / "paper_equity.jsonl"
            if p.exists():
                for line in p.read_text(encoding="utf-8").splitlines():
                    try:
                        all_rows.append(json.loads(line))
                    except Exception:
                        pass
            pd.DataFrame(all_rows).to_csv(self.out_dir / "paper_equity.csv", index=False)
        return state
