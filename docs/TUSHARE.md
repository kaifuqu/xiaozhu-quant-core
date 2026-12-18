# Tushare 数据接入说明（xq）

> 面向本项目维护者。Tushare token 只保存在本地 gitignored 文件或环境变量中，绝不写入代码、报告与账本。

## 1. 官方文档依据

- 历史日线：https://tushare.pro/document/2?doc_id=27
- 复权因子：https://tushare.pro/document/2?doc_id=28
- 每日指标：https://tushare.pro/document/2?doc_id=32
- 股票列表：https://tushare.pro/document/2?doc_id=25
- 指数日线：https://tushare.pro/document/2?doc_id=95
- 通用行情接口：https://tushare.pro/document/2?doc_id=109
- 交易日历：https://tushare.pro/document/2?doc_id=26
- 每日停复牌：https://tushare.pro/document/2?doc_id=214

官方文档确认：

- `daily` 是**未复权**行情；5000 积分约 500 次/分钟、单次 6000 条；全市场建议按交易日循环，不要逐票循环。
- `adj_factor` 2000 积分起，5000 积分以上可高频调取，支持按 `trade_date` 取全市场。
- `daily_basic` 2000 积分起，单次最多 6000 条，含 `total_mv`（万元）、`turnover_rate`（%）。
- `stock_basic` 2000 积分起、50 次/分钟，支持 L/D/P/G/UN 状态，可降低幸存者偏差。
- `index_daily` 2000 积分起，5000 积分以上频次更高；`vol` 单位为手、`amount` 为千元。

## 2. 当前实现

`src/xq/data/provider.py::TushareProvider`：

- token：环境变量 `TUSHARE_TOKEN` → `config/secrets.local.json`（该文件被 `.gitignore` 排除）；
- 股票基础信息：遍历 L/P/D/G/UN 状态，合并名称、行业、上市/退市日期；
- 少量标的（≤120）：按 `ts_code` 拉 `daily` + `adj_factor` + `daily_basic`；
- 大量标的或全市场：先取 `trade_cal` 交易日，再按 `trade_date` 批量拉行情、复权因子与每日指标；
- 复权：`qfq` 时按区间最新因子归一，`hfq` 时按区间最早因子归一；`pre_close` 同步重建，避免除权缺口干扰回测；
- 单位：`vol`（手）→ 股；`amount`（千元）→ 元；`total_mv`（万元）→ 元；
- 基准：自动追加 `index_code` 与 `secondary_index_code`（默认沪深 300 + 中证 500）；
- 限流：默认 400 次/分钟，可通过 `data.tushare_calls_per_min` 调整；每次调用失败重试 3 次；
- 缺失：关键字段缺失保持 `NaN`，不伪造 `9999/False/unknown`；数据契约门禁会拒绝低覆盖率数据。

## 3. CLI 用法

```powershell
$env:PYTHONPATH="D:\xiaozhu\src"
py -3.11 -m xq validate --provider tushare --symbols 000001.SZ,600000.SH --start 2022-01-04 --end 2025-12-31
```

- `--symbols` 在 Tushare 下必填；防止默认全市场逐票拉取。
- 在线数据写入 `data/tushare/bars`，与 synthetic 的 `data/bars` 隔离。
- `data.adj_policy` 默认 `qfq`；数据契约要求复权口径明确。

## 4. 仍然存在的限制

- `is_st` 与 `industry` 已优先按 `namechange` / `index_member_all` 的历史区间逐日回填（`historical_pit`）；接口无数据或失败时回退当前值，并在数据契约 provenance 中明确标记为 warning。
- `index_weight` 月度快照已接为可选 PIT 股票池（`--pit-index 000300.SH`），快照日收盘后下一交易日生效；默认固定 80 只列表仍是固定股票池，会显示选择偏差 warning。
- 停牌日不出现在 Tushare `daily` 中；本适配器不会伪造停牌日 OHLC，引擎按“无当日 bar + 最近收盘估值”处理。若需要完整停牌行，需要再接 `suspend_d`。
- 单票单次最多 6000 行；当前未做 offset 分页，适用约 23 年以内日线。更长区间需要分页。
- `qfq/hfq` 只调整 OHLC 与 `pre_close`；成交额/成交量保持原始口径。
- qfq/hfq 涨跌停口径已改为先按不复权 `pre_close` 舍入到 0.01 元，再换算回复权尺度用于撮合；数据与缓存带 `adj_scale`，旧缓存通过 `price_basis_version` 失效重建。
- Akshare 在 `adj_factor` 缺失时不会通过 `data_contract`，放行路径应优先使用 Tushare 或字段完整的 CSV。
- 财务 PIT 与历史行业分类的完整覆盖尚未接入；PIT 字段缺失时仍会回退并在 provenance 中警告。

## 5. 验证记录

- 离线单测覆盖 qfq、字段、L/P/D/G/UN 状态、基准补齐与数据契约；
- 实 token 小样本拉取成功：`000001.SZ + 000300.SH + 000905.SH`，`adj_factor`、`market_cap`、`listing_days`、`industry` 均有值；
- `xq validate --provider tushare --symbols 000001.SZ --start 2024-01-02 --end 2024-06-30` 中 `data_contract` 为 **PASS**；门禁因样本不足继续 **REJECT**，这是正确行为。
