# 交易逻辑全流程

> 记录时间：2026-05-02  
> 版本：S5 量能信号集成后（commits c06e397, 20705cb, e04dcbf, b75ab68, c8e5652）

---

## 一、主循环架构

```
run_scan_loop()       — 每60s 发现新BTC市场，订阅OB
run_trading_loop()    — 事件驱动执行，每次调用 _trading_step()
run_keyboard_loop()   — 键盘监听（S/Q/ESC）
```

**事件驱动触发**（`vol_trigger.enabled=true`）：

- `btc_feed.trigger_event` 由 `_check_volume_trigger` 设置
  - 条件1：量能 spike > 3× 滚动均量
  - 条件2：BVR翻转 `|BVR_5s - BVR_30s| > 0.20`
- 交易循环 `await wait_for(trigger_event, timeout=3s)` — 量能异动 <100ms 响应，无触发则3s 轮询兜底
- 冷却0.5s 防重复触发；`vol_trigger.enabled=false` 回退3s 轮询

---

## 二、`_trading_step()` 执行顺序

### 准备阶段

| 步骤 | 内容 |
|---|---|
| 余额刷新 | 每30s 调 CLOB API；`risk_mgr.update_balance()` 更新回撤熔断器 |
| 市场扫描 | 从 `_active_markets` 取活跃列表；确定"当前窗口"（5min/15min 各取最近一个） |
| VPIN全局检查 | `risk_mgr.check_vpin()` → VPIN >0.6 全局暂停入场 |
| 全局停机检查 | `is_daily_killed` / `state_machine != TRADING` 则跳过所有入场 |

---

### 阶段1：退出检查（每个持仓市场）

对每个有持仓的市场执行 `compute_exit()`：

| 触发条件 | 操作 |
|---|---|
| 到期临近 T<30s（5min）或 T<120s（15min） | 市价平仓 |
| 止损：亏损 > stop_loss_pct (20%) | FAK 平仓 |
| Chainlink止损：T≤90s 且价格穿越开盘价 | FAK 平仓 |
| Bayesian底价止损：P(Win) < 0.08 | FAK 平仓 |
| 方向翻转保护 | 持有不动，不建反向 |

退出单 → `place_exit_order()` → FAK 8轮重试（每轮价格下调1tick）

---

### 阶段2：信号计算

#### 融合策略（四路 P(Up) 加权）

| 策略 | 权重 | 说明 |
|---|---|---|
| **S1 Lognormal** | 0.25 | `P(Up) = N((ln(S/S₀) + drift·T) / (σ√T))`；需≥5 tick，不足时用 `market_mid_up` |
| **S3 Markov** | 0.25 | 近期价格变化状态转移概率估计 P(Up) |
| **S4 MicrostructureCombiner** | 0.20 | 6特征体制自适应权重（见下） |
| **S5 VolumeSignal** | 0.30 | 多窗口BVR + 量能动量 → sigmoid（见下） |

数据不足的策略权重归零后重新归一化。

**S4 微结构6特征：**

```
F1 动量（5s/15s/60s z-score）
F2 加速度（动量变化率）
F3 波动率比（趋势/震荡检测）
F4 Tick失衡（上涨/下跌比）
F5 位移z-score + 动量漂移修正
F6 Polymarket滞后（估值 vs BTC市价）
```

**S5 VolumeSignal 计算路径：**

```
BVR_5s  × 0.50
BVR_15s × 0.30  →  buy_pressure（归一化加权均值）
BVR_60s × 0.20

vol_momentum = BVR_5s - BVR_60s

composite = buy_pressure + 0.30 × vol_momentum   [clip 0~1]
P(Up) = sigmoid(8 × (composite - 0.5))            [0.05~0.95]

confidence = coverage × (0.4 + 0.6 × signal_strength)   ∈ [0, 1]
  coverage = 有效窗口数 / 3
  signal_strength = min(1.0, |composite - 0.5| / 0.10)
```

数据不足（有效窗口 < 2）返回 None，不参与融合。

#### 补充模型（覆盖/增强主信号）

| 模型 | 触发条件 | 作用 |
|---|---|---|
| **OBI** (20%) | 始终 | `fv_up = 0.8×fv_up + 0.2×obi_p` 融合 |
| **DisplacementModel** | `\|displacement_z\| > 2.0` | 补充 BUY 信号 |
| **CrossMarketModel** | 5min/15min 同向 | 增强 edge |
| **BayesianModel** | T<120s 且有历史数据 | 动态更新 P(Win) |
| **ChainlinkModel** | T≤90s（最高优先级） | 覆盖/补充方向；方向冲突时 CL 优先 |

---

### 置信度计算 `_compute_confidence()`（纯价格质量指标）

```
初始 conf = 1.0

Step1: 价格静止惩罚    has_recent_move=False（5s/15s/30s 均无显著移动）  → ×0.75
Step2: 多窗口趋势确认  trend_confirm ≥ 3                                  → ×1.3
                        trend_confirm ≥ 2 且 trend_oppose == 0             → ×1.15
                        trend_oppose ≥ 3                                   → ×0.45
                        trend_oppose ≥ 2                                   → ×0.65
                        （窗口集合：5s/15s/30s/60s，单窗口阈值 |chg| > 0.005%）
Step3: 假反弹惩罚      60s 大幅变动反方向 + 5s 微弱同向反弹（<30%力度）   → ×0.40
Step4: OBI 确认        OBI 方向与 edge_direction 一致                     → ×1.10
Step5: Tick 失衡确认   tick_imbalance(15s) 方向与 edge_direction 一致     → ×1.10

→ clip(0.3, 1.5)
→ 与 min_confidence(0.60) 比较，低于则不入场
```

> 注意：S5集成后置信度改为纯价格信号；量能方向只通过 S5 P(Up) 影响决策，不再出现在置信度计算中。

---

### 趋势感知过滤 v8（纯价格）

```
trend_slope = btc_feed.trend_slope_pct(30s)   ← 量能加权WLS回归

逆势条件:
  UP   且 slope < -0.2%   → required_edge = effective_min_edge × counter_trend_edge_mult(1.8)
  DOWN 且 slope > +0.2%   → required_edge = effective_min_edge × counter_trend_edge_mult(1.8)

注: effective_min_edge = base_min_edge × time_edge_mult × session_edge_mult × bellman_entry_mult
    （已叠加时间衰减、时段权重、Bellman 熵增等修正，不是裸的 min_edge）
```

> 注意：S5集成后趋势过滤改为纯价格斜率，不再使用 BVR 做量能确认（避免双重计数）。

---

### 阶段2.5：GTC生命周期管理

已有挂单时检查状态（FILLED / PARTIAL / OPEN / EXPIRED）：
- 成交 → `continue`，本轮不再入场
- 过期/撤销 → 清理状态，下轮可重新入场

---

### 阶段3：入场过滤清单

按顺序检查，任一不满足则 `continue` 跳过：

| # | 过滤条件 | 说明 |
|---|---|---|
| 1 | 非当前窗口市场 | 只在覆盖当前UTC时间的5min/15min窗口入场 |
| 2 | OB数据缺失 | 等待最多60s；超时跳过 |
| 3 | `sig.action != "BUY"` | 无有效信号 |
| 4 | VPIN拦截 | `vpin_ok=False` |
| 5 | 已有持仓 | 同一市场不加仓 |
| 6 | 已结算市场 | `pos_mgr.is_settled()` |
| 7 | GTC已挂单 | 由lifecycle管理，不重复下单 |
| 8 | FAK/GTC冷却 | 同市场60s内不重复触发 |
| 9 | OB重定价保护 | `\|fv - mid\| ≥ 0.25` 时禁用 force_fak（不跳过入场，强制走 GTC 等待 OB 稳定）|
| 10 | **流动性截止门（方案A）** | T < 60s 跳过；强信号（edge≥0.30 且 conf≥0.90）放宽至 T < 45s |
| 11 | **lag反向二次门（P0）** | BTC_30s变化>0.02% 且市场中价反对入场方向 → 拦截 |
| 12 | **风控 `check_order()`** | 三层防御（见下） |
| 13 | **REST ask一致性校验** | WS ask vs REST ask 偏差 >5c → 拦截（fail-open：REST查询失败不阻断）|

---

### 风控 `check_order()` 三层防御

```
Layer 0（熔断）:
  - VPIN 杀生开关（VPIN > 0.6）
  - 日内亏损熔断（连续亏损 ≥ max_daily_losses=4 笔）
  - 最大回撤熔断（回撤 ≥ max_drawdown_pct，恢复需回升至70%以下）

Layer 1（市场数量）:
  - 已参与市场数 ≥ max_markets (2)

Layer 2（单市场敞口）:
  - 持仓 + 已承诺挂单资金 ≥ max_position_usdc

Layer 3（余额硬限制）:
  - USDC余额 < min_balance_usdc ($10)
  - 余额查询失败（-1）→ 放行，避免RPC抖动误杀

通过后 → Kelly(1/4) 计算 allowed_size
连续亏损缩量：streak≥2 → ×0.5；streak≥3 → ×0.25
高价入场缩量：price∈[0.70, 0.72] → ×0.80（max_entry_price=0.72）
```

---

### 阶段4：入场下单

**GTC 模式**（默认，`entry_mode=gtc`）：

```
place_gtc_entry()
  → 挂限价单（ask + 1tick）
  → 记录 GtcOrderState
  → lifecycle 每轮轮询：FILLED/PARTIAL → 确认成交
                         超时 → 撤单重挂（更新价格）
                         ask超限（>mid+0.10）→ 不下单
```

**FAK 模式** 或 **force_fak**（GTC模式下 edge ≥ fak_edge_threshold 且 OB稳定）：

```
refresh_orders()
  → FAK 立即成交或撤销（不留挂单）
  → 8轮重试，每轮价格下调1tick
```

---

## 三、结算

`PositionManager` 每轮检查持仓结算：

1. Chainlink 报价确认结果 → 判定 WIN / LOSS
2. `risk_mgr.record_win()` / `record_loss()` — 更新连续亏损计数
3. 写 `logs/trades.csv`

---

## 四、核心数据流

```
BTC WS tick (ts, price, vol, side)
  ├─ vol_trigger_event  ──────────────────────→ 唤醒交易循环 (<100ms)
  ├─ buy_vol_ratio(5s/15s/60s) ──────────────→ S5 P(Up) [w=0.30]
  ├─ trend_slope_pct(30s, WLS) ──────────────→ 趋势过滤（纯价格）
  └─ 价格序列 ────────────────────────────────→ S1/S3/S4 P(Up)

Polymarket OB WS
  ├─ OBI ─────────────────────────────────────→ 融合 [w=0.20]
  └─ 买卖深度 ────────────────────────────────→ VPIN 计算

融合 P(Up) → Signal → 置信度过滤 → 趋势过滤 → 补充模型
  → 入场过滤清单（13道） → 风控三层 → 下单
```

---

## 五、关键参数速查

| 参数 | 默认值 | 说明 |
|---|---|---|
| `min_confidence` | 0.60 | 入场最低置信度 |
| `counter_trend_edge_mult` | 1.8 | 逆势边际乘数 |
| `max_entry_price` | 0.72 | 最高入场价（UP方向）|
| `min_entry_remaining_s` | 60 | 普通信号流动性截止 |
| `min_entry_remaining_s_strong` | 45 | 强信号流动性截止 |
| `vpin_kill_threshold` | 0.95 | VPIN熔断阈值（5min 市场天然 VPIN 高，已放宽）|
| `max_daily_losses` | 8 | 日内最大亏损笔数（原 4 → 8）|
| `kelly_fraction` | 0.15 | Kelly 系数（1/6.7 Kelly，更保守）|
| `max_markets` | 1 | 同时参与最大市场数（仅当前窗口 1 个）|
| `max_position_usdc` | 5.0 | 单市场最大敞口（小额验证阶段）|
| `low_price_min_confidence` | 0.85 | 低价入场所需更高置信度 |
| `fak_cooldown_s` | 60 | FAK/GTC下单冷却 |
| `entry_rest_max_ask_divergence` | 0.05 | REST校验最大偏差 |
| `w_volume` | 0.30 | S5量能信号融合权重 |
| `sigmoid_k` | 8.0 | S5 sigmoid陡峭度 |
| `vol_spike_multiplier` | 3.0 | 量能spike检测倍数 |
| `bvr_flip_threshold` | 0.20 | BVR翻转检测阈值 |
