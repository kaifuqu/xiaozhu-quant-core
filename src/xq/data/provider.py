"""数据源适配器。

统一返回 long 表：columns = [symbol, trade_date, open, high, low, close, pre_close,
volume, amount, turnover_rate, market_cap, is_st, suspended, listing_days, industry]
- 价格：元；成交额：元；市值：元；换手率：百分数（如 3.5 表示 3.5%）。
所有适配器必须遵守该契约，缺失值只能是 NaN/None，不得填 0 假装有数据。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
import json
import os
import time
from pathlib import Path
from typing import Iterable, List, Optional

import pandas as pd

from xq.calendar import TradingCalendar
from xq.errors import DataError

BAR_COLUMNS = [
    "symbol", "trade_date", "open", "high", "low", "close", "pre_close",
    "volume", "amount", "turnover_rate", "market_cap", "is_st",
    "suspended", "listing_days", "industry", "adj_factor", "adj_scale",
]


def _read_local_tushare_token() -> str:
    """从本地 gitignored 密钥文件读取 Tushare token（不写入日志/报告）。"""
    path = Path(__file__).resolve().parents[3] / "config" / "secrets.local.json"
    if not path.exists():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("tushare_token", "")).strip()
    except Exception as exc:
        raise DataError("本地 Tushare 密钥文件格式非法") from exc


class DataProvider(ABC):
    """数据源抽象：实现 fetch() 即可接入任意数据源。"""

    name: str = "base"

    @abstractmethod
    def fetch(self, start: date, end: date, symbols: Optional[Iterable[str]] = None) -> pd.DataFrame:
        """返回符合 BAR_COLUMNS 契约的长表，日期倒序/正序均可，入库前统一排序。"""


class SyntheticProvider(DataProvider):
    """确定性合成市场：离线演示与测试用，不代表真实市场。"""

    name = "synthetic"

    def __init__(self, n_symbols: int = 36, seed: int = 20260101, calendar: Optional[TradingCalendar] = None):
        self.n_symbols = n_symbols
        self.seed = seed
        self.calendar = calendar or TradingCalendar()

    def fetch(self, start: date, end: date, symbols: Optional[Iterable[str]] = None) -> pd.DataFrame:
        from xq.data.synthetic import generate_market

        df = generate_market(start, end, n_symbols=self.n_symbols, seed=self.seed, calendar=self.calendar)
        if symbols is not None:
            wanted = set(symbols)
            df = df[df["symbol"].isin(wanted)].copy()
        return df


class CSVProvider(DataProvider):
    """本地 CSV 数据源：目录下每个 csv 文件是一只股票，或单个 long 表 bars.csv。

    最小列：symbol, trade_date, open, high, low, close；其余列缺失时会显式补 NaN/默认标记。
    """

    name = "csv"

    def __init__(self, csv_dir: str | Path):
        self.csv_dir = Path(csv_dir)
        if not self.csv_dir.exists():
            raise DataError(f"CSV 目录不存在: {self.csv_dir}")

    def fetch(self, start: date, end: date, symbols: Optional[Iterable[str]] = None) -> pd.DataFrame:
        files = sorted(self.csv_dir.glob("*.csv"))
        if not files:
            raise DataError(f"CSV 目录为空: {self.csv_dir}")
        frames: List[pd.DataFrame] = []
        for f in files:
            df = pd.read_csv(f)
            if "symbol" not in df.columns:
                df["symbol"] = f.stem
            frames.append(df)
        raw = pd.concat(frames, ignore_index=True)
        required = {"symbol", "trade_date", "open", "high", "low", "close"}
        missing = required - set(raw.columns)
        if missing:
            raise DataError(f"CSV 缺少必要列: {sorted(missing)}")
        raw["trade_date"] = pd.to_datetime(raw["trade_date"]).dt.date
        raw = raw[(raw["trade_date"] >= start) & (raw["trade_date"] <= end)].copy()
        if symbols is not None:
            raw = raw[raw["symbol"].isin(set(symbols))]
        raw = raw.sort_values(["symbol", "trade_date"]).reset_index(drop=True)
        # 补全契约列；pre_close 优先取前一日 close
        for col, default in (
            ("turnover_rate", 0.0), ("market_cap", float("nan")), ("is_st", False),
            ("suspended", False), ("listing_days", 9999), ("industry", "unknown"),
            ("volume", 0.0), ("amount", 0.0), ("adj_factor", float("nan")),
        ):
            if col not in raw.columns:
                raw[col] = default
        if "pre_close" not in raw.columns:
            raw["pre_close"] = raw.groupby("symbol")["close"].shift(1)
            first = raw["pre_close"].isna()
            raw.loc[first, "pre_close"] = raw.loc[first, "close"]
        raw = raw[BAR_COLUMNS]
        return raw


class _RateLimiter:
    """极简进程内限流：按每分钟调用数均匀间隔，避免触发 Tushare 频次限制。"""

    def __init__(self, calls_per_minute: int = 400):
        self.interval = 60.0 / max(int(calls_per_minute), 1)
        self._next = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        if now < self._next:
            time.sleep(self._next - now)
            now = time.monotonic()
        self._next = max(now, self._next) + self.interval


class TushareProvider(DataProvider):
    """Tushare 适配器，按 10000 积分权限优化。

    设计要点：
    - 按官方建议，全市场大量标的时按交易日批量拉取；少量标的按 ts_code 拉取；
    - 日线是未复权行情，使用 daily_basic 的 total_mv、turnover_rate 与 adj_factor 做 qfq；
    - 股票基础信息覆盖 L/P/D/G/UN 状态，减少幸存者偏差；
    - 内置低频限流与重试，避免触发 Tushare 频次惩罚；
    - token 只从环境变量或 config/secrets.local.json 读取，不写日志/报告。
    """

    name = "tushare"
    _BASIC_FIELDS = "ts_code,symbol,name,area,industry,market,exchange,list_date,delist_date,list_status,is_hs"
    _DB_FIELDS = "ts_code,trade_date,total_mv,circ_mv,turnover_rate,turnover_rate_f,volume_ratio"

    def __init__(self, token: Optional[str] = None, index_code: str = "000300.SH",
                 secondary_index_code: Optional[str] = None, adj_policy: str = "qfq",
                 calls_per_minute: int = 400, pro=None):
        self.token = token or os.environ.get("TUSHARE_TOKEN", "") or _read_local_tushare_token()
        self.index_code = index_code
        self.secondary_index_code = secondary_index_code
        self.adj_policy = adj_policy
        self._limiter = _RateLimiter(calls_per_minute)
        self._pro = pro
        if not self.token and pro is None:
            raise DataError("未配置 Tushare token（环境变量 TUSHARE_TOKEN 或 config/secrets.local.json）")

    def _client(self):
        if self._pro is not None:
            return self._pro
        try:
            import tushare as ts  # type: ignore
        except Exception as exc:  # pragma: no cover - 依赖外部库
            raise DataError(f"未安装 tushare: {exc}") from exc
        self._pro = ts.pro_api(self.token)
        return self._pro

    def _call(self, fn, **kwargs) -> pd.DataFrame:
        last: Optional[Exception] = None
        for attempt in range(3):
            self._limiter.wait()
            try:
                res = fn(**kwargs)
                return res if res is not None else pd.DataFrame()
            except Exception as exc:  # pragma: no cover - 外部 API 异常
                last = exc
                if attempt < 2:
                    time.sleep(2 ** attempt)
        raise DataError(f"Tushare 调用失败: {type(last).__name__}") from last

    def _basic(self, pro) -> pd.DataFrame:
        frames: List[pd.DataFrame] = []
        for status in ("L", "P", "D", "G", "UN"):
            try:
                b = self._call(pro.stock_basic, exchange="", list_status=status, fields=self._BASIC_FIELDS)
            except DataError:
                if status == "L":
                    raise
                continue
            if b is not None and not b.empty:
                frames.append(b)
        if frames:
            return pd.concat(frames, ignore_index=True).drop_duplicates("ts_code")
        return pd.DataFrame(columns=self._BASIC_FIELDS.split(","))

    def fetch_index_members(self, index_code: Optional[str], start: date, end: date) -> pd.DataFrame:
        """读取指数历史成分快照（月度 index_weight），用于 point-in-time 股票池。"""
        code = str(index_code or self.index_code or "")
        if not code:
            raise DataError("PIT 股票池缺少指数代码")
        code = {"000300.SH": "399300.SZ", "000905.SH": "399905.SZ"}.get(code, code)
        pro = self._client()
        frames: List[pd.DataFrame] = []
        for period in pd.period_range(start=start, end=end, freq="M"):
            m_start = max(start, period.start_time.date())
            m_end = min(end, period.end_time.date())
            raw = self._call(pro.index_weight, index_code=code,
                             start_date=m_start.strftime("%Y%m%d"), end_date=m_end.strftime("%Y%m%d"),
                             fields="trade_date,con_code,weight")
            if raw is not None and not raw.empty:
                frames.append(raw.copy())
        if not frames:
            return pd.DataFrame(columns=["as_of", "symbol", "weight"])
        out = pd.concat(frames, ignore_index=True)
        if "trade_date" not in out.columns or "con_code" not in out.columns:
            raise DataError("index_weight 缺少 trade_date/con_code 字段")
        out["as_of"] = pd.to_datetime(out["trade_date"], errors="coerce").dt.date
        out["symbol"] = out["con_code"].astype(str)
        out["weight"] = pd.to_numeric(out.get("weight"), errors="coerce").fillna(0.0)
        out = out.dropna(subset=["as_of"]).drop_duplicates(["as_of", "symbol"], keep="last")
        return out[["as_of", "symbol", "weight"]].sort_values(["as_of", "symbol"]).reset_index(drop=True)

    def _name_history(self, pro, sym: str) -> Optional[pd.DataFrame]:
        fn = getattr(pro, "namechange", None)
        if not callable(fn):
            return None
        raw = self._call(fn, ts_code=sym,
                         fields="ts_code,name,start_date,end_date,ann_date,change_reason")
        if raw is None or raw.empty or "name" not in raw.columns or "start_date" not in raw.columns:
            return None
        out = raw.copy()
        out["start_date"] = pd.to_datetime(out["start_date"], errors="coerce", format="%Y%m%d").dt.date
        end_raw = out["end_date"] if "end_date" in out.columns else pd.Series([None] * len(out), index=out.index)
        out["end_date"] = pd.to_datetime(end_raw, errors="coerce").dt.date
        out["end_date"] = out["end_date"].fillna(date.max)
        out["is_st"] = out["name"].astype(str).str.upper().str.contains("ST", regex=False)
        out = out.dropna(subset=["start_date"])
        return out[["start_date", "end_date", "is_st"]].sort_values("start_date").reset_index(drop=True)

    def _industry_history(self, pro, sym: str) -> Optional[pd.DataFrame]:
        fn = getattr(pro, "index_member_all", None)
        if not callable(fn):
            return None
        raw = self._call(fn, ts_code=sym)
        if raw is None or raw.empty or "l1_name" not in raw.columns or "in_date" not in raw.columns:
            return None
        out = raw.copy()
        out["start_date"] = pd.to_datetime(out["in_date"], errors="coerce", format="%Y%m%d").dt.date
        end_raw = out["out_date"] if "out_date" in out.columns else pd.Series([None] * len(out), index=out.index)
        out["end_date"] = pd.to_datetime(end_raw, errors="coerce").dt.date
        out["end_date"] = out["end_date"].fillna(date.max)
        out["industry_value"] = out["l1_name"].astype(str)
        out = out.dropna(subset=["start_date"])
        return out[["start_date", "end_date", "industry_value"]].sort_values("start_date").reset_index(drop=True)

    @staticmethod
    def _interval_asof(dates: pd.Series, intervals: Optional[pd.DataFrame],
                       value_col: str, default: Any) -> list[Any]:
        if intervals is None or intervals.empty:
            return [default] * len(dates)
        records = list(intervals.sort_values("start_date").itertuples(index=False))
        out: list[Any] = []
        for d in dates:
            chosen = None
            for rec in records:
                if rec.start_date <= d <= rec.end_date:
                    chosen = getattr(rec, value_col)
            out.append(default if chosen is None else chosen)
        return out

    def _to_date(self, df: pd.DataFrame) -> pd.DataFrame:
        if df is None or df.empty or "trade_date" not in df.columns:
            return df
        out = df.copy()
        out["trade_date"] = pd.to_datetime(out["trade_date"]).dt.date
        return out

    def _build_frame(self, sym: str, daily: pd.DataFrame, adj: pd.DataFrame,
                     db: pd.DataFrame, meta: dict) -> Optional[pd.DataFrame]:
        if daily is None or daily.empty:
            return None
        df = daily.copy()
        df["symbol"] = sym
        df = self._to_date(df)
        df["amount"] = pd.to_numeric(df.get("amount"), errors="coerce") * 1000.0  # 千元 -> 元
        df["volume"] = pd.to_numeric(df.get("volume", df.get("vol")), errors="coerce") * 100.0  # 手 -> 股
        df["pre_close"] = pd.to_numeric(df.get("pre_close"), errors="coerce")
        df = df.sort_values("trade_date")

        if adj is not None and not adj.empty:
            adj = self._to_date(adj)
            if "adj_factor" in adj.columns:
                df = df.merge(adj[["trade_date", "adj_factor"]], on="trade_date", how="left")
        if "adj_factor" not in df.columns:
            df["adj_factor"] = float("nan")

        if db is not None and not db.empty:
            db = self._to_date(db)
            if "total_mv" in db.columns:
                db["market_cap"] = pd.to_numeric(db["total_mv"], errors="coerce") * 10000.0
            if "turnover_rate" in db.columns:
                db["turnover_rate"] = pd.to_numeric(db["turnover_rate"], errors="coerce")
            keep = [c for c in ("trade_date", "market_cap", "turnover_rate") if c in db.columns]
            if len(keep) > 1:
                df = df.merge(db[keep], on="trade_date", how="left")

        industry_hist = getattr(self, "_industry_intervals", {}).get(sym)
        default_industry = meta.get("industry", "unknown") or "unknown"
        if industry_hist is not None and not industry_hist.empty:
            df["industry"] = self._interval_asof(df["trade_date"], industry_hist, "industry_value", default_industry)
        else:
            df["industry"] = default_industry
        name = str(meta.get("name", "") or "")
        st_hist = getattr(self, "_st_intervals", {}).get(sym)
        if st_hist is not None and not st_hist.empty:
            df["is_st"] = self._interval_asof(df["trade_date"], st_hist, "is_st", False)
        else:
            df["is_st"] = "ST" in name.upper()
        list_date = str(meta.get("list_date", "") or "")
        try:
            df["listing_days"] = (pd.to_datetime(df["trade_date"]) - pd.to_datetime(list_date)).dt.days
        except Exception:
            df["listing_days"] = float("nan")
        df["suspended"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0) <= 0
        df["adj_scale"] = 1.0

        if self.adj_policy in ("qfq", "hfq"):
            factor = pd.to_numeric(df["adj_factor"], errors="coerce")
            if factor.notna().any() and (factor.dropna() > 0).all():
                base = factor.iloc[-1] if self.adj_policy == "qfq" else factor.iloc[0]
                scale = factor / base
                df["adj_scale"] = pd.to_numeric(scale, errors="coerce").fillna(1.0)
                raw_pre = df["pre_close"].copy()
                for col in ("open", "high", "low", "close"):
                    if col in df.columns:
                        df[col] = pd.to_numeric(df[col], errors="coerce") * scale
                adjusted_pre = df["close"].shift(1)
                if len(df):
                    adjusted_pre.iloc[0] = float(raw_pre.iloc[0]) * float(scale.iloc[0])
                df["pre_close"] = adjusted_pre
        else:
            df["pre_close"] = df["pre_close"].fillna(df["close"].shift(1)).fillna(df["close"])

        for col, default in (("turnover_rate", float("nan")), ("market_cap", float("nan")),
                             ("is_st", False), ("suspended", False), ("listing_days", float("nan")),
                             ("industry", "unknown"), ("adj_factor", float("nan")), ("adj_scale", 1.0)):
            if col not in df.columns:
                df[col] = default
        return df[BAR_COLUMNS]

    def _index_frame(self, index_code: str, start_s: str, end_s: str) -> Optional[pd.DataFrame]:
        idx = self._call(self._client().index_daily, ts_code=index_code,
                         start_date=start_s, end_date=end_s)
        if idx is None or idx.empty:
            return None
        idx = idx.copy().rename(columns={"vol": "volume"})
        idx["symbol"] = index_code
        idx = self._to_date(idx)
        idx["amount"] = pd.to_numeric(idx.get("amount"), errors="coerce") * 1000.0
        idx["volume"] = pd.to_numeric(idx.get("volume"), errors="coerce") * 100.0
        idx["pre_close"] = pd.to_numeric(idx.get("pre_close"), errors="coerce").fillna(idx["close"])
        idx["market_cap"] = float("nan")
        idx["is_st"] = False
        idx["suspended"] = False
        idx["listing_days"] = 5000
        idx["industry"] = "index"
        idx["adj_factor"] = 1.0
        idx["adj_scale"] = 1.0
        idx["turnover_rate"] = float("nan")
        return idx[BAR_COLUMNS]

    def _per_symbol(self, pro, syms: List[str], start_s: str, end_s: str, info: dict) -> List[pd.DataFrame]:
        frames: List[pd.DataFrame] = []
        for sym in syms:
            daily = self._call(pro.daily, ts_code=sym, start_date=start_s, end_date=end_s)
            if daily is None or daily.empty:
                continue
            adj = self._call(pro.adj_factor, ts_code=sym, start_date=start_s, end_date=end_s,
                             fields="ts_code,trade_date,adj_factor")
            db = self._call(pro.daily_basic, ts_code=sym, start_date=start_s, end_date=end_s,
                            fields=self._DB_FIELDS)
            frame = self._build_frame(sym, daily, adj, db, info.get(sym, {}))
            if frame is not None and not frame.empty:
                frames.append(frame)
        return frames

    def _by_dates(self, pro, syms: List[str], start_s: str, end_s: str, info: dict) -> List[pd.DataFrame]:
        cal = self._call(pro.trade_cal, exchange="SSE", start_date=start_s, end_date=end_s,
                         fields="cal_date,is_open")
        if cal is None or cal.empty:
            raise DataError("Tushare trade_cal 为空，无法按交易日批量拉取")
        dates = cal[pd.to_numeric(cal["is_open"], errors="coerce") == 1]["cal_date"].astype(str).tolist()
        wanted = set(syms)
        daily_parts: List[pd.DataFrame] = []
        adj_parts: List[pd.DataFrame] = []
        db_parts: List[pd.DataFrame] = []
        for d in dates:
            daily = self._call(pro.daily, trade_date=d)
            if daily is not None and not daily.empty:
                daily = daily[daily["ts_code"].isin(wanted)].copy()
                if not daily.empty:
                    daily_parts.append(daily)
            adj = self._call(pro.adj_factor, trade_date=d, fields="ts_code,trade_date,adj_factor")
            if adj is not None and not adj.empty:
                adj = adj[adj["ts_code"].isin(wanted)].copy()
                if not adj.empty:
                    adj_parts.append(adj)
            db = self._call(pro.daily_basic, trade_date=d, fields=self._DB_FIELDS)
            if db is not None and not db.empty:
                db = db[db["ts_code"].isin(wanted)].copy()
                if not db.empty:
                    db_parts.append(db)
        if not daily_parts:
            return []
        daily_all = pd.concat(daily_parts, ignore_index=True)
        adj_all = pd.concat(adj_parts, ignore_index=True) if adj_parts else pd.DataFrame()
        db_all = pd.concat(db_parts, ignore_index=True) if db_parts else pd.DataFrame()
        adj_by = {k: v for k, v in adj_all.groupby("ts_code")} if not adj_all.empty else {}
        db_by = {k: v for k, v in db_all.groupby("ts_code")} if not db_all.empty else {}
        frames: List[pd.DataFrame] = []
        for sym, g in daily_all.groupby("ts_code"):
            frame = self._build_frame(str(sym), g, adj_by.get(sym), db_by.get(sym), info.get(str(sym), {}))
            if frame is not None and not frame.empty:
                frames.append(frame)
        return frames

    def fetch(self, start: date, end: date, symbols: Optional[Iterable[str]] = None) -> pd.DataFrame:
        pro = self._client()
        basic = self._basic(pro)
        info = {}
        for r in basic.itertuples(index=False):
            info[str(r.ts_code)] = {"name": str(getattr(r, "name", "") or ""),
                                    "list_date": str(getattr(r, "list_date", "") or ""),
                                    "industry": str(getattr(r, "industry", "") or "unknown")}
        requested = list(symbols) if symbols is not None else [s for s in info if str(s)[-3:] in ("SH", "SZ", "BJ")]
        index_codes = [c for c in (self.index_code, self.secondary_index_code) if c]
        stock_syms = [s for s in requested if s not in index_codes]
        if not stock_syms and not index_codes:
            raise DataError("Tushare 没有可用标的")
        self._st_intervals = {}
        self._industry_intervals = {}
        self.last_provenance = {}
        st_available = callable(getattr(pro, "namechange", None))
        ind_available = callable(getattr(pro, "index_member_all", None))
        for sym in stock_syms:
            if st_available:
                try:
                    self._st_intervals[sym] = self._name_history(pro, sym)
                except Exception:
                    st_available = False
                    self._st_intervals[sym] = None
            else:
                self._st_intervals[sym] = None
            if ind_available:
                try:
                    self._industry_intervals[sym] = self._industry_history(pro, sym)
                except Exception:
                    ind_available = False
                    self._industry_intervals[sym] = None
            else:
                self._industry_intervals[sym] = None
        start_s, end_s = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
        if len(stock_syms) <= 120:
            frames = self._per_symbol(pro, stock_syms, start_s, end_s, info)
        else:
            frames = self._by_dates(pro, stock_syms, start_s, end_s, info)
        for code in index_codes:
            f = self._index_frame(code, start_s, end_s)
            if f is not None and not f.empty:
                frames.append(f)
        if not frames:
            raise DataError("Tushare 返回空数据")
        data = pd.concat(frames, ignore_index=True)
        data = data.drop_duplicates(["symbol", "trade_date"], keep="last")

        index_set = set(index_codes)
        fetched_stock = {str(s) for s in data["symbol"].astype(str) if str(s) not in index_set}
        st_ok = sum(1 for s in fetched_stock
                    if self._st_intervals.get(s) is not None and not self._st_intervals[s].empty)
        ind_ok = sum(1 for s in fetched_stock
                     if self._industry_intervals.get(s) is not None and not self._industry_intervals[s].empty)

        def _coverage_source(total: int, ok: int, fallback: str, partial: str = "partial_historical_pit") -> str:
            if total <= 0:
                return "not_applicable"
            if ok == total:
                return "historical_pit"
            if ok > 0:
                return partial
            return fallback

        provenance = {
            "provider": "tushare",
            "st_source": _coverage_source(len(fetched_stock), st_ok, "current_name"),
            "industry_source": _coverage_source(len(fetched_stock), ind_ok, "current_classification"),
            "price_source": f"{self.adj_policy}_adjusted" if self.adj_policy in {"qfq", "hfq"} else "unadjusted",
            "universe_source": "fixed_symbols",
        }
        self.last_provenance = provenance
        result = data.sort_values(["trade_date", "symbol"]).reset_index(drop=True)
        result.attrs["provenance"] = provenance
        return result


class AkshareProvider(DataProvider):
    """AkShare 适配器（需自行安装 akshare；免费、可离线测试不可运行部分保持可读）。"""

    name = "akshare"

    def __init__(self, symbols: Optional[Iterable[str]] = None):
        self.symbols = list(symbols) if symbols else []

    def fetch(self, start: date, end: date, symbols: Optional[Iterable[str]] = None) -> pd.DataFrame:
        try:
            import akshare as ak  # type: ignore
        except Exception as exc:  # pragma: no cover
            raise DataError(f"未安装 akshare: {exc}") from exc
        syms = list(symbols) if symbols else self.symbols
        if not syms:
            raise DataError("AkshareProvider 需要显式传入 symbols 列表")
        frames = []
        for sym in syms:
            code = sym.split(".")[0]
            df = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start.strftime("%Y%m%d"),
                                    end_date=end.strftime("%Y%m%d"), adjust="")
            if df is None or df.empty:
                continue
            ren = {"日期": "trade_date", "开盘": "open", "收盘": "close", "最高": "high", "最低": "low",
                   "成交量": "volume", "成交额": "amount", "换手率": "turnover_rate"}
            df = df.rename(columns=ren)
            df["symbol"] = sym
            df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.date
            df["volume"] = pd.to_numeric(df["volume"], errors="coerce") * 100.0  # 手 -> 股
            df["amount"] = pd.to_numeric(df["amount"], errors="coerce")
            df = df.sort_values("trade_date")
            df["pre_close"] = df["close"].shift(1).fillna(df["close"])
            df = df.sort_values("trade_date").reset_index(drop=True)
            for col, default in (("market_cap", float("nan")), ("is_st", False), ("suspended", False),
                                 ("listing_days", 9999), ("industry", "unknown"),
                                 ("adj_factor", float("nan"))):
                if col not in df.columns:
                    df[col] = default
            frames.append(df[BAR_COLUMNS])
        if not frames:
            raise DataError("AkShare 返回空数据")
        return pd.concat(frames, ignore_index=True)
