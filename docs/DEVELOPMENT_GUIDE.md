# Xiaozhu Quant Core (xq) 开发指南

> 面向维护者与二次开发者。目标：在不破坏“诚实、可证伪、fail-closed”的前提下扩展系统。  
> 配套文档：`docs/WHITEPAPER.md`（白皮书）、`docs/DESIGN.md`（设计说明）。

---

## 1. 环境与安装

```powershell
cd D:\xiaozhu
$env:PYTHONPATH="D:\xiaozhu\src"
py -3.11 -m pytest
py -3.11 -m xq demo
```

依赖：

- Python 3.11+
- `pandas`、`numpy`、`PyYAML`、`pyarrow`（Parquet）
- 测试：`pytest`

项目未强制打包安装；通过 `PYTHONPATH=src` 或 `pip install -e .` 使用。`pyproject.toml` 已配置 `pythonpath = ["src"]`，因此直接 `py -3.11 -m pytest` 即可。

---

## 2. 目录结构

```
D:\xiaozhu
├─ config/settings.yaml          # 严格配置（未知键报错）
├─ src/xq/
│  ├─ config.py                  # 配置校验、config_hash、快照/回滚
│  ├─ calendar.py                # 交易日历（2021–2026 内置节假日）
│  ├─ domain.py                  # Bar/Signal/Order/Fill/Position/ClosedTrade
│  ├─ logging_setup.py           # 日志与密钥脱敏
│  ├─ data/
│  │  ├─ provider.py             # synthetic / csv / tushare / akshare
│  │  ├─ store.py                # Parquet 按日分区、manifest、checksum
│  │  ├─ validate.py             # 数据质量校验
│  │  ├─ universe.py             # 市值/ST/上市天数/价格/停牌过滤
│  │  ├─ features.py             # 纯函数指标（防未来函数）
│  │  └─ synthetic.py            # 确定性合成市场（仅演示/测试）
│  ├─ strategies/
│  │  ├─ base.py                 # Strategy、StrategyContext、注册表
│  │  ├─ trend_breakout.py       # 主策略
│  │  └─ etf_dual_momentum.py    # ETF 对照策略
│  ├─ execution/
│  │  ├─ costs.py                # Decimal 费用模型（印花税按日期）
│  │  └─ broker.py               # T+1、涨跌停、停牌、整手、滑点
│  ├─ portfolio/
│  │  ├─ risk.py                 # 风险预算、仓位上限、熔断恢复、冷却
│  │  ├─ exit_rules.py           # ATR 止损、分批止盈、移动止损、时间止损
│  │  └─ accounting.py           # TWR、trade 聚合
│  ├─ backtest/
│  │  ├─ engine.py               # 事件驱动日线回测
│  │  ├─ metrics.py              # CAGR/Sharpe/回撤/PF/期望/集中度
│  │  └─ runner.py               # run_backtest 便捷入口
│  ├─ validation/
│  │  ├─ stats.py                # bootstrap、Wilson、purged K-Fold、deflated
│  │  ├─ walkforward.py          # walk-forward 折、参数扰动、OOS 验证
│  │  ├─ preregistration.py      # 预注册实验登记
│  │  └─ gates.py                # 放行门禁 + assert_live_allowed
│  ├─ paper/engine.py            # 模拟盘增量状态机
│  ├─ agent/research_assistant.py# 只读复盘/审查卡/门禁解释/预注册审计
│  ├─ ledger/ledger.py           # JSONL 追加账本 + digest 校验
│  ├─ monitor/health.py          # 体检
│  ├─ notify/notifier.py         # 去重/脱敏通知（默认打印）
│  ├─ cli.py / __main__.py       # 命令行入口
├─ tests/                        # 31 项测试
├─ reports/ data/ ledger/        # 运行产物（已 gitignore）
└─ docs/
```

---

## 3. 核心接口

### 3.1 配置

```python
from xq.config import load_settings

s = load_settings()                 # 读取 config/settings.yaml
s.config_hash()                     # 不含 paths；移动数据目录不改变规则口径
```

新增配置字段的规则：

1. 在 `src/xq/config.py` 对应 dataclass 中加字段并给默认值；
2. 需要业务边界就在 `_validate_business_rules` 增加校验；
3. 同步更新 `config/settings.yaml`（可选，默认值会生效）；
4. 增加配置测试（未知键报错、越界值报错、默认值）。

### 3.2 行情与信号

```python
from xq.domain import Bar, Signal
```

- `Bar`：单标的单日 OHLCV、`pre_close`、市值、ST/停牌标记等；价格单位元。
- `Signal`：策略只输出开仓意图，必须带 `symbol/date/rule_version/reason/close/atr/stop_price`。
- 出场不由策略负责，统一交给 `ExitManager`。

### 3.3 策略接口

```python
class Strategy(ABC):
    meta: StrategyMeta
    @classmethod
    def default_params(cls) -> dict: ...
    def generate_signals(self, as_of, history, context) -> list[Signal]: ...
```

硬约束：

- `default_params()` 的键总数 ≤ `meta.max_params`（默认 5）。
- `history` 中每只标的只包含 `trade_date <= as_of` 的数据。
- 策略不读写数据库、不下单、不修改入参。
- 规则改动必须提升 `rule_version`。

### 3.4 回测入口

```python
from xq.backtest.runner import run_backtest
result = run_backtest(settings, bars, strategy, benchmark_symbol="000300.SH")
```

`BacktestResult` 字段：`equity`、`trades`、`signals`、`orders_log`、`fills`、`strategy_params`、`config_hash`、`rule_version`、`metrics`。

### 3.5 门禁

```python
from xq.validation.gates import evaluate_gates, assert_live_allowed

report = evaluate_gates(metrics, trades, settings.validation,
                        perturbation=..., preregistered=..., n_trials=...,
                        oos_report=..., expected=..., actual=...,
                        live_approved=False)
assert_live_allowed(report)   # 任一未通过/未人工批准 -> GateRejected
```

---

## 4. 开发流程（必须按顺序）

1. **预注册**：在跑任何新想法前，把假设、样本区间、判据写入 `ledger/experiments.jsonl`。
   ```powershell
   py -3.11 -m xq prereg add --hypothesis "..." --criteria '{"min_trades":100,"min_expectancy":0.003}'
   ```
   `--criteria` 必填，禁止默认判据。

2. **写策略**：参数 ≤ 5；能一句话讲清逻辑；能写出精确公式；历史可回放。

3. **回测**：先用最长可用样本 + 分年/分市场状态观察，不追求“最漂亮的总收益”。

4. **验证层**：
   - 参数扰动（±20%）；
   - walk-forward 样本外；
   - 尝试次数登记（用于多重检验折扣）；
   - 基准对比（沪深 300 / 中证 1000 等）。

5. **模拟盘**：`xq paper --enable` 按交易日增量推进；跑满样本门槛只修 bug，不调参。

6. **人工批准**：门禁全过且连续样本外稳定后，才考虑小资金；系统本身不自动下单。

---

## 5. 扩展指南

### 5.1 新增策略

1. 在 `src/xq/strategies/` 新建模块；
2. 继承 `Strategy`，定义 `meta` 与 `default_params`；
3. 用 `@register_strategy("name")` 注册；
4. 在 `config/settings.yaml` 的 `strategy.name` 填入名称（或 `xq backtest --strategy name`）；
5. 写测试：参数超限报错、历史数据截断不使用未来、信号字段完整、规则版本唯一。

禁止：把出场逻辑写进策略；一个策略包含多个互不相关的入场逻辑；用未来数据调参。

### 5.2 新增数据源

实现 `DataProvider.fetch(start, end, symbols) -> DataFrame`，返回契约列：

`symbol, trade_date, open, high, low, close, pre_close, volume, amount, turnover_rate, market_cap, is_st, suspended, listing_days, industry`

要求：

- 缺失值保留 `NaN/None`，不填 0；
- 单位按契约（元/股/百分数）；
- 真实数据需处理复权、退市样本、PIT 财务、指数成分历史、ST/停牌；
- 适配器不得静默给 `listing_days=9999`、`is_st=False` 冒充已知字段；
- 新数据源先通过 `validate_bars`，再进回测。

#### 5.2.1 Tushare（当前已接入）

详见 `docs/TUSHARE.md`。要点：

- token 来自 `TUSHARE_TOKEN` 或本地 `config/secrets.local.json`（已 gitignore）；
- `--symbols` 必填，避免默认全市场逐票拉取；在线数据写入 `data/tushare/bars`，与 synthetic 隔离；
- 少量标的按 `ts_code` 拉 `daily` / `adj_factor` / `daily_basic`；大量标的按 `trade_date` 批量拉；
- 股票基础信息覆盖 L/P/D/G/UN 状态；`vol` 手→股、`amount` 千元→元、`total_mv` 万元→元；
- `data.adj_policy=qfq` 时用区间最新因子归一，`hfq` 用最早因子；`pre_close` 同步重建；
- 默认限流 400 次/分钟（`data.tushare_calls_per_min`），失败重试 3 次；
- 关键字段缺失保持 NaN，交给数据契约门禁拒绝；合成数据永远不能作为放行依据。

仍未完成：历史逐日 ST 状态、停牌日完整行、单票超过 6000 行的 offset 分页、财务 PIT 与指数成分历史。这些是接真实判卷前的 P2 项。

### 5.3 新增门禁

1. 在 `evaluate_gates` 加 `GateCheck`；
2. 缺证据必须判失败（fail-closed）；
3. 能从 `trades` / `equity` 重算的指标必须重算，不信任自报 `metrics`；
4. 新增门禁测试：通过、失败、缺证据三种情况；
5. 更新白皮书与开发指南的门禁表。

### 5.4 新增 Agent 能力

- 只读输入：`reports/`、`ledger/`、`data/`；
- 只写 `data/agent_reports/`；
- 不 import `execution/strategies/risk`，不参与下单；
- 输出必须结构化、可校验；默认确定性模板、不联网；
- 任何“建议”都必须标注“草稿·非结论·不构成投资建议”。

---

## 6. 测试策略

当前 28 项测试，核心覆盖：

- 费用：佣金最低 5 元、卖出印花税、2023-08-28 分界；
- 撮合：T+1、整手、一字涨停买不进、跌停封死卖不出、价格夹逼；
- 出场：止损优先于止盈、ATR 止损夹逼、分批止盈；
- 净值：TWR 排除外部出入金；
- 指标：小样本对账、基准/超额；
- 门禁：fail-closed、完整证据 PASS、缺预注册/OOS/参数扰动/人工批准 REJECT、metrics 与 trades 不一致 REJECT；
- 配置：未知键/越界值报错、快照/回滚；
- 日历：2021–2026 节假日、2022 春节/国庆、2024-02-09、非交易日数据 ERROR；
- 数据：Parquet 全列 checksum、manifest 冲突；
- 引擎：股票池过滤（ST/小市值/停牌不进信号）；
- 模拟盘：增量推进、重复运行幂等、状态结构完整；
- Tushare：qfq 复权、daily_basic 市值/换手、L/P/D/G/UN 状态、基准补齐、数据契约通过；
- Agent：审查卡校验、归因、门禁解释、只读边界。

新增测试要求：

1. 先写失败用例，再修代码；
2. 所有金额使用 `Decimal` 断言；
3. 所有日期使用明确交易日；
4. 至少覆盖一个边界条件；
5. 涉及未来函数时，构造“截断前后结果一致”的测试。

---

## 7. CLI 参考

```powershell
# 演示：合成数据 → 回测 → 门禁 → 报告 → Agent 复盘
py -3.11 -m xq demo
py -3.11 -m xq demo --with-perturbation --with-walkforward --live-approved

# 回测 / 验证
py -3.11 -m xq backtest --strategy trend_breakout --report
py -3.11 -m xq validate --with-perturbation --with-walkforward --live-approved

# 模拟盘（必须显式开启）
py -3.11 -m xq paper --enable

# 体检
py -3.11 -m xq doctor

# 配置
py -3.11 -m xq config snapshot
py -3.11 -m xq config list
py -3.11 -m xq config rollback --snapshot <hash>
py -3.11 -m xq config table

# 预注册
py -3.11 -m xq prereg add --hypothesis "..." --criteria '{"min_trades":100}'
py -3.11 -m xq prereg list

# 只读研究助手
py -3.11 -m xq agent brief --stem demo
py -3.11 -m xq agent prereg-audit
```

通用选项：`--config <path>`、`--provider synthetic|csv|tushare|akshare`、`--csv-dir`、`--start`、`--end`、`--strategy`、`--verbose-errors`。

---

## 8. 运维与审计

- **账本**：`ledger/demo_ledger.jsonl`、`ledger/backtest_ledger.jsonl`、`ledger/experiments.jsonl`；每条记录带 `seq/ts/digest`。
- **报告**：`reports/<stem>_report.md`、`_metrics.json`、`_gate_report.md/json`、`_equity.csv`、`_trades.csv`。
- **Agent 产物**：`data/agent_reports/`，只读复盘草稿与审查卡。
- **快照**：`data/config_snapshots/`，每次 `xq demo` 启动会自动快照。
- **体检**：`xq doctor` 检查配置、日历、数据新鲜度、磁盘、快照、心跳。

排障顺序：

1. `xq doctor`；
2. 检查 `config_hash` 是否与报告一致；
3. 检查报告门禁 `failing` 列表；
4. 检查 `orders_log`（策略异常/风控拒绝/停牌）；
5. 检查账本 `verify_chain`；
6. 检查数据 manifest 与分区 checksum。

---

## 9. 发布/审计检查表

- [ ] `py -3.11 -m pytest` 全绿；
- [ ] `xq demo` 可复现，交易日历无节假日分区；
- [ ] 股票池过滤已接入引擎（ST/小市值/停牌不进信号）；
- [ ] 费用、T+1、涨跌停、整手、停牌单测通过；
- [ ] 门禁缺证据时 REJECT（预注册/OOS/参数扰动/人工批准）；
- [ ] `metrics` 与 `trades` 交叉校验通过；
- [ ] `config_hash/rule_version/strategy_params` 一致性检查通过；
- [ ] 模拟盘重复运行幂等；
- [ ] 报告与账本时间戳一致；
- [ ] `.gitignore` 排除 `data/ reports/ ledger/`；
- [ ] 已知局限（真实数据适配器、特征预计算）已如实写入白皮书。

---

## 10. 已知限制与不做的事

- 不做自动实盘下单；不接券商接口；门禁只是拒绝条件。
- 不做 LLM 选股；Agent 只做只读研究与复盘。
- 不做 69 条战法、多档打分、盘中秒级扫描。
- 真实数据适配器尚未完成 PIT/复权/退市/指数成分，接入真实数据前必须补齐。
- 特征预计算/缓存未做；全市场长周期回测会慢，但当前不牺牲可读性做优化。
- 门禁不是密码学级防伪；个人系统的正确防线是人工批准 + 不自动下单。

---

## 11. 设计取舍记录（审计后）

采纳并修复：

- 交易日历补齐 2021–2022、2024-02-09；
- 股票池过滤接入引擎；
- 熔断恢复与交易日冷却；
- 同日多单虚拟占用；
- 策略异常抛出而非吞掉；
- 印花税按日期；
- 成交价夹逼、hold_days 统一、`_apply_exit` 走 `close_trade_record`；
- store 全列 checksum / manifest 严格；
- 门禁接入预注册、OOS、多重检验、人工批准、trades 交叉校验；
- paper 改为增量状态机；
- CLI `--config` 覆盖问题、`--verbose-errors`、`prereg` 判据必填；
- Agent 每日复盘只取当日平仓；`.gitignore`。

保留意见（未过度设计）：

- 门禁报告的“防伪造”不做密码学签名，依靠人工批准与账本审计；
- 不在此轮做全市场特征预计算；
- 真实数据适配器的生产级 PIT/复权/幸存者偏差修正留到 P2；
- 不引入 LLM 交易决策，Agent 仅作为研究助理。

---

## 12. 免责声明

本系统与文档中的任何信号、指标、回测、模拟盘与报告均为程序化统计结果，不构成投资建议。门禁通过不代表未来盈利；门禁未通过时，正确动作是不投真钱。股市有风险，入市需谨慎。
