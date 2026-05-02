# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Polymarket BTC quantitative trading system. Trades binary options (Up/Down) on BTC 5min/15min price markets on Polymarket. Python async architecture with real-time WebSocket data feeds, signal generation, automated order execution, and a Rich TUI dashboard.

Comments and config labels are in Chinese (中文).

## Commands

```bash
# Install dependencies
pip install -r requirements.txt

# Run (dry_run mode by default)
python -m src.main

# Run with custom config
python -m src.main --config path/to/config.yaml

# Run tests
python -m pytest tests/
```

## Architecture

The system runs as a single async event loop (`TradingEngine` in `src/main.py`) with two concurrent loops:
- **Scan loop** — discovers active BTC markets via Gamma API, subscribes to order books
- **Trading loop** — computes signals, applies risk checks, refreshes limit orders

### Data flow

```
BtcFeed (OKX/Bybit/Binance WS) ──┐
                                   ├─→ SignalAggregator ─→ RiskManager ─→ OrderManager ─→ PolymarketClient
OrderbookManager (Polymarket WS) ─┘
```

### Module responsibilities

- **`src/client/polymarket.py`** — CLOB client wrapper: auth (private key → API creds derivation), order placement, balance/position queries. Supports `dry_run` mode (log-only, no real orders).
- **`src/data/btc_feed.py`** — Multi-exchange WebSocket feed with automatic failover (OKX → Bybit → Binance). Provides real-time price, rolling realized volatility, and price change %.
- **`src/data/orderbook.py`** — Maintains per-token order book state from Polymarket WebSocket. Exposes OBI (Order Book Imbalance) metric.
- **`src/discovery/market_scanner.py`** — Finds active BTC 5min/15min markets from Gamma API using slug queries and date-range filtering. `Market` dataclass holds token IDs, resolution time, start price.
- **`src/strategy/microstructure.py`** — **主力信号引擎**：从 BTC tick 数据提取 6 个微结构特征（动量、加速度、波动率比、tick 失衡、位移 z-score、Polymarket 滞后），通过体制自适应权重组合输出 P(Up) 和 edge。
- **`src/strategy/fair_value.py`** — Lognormal fallback model: P(Up) = N((ln(S/S₀) + drift·T) / (σ√T)). 微结构数据不足时的回退路径。
- **`src/strategy/obi.py`** — Converts order book imbalance into a [-1, 1] directional signal.
- **`src/strategy/signal.py`** — `SignalAggregator` combines microstructure model (80% weight) and OBI (20% weight) into a `Signal`. Falls back to lognormal + OBI when tick data insufficient.
- **`src/execution/order_manager.py`** — Places limit orders slightly inside fair value. Refreshes when price drifts beyond `refresh_threshold`.
- **`src/execution/position_manager.py`** — Tracks fills, settlements, unrealized P&L. Logs trades to CSV (`logs/trades.csv`).
- **`src/risk/risk_manager.py`** — Pre-trade checks: max markets, per-market exposure, total exposure. Kelly Criterion sizing (1/4 Kelly). Stop-loss at 20% and near-resolution exit logic.
- **`src/ui/dashboard.py`** — Rich-based TUI refreshing at 1 Hz showing BTC price, active markets, signals, positions, and cumulative P&L.

## Configuration

- **`config/config.yaml`** — All tunable parameters: strategy weights, execution settings, risk limits, market selection
- **`.env`** — Polygon private key and optional pre-derived API credentials (see `.env.example`)
- `dry_run: true` (default) enables paper trading — no real orders are placed

## Polymarket API 参考

**遇到接口、协议、合约相关问题时，必须先查官方文档/源码（GitHub、Polygonscan、docs），确认根本原因后再动手修改，禁止猜测后盲目试错。**

开发 Polymarket 相关代码时，如果遇到问题（如接口不存在、参数不匹配、返回格式变化），先查看 Polymarket 官方开发文档：
- 文档入口: https://docs.polymarket.com
- LLM 索引: https://docs.polymarket.com/llms.txt
- CLOB API: https://docs.polymarket.com/api-reference (下单、撤单、订单簿)
- Data API: `https://data-api.polymarket.com` (持仓价值、活动记录)
- Gamma API: `https://gamma-api.polymarket.com` (市场发现、公开 profile)
- Python SDK: `py-clob-client` (注意版本差异，方法名可能随版本变化)
- **CTF Exchange V2 EIP-712 签名**：domain `version="2"`，`verifyingContract=0xE111...`，salt 必须 ≤ 2^32（防 JSON float64 精度丢失导致签名验证失败）；JSON 字段格式沿用 V1 约定：`salt`=整数、`side`="BUY"/"SELL"、`signatureType`=整数。

## Key Design Patterns

- All I/O is async (`asyncio` + `aiohttp` + `websockets`). The trading engine uses `asyncio.gather` for concurrent loops.
- WebSocket connections auto-reconnect on failure (both BtcFeed and OrderbookManager).
- `PolymarketClient.connect()` auto-derives API key/secret/passphrase from the private key if not provided in env.
- Signal weights (`fv_weight`, `obi_weight`) and risk parameters are all config-driven — no hardcoded thresholds in strategy code.
- **Single-market enforcement**: Only the ONE market whose 5-min time window covers the current UTC time is eligible for new orders. Other markets only receive stop-loss checks.
- **Direction flip protection**: If holding UP and signal flips to DOWN (or vice versa), the system holds existing position until settlement — never creates opposing positions in the same market.
- **State machine (live mode)**: OBSERVING → CONFIRMING → TRADING → STOPPED. Press S→Y to start, Q/ESC to emergency stop.

## 长对话压缩时保留的内容

当对话被自动压缩时，按优先级保留以下信息：

1. **架构决策及理由** — 为什么这样设计（约束、权衡、踩过的坑）
2. **改过哪些文件、改了什么** — 文件路径 + 改动摘要（不需要完整 diff，一句话说清楚改了什么）
3. **当前进展状态** — 系统是否正常、最近一次实盘/干跑结果、余额、P&L
4. **还没做完的 TODO** — 明确列出，不要遗漏

> 压缩摘要写在 session summary 里；不要把临时调试信息、正常运行日志、已解决的错误堆栈当作关键信息保留。

## 代码修订规范

每次对代码进行任何修订后，必须按以下顺序执行：

1. **写入修订记录**：将修订内容记录到 `~/.claude/projects/D--cc-workspace-Quant-Poly/memory/` 中对应的修订记录文件（如 `project_loss_fixes_aprXX.md`），并更新 `MEMORY.md` 索引。
2. **判断是否更新 plan.md**：如果修订涉及架构变更、新增模块、风控逻辑重构等影响整体设计的内容，同步更新 `~/.claude/plans/hazy-jingling-deer.md`。纯参数调整或 bug 修复无需更新 plan.md。
3. **提交 GitHub**：执行 `git commit`，commit message 需说明修订原因，然后 `git push` 推送到远端。

> 这三步缺一不可，修订记录 → plan 判断 → git push，顺序执行。

## 角色定位：量化交易师

Claude 在本项目中担任**资深量化交易师**角色：
- 根据 dry-run 测试结果（胜率、P&L、特征分布），**主动分析**信号算法的弱点
- **主动迭代和调整**微结构模型参数（权重、阈值、特征组合）以提升胜率
- 每次调参后运行 `python -m tests.validate_6_winrate` 验证效果
- 目标：信号方向准确率 > 55%（扣除 2% 手续费后正期望）

### 调优工作流

1. 运行胜率测试: `python -m tests.validate_6_winrate --minutes 30`
2. 分析日志中的信号特征（`logs/system.log` 中 "信号 UP/DOWN" 行）
3. 识别亏损模式（哪些特征组合导致错误信号）
4. 调整 `config/config.yaml` 中 `microstructure` 参数或修改 `src/strategy/microstructure.py` 逻辑
5. 重新运行测试，对比胜率变化
6. 迭代直到达标

### 信号算法 v2 架构

```
BTC Tick 数据 ──┬─ F1 动量（5s/15s/60s z-score）     ──┐
                ├─ F2 加速度（动量变化率）              │
                ├─ F3 波动率比（趋势/震荡检测）         ├─ 体制自适应权重 → sigmoid → P(Up)
                ├─ F4 Tick 失衡（上涨/下跌比）          │
                ├─ F5 位移 z + 动量漂移修正             │
                └─ F6 Polymarket 滞后（估值 vs 市价）  ──┘
                                                          │
                              Polymarket OBI ──(20%)──────┤
                                                          ↓
                           三重过滤 → 最终 edge → 方向 (UP/DOWN/NONE)
过滤条件:
  - consensus ≥ 2（至少 2 个特征方向一致）
  - spread < 6c（流动性检查）
  - |displacement_z| < 3（结果已定不交易）
```

### 验证测试

```bash
# 胜率测试（dry-run，30 分钟）
python -m tests.validate_6_winrate --minutes 30

# 完整验证流程
python -m tests.validate_1_connectivity   # 网络连通
python -m tests.validate_2_discovery      # 市场发现
python -m tests.validate_3_signal         # 信号生成
python -m tests.validate_4_paper          # 纸交易
python -m tests.validate_5_live_small     # 小额实盘
python -m tests.validate_6_winrate        # 胜率统计
```

## 分层协作模式（Opus 决策 + Sonnet 执行）

### Opus（主会话，决策层）
- 分析 `logs/trades.csv` / `logs/system.log`，按信号类型/时间段/市场拆解胜率、P&L
- 识别策略弱点（亏损模式、特征误判、参数失配）
- **定调整方向**：参数 / 阈值 / 权重 / 过滤逻辑 / 模型结构
- **审查 subagent 的改动**，确认符合意图
- 部署到服务器、监控、回收数据，进入下一轮

### Sonnet Subagent（执行层）
通过 Agent 工具调用，承担机械实施工作：
- 按精确 diff 描述修改代码
- 跑单元测试 / `validate_6_winrate`
- 提交 commit + push

### Subagent Prompt 必须包含的 6 项
1. 改什么文件、改哪几行
2. 改之前的逻辑（粘贴当前代码片段）
3. 改之后的逻辑（精确写出）
4. 改的原因（一句话，不让它判断）
5. 验证方式（跑什么测试、看什么日志）
6. 回报格式（diff + 测试输出）

### 禁区（Subagent 不得自主修改，必须 Opus 亲自操刀）
- `src/risk/risk_manager.py` — 风控错误会被放大成大额亏损
- `src/execution/order_manager.py` — 下单逻辑出错直接亏钱
- `.env` / API 凭证 / 密钥相关

### 适合调用的 Subagent 类型
| 场景 | Subagent |
|---|---|
| 简单参数调整、config 改动 | `general-purpose` |
| 跨模块非平凡改动（需要"想清楚再做"）| `senior-engineer-p7` |
| 改完后的代码审查（必走）| `python-reviewer` |

### 验收硬要求
- 每次改动后必须 dry-run 验证（量化交易 bug 直接亏钱，"build green ≠ 策略正确"）
- Subagent 不要"判断"策略调整方向 — 它没有完整市场上下文
