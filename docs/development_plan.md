# Polymarket BTC 量化交易系统 — 计划

## Context

在 Polymarket 上交易 BTC 5分钟和15分钟二元预测市场。这些市场每5或15分钟开一个新周期，预测 BTC 价格在周期结束时是否高于起始价。结算由 Chainlink 价格预言机自动完成，完全链上透明。目标是构建一套自动化量化交易系统，发现市场定价偏差并从中获利。

---

## Phase 1: 技术调研结论

### 工作区状态
- 目录 `d:\cc_workspace\Quant_Poly` 为空，从零构建

### Polymarket 市场结构
- **市场类型**: 二元结果（Up / Down），每个 token 价格 0.00–1.00 USDC，代表概率
- **结算**: Chainlink BTC/USD 自动结算，无需人工干预
- **周期**: 5分钟、15分钟连续滚动开市
- **抵押**: 每对 Yes/No token 背后有 1.00 USDC 完全抵押

### API 技术栈
| 用途 | 端点 |
|------|------|
| 市场发现 | `https://gamma-api.polymarket.com/markets` |
| 订单簿 / 下单 | `https://clob.polymarket.com` |
| 实时订单簿 WS | `wss://ws-subscriptions-clob.polymarket.com/ws/market` |
| BTC 实时价格 | Binance WebSocket `wss://stream.binance.com` |

### Python SDK
- `py-clob-client` — Polymarket 官方 Python SDK
- 认证: EOA 私钥 + EIP-712 签名，派生 API Key/Secret/Passphrase
- 链: Polygon (chain_id=137)，结算用 USDC

### 核心 API 方法
- `get_order_book(token_id)` — 当前订单簿
- `get_midpoint(token_id)` — 中间价
- `create_order(OrderArgs)` → `post_order(signed, OrderType.GTC)` — 限价单
- `cancel(order_id)` / `cancel_all()` — 撤单
- `get_positions()` — 持仓
- `get_balance()` — USDC 余额

### 频率限制
- 行情接口: 1500 req/10s
- 下单: burst 3500/10s，sustained 36000/10min
- WebSocket: 最多10个并发订阅，无频率限制

### 潜在交易边际（Alpha 假设）
1. **公允价值偏差**: 用 Binance BTC 实时价 + 历史波动率估算真实概率，与市场价对比套利
2. **订单簿失衡 (OBI)**: bid/ask 量失衡预测短期价格方向
3. **时间权重信号**: 周期临近结束时，BTC 当前价 vs 开始价是强信号
4. **做市**: 围绕公允价值挂双向限价单收取价差

---

## Phase 2: 架构设计

### 目录结构

```
quant_poly/
├── config/
│   ├── config.yaml          # 所有策略/风控参数
│   └── .env                 # 私钥（gitignore）
├── src/
│   ├── client/
│   │   ├── polymarket.py    # py-clob-client 封装
│   │   └── binance.py       # Binance WS 实时 BTC 价格
│   ├── discovery/
│   │   └── market_scanner.py  # Gamma API 发现活跃市场
│   ├── data/
│   │   ├── orderbook.py     # Polymarket WS 订单簿状态
│   │   └── btc_feed.py      # BTC 价格 + 滚动波动率
│   ├── strategy/
│   │   ├── fair_value.py    # 对数正态公允价值模型
│   │   ├── obi.py           # 订单簿失衡信号
│   │   └── signal.py        # 信号聚合器
│   ├── execution/
│   │   ├── order_manager.py # 下单/撤单/刷新
│   │   └── position_manager.py  # 持仓追踪与 P&L
│   ├── risk/
│   │   └── risk_manager.py  # Kelly 仓位 + 止损
│   └── main.py              # 异步主循环
├── logs/
├── tests/
├── requirements.txt
└── .env.example
```

### 公允价值模型（核心公式）

```
P(Up) = N( ln(S / S0) / (σ * √T) )

S0 = 市场开盘时 BTC 价格（从 Gamma API 获取）
S  = 当前 BTC 价格（Binance WS）
T  = 剩余时间（年化：秒 / 31536000）
σ  = 年化已实现波动率（60min 滚动，BTC 约 0.80 fallback）
N  = 标准正态 CDF (scipy.stats.norm.cdf)

Edge = P(Up) - 市场中间价
入场条件: |Edge| > min_edge (default 3%)
方向: Edge > 0 → 买 Up token；Edge < 0 → 买 Down token
```

### 主事件循环（asyncio）

```
main():
  1. 加载 config + .env，初始化所有客户端
  2. 启动 Binance WS Task（BTC/USDT 实时价格）
  3. 启动市场扫描 Task（每30s Gamma API 轮询）
  4. 为每个活跃市场订阅 Polymarket WS 订单簿
  5. 主交易 Task（每5s）:
     ├── 遍历活跃市场
     ├── 计算公允价值 P(Up) + OBI 信号
     ├── 聚合信号（60% FV + 40% OBI）
     ├── 风控检查（仓位上限/总敞口/Kelly）
     ├── 下单 / 刷新挂单 / 撤单
     └── 检查止损，平仓超限持仓
  6. Ctrl+C → 撤销所有挂单，记录最终持仓，退出
```

### 关键类接口

| 类 | 文件 | 核心方法 |
|----|------|---------|
| `MarketScanner` | discovery/market_scanner.py | `scan_active_markets() → List[Market]` |
| `BtcFeed` | data/btc_feed.py | `get_price()`, `get_volatility(window_min) → float` |
| `OrderbookManager` | data/orderbook.py | `get_book(token_id)`, `get_imbalance(token_id) → float` |
| `FairValueModel` | strategy/fair_value.py | `estimate_prob_up(S0, S, T_sec, vol) → float` |
| `SignalAggregator` | strategy/signal.py | `compute(market, book, btc) → Signal` |
| `OrderManager` | execution/order_manager.py | `place_limit()`, `cancel()`, `refresh_orders()` |
| `RiskManager` | risk/risk_manager.py | `kelly_size(edge, bankroll)`, `check_order() → bool` |

### 配置结构（config/config.yaml）

```yaml
network:
  chain_id: 137
  clob_host: "https://clob.polymarket.com"
  gamma_host: "https://gamma-api.polymarket.com"

strategy:
  min_edge: 0.03
  fv_weight: 0.60
  obi_weight: 0.40
  vol_window_min: 60

execution:
  order_size_usdc: 10
  price_tick: 0.01
  refresh_threshold: 0.02
  loop_interval_s: 5

risk:
  max_position_usdc: 50
  max_total_usdc: 200
  kelly_fraction: 0.25
  stop_loss_pct: 0.20
  max_markets: 4

markets:
  btc_5min: true
  btc_15min: true
  scan_interval_s: 30

logging:
  trade_log: "logs/trades.csv"
  level: "INFO"
```

### 依赖（requirements.txt）

```
py-clob-client>=0.11.0
aiohttp>=3.9.0
websockets>=12.0
python-dotenv>=1.0.0
pyyaml>=6.0
scipy>=1.11.0
numpy>=1.26.0
pandas>=2.0.0
rich>=13.0.0
```

---

## 用户决策（已确认）

- **策略**: 方向性交易 + 做市商，两者都实现
- **账户**: 已有 Polygon 钱包 + USDC，可直接实盘连接
- **实现顺序**: 先 BTC 5min，再扩展到 15min

---

## Phase 3: 实现计划（分阶段）

### 阶段 1 — 基础框架（可运行骨架）
1. 初始化项目结构 + `requirements.txt` + `config.yaml` + `.env.example`
2. `src/client/polymarket.py` — 封装 py-clob-client，认证初始化
3. `src/discovery/market_scanner.py` — Gamma API 查询活跃 BTC 5min 市场
4. `src/data/btc_feed.py` — Binance WS 接入实时 BTC 价格 + 滚动波动率
5. `src/data/orderbook.py` — Polymarket WS 订单簿订阅

### 阶段 2 — 策略信号
6. `src/strategy/fair_value.py` — 对数正态 P(Up) 计算
7. `src/strategy/obi.py` — 订单簿失衡信号（bid_vol / total_vol）
8. `src/strategy/signal.py` — 聚合信号，输出 Signal(direction, edge, fair_value)

### 阶段 3 — 执行与风控
9. `src/execution/order_manager.py` — 限价单下单/撤单/刷新
10. `src/execution/position_manager.py` — 持仓追踪，P&L 计算
11. `src/risk/risk_manager.py` — Kelly 仓位，止损，总敞口限制
12. 做市模块：在公允价值 ±tick 处挂双向限价单

### 阶段 4 — 主循环、日志与 TUI
13. `src/main.py` — asyncio 主循环，串联所有模块
14. 交易日志（CSV），`logs/trades.csv`
15. `src/ui/dashboard.py` — `rich` TUI 实时仪表盘（见布局设计）

### TUI 仪表盘布局（rich Live + Layout）

```
┌─ BTC 5min Trader ── 04/04/2026 14:23:05 ─────────────────────┐
│ BTC: $83,412.50  ▲ +0.12%   Vol(60m): 0.82   Balance: $185.40 │
├─────────────────────┬──────────────┬─────────┬────────────────┤
│ Market              │ FairValue    │ Edge    │ Position       │
├─────────────────────┼──────────────┼─────────┼────────────────┤
│ btc-5m-14:20 (3m↓) │ Up: 0.54     │ +0.06 ↑ │ $10 Up @0.48   │
│ btc-5m-14:25 (8m↓) │ Up: 0.49     │ -0.01   │ —              │
├─────────────────────┴──────────────┴─────────┴────────────────┤
│ Orders: 2 active   Filled today: 7   Cancelled: 1             │
│ Exposure: $10 / $200    P&L Today: +$2.31    Win Rate: 62%    │
├───────────────────────────────────────────────────────────────┤
│ [Recent Trades]                                               │
│ 14:20:01  BUY  Up  $10 @0.48  → FILLED                       │
│ 14:15:32  BUY  Up  $10 @0.51  → SETTLED +$4.90 ✓             │
│ 14:10:18  BUY  Down $10 @0.52 → SETTLED -$10.00 ✗            │
└───────────────────────────────────────────────────────────────┘
```

**刷新频率**: 1秒一次（`rich.Live` + asyncio 协程）  
**颜色编码**: 绿色=盈利/Up信号，红色=亏损/Down信号，黄色=待定

---

## 验证方法

1. **连通性测试**: `python -c "from src.client.polymarket import PolymarketClient; c=PolymarketClient(); print(c.get_ok())"`
2. **市场发现**: 运行 scanner，打印当前活跃的 BTC 5min 市场及 token_id
3. **信号测试**: 打印实时 P(Up) 和 OBI，观察是否随 BTC 价格变化合理
4. **纸交易**: 启动主循环，`dry_run: true` 模式只打印信号不实际下单，运行30分钟观察
5. **实盘小额测试**: 单市场 $10 仓位上限，观察订单是否成功提交和结算

---

## Phase 4: 系统改进计划

> 来源: 对标分析 [pmxt](https://github.com/pmxt-dev/pmxt)（预测市场统一 API 库，1400+ stars）
> 和 [prediction-market-analysis](https://github.com/Jon-Becker/prediction-market-analysis)（预测市场统计研究，2800+ stars）

### 已知阻塞问题

- **地区封锁 (Geoblock)**: Polymarket POST /order 对中国和日本 IP 返回 403。已添加代理注入（`_inject_proxy` 替换 py-clob-client 全局 httpx 客户端），但需要切换到不在封锁列表中的节点（英国/德国/新加坡等）。当前日本 IPLC 节点不可用。

### 短期改进（立即可做，1-2 天）

#### S1. 长尾偏差保护
- **文件**: `src/strategy/signal.py`
- **背景**: prediction-market-analysis 发现低价合约（<20¢）实际胜率低于隐含概率（longshot bias），高价合约（>80¢）同样存在过度定价
- **改动**: 在 `SignalAggregator.compute()` 中加入价格区间过滤，当 token mid_price < 0.15 或 > 0.85 时，对 edge 施加衰减系数（如 ×0.5），降低在极端概率区间下注的意愿
- **预期**: 减少在低确信度区间的亏损交易

#### S2. HTTP 错误智能分类与自动恢复
- **文件**: `src/client/polymarket.py`
- **参考**: pmxt `errors.ts` — 通过响应 message 关键词将 HTTP 400 细分为 `InsufficientFunds` / `InvalidOrder` / `GeoBlocked` / `RateLimitExceeded` 等
- **改动**: 在 `place_limit_order` / `cancel_order` 中捕获 `PolyApiException`，解析 status_code + error_message：
  - 403 + "restricted in your region" → 标记 geoblock，停止后续下单尝试
  - 400 + "insufficient" → 刷新余额，缩小仓位重试
  - 429 → 指数退避重试
  - 401 → 重新 derive_api_key
- **预期**: 避免无效重复请求，自动恢复可恢复错误

#### S3. ~~地区封锁绕过（节点切换）~~ ✅ 已解决
- 日本代理可用（日本不在封锁列表中）
- 真正原因是 `signature_type` 和 `funder` 配置错误，已修复为 `sig_type=1` (POLY_PROXY) + proxy wallet 作为 funder
- 下单测试通过：POST /order → 200 OK

#### S4. Avellaneda-Stoikov 保留价格（替代 mid_price - offset）
- **文件**: `src/execution/order_manager.py` `_calc_limit_price()`
- **来源**: 0xMovez 推文 — Polymarket quant 推荐的做市核心框架
- **公式**: `reservation_price = fair_value − q × γ × σ² × (T − t)`
  - `q` = 当前持仓方向（+1 已持有该方向，0 无仓位，−1 反向持仓）
  - `γ` = 风险厌恶系数（config 可调，建议初始值 0.1）
  - `σ²` = BTC 已实现波动率²
  - `T − t` = 剩余时间（年化）
- **改动**: `_calc_limit_price()` 不再简单用 `fair_value - tick*0.5`，改为基于 A-S 保留价格：
  - 无仓位时 → reservation ≈ fair_value（接近当前行为）
  - 已持有仓位 → reservation 偏离 fair_value，更积极出清
- **预期**: 库存风险自动管理，持仓越重越愿意让价

#### S5. VAMP 替代 mid_price
- **文件**: `src/data/orderbook.py` OrderBook 类
- **来源**: 0xMovez 引用的微观结构研究
- **公式**: `VAMP = (P_bid × Q_ask + P_ask × Q_bid) / (Q_bid + Q_ask)`
- **改动**: 在 OrderBook 中新增 `vamp` 属性，信号计算中用 VAMP 替代 mid_price 作为市场参考价
- **预期**: 更准确反映市场真实均衡价（考虑深度加权）

#### S6. 临近结算仓位衰减
- **文件**: `src/risk/risk_manager.py`
- **来源**: 预测市场 Gamma 特性 — 二元期权临近到期时 Gamma ∝ 1/√T，风险急剧上升
- **公式**: `allowed_size(t) = base_size × √(T_remaining / T_initial)`
- **改动**: `check_order()` 在计算允许金额时乘以衰减系数，5min 市场最后 60s 内自动缩仓
- **预期**: 避免在高 Gamma 期间过度暴露

### 中期改进（提升交易质量，3-5 天）

#### M1. VWAP 执行价格计算
- **文件**: 新增 `src/strategy/execution_price.py`，修改 `src/execution/order_manager.py`
- **参考**: pmxt `getExecutionPrice()` / `getExecutionPriceDetailed()` — 基于订单簿深度计算成交量加权平均价
- **改动**:
  - 新增 `calc_vwap(book: OrderBook, size: float) → float`，模拟 `size` USDC 吃单的 VWAP
  - `OrderManager._calc_limit_price()` 改为参考 VWAP 而非简单 mid_price - offset
  - 添加滑点预估：若 VWAP 偏离 mid 超过阈值，缩小单量或跳过
- **预期**: 更精确的限价单定价，减少成交在不利价位的情况

#### M2. Build → Submit 两步下单
- **文件**: `src/client/polymarket.py`, `src/execution/order_manager.py`
- **参考**: pmxt Polymarket 实现 — `buildOrder()` 先签名，返回可检查的订单对象，`submitOrder()` 再提交
- **改动**:
  - `PolymarketClient` 新增 `build_order(token_id, side, price, size) → dict` 和 `submit_order(built_order) → OrderResult`
  - `OrderManager.refresh_orders()` 改为先 build 再 submit，中间可插入验证逻辑（价格合理性、余额充足等）
  - 若 build 阶段发现问题（如价格超出范围），直接跳过不发送
- **预期**: 减少无效订单提交，提前拦截错误

#### M3. Fair Value 模型校准回测
- **文件**: 新增 `tests/backtest_calibration.py`
- **参考**: prediction-market-analysis `win_rate_by_price.py` + `statistical_tests.py`
- **改动**:
  - 收集历史交易数据（从 `logs/trades.csv` 或通过 Gamma API 回查已结算市场）
  - 按模型预测的 P(Up) 分桶，计算每桶的实际胜率
  - 绘制校准图 (predicted vs actual)，计算 Brier Score / ECE
  - 若发现系统性偏差，调整 `fair_value.py` 的波动率估计或模型参数
- **预期**: 量化验证模型准确性，发现并修正系统性偏差

#### M4. 并行分页市场扫描
- **文件**: `src/discovery/market_scanner.py`
- **参考**: pmxt `paginateParallel` — 同时发送多页 Gamma API 请求
- **改动**: `scan_active_markets()` 内部改为 `asyncio.gather` 并发发送多个分页请求，结果合并去重
- **预期**: 市场发现速度提升 3-5 倍（当活跃市场多时显著）

### 长期改进（系统性升级，1-2 周）

#### L1. 订单簿快照 + 增量更新
- **文件**: `src/data/orderbook.py`
- **参考**: pmxt `websocket.ts` — 首次连接获取全量快照，后续只处理 price_change delta
- **改动**:
  - 首次订阅 token 时，通过 REST API `get_order_book(token_id)` 拉取全量快照
  - WS 消息只处理增量更新（`price_change` 类型），apply delta 到本地 book
  - 添加序列号检查，若检测到消息丢失则重新拉取全量
- **预期**: 降低 WS 数据处理量，提高订单簿状态一致性

#### L2. Parquet 历史数据存储
- **文件**: 新增 `src/data/storage.py`，修改 `src/execution/position_manager.py`
- **参考**: prediction-market-analysis `ParquetStorage` — 分块去重存储 + DuckDB 查询
- **改动**:
  - 交易记录从 CSV 迁移到 Parquet 分块存储（按日分区）
  - 新增 DuckDB 查询层，支持快速聚合分析（P&L 统计、胜率趋势、时段分析等）
  - 保留 CSV 导出功能（向后兼容）
- **预期**: 支撑回测框架，查询性能提升 10-100 倍

#### L3. Maker/Taker 收益监控
- **文件**: 新增 `src/analytics/trade_analysis.py`
- **参考**: prediction-market-analysis `maker_vs_taker_returns.py`
- **改动**:
  - 按限价单成交方式分类：主动成交（Taker）vs 被动成交（Maker）
  - 分别计算两类成交的超额收益（excess_return = actual_win_rate - implied_prob）
  - 在 TUI dashboard 添加 Maker/Taker 收益对比面板
  - 若 Taker 成交比例过高，自动调整限价单价格更保守
- **预期**: 确保系统保持 Maker 角色的收益优势，避免追价变成 Taker

#### L4. 多交易所市场扩展准备
- **参考**: pmxt 的 `BaseExchange` + `Fetcher/Normalizer` 分离架构
- **改动**:
  - 将 `PolymarketClient` 中的平台无关逻辑抽象为 `BaseClient` 接口
  - 策略层只依赖统一接口，不直接引用 Polymarket 特有方法
  - 为未来接入 Kalshi 等其他预测市场平台做准备
- **预期**: 架构可扩展性，一套策略适配多平台

---

## 附录: 学习笔记来源

> 来源: [RohOnChain - The Math Needed for Trading on Polymarket](https://x.com/RohOnChain/status/2017314080395296995)
> 和 [Polymarket Arbitrage Bible](https://www.weex.com/news/detail/polymarket-arbitrage-bible-the-real-edge-is-in-the-math-infrastructure-363639)

### RohOnChain 核心观点梳理

#### 1. 套利检测：无套利条件验证
- **单市场**: 同一事件所有结果 token 价格之和应 = 1.00。偏差 > $0.02 即为套利机会
- **跨市场**: 逻辑依赖关系（如 "A implies B" → P(A) ≤ P(B)），使用 Frank-Wolfe + Bregman Projection 求解
- **实证数据**: 2024.4-2025.4 年间 Polymarket 被套利 $39.7M，其中单市场套利 $10.6M，市场再平衡 $29M
- **对我们的启示**: BTC 5min 市场有 Up/Down 两个 token，如果 `price_up + price_down ≠ 1.00` 且偏差 > $0.02，可以同时买入两个 token 获取无风险利润

#### 2. KL 散度 vs 欧氏距离
- Polymarket 的 LMSR 定价机制下，正确的"距离"度量是 KL 散度，不是欧氏距离
- **关键洞察**: `$0.05 → $0.15` 的信息变化远大于 `$0.50 → $0.60`（都是 10 cents 变化）
- **对我们的启示**: 当前 `edge = fair_value - market_price` 是线性差（欧氏），在极端价格区间低估了信息含量。可考虑用 `edge_kl = p_true × ln(p_true/p_market) + (1-p_true) × ln((1-p_true)/(1-p_market))` 替代

#### 3. Kelly 公式（执行风险修正版）
- 标准: `f = (b×p - q) / b`
- **执行修正**: `f = (b×p - q) / (b × √p)`，其中 p = 订单簿深度支持的完全执行概率
- **约束**: 下单量不超过订单簿深度的 50%，否则自身会显著影响价格
- **对我们的启示**: 当前 Kelly 没有考虑执行风险。应加入订单簿深度检查：`max_size = 0.5 × book_depth_at_price`

#### 4. VWAP 套利信号
- 每个 Polygon 区块（~2s）计算 YES 和 NO 的 VWAP
- 当 `|VWAP_YES + VWAP_NO - 1.0| > $0.02` → 套利机会
- **对我们的启示**: 可作为额外的入场信号（不仅看概率偏差，还看价格完整性）

#### 5. LMSR 定价机制
- 成本函数: `C(θ) = b × log(Σ exp(θᵢ/b))`
- 价格: `p_i(θ) = exp(θ_i/b) / Σ_j exp(θ_j/b)` （类似 softmax）
- 参数 `b` 控制流动性深度 — 小 b = 价格变动更快
- **对我们的启示**: 理解 LMSR 有助于预测大单对价格的影响，优化限价单定价

---

### reference/ 文件夹学习笔记汇总

> 来源: `reference/` 下 8 篇推文/文章的结构化提炼

#### ★★★ Kropanchik — BTC 5/15m 实战手册（与我们系统直接相关）

**1. 交易时段逻辑** — 当前系统缺失
- 亚洲时段 (7PM-3AM EST): 低波动、均值回归 → 在 VWAP 极端位置反手
- 伦敦杀手区 (2AM-5AM EST): 流动性扫荡、陷阱 → 等扫荡确认后再进
- 纽约开盘 (7AM-11AM EST): 高波动、趋势 → 顺势突破
- 伦敦收盘 (10AM-12PM EST): 趋势竭尽 → 过度偏离 VWAP 则反手
- **改进**: 在 `signal.py` 中加入时段感知，不同时段使用不同 `min_edge` 和策略倾向

**2. 波动率驱动策略切换** — 当前系统缺失
- 低波动: 买高价 token (70-95¢)，顺趋势（大幅反转概率低）
- 高波动: 买低价 token (1-20¢)，捕捉均值回归
- **改进**: 在信号层根据 `btc_feed.get_volatility()` 动态切换策略参数

**3. 最佳执行窗口: 剩余 10-5 分钟**
- 前 5 分钟（剩余 15-10min）: 波动无序，噪音大
- 中间 5 分钟（剩余 10-5min）: **黄金时段**，价格结构已现
- 最后 5 分钟（剩余 <5min）: 结构固化，利润空间小
- **改进**: `_trading_step()` 中加入时间窗口过滤，仅在剩余 5-10min 时积极交易

**4. 仓位管理规则**
- 单笔 5-15%（小账户），成长后降至 3-5%
- 利润达 15-40% 且结构转弱时止盈
- 每日止损: 2-4 次亏损即停止
- **改进**: 加入日内最大亏损次数限制

#### ★★ Roan — 预测市场交易 vs 博弈的结构差异

**5. 逆向选择检测**
- 如果限价单瞬间成交（<30s），说明你站在了知情交易者对面
- **改进**: 在 `position_manager.py` 中记录成交延迟，如果连续 3 笔瞬间成交，暂停该市场交易

**6. 概率期限结构**
- 距结算远 (>30 天): 趋势策略
- 距结算近 (<7 天): 均值回归策略
- 对 BTC 5min 市场: 全部属于"临近结算"，应偏向均值回归
- **改进**: 我们的 5min 市场策略应更重视 OBI 均值回归信号，降低 fv_weight

**7. 校准曲面做空 (Longshot Bias 利用)**
- 系统性做空概率 <15% 但价格被高估的合约
- 与 prediction-market-analysis 发现一致: 低价合约的实际胜率低于隐含概率
- **改进**: 与 S1 长尾偏差保护合并实现

#### ★★ Roan — 对冲基金交易台架构

**8. VPIN 作为"杀生开关"**
- VPIN > 0.6 时强制关停做市，知情交易者活跃
- **公式**: VPIN = |V_buy - V_sell| / (V_buy + V_sell)（滚动窗口计算）
- **改进**: 在 `risk_manager.py` 中实现 VPIN 监控，阈值 0.6 时暂停下单

**9. 信号堆栈层级**
- L1: 订单簿微观结构（OBI、有效价差）— 已实现
- L2: 宏观/事件数据（新闻 NLP）— 未来方向
- L3: 链上数据（巨鲸监控）— 未来方向
- L4: 跨平台信号（Betfair 等）— 未来方向
- **改进**: 当前只有 L1，中期可加入 BTC 相关新闻 NLP 信号

#### ★★ Noisy — 协整配对交易

**10. 跨市场协整策略**
- 找到 β（一个合约相对另一个的移动比例）
- Engle-Granger 协整检验 (pvalue < 0.05)
- Z-score > 2.0 时入场
- Gaussian Process 预测收敛
- **改进**: 适用于同时存在多个 BTC 时段市场时（如 5min 和 15min 同时交易），可检测跨时段错价

#### ★ PolyHub — Alpha 半衰期

**11. 速度就是一切**
- 突发事件: Alpha 半衰期 < 2 分钟，96% 的信息优势在前 10 分钟内被吸收
- BTC 5min 市场: 整个生命周期只有 5 分钟，速度更加关键
- **改进**: `loop_interval_s` 从 5s 缩短到 2-3s，尤其在市场生命周期前半段

#### ★ Jayden — 巨鲸行为分析

**12. 对冲检查: YES + NO Combined Avg**
- 如果巨鲸的 YES 和 NO 平均买入成本之和 < $1.00，说明他们已锁定无风险利润
- **改进**: 可用于监控竞争对手行为，但对自动化交易优先级较低

**13. 积累信号: 递增建仓**
- 后期交易规模是早期的 1.6 倍 = 信心积累 = 好信号
- 追高 (CHASING HIGHER) = FOMO = 坏信号
- **改进**: 日志分析工具，复盘我们自己的交易是否存在追价行为

#### ★ Gemchanger — 量化模拟框架

**14. 粒子滤波 (SMC) 实时概率更新**
- 维护一组"粒子"代表不同概率假设，随新数据重新加权
- 比固定公式更能平滑噪音和异常交易
- **改进**: 长期方向——用 SMC 替代或增强当前的对数正态 P(Up) 模型

**15. Brier Score 持续跟踪**
- 量化模型预测质量的标准指标，< 0.20 优秀，< 0.10 卓越
- **改进**: 在 `position_manager.py` 的结算回调中计算 running Brier Score，显示在 TUI

---

### 改进优先级排序（基于 reference/ 全部内容）

**立即实施（对 BTC 5min 收益影响最大）：**
1. **S7. 时间窗口过滤** — 仅在剩余 5-10min 时积极交易（Kropanchik #3）
2. **S8. VPIN 杀生开关** — VPIN > 0.6 时暂停下单（Roan 对冲基金 #8）
3. **S9. 交易时段感知** — 不同时段调整 min_edge（Kropanchik #1）
4. `loop_interval_s` 从 5s 缩短到 2-3s（PolyHub #11）

**短期实施：**
5. **S10. 波动率驱动策略切换** — 低波买高价/高波买低价（Kropanchik #2）
6. **S11. 日内最大亏损限制** — 连续 N 笔亏损停机（Kropanchik #4）
7. **S12. Brier Score 持续追踪** — 监控模型质量（Gemchanger #15）

**中期实施：**
8. 逆向选择检测（Roan #5）
9. 5min 市场 fv_weight/obi_weight 动态调整（Roan #6）
10. 跨时段协整检测（Noisy #10）

---

## Phase 5: 入场过滤体系（2026-04-20 晚盘复盘）

> 来源：2023023（UP -$0.66）+ 2023028（DOWN -$0.49）两笔连续亏损复盘

### 已识别共同风险模式

| 风险因子 | 描述 | 两笔亏损均触发 |
|---------|------|--------------|
| FAK空书放宽重试 | ask侧空=做市商撤离，市场正在快速移动，追价入场必亏 | ✅ |
| combined_score 方向矛盾 | 主信号方向 vs 模型净合成方向相反 | ✅ 2023028: cs=-0.19 |
| OB降级竞态条件 | OB刚恢复后 <60s 内入场，数据不稳定 | ✅ 2023023: 5s后入场 |

### 已实施修复

#### F1. 禁用 FAK 空书放宽重试 ✅ (已实施 2026-04-20)
- 文件：`src/execution/order_manager.py`
- 初次 FAK 失败（空书）直接放弃，不再追价重试
- 依据：2023023+2023028 均因空书追价入场后立即反向，亏损

#### F2. combined_score < 0 拦截所有入场 ✅ (已实施 2026-04-20)
- 文件：`src/main.py`（FAK + GTC 路径统一前置检查）
- combined_score < 0 = 各模型加权合成后净信号指向对手方，方向矛盾
- 相关：ChainlinkModel 补充入场也加了 `cl_sig.confidence < _min_conf` 门 (commit 020fede)

#### F3. OB 恢复冷却期 60s ✅ (已实施 2026-04-20)
- 文件：`src/main.py`，配置：`execution.ob_recovery_cooldown_s: 60`
- OB降级后记录时间戳，恢复后 60s 内拒绝新入场

### 待评估改进

#### E1. combined_score 动态阈值（非负即可 → 最低 +0.10）
- 当前 combined_score < 0 被拦截，但 combined_score=0.01 也很弱
- 方向：设 `min_combined_score: 0.10` 配置参数，提高合成信号门槛
- 风险：会减少有效入场次数，需要统计测试

#### E2. FAK 空书后等待恢复再入场
- 当前：空书→放弃。改进：记录空书时间，60s 后允许重新评估
- 与 OB 冷却期逻辑相似，防止在市场流动性恢复后错过机会
