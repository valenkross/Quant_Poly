# 修订记录

## 2026-04-19（续）

### 执行层优化

#### fix: 信号系统感知 SELL UP edge (`src/strategy/signal.py`)
- **问题**：DOWN 信号只计算 BUY DN edge（`fv_dn - ask_dn`）。BTC 急跌时 `ask_dn` 飙至 0.94，`edge_dn=-0.056` → `signal=NONE`，`_try_sell_up_entry` 永远不触发
- **实际 SELL UP edge**：`fv_dn - (1 - bid_up)` = 0.884 - 0.35 = **+0.534**（巨大正 edge，被完全忽略）
- **修复**：计算 `edge_down` 后，立即算 SELL UP edge = `fv_dn - (1 - bid_up)`，取 `max(edge_down, sell_up_edge)`
- **效果**：崩盘场景信号正确输出 DOWN，order_manager 的 `_try_sell_up_entry` fallback 路径才能实际触发

#### feat: SELL UP 备选入场 — 利用 UP 侧流动性做空 (`src/execution/order_manager.py`, `src/execution/position_manager.py`)
- **问题**：DOWN 信号时（BTC 暴跌），DN token asks 被市场做市商清空，BUY DN 路径"订单簿为空"，错过高胜率入场
- **原理**：`SELL UP @bid_up ≡ BUY DN @(1-bid_up)`，两者 P&L 完全相同
  - 收到 bid_up USDC/份，锁定 (1-bid_up) USDC/份作 USDC 抵押
  - DOWN 结算：取回抵押，净利润 = bid_up/份
- **触发条件**：DOWN 信号 + DN `_calc_gtc_price` 返回 None（ask_dn > fair_value）→ 检查 UP bid 侧
- **实现**：
  - `GtcOrderState.entry_side`：新增字段区分 "BUY"（买DN）/ "SELL"（卖UP）
  - `_try_sell_up_entry()`：检查 UP bid 深度 + edge，挂 GTC SELL UP
  - `_on_gtc_filled()`：SELL UP 成交时以等价DN成本（1-sell_price）记账
  - `_simulate_gtc_fill()`：干跑时检查 UP bid 侧
  - `_place_exit_gtc/_manage_exit_gtc/_place_exit_fak_buy_up`：SELL UP 仓位退出改用 BUY UP 平空
  - `Position.entry_side`：持久化 entry_side 到 positions.json

---

## 2026-04-19

### 执行层优化

#### feat: 方案A — 流动性截止门（早入场策略）(`src/main.py`, `config/config.yaml`)
- **问题**：Chainlink 信号在 T=22s 触发，此时订单簿 asks 已清空，所有入场尝试以"订单簿为空"失败
- **根因**：Chainlink edge 较高（>0.15）触发 `force_fak`，FAK 路径检查订单簿为空，跳过下单
- **方案A**：新增 `min_entry_remaining_s: 60`（可配置）截止门
  - T >= 60s：允许 Displacement/Bayesian/CrossMarket/Chainlink 发起新 GTC 入场
  - T < 60s：不再发起新入场（流动性窗口关闭），已挂 GTC 继续由 lifecycle 管理等待成交
  - Chainlink 在 T<60s 阶段仅作方向验证，不再触发新单
- **逻辑**：将入场机会从 T<30s（无流动性）前移到 T=60-240s（流动性充足窗口）

---

## 2026-04-18

### 执行层优化

#### feat: 启动时孤儿订单清理 (`src/main.py`)
- **问题**：系统崩溃或强制重启后，Polymarket 上残留的 live 挂单不在 `_active_orders` 记录中，可能被意外成交形成无记录持仓
- **修复**：`start()` 方法中，实盘模式下连接成功后立即查询所有 open orders，若有残留则调用 `cancel_all()` 全部撤销
- **范围**：仅实盘模式（`dry_run=false`）生效，dry_run 跳过

#### feat: 升级 Chainlink RPC (`src/data/chainlink_feed.py`)
- 将 Alchemy 私有节点 `polygon-mainnet.g.alchemy.com` 加入 `DEFAULT_RPC_ENDPOINTS` 最高优先级
- 原公共节点（polygon-rpc.com、QuikNode、BlastAPI）保留作后备
- 效果：Chainlink 连接稳定性提升，减少晚窗口信号缺失

### 信号模型

#### config: 关闭 microstructure 模型 (`config/config.yaml`)
- **依据**：经 811 条记录 / 跨日验证，microstructure 胜率 49.6%（低于随机，无 alpha）
- `signal_models.microstructure.enabled: false`
- 当前有效模型：displacement（85.9%）+ chainlink（92.1%）

#### fix: 修复模型信号记录逻辑 (`src/main.py`, `src/strategy/model_registry.py`)
- **问题 1**：`record_signal` 只在模型被采用为最终信号时才调用，导致大量活性信号未被记录（290 条 displacement 信号只记录了 50 条）
- **修复 1**：`compute_all()` 后统一对所有活性模型调用 `record_signal`，与是否采用无关
- **问题 2**：同一市场同一模型每次 loop（~3s）重复写入，导致 50 条记录全是同一市场的重复
- **修复 2**：`ModelRegistry` 增加 `_last_recorded` 字典，60s 内同一 `(market_id, model_name)` 只记录一次

### 数据验证（2026-04-18 跨日结果）

| 模型 | 已结算样本 | 胜率 |
|------|-----------|------|
| chainlink | 126 | 92.1% |
| displacement | 262 | 85.9% |
| microstructure | 423 | 49.6% → 已关闭 |

---

## 2026-04-17

### 信号模型架构（Sprint 5 & 6）

#### feat: M4 位移锁定模型 (`src/strategy/models/displacement_model.py`)
- 基于历史实测数据（148 个市场）建立分层阈值表 `TIERED_THRESHOLDS`
- 激活窗口：T ≤ 300s，位移 ≥ 0.05%，历史准确率 ≥ 82%

#### feat: M5 跨市场相对价值 (`src/strategy/models/cross_market_model.py`)
- 比较 5min vs 15min 市场 mid_up 偏差，向 sibling_mid 方向纠偏
- 激活条件：偏差 > 8c，T 在 30~240s，sibling 剩余 > 120s
- 状态：已实现，`enabled: false`（待启用验证）

#### feat: M6 贝叶斯序列更新 (`src/strategy/models/bayesian_model.py`)
- 基于 Chainlink 价格历史序列做贝叶斯后验更新
- 后验 > 0.72 且与 CL 位移方向一致时出信号
- 状态：已实现，`enabled: false`

#### fix: 多个模型 Bug 修复
- `btc_feed.current_price` → `btc_feed.get_price()`（displacement、chainlink、vol_stat）
- `MicrostructureModel.compute()` 包装器参数错误修正
- `OBISignal.compute()` 参数顺序修正
- confidence 上限从 2.0 修正为 1.0（chainlink、obi、displacement）
- `model_performance.jsonll` 双扩展名 bug 修复

#### feat: 结算闭环
- `ModelRegistry.record_outcome()` 方法：结算后回填 `settled` + `correct` 字段
- `tests/backfill_model_outcomes.py`：批量查询 Gamma API 离线回填
