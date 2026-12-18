# Xiaozhu Quant Core (xq)

一套**诚实、可证伪、低维护**的 A 股日线量化研究与验证系统。

它不承诺盈利。它的设计目标只有一个：**用代码强制自己不在没有证据的策略上投真钱**。

## 设计原则

1. **回测优先**：先有可复现的回测与模拟盘，再谈推送和运维。
2. **策略封顶**：只用 1~2 条能用一句话讲清的日线策略，参数 ≤ 5 个。
3. **验证前置**：样本门槛、悲观期望、基准对比、置信区间、集中度、参数扰动全部代码化；未通过就抛异常。
4. **交易口径精确**：T+1、涨跌停、停牌、整手、佣金/印花/过户费、滑点、ATR 风险预算出场、TWR 净值。
5. **数据可替换**：Provider 适配器 + Parquet 原始层（只追加），内置换数据/离线可用。
6. **Agent 只读**：研究助手只读账本、生成复盘草稿，不写主库、不改参数、不进下单路径。
7. **轻治理**：Pydantic 风格严格配置校验（未知键报错）、配置快照与一行回滚、规则版本戳。

## 当前实验结论（2026-12-17）

`trend_breakout` / `tb_v1.0` 在 2021-01-04 ~ 2025-12-31、固定 80 只大市值股票和 Tushare 真实数据上的正式判决为 **REJECT**：

- 预注册实验：`exp_9894ce28fed1`
- 225 笔平仓、142 个独立信号日
- 总收益 -14.63%、CAGR -3.12%、最大回撤 -16.78%、PF 0.672、期望 -0.7677%/笔
- 跑输沪深300约 2.52pp；样本外 132 笔、期望 -0.3941%、正期望折 0/5
- `min_sample_years` 已 PASS（4.9884 年，允许 0.02 年取整误差）
- 门禁结论：**REJECT**

**这条策略已标记为判死：不再在同一数据和同一假设上调参“救活”。** 后续只能换更少参数、更慢、机制更清楚的新假设，重新预注册后判卷；任何 PASS 之前一分钱实盘都不投。

## 快速开始（Windows / Python 3.11）

```powershell
cd D:\xiaozhu
py -3.11 -m pytest                       # 运行测试
py -3.11 -m xq demo                     # 合成数据端到端演示（回测 + 门禁 + 报告）
py -3.11 -m xq validate --with-perturbation --with-walkforward
py -3.11 -m xq validate --provider tushare --pit-index 000300.SH --with-perturbation --with-walkforward --stem pit_validate
py -3.11 -m xq agent brief --stem demo  # 只读研究简报 + 审查卡
py -3.11 -m xq doctor                   # 体检
py -3.11 -m xq config snapshot          # 配置快照
py -3.11 -m xq config rollback --snapshot <hash>   # 一行回滚
```

如果不想安装，直接设置 `PYTHONPATH=src` 或使用：

```powershell
$env:PYTHONPATH="D:\xiaozhu\src"; py -3.11 -m xq demo
```

## 图形界面（推荐）

双击根目录的 `run_gui.bat`，或用 PowerShell 启动：

```powershell
.\run_gui.bat
```

浏览器会自动打开 `http://127.0.0.1:8765`。界面统一包含：

- 首页：当前设置编号、数据从哪来、上次审核结果、系统检查、最近生成的结果
- 自己操作：一键跑测试、用假数据走完整流程、检查系统、真实数据小试、正式审核、更新模拟账户，并在页面里实时看输出
- 看结果：查看并下载结果报告、说明文档、账本、模拟账户文件
- 先定规矩：先登记实验和通过标准，再允许跑正式审核
- 检查与设置：看系统检查结果、模拟账户状态、真实数据股票名单和当前设置内容

界面只在本机打开，不提供远程访问；所有操作仍由现有 `xq` 程序执行，不会绕过审核规则。第一次启动如果缺依赖，`run_gui.bat` 会自动安装 `requirements.txt`。

## 文档

- `docs/WHITEPAPER.md`：白皮书（设计目标、系统架构、数据与交易口径、门禁、模拟盘、Agent、实验基线、局限与路线图）
- `docs/DEVELOPMENT_GUIDE.md`：开发指南（环境、目录、核心接口、开发流程、扩展方法、测试策略、CLI、发布检查表、设计取舍记录）
- `docs/TUSHARE.md`：Tushare 数据接入说明（官方文档依据、复权/限流/字段口径、token 管理、限制与验证记录）
- `docs/DESIGN.md`：设计说明（分层职责与关键口径摘要）

## 目录

- `src/xq/config.py`：严格配置、快照与回滚
- `src/xq/calendar.py`：交易日历（唯一真相源）
- `src/xq/domain.py`：数据契约（Bar / Signal / Order / Fill / Position / ClosedTrade）
- `src/xq/data/`：Provider、Parquet 存储、数据校验、特征、股票池、合成数据
- `src/xq/strategies/`：策略注册表与 2 条低换手日线策略
- `src/xq/execution/`：费用模型与撮合引擎（T+1、涨跌停、整手、停牌）
- `src/xq/portfolio/`：组合、风控、ATR 出场阶梯、TWR
- `src/xq/backtest/`：事件驱动回测、指标、向量化校验
- `src/xq/validation/`：统计工具、walk-forward、放行门禁、预注册登记
- `src/xq/paper/`：模拟盘（复用同一撮合与风控）
- `src/xq/agent/`：只读研究助手（复盘草稿、证据审查卡）
- `src/xq/ledger/`：JSONL 账本
- `src/xq/monitor/`：体检
- `src/xq/cli.py`：命令行入口

## 关于盈利

本系统不会创造 alpha。它只负责更快、更便宜、更诚实地告诉你：**你的策略到底行不行**。
门禁不通过时，正确动作是不投真钱，而不是改判据。

## 免责声明

本系统输出的任何信号、评分、回测与报告均为程序化统计结果，不构成投资建议。股市有风险，入市需谨慎。
