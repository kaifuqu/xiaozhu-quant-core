"""Parquet 存储层：raw 层只追加、派生层可重算，PNG 单写者问题从架构上移除。

目录：
  <data_dir>/bars/<YYYY>/<YYYY-MM-DD>.parquet   每日分区（只追加，不修改历史文件）
  <data_dir>/bars_manifest.json                  写入清单（日期/行数/去重checksum）
  <data_dir>/universe/<YYYY-MM-DD>.parquet       每日股票池（派生，可重算）
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date
from pathlib import Path
from typing import Iterable, List, Optional

import pandas as pd

from xq.data.provider import BAR_COLUMNS
from xq.errors import DataError

BAR_DTYPES = {
    "symbol": "string", "open": "float64", "high": "float64", "low": "float64",
    "close": "float64", "pre_close": "float64", "volume": "float64", "amount": "float64",
    "turnover_rate": "float64", "market_cap": "float64", "is_st": "bool",
    "suspended": "bool", "listing_days": "int64", "industry": "string",
    "adj_factor": "float64", "adj_scale": "float64",
}


class ParquetStore:
    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir)
        self.bars_dir = self.root / "bars"
        self.universe_dir = self.root / "universe"
        self.manifest_path = self.root / "bars_manifest.json"
        self.bars_dir.mkdir(parents=True, exist_ok=True)
        self.universe_dir.mkdir(parents=True, exist_ok=True)

    # ---------- manifest ----------
    def _load_manifest(self) -> dict:
        if not self.manifest_path.exists():
            return {"partitions": {}}
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or "partitions" not in data:
                raise ValueError("manifest 结构非法")
            return data
        except Exception as exc:
            raise DataError(f"manifest 损坏，拒绝继续（不会静默绕过冲突检查）: {exc}") from exc

    def _save_manifest(self, manifest: dict) -> None:
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.manifest_path)

    # ---------- raw bars ----------
    def partition_path(self, d: date) -> Path:
        return self.bars_dir / f"{d.year:04d}" / f"{d.isoformat()}.parquet"

    def write_bars(self, df: pd.DataFrame, mode: str = "append") -> List[Path]:
        """按交易日拆分写入。raw 层默认只追加：已存在的日期不会被覆盖（幂等键 = 日期 + checksum）。"""
        if df is None or df.empty:
            raise DataError("write_bars 收到空数据")
        missing = set(["symbol", "trade_date", "open", "high", "low", "close"]) - set(df.columns)
        if missing:
            raise DataError(f"bars 缺少必要列: {sorted(missing)}")
        data = df.copy()
        data["trade_date"] = pd.to_datetime(data["trade_date"]).dt.date
        if "pre_close" not in data.columns:
            data = data.sort_values(["symbol", "trade_date"])
            data["pre_close"] = data.groupby("symbol")["close"].shift(1).fillna(data["close"])
        for col, default in (("volume", 0.0), ("amount", 0.0), ("turnover_rate", 0.0),
                             ("market_cap", float("nan")), ("is_st", False), ("suspended", False),
                             ("listing_days", 9999), ("industry", "unknown"),
                             ("adj_factor", 1.0), ("adj_scale", 1.0)):
            if col not in data.columns:
                data[col] = default
        data = data[BAR_COLUMNS]
        manifest = self._load_manifest()
        written: List[Path] = []
        for d, day_df in data.groupby("trade_date", sort=True):
            d = d if isinstance(d, date) else date.fromisoformat(str(d))
            path = self.partition_path(d)
            path.parent.mkdir(parents=True, exist_ok=True)
            day_df = day_df.sort_values("symbol").drop_duplicates("symbol", keep="last")
            all_cols = [c for c in BAR_COLUMNS if c in day_df.columns]
            checksum = hashlib.sha256(pd.util.hash_pandas_object(day_df[all_cols].astype(str),
                                                                  index=False).values.tobytes()).hexdigest()[:16]
            key = d.isoformat()
            if path.exists() and mode == "append":
                existing = manifest.get("partitions", {}).get(key)
                if existing is None:
                    raise DataError(f"分区 {key} 文件已存在但 manifest 无记录（raw 层只追加，不覆盖）")
                if existing.get("checksum") == checksum:
                    continue  # 幂等：同日同数据，不重写
                # 已存在不同数据：raw 层不允许静默覆盖，报错而非吞掉
                raise DataError(f"分区 {key} 已存在且 checksum 不一致（raw 层只追加，不覆盖）")
            tmp = path.with_suffix(".parquet.tmp")
            day_df.to_parquet(tmp, index=False)
            os.replace(tmp, path)
            manifest.setdefault("partitions", {})[key] = {
                "rows": int(len(day_df)), "checksum": checksum, "file": str(path.relative_to(self.root)),
            }
            written.append(path)
        self._save_manifest(manifest)
        return written

    def list_partitions(self) -> List[date]:
        if not self.bars_dir.exists():
            return []
        out: List[date] = []
        for p in sorted(self.bars_dir.glob("*/*.parquet")):
            try:
                out.append(date.fromisoformat(p.stem))
            except ValueError:
                continue
        return out

    def read_bars(self, start: Optional[date] = None, end: Optional[date] = None,
                  symbols: Optional[Iterable[str]] = None) -> pd.DataFrame:
        parts = self.list_partitions()
        if start:
            parts = [d for d in parts if d >= start]
        if end:
            parts = [d for d in parts if d <= end]
        if not parts:
            return pd.DataFrame(columns=BAR_COLUMNS)
        frames = [pd.read_parquet(self.partition_path(d)) for d in parts]
        df = pd.concat(frames, ignore_index=True)
        df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.date
        if symbols is not None:
            df = df[df["symbol"].isin(set(symbols))]
        return df.sort_values(["trade_date", "symbol"]).reset_index(drop=True)

    def has_data(self, start: date, end: date) -> bool:
        parts = set(self.list_partitions())
        if not parts:
            return False
        return start in parts and end in parts

    # ---------- universe（派生） ----------
    def write_universe(self, d: date, df: pd.DataFrame) -> Path:
        path = self.universe_dir / f"{d.isoformat()}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".parquet.tmp")
        df.to_parquet(tmp, index=False)
        os.replace(tmp, path)
        return path

    def read_universe(self, d: date) -> Optional[pd.DataFrame]:
        path = self.universe_dir / f"{d.isoformat()}.parquet"
        if not path.exists():
            return None
        return pd.read_parquet(path)
