# xq 设计说明（Xiaozhu Quant Core）

## 1. 目标与边界

xq 不是“更聪明的选股器”，而是一套**可证伪、诚实、低维护**的 A 股日线量化研究与验证系统。它只做三件事：

1. 用可复现的数据与交易口径，回答“这条策略过去是否真的有效”；
2. 用代码强制的门禁，回答“如果没有足够证据，是否拒绝实盘”；
3. 把研究过程中的信号、成交、指标、门禁结论全部落盘，供只读研究助手复盘。

**不承诺盈利。** 门禁通过也不等于未来盈利；门禁未通过时，正确动作是不投真钱。

## 2. 分层架构

| 层 | 模块 | 职责 |
|---|---|---|
| 配置层 | `config.py` | 严格 YAML 校验（未知键报错）、业务边界检查、`config_hash`、快照/一行回滚、参数表自动生成 |
| 时间层 | `calendar.py` | 唯一交易日历（节假日 + 周末），供数据/回测/模拟盘共用 |
| 契约层 | `domain.py` | Bar / Signal / Order / Fill / Position / ClosedTrade 不可变或明确可变对象 |
| 数据层 | `data/` | Provider 适配器（synthetic / csv / tushare / akshare）、Parquet 日分区只追加存储、数据质量校验、股票池过滤、防未来函数特征、合成市场 |
| 策略层 | `strategies/` | 注册表 + 策略基类；参数上限 5 个；`trend_breakout`（主）与 `etf_dual_momentum`（对照） |
| 执行层 | `execution/` | Decimal 费用模型（佣金最低 5 元、印花税卖出单边、过户费）；SimBroker 内置 T+1、涨跌停、停牌、整手、滑点、资金约束 |
| 组合层 | `portfolio/` | RiskEngine（单笔风险预算、单票/总仓位上限、连续亏损冷却、单日/回撤熔断）；ExitManager（ATR 初始止损夹逼、+1R/+2R 分批止盈、保本/移动止损、时间止损，止损优先于止盈）；TWR 与 trade 级聚合 |
| 回测层 | `backtest/` | 事件驱动日线引擎（T 日收盘出信号 → T+1 开盘成交 → 盘中出场 → 收盘估值）、指标计算（CAGR/Sharpe/回撤/PF/期望/集中度/基准超额） |
| 验证层 | `validation/` | 统计工具（bootstrap CI、Wilson 区间、purged K-Fold、多重检验阈值）、walk-forward、参数扰动稳健性、预注册登记、放行门禁 |
| 模拟盘 | `paper/` | 复用同一引擎与费用/风控口径，只落盘状态；需显式 `paper.enabled=true` |
| 研究与通知 | `agent/`、`notify/` | 只读复盘草稿与审查卡（JSON）；通知去重、脱敏、网络失败降级，不参与交易决策 |
| 治理 | `ledger/`、`monitor/`、`cli.py` | 追加式 JSONL 账本（seq + payload 摘要校验）；体检（配置/日历/数据新鲜度/磁盘/快照/心跳）；CLI 入口 |

## 3. 放行门禁（fail-closed）

`evaluate_gates()` 逐项检查，任何一项失败或缺少证据均为 REJECT：

- `min_trades` ≥ 100 笔平仓
- `min_independent_days` ≥ 30 个独立信号日
- `min_sample_years` ≥ 1 年
- `pessimistic_expectancy>0`：期望收益 - 额外保守成本 > 0
- `profit_factor` ≥ 1.3
- `bootstrap_ci_lower>0`：交易收益均值的 95% bootstrap 置信下界 > 0
- `max_drawdown` 绝对值不超过 25%
- `top1/top3_concentration`：最大单笔/前三笔利润占毛利比例受控
- `benchmark_excess>0`：相对基准买入持有的超额为正
- `param_robustness`：±20% 参数扰动后悲观期望仍为正（未跑扰动即失败）

`assert_live_allowed(report)` 在门禁未通过或无报告时抛出 `GateRejected`。
**注意：系统不自动下单，不接券商接口；实盘是人工动作，门禁只是拒绝条件。**

## 4. 交易口径（与真实 A 股一致的关键点）

- 信号在 T 日收盘后生成，**T+1 开盘**以开盘价加/减滑点成交；
- T+1：当日买入的仓位 `available_qty=0`，次交易日开始才可卖；
- 买入按整手（100 股）向下取整；卖出可卖零股；
- 涨停开盘/一字板买不进；跌停封死卖不出；停牌无成交；
- 初始止损：`max(entry - 1.2*ATR14, 结构位)`，距离夹逼在 [1%, 4.5%]；
- 同一根 K 线同时触发止损与止盈时，**止损优先**（保守口径）；
- 分批止盈：+1R 卖 1/3，+2R 再卖 1/3，剩余底仓保本/移动止损（`high_water - 1.5*ATR`）；
- 时间止损：持有达到 `max_hold_days` 个交易日按收盘价退出；
- 费用：佣金万三最低 5 元、印花税卖出万五、过户费十万分之一，全部 Decimal `ROUND_HALF_UP`；
- 净值：TWR（外部出入金不计入收益）；分批卖出合并为一笔 `ClosedTrade`，避免样本放大。

## 5. 数据契约与防未来函数

- 统一单位：价格/金额元，成交量股，换手率百分数，市值元；
- 缺失值保留 NaN/None，绝不填 0 冒充；
- 日分区 Parquet（`data/bars/YYYY/YYYY-MM-DD.parquet`）只追加；同日不同数据报错不覆盖；manifest 记录行数/摘要；
- 指标层的滚动窗口默认**不含当日**（`rolling_max_prior`/`vol_sma` 均 `shift(1)`）；策略只接收 `trade_date <= as_of` 的历史帧；回测引擎按日期推进并维护每只股票的历史游标；
- 已知限制：Tushare/Akshare 适配器只做了基础字段映射与单位换算，未接入真实账户/复权因子/停牌表/指数成分历史；生产使用前需要自行补全 PIT 数据契约与离线缓存。

## 6. 设计取舍与不做的事

- 不做 69 条战法、不做多档插值打分、不做 P2/P3 盘中扫描；
- 不内置 LLM 代理做买卖判断；研究助手只产出 Markdown/JSON 草稿；
- 不做 DuckDB 单写者互斥；数据存 Parquet，状态/配置存文件，天然可迁移；
- 不做 24×7 守护与企微推送链路；`notify` 只提供可选的去重推送函数，默认 `sink=print`；
- 不做自动实盘下单。A 股实盘接入（QMT/PTrade/vnpy 等）应作为未来独立模块，且必须先通过门禁。

## 7. 运行方式

```powershell
cd D:\xiaozhu
$env:PYTHONPATH="D:\xiaozhu\src"
py -3.11 -m pytest
py -3.11 -m xq demo
py -3.11 -m xq validate --with-perturbation
py -3.11 -m xq doctor
py -3.11 -m xq config snapshot
py -3.11 -m xq prereg add --hypothesis "..." --criteria '{"min_trades":100}'
```

合成数据演示结果（2022-01-04 ~ 2025-12-31，37 标的，`trend_breakout tb_v1.0`）：
总收益 +19.05%，最大回撤 -4.94%，期望 +0.8369%/笔，PF 1.543，228 笔，独立信号日 185；
同期基准 +73.87%，超额 -54.82%。门禁结论 **REJECT**（基准超额为负、未做/未通过参数扰动）。
这正是系统诚实的表现：**合成数据上看似赚钱，但跑不赢基准，就不放行。**
