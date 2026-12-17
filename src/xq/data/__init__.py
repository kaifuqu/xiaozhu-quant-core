"""数据层：Provider、Parquet 存储、质量校验、特征、股票池、合成市场。"""

from xq.data.provider import CSVProvider, DataProvider, SyntheticProvider
from xq.data.store import ParquetStore

__all__ = ["DataProvider", "SyntheticProvider", "CSVProvider", "ParquetStore"]
