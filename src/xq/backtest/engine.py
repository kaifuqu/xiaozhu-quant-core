"""事件驱动日线回测引擎。

流程（每个交易日 T）：
1. 开盘前：释放 T+1 可卖数量；按当日开盘价撮合上一日生成的买单与整仓卖单。
2. 盘中：对昨日及以前持有的仓位执行统一 ExitManager（止损/分批止盈/跌停封死拦截）；当日新买入仓位按 T+1 不做当日卖出。
3. 收盘：检查时间止损；按当日收盘价估值、记录净值与基准；更新回撤熔断。
4. 收盘后：以截至 T 的历史数据调用策略，生成 T+1 开盘的买单（受 RiskEngine 仓位约束）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from collections import Counter
from datetime import date
from decimal import Decimal
from typing import Dict, List, Mapping, Optional

import pandas as pd

from xq.calendar import TradingCalendar
from xq.config import Settings
from xq.data.universe import filter_universe
from xq.domain import Bar, ClosedTrade, EquityPoint, Fill, Order, Position, Side, Signal
from xq.errors import StrategyError
from xq.execution.broker import SimBroker
from xq.portfolio.accounting import TWRCalculator, close_trade_record
from xq.portfolio.exit_rules import ExitIntent, ExitManager, make_initial_stop
from xq.portfolio.risk import RiskEngine
from xq.strategies.base import Strategy, StrategyContext

logger = logging.getLogger("xq.backtest")


@dataclass
class BacktestResult:
    equity: pd.DataFrame                  # trade_date, cash, market_value, equity, twr_index, benchmark_close
    trades: List[ClosedTrade]
    signals: List[Signal]
    orders_log: List[Dict]                # 被拒绝/被风控拦下的订单也在这里，方便归因
    fills: List[Fill]
    benchmark_symbol: str
    config_hash: str
    rule_version: str
    strategy_name: str
    strategy_params: Dict
    initial_cash: float
    metrics: Optional[object] = None      # PerformanceMetrics，engine 中填充


def _to_float_date(d) -> date:
    if isinstance(d, date) and not isinstance(d, pd.Timestamp):
        return d
    return pd.Timestamp(d).date()


def _row_get(row, key: str, default=None):
    """兼容 dict 与 namedtuple（itertuples）两种行对象。"""
    if isinstance(row, dict):
        return row.get(key, default)
    return getattr(row, key, default)


def _is_na(v) -> bool:
    try:
        return v is None or bool(pd.isna(v))
    except Exception:
        return v is None


def _bar_from_row(row) -> Bar:
    def f(key: str, default: float = float("nan")) -> float:
        v = _row_get(row, key, default)
        return default if _is_na(v) else float(v)

    symbol = str(_row_get(row, "symbol", ""))
    close = f("close", 0.0)
    pre_close = f("pre_close", float("nan"))
    if _is_na(pre_close):
        pre_close = close
    return Bar(
        symbol=symbol,
        date=_to_float_date(_row_get(row, "trade_date")),
        open=f("open", 0.0), high=f("high", 0.0), low=f("low", 0.0), close=close,
        pre_close=pre_close,
        volume=f("volume", 0.0),
        amount=f("amount", 0.0),
        turnover_rate=f("turnover_rate", 0.0),
        market_cap=f("market_cap", 0.0),
        is_st=bool(_row_get(row, "is_st", False)) if not _is_na(_row_get(row, "is_st", False)) else False,
        suspended=bool(_row_get(row, "suspended", False)) if not _is_na(_row_get(row, "suspended", False)) else False,
        listing_days=int(_row_get(row, "listing_days", 9999) or 9999),
        industry=str(_row_get(row, "industry", "unknown") or "unknown"),
        adj_scale=f("adj_scale", 1.0),
    )


class BacktestEngine:
    def __init__(self, settings: Settings, bars: pd.DataFrame, strategy: Strategy,
                 benchmark_symbol: Optional[str] = None):
        self.settings = settings
        self.bars = bars
        self.strategy = strategy
        self.benchmark_symbol = benchmark_symbol or settings.data.benchmark
        self.cfg = settings

    # ------------------------------------------------------------------
    def run(self) -> BacktestResult:
        s = self.settings
        bars = self.bars.copy()
        bars["trade_date"] = pd.to_datetime(bars["trade_date"]).dt.date
        bars = bars.sort_values(["trade_date", "symbol"]).reset_index(drop=True)
        all_dates: List[date] = sorted(bars["trade_date"].unique().tolist())

        # 以 {date: {symbol: Bar}} 组织，同时保留当日原始行用于股票池过滤
        day_bars: Dict[date, Dict[str, Bar]] = {}
        day_frames: Dict[date, pd.DataFrame] = {}
        for d, g in bars.groupby("trade_date", sort=True):
            dd = _to_float_date(d)
            day_bars[dd] = {str(r.symbol): _bar_from_row(r) for r in g.itertuples(index=False)}
            day_frames[dd] = g.reset_index(drop=True)
        # 按 symbol 分组的历史帧，用于策略（只在 as_of 前追加，防未来函数）
        frames_by_symbol: Dict[str, pd.DataFrame] = {}
        for sym, g in bars.groupby("symbol", sort=True):
            gg = g.sort_values("trade_date").reset_index(drop=True).copy()
            gg["trade_date"] = pd.to_datetime(gg["trade_date"]).dt.date
            frames_by_symbol[str(sym)] = gg
        frames_by_symbol = dict(self.strategy.prepare_history(frames_by_symbol))

        broker = SimBroker(s.execution)
        calendar = TradingCalendar()
        risk = RiskEngine(s.risk, s.execution.initial_cash, calendar=calendar,
                          min_stop_pct=s.exit.min_stop_pct)
        exits = ExitManager(s.exit)
        twr = TWRCalculator()
        last_close: Dict[str, float] = {}

        pending: List[Order] = []
        trades: List[ClosedTrade] = []
        signals_log: List[Signal] = []
        orders_log: List[Dict] = []
        fills_log: List[Fill] = []
        equity_rows: List[Dict] = []
        history_end_idx: Dict[str, int] = {sym: -1 for sym in frames_by_symbol}

        order_seq = 0

        for di, d in enumerate(all_dates):
            today = day_bars[d]
            # 0) 更新每只股票的历史游标（截至今日）
            for sym, df in frames_by_symbol.items():
                if sym in today:
                    idx = history_end_idx[sym] + 1
                    # 假定同一 symbol 每日一行，索引与日期对齐
                    history_end_idx[sym] = idx
            # 1) 新交易日：释放 T+1 可卖数量，日初权益用昨日收盘快照
            broker.start_of_day()
            closes_for_equity = {sym: last_close.get(sym, p.entry_price) for sym, p in broker.positions.items()}
            prev_equity = broker.equity(closes_for_equity)
            risk.on_new_day(d, prev_equity)
            # 开盘撮合前才切换到今日收盘，供当日收盘估值使用
            last_close.update({sym: bar.close for sym, bar in today.items()})

            # 2) 开盘撮合上一日挂单
            new_today: List[str] = []
            if pending:
                for order in pending:
                    bar = today.get(order.symbol)
                    if bar is None:
                        orders_log.append({"date": str(d), "symbol": order.symbol, "side": order.side.value,
                                           "qty": order.qty, "status": "no_bar"})
                        continue
                    fill = broker.execute_open(order, bar)
                    if fill is None:
                        orders_log.append({"date": str(d), "symbol": order.symbol, "side": order.side.value,
                                           "qty": order.qty, "status": "rejected",
                                           "reason": order.meta.get("reject", "")})
                        continue
                    fills_log.append(fill)
                    orders_log.append({"date": str(d), "symbol": order.symbol, "side": order.side.value,
                                       "qty": fill.qty, "price": fill.price, "status": "filled",
                                       "reason": order.reason})
                    if order.meta.get("kind") == "entry":
                        new_today.append(order.symbol)
                        # 设置初始止损（按实际成交价与信号 ATR 重新计算，夹逼）
                        pos = broker.positions.get(order.symbol)
                        if pos is not None:
                            atr_v = float(order.meta.get("atr", 0.0) or 0.0)
                            stop = make_initial_stop(fill.price, atr_v, s.exit, pos.initial_stop)
                            pos.initial_stop = stop
                            pos.current_stop = stop
                            pos.atr = atr_v
                            pos.entry_price = fill.price
                            pos.high_water = fill.price
                pending = []

            # 3) 对“非今日开仓”的持仓执行出场
            #   注意：以 sorted 顺序处理，避免修改 dict 迭代时删除
            for sym in sorted(list(broker.positions.keys())):
                pos = broker.positions.get(sym)
                bar = today.get(sym)
                if pos is None:
                    continue
                if sym in new_today:
                    # T+1：今日买入不可卖，只更新状态
                    if bar is not None:
                        exits.update_trailing(pos, bar)
                    continue
                if bar is None:
                    # 今日无行情（停牌/数据缺失）：持有并计数
                    pos.hold_days += 1
                    continue
                if not bar.suspended and bar.volume > 0:
                    # 停止价/止盈
                    for intent in exits.intrabar_exits(pos, bar, allow_sell=True):
                        self._apply_exit(broker, risk, pos, intent, bar, d, trades, fills_log, orders_log)
                        pos = broker.positions.get(sym)
                        if pos is None:
                            break
                        if intent.reason == "tp1":
                            pos.tp1_done = True
                            pos.current_stop = max(pos.current_stop, round(pos.entry_price, 2))
                        elif intent.reason == "tp2":
                            pos.tp2_done = True
                        # 若部分止盈后仍有剩余仓位，检查时间止损在收盘处理
                    if sym in broker.positions:
                        exits.update_trailing(broker.positions[sym], bar)
                else:
                    pos.hold_days += 1

            # 4) 收盘：时间止损（针对仍有持仓且可卖者）
            for sym in sorted(list(broker.positions.keys())):
                pos = broker.positions.get(sym)
                bar = today.get(sym)
                if pos is None or bar is None or sym in new_today:
                    continue
                intent = exits.time_exit(pos, bar)
                if intent is not None:
                    self._apply_exit(broker, risk, pos, intent, bar, d, trades, fills_log, orders_log)

            # 5) 估值与净值（收盘价）
            closes = {sym: last_close.get(sym, p.entry_price) for sym, p in broker.positions.items()}
            equity = broker.equity(closes)
            twr.update(equity, Decimal("0"))
            b_close = today[self.benchmark_symbol].close if (self.benchmark_symbol in today) else None
            equity_rows.append({
                "trade_date": d, "cash": float(broker.cash),
                "market_value": float(broker.market_value(closes)),
                "equity": float(equity), "twr_index": twr.index,
                "benchmark_close": b_close,
            })

            # 6) 日亏损检查（熔断后只平仓不开新仓）
            day_check = risk.check_day_loss(equity)
            if not day_check.allowed:
                risk.halt(day_check.reason)

            # 7) 收盘后生成次日信号（把所有日期 <= d 的历史帧传进去）
            if risk.state.halted or risk.in_cooldown(d):
                continue
            if di >= len(all_dates) - 1:
                break
            filtered, _ = filter_universe(day_frames[d], s.universe)
            allowed_syms = set(filtered["symbol"].astype(str).tolist())
            history: Dict[str, pd.DataFrame] = {}
            universe: List[str] = []
            for sym, df in frames_by_symbol.items():
                if sym == self.benchmark_symbol:
                    history[sym] = df.iloc[: history_end_idx[sym] + 1]
                    continue
                hist = df.iloc[: history_end_idx[sym] + 1]
                history[sym] = hist
                if len(hist) > 0 and hist["trade_date"].iloc[-1] == d and sym in allowed_syms:
                    universe.append(sym)

            ctx = StrategyContext(
                index_symbol=self.benchmark_symbol,
                universe=universe,
                equity=float(equity),
                open_positions=len(broker.positions),
                max_positions=s.risk.max_positions,
                config_hash=s.config_hash(),
                as_of=d,
            )
            try:
                day_signals = self.strategy.generate_signals(d, history, ctx)
            except Exception as exc:
                logger.exception("strategy %s failed on %s", self.strategy.meta.name, d)
                orders_log.append({"date": str(d), "symbol": "", "side": "buy", "qty": 0,
                                   "status": "strategy_error", "reason": f"{type(exc).__name__}: {exc}"})
                raise StrategyError(f"策略 {self.strategy.meta.name} 在 {d} 执行失败: {exc}") from exc
            # 过滤：已有持仓/风控名额/冷却
            existing = set(broker.positions.keys())
            slots = max(s.risk.max_positions - len(existing), 0)
            accepted: List[Signal] = []
            for sig in day_signals:
                if sig.symbol in existing:
                    continue
                # 只允许下一交易日存在的标的
                if di + 1 < len(all_dates) and sig.symbol not in day_bars[all_dates[di + 1]]:
                    continue
                accepted.append(sig)
                if len(accepted) >= slots:
                    break

            next_date = all_dates[di + 1]
            reserved_mv: Dict[str, Decimal] = {}
            reserved_cash = Decimal("0.00")
            reserved_industries: Counter[str] = Counter()
            for sig in accepted:
                signals_log.append(sig)
                # 风控初筛用假设成交价（次日开盘不可知，用当日收盘近似）
                est_price = sig.close
                stop_ref = make_initial_stop(est_price, sig.atr, s.exit)
                mv = {sym: Decimal(str(today[sym].close)) * p.qty for sym, p in broker.positions.items() if sym in today}
                mv.update(reserved_mv)
                avail_cash = max(broker.cash - reserved_cash, Decimal("0.00"))
                industries = Counter(p.industry for p in broker.positions.values())
                industries.update(reserved_industries)
                decision = risk.size_position(equity, avail_cash, est_price, stop_ref,
                                              s.execution.board_lot, mv,
                                              industry=sig.industry,
                                              existing_industries=dict(industries))
                if not decision.allowed or decision.qty <= 0:
                    orders_log.append({"date": str(d), "symbol": sig.symbol, "side": "buy", "qty": 0,
                                       "status": "risk_rejected", "reason": decision.reason})
                    continue
                order_seq += 1
                est_value = Decimal(str(est_price)) * decision.qty
                reserved_mv[f"pending_{order_seq}"] = est_value
                reserved_cash += est_value * Decimal("1.001")
                if sig.industry:
                    reserved_industries[sig.industry] += 1
                pending.append(Order(
                    order_id=f"o{order_seq}", symbol=sig.symbol, side=Side.BUY, qty=decision.qty,
                    created_date=d, execute_date=next_date, reason=sig.reason,
                    rule_version=sig.rule_version, stop_price=stop_ref,
                    meta={"kind": "entry", "atr": sig.atr, "max_hold_days": sig.max_hold_days,
                          "signal": sig, "signal_meta": dict(sig.meta), "industry": sig.industry},
                ))

        equity_df = pd.DataFrame(equity_rows)
        return BacktestResult(
            equity=equity_df,
            trades=trades,
            signals=signals_log,
            orders_log=orders_log,
            fills=fills_log,
            benchmark_symbol=self.benchmark_symbol,
            config_hash=s.config_hash(),
            rule_version=self.strategy.rule_version,
            strategy_name=self.strategy.meta.name,
            strategy_params=dict(self.strategy.params),
            initial_cash=float(s.execution.initial_cash),
        )

    # ------------------------------------------------------------------
    def _apply_exit(self, broker: SimBroker, risk: RiskEngine, pos: Position, intent: ExitIntent,
                    bar: Bar, d: date, trades: List[ClosedTrade], fills_log: List[Fill],
                    orders_log: List[Dict]) -> None:
        """执行出场意图：调用 broker.sell_at；清仓时统一走 accounting.close_trade_record。"""
        is_full = intent.qty >= pos.qty
        locked = intent.limit_down_locked or (bar.open <= bar.limit_down() + 0.005 and bar.low >= bar.limit_down() - 0.005)
        snapshot = Position(
            symbol=pos.symbol, qty=pos.qty, available_qty=pos.available_qty, entry_date=pos.entry_date,
            entry_price=pos.entry_price, initial_stop=pos.initial_stop, current_stop=pos.current_stop,
            atr=pos.atr, rule_version=pos.rule_version, entry_reason=pos.entry_reason,
            entry_fees=pos.entry_fees, realized_pnl=pos.realized_pnl, realized_fees=pos.realized_fees,
            high_water=pos.high_water, tp1_done=pos.tp1_done, tp2_done=pos.tp2_done,
            entry_qty=pos.entry_qty, legs=list(pos.legs), hold_days=pos.hold_days,
            max_hold_days=pos.max_hold_days, sell_fills=list(pos.sell_fills),
        )
        fill = broker.sell_at(pos.symbol, intent.qty, intent.price, d, intent.reason,
                              limit_down_locked=locked, bar=bar)
        if fill is None:
            orders_log.append({"date": str(d), "symbol": pos.symbol, "side": "sell", "qty": intent.qty,
                               "status": "rejected", "reason": intent.reason})
            return
        fills_log.append(fill)
        orders_log.append({"date": str(d), "symbol": pos.symbol, "side": "sell", "qty": fill.qty,
                           "price": fill.price, "status": "filled", "reason": intent.reason})
        if is_full:
            trade = close_trade_record(snapshot, list(pos.sell_fills), intent.reason, d)
            trade.legs = list(pos.legs)
            trades.append(trade)
            risk.on_trade_closed(trade.pnl, d)
