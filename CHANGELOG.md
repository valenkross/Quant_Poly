# 修订记录

## 2026-04-21

### 结算误判修复（影响 3 笔历史交易，实际 P&L -$18.98，系统误报 +$4.27）

#### fix: Gamma 结算重试 — 防止 Chainlink 当前价误判 WIN/LOSS (`src/main.py`)
- **根因**：市场关闭后 ~26s 系统才检测到结算事件，此时 Gamma API 的 `closed` 字段尚未更新（写入延迟约 20-60s），`fetch_resolved_outcome` 返回 `None`，fallback 到 Chainlink **当前价**判定。当前价与链上结算时刻（T=0）价格不同，导致误判：
  - `1776692100`：UP 持仓，Gamma=DOWN，系统误记 WIN +$2.49（实际 LOSS -$4.62）
  - `1776708900`：UP 持仓，Gamma=DOWN，系统误记 WIN +$3.34（实际 LOSS -$4.80）
  - `1776722700`：UP 持仓，Gamma=DOWN，系统误记 WIN +$3.12（实际 LOSS -$4.88）
- **修复**：
  - `_settle_expired_market_async`：Gamma 未就绪时改为 `asyncio.create_task` 启动后台重试，不阻塞扫描循环
  - 新增 `_settle_with_gamma_retry`：最多重试 4 次（每次间隔 30s，共 120s），等待 Gamma 写入完成
  - 新增 `_apply_gamma_settlement`：提取公共结算逻辑，加 `is_settled` 守卫防重复结算
  - 最终兜底保留 Chainlink fallback（4 次重试全部失败后触发）
- **commit**: d6ab917

---

## 2026-04-20（晚盘）

### 复盘修复（基于 2026-04-20 实盘 2023023/2023028 两笔亏损 -$1.15 USDC）

共同模式：FAK空书放宽重试 + OB刚恢复后入场 + combined_score 方向矛盾，三重因素叠加导致亏损。

#### fix: ChainlinkModel 补充入场加 min_confidence 门 + 同步 combined_score (`src/main.py`)
- **根因（2022837）**：ChainlinkModel 补充入场未检查 `cl_sig.confidence`，且未更新 `sig.combined_score`，导致 GTC 以 combined_score=-0.24 入场（OB重定价禁用了 force_fak，GTC 路径无置信度门）
- **修复 1**：补充入场分支加 `cl_sig.confidence < _min_conf` 门（与 displacement/bayesian 逻辑对齐）
- **修复 2**：两个分支（补充入场 + 方向冲突）均写入 `sig.combined_score = cl_sig.confidence`，防止负值传播
- **commit**: 020fede

#### fix: FAK/GTC 入场 combined_score < 0 拦截 (`src/main.py`)
- **根因（2023028）**：主信号 DOWN conf=1.50 通过置信度检查，但 combined_score=-0.19（各模型加权合成后净信号指向 UP），7s 内贝叶斯翻转
- **修复**：在所有入场路径（FAK + GTC）之前，combined_score < 0 时记录日志并 continue
- combined_score < 0 = 模型净信号方向与入场方向相反，应拒绝入场

#### fix: 禁用 FAK 空书放宽重试 (`src/execution/order_manager.py`)
- **根因（2023023 + 2023028）**：ask 侧空书时系统放宽 8c 追价重试，而空书 = 做市商已撤离，市场正在快速移动
- 两笔亏损均触发了"FAK空书→放宽重试"，成交后立即反向
- **修复**：初次 FAK 失败（空书）直接放弃入场，记录日志，等下一循环重新评估
- 保留旧代码以 `noinspection PyUnreachableCode` 注释备查

#### feat: OB 恢复冷却期 (`src/main.py`, `config/config.yaml`)
- **根因（2023023）**：OB降级结束后 5s 立即触发 FAK 入场，OB刚恢复时订单簿数据不稳定
- **修复**：OB降级记录时间戳（`self._last_ob_degraded[market_id]`），恢复后 60s 内拒绝新入场
- **配置**：`execution.ob_recovery_cooldown_s: 60`

---

## 2026-04-20

### 复盘修复（基于 2026-04-19 实盘 15 笔亏损 -$29.9 USDC）

#### fix: 中期趋势硬阻断 (`src/strategy/signal.py`, `config/config.yaml`)
- **根因**：2012527 DOWN@0.53 → -$4.72：BTC 持续 15-30min 上涨，原趋势过滤仅覆盖 5-10min，逆势信号未被阻断
- **修复**：新增 `long_lookback_s: [900, 1800]`，15min+30min 双窗口均超 `long_trend_min_pct: 0.10%` → 硬阻断逆势 BUY，不可通过 edge 乘数绕过
- **配置**：`trend_filter.long_lookback_s`, `trend_filter.long_trend_min_pct`

#### feat: Chainlink 跳空预警退出 (`src/strategy/signal.py`, `config/config.yaml`)
- **根因**：2013294 UP bayesian_flip 退出后 DOWN 重入 → Chainlink 跳空瞬间流动性枯竭，FAK 无对手方 -$4.77
- **原理**：BTC spot 可作为 Chainlink 更新的领先指标（Chainlink 触发阈值 0.5%），BTC 3min 移动 >0.35% 时 Chainlink 更新几乎必然发生
- **修复**：`compute_exit` 新增 `cl_warning_exit` 优先级，BTC 3min 不利方向超阈值时预防性退出
- **配置**：`trend_filter.cl_warning_pct: 0.35`

#### fix: bayesian_flip 退出后封锁重入 (`src/main.py`)
- **根因**：`bayesian_flip` 未加入 `settled_ids` 触发列表，翻转退出后同市场可立即重入
- **修复**：`exit_reason == "bayesian_flip"` 时同步将 `market_id` 加入 `settled_ids`，阻断危险重入
- 同时将 `"cl_warning_exit"` 也加入止损记录触发列表

#### fix: FAK 全失败后 GTC 兜底单 (`src/execution/order_manager.py`)
- **根因**：8 轮 FAK 全部失败（OB 流动性枯竭）后持仓悬空，无任何退出机制
- **修复**：8 轮 FAK 均失败后，补挂 GTC 兜底单 `price = max(0.02, min_acceptable)`，至少锁定一个出场价

#### fix: SELL 份额系统性缺口 (`src/execution/order_manager.py`)
- **根因**：Polymarket CLOB 从 token 数量扣手续费（约 1.5-3%），`position.shares` 记录请求量 > 实际到账量，导致 138 次 "not enough balance"
- **修复**：SELL 以 `shares * 0.985` 起步，覆盖已观察到的最大缺口
- **注意**："not enough balance" 错误为 **SELL token 余额不足**，与 USDC 账户余额无关

#### fix: SELL balance=0 无限重试 (`src/execution/order_manager.py`)
- **根因**：token 已结算（外部清零），pos_mgr 仍持有记录，每 5s 触发一次重试，循环10分钟以上
- **修复**：检测到 `actual_bal == 0` 时立即停止重试，将 market_id 加入 `settled_ids`

#### fix: SELL 余额修正 None 安全 (`src/execution/order_manager.py`)
- **根因**：`_parse_balance_from_error` 返回 `None` 时（API 格式变化），`None > 0` 抛 `TypeError`，退出循环崩溃
- **修复**：`actual_bal is not None and actual_bal == 0` / `actual_bal is not None and actual_bal > 0`；None 时降 5% 兜底重试

#### risk: 入场价上限 0.95→0.88 (`config/config.yaml`)
- **根因**：2013563 UP@0.95 结算 $0 → -$4.75；@0.95 赔率 1:19，需胜率 >95% 才正期望
- **修复**：`max_entry_price: 0.88`（@0.88 赔率 1:7.3，同时自动阻断 2012678 第5笔追单@0.94）

#### risk: 最低剩余时间 45→70s (`config/config.yaml`)
- **根因**：2013463/2013563 均在 <90s 窗口入场，OB 枯竭导致结算亏损
- **修复**：`min_entry_remaining_s: 70`（保留 70-90s 窗口接收 Chainlink 信号）

---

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
