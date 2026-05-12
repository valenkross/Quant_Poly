# LSTM v4 Fusion 接入方案（纸面设计）

**目标**: 把已训练的 LSTM v4（Test AUC 0.73 in May10 屠杀日）接入实盘信号管线，作为**高精度 entry filter**，避免规则信号失效日（如 May 10 0% WR）。

**不是替代规则信号** — 规则信号在常规市场（May 9 +$0.38 WR 53.8%）仍工作。LSTM 是上层过滤层。

---

## 1. 设计原则

**单一职责**：LSTM 只回答一个问题 — "现在 BUY 这个方向，有多大把握赢？"

```
规则信号决定方向 → LSTM 判定信心 → 通过则下单，否则跳过
```

**保守阈值**：取 `thr=0.70`（已知 38% 交易率 + 77.3% acc on May 10）。意味着 LSTM 拦掉 62% 的规则信号入场。这可能太严，但**第一周必须先看实战 acc**，再考虑放宽到 0.65（50% 交易率 + 74.9% acc）。

**Fallback 安全**：LSTM 推理失败 / 模型缺失 / 数据不够时 → **放行**，按现有规则信号决策。不让 ML 故障 block 所有交易。

---

## 2. 输入数据流（critical path）

每次 `compute()` 调用，需要：

| 数据 | 来源 | 现状 |
|------|------|------|
| log_ret_1/5/20 | `book_up.mid_price` 时间序列 | 需新增缓存 |
| mid_diff_1 | 同上 | 需新增 |
| vol_ratio | 同上 | 需新增 |
| spread_z | `book_up` ask-bid 滚动 z-score | 需新增 |
| obi_a | level=1..5 size 累加 | OB 有数据，需取 |
| cross_log_ret | book_down.mid 也要 | 需新增 |

总计 **120 个时间步 × 8 特征 = 960 floats / 推理**

**核心问题**：现在 OrderbookManager 只暴露 `book.mid_price`（最新值），没有时间序列。需要新增 `MidPriceBuffer` 类，每市场维护 deque[(ts, mid_up, mid_down, ask_a, bid_a, obi_top5)]。

---

## 3. 新模块设计

### 3.1 `src/ml/lstm_inference.py` (新)

```python
class LSTMSignalFilter:
    """LSTM v4 推理 wrapper，单例。"""

    def __init__(self, model_path, scaler_path, meta_path):
        # 启动时一次性加载 torch model + StandardScaler + meta
        # 失败时 self.ready = False，所有 predict() 调用返回 None

    def predict(self, feature_window: np.ndarray) -> Optional[float]:
        """输入: shape=(120, 8) 标准化前特征
        返回: p(UP) ∈ [0, 1]，或 None（失败 fallback）"""
        # 1. scaler.transform
        # 2. torch.FloatTensor → model.forward → sigmoid
        # 3. 异常一律返回 None，调用方按 fallback 处理

    @property
    def ready(self) -> bool: ...
```

### 3.2 `src/data/feature_buffer.py` (新)

```python
class FeatureBuffer:
    """每市场维护 LSTM 推理所需的特征时间序列。
    每 0.5s（与 ob_recorder 同步）从 OB manager 拉一次快照，存入 deque。"""

    def __init__(self, max_lookback: int = 120):
        self._buffers: dict[market_id, deque[snapshot]] = {}

    def push(self, market_id, ob_manager, ts):
        """每次 scan_loop 或独立 tick 调用一次"""
        # 计算 a_bid, a_ask, b_bid, b_ask, obi_top5
        # append 到 _buffers[market_id]

    def get_feature_window(self, market_id) -> Optional[np.ndarray]:
        """输出 shape=(120, 8) 的特征矩阵，与 train_lstm_v4 完全相同的计算"""
        # 1. 从 deque 取最近 120 个 snapshots
        # 2. 计算 log_ret_1/5/20, mid_diff_1, vol_ratio, spread_z, obi_a, cross_log_ret
        # 3. 不够 120 个则返回 None
```

### 3.3 `src/strategy/signal.py` compute() 集成

在所有现有 gate **之后**、`return Signal(...)` **之前** 加：

```python
if action == "BUY" and self.lstm_filter and self.lstm_filter.ready:
    feat = self.feature_buffer.get_feature_window(market.market_id)
    if feat is not None:
        p_up = self.lstm_filter.predict(feat)
        if p_up is not None:
            # LSTM 看好程度 vs 入场方向
            lstm_conf = p_up if direction == "UP" else (1.0 - p_up)
            if lstm_conf < self.lstm_min_conf:  # config 默认 0.70
                logger.info(
                    f"[LSTM_BLOCK_ENTRY] {direction} 入场被 LSTM 拦截: "
                    f"p_up={p_up:.3f} → conf={lstm_conf:.3f} < {self.lstm_min_conf} "
                    f"市场={market.market_id[:16]}"
                )
                direction = "NONE"
                action = "NONE"
    # 若 feat is None 或 predict None → 放行（fallback）
```

---

## 4. 性能预算

已知 v4 端到端 latency = 1.33ms p95（参考 `ml/latency_test.py`）。

每市场每 scan_loop tick 推理一次。Scan loop ~10/s，活跃市场 ~8 个 → 80 次推理/秒 → ~107ms/s = 10.7% CPU。可接受。

特征 buffer push 是 O(1) deque 操作。get_feature_window 是 O(120) numpy 计算 ~50µs。

---

## 5. 配置

```yaml
strategy:
  lstm_filter:
    enabled: false              # 默认关闭，证据充足后开
    model_path: ml/lstm_v4_weights.pt
    scaler_path: ml/lstm_v4_scaler.pkl
    meta_path: ml/lstm_v4_meta.json
    min_conf: 0.70              # |p - 0.5| ≥ 0.20 才入场
    fallback_on_error: true     # 模型故障时放行，不阻塞交易
```

---

## 6. 部署 rollout 计划

### Phase 0 — 实现 + 影子模式（1-2 天）
- 写完 `LSTMSignalFilter` + `FeatureBuffer` + signal.py 集成
- 默认 `enabled: false`，但日志记录每次 prediction 的 `p_up` + `would_block`
- 跑 1-2 天：对比 LSTM 阴影决策 vs 规则信号实际表现
- **判定**：如果阴影决策的 acc 显著高于规则信号 acc → 开
- **不判定**：如果阴影决策跟规则信号差不多 → 暂不开，重新评估

### Phase 1 — 启用 + 小金额（3-5 天）
- `enabled: true`, `min_conf: 0.70`（保守）
- 监控：
  - LSTM_BLOCK_ENTRY 拦截率（期望 ~60%）
  - LSTM 通过的 trades 的 WR（期望 ≥ 60%）
  - 端到端延迟（不应超过 5ms）
- **判定**：周 WR ≥ 55% + 无系统性失败 → Phase 2

### Phase 2 — 优化阈值
- 如果 0.70 拦得太严（< 5 笔/天）→ 调 0.65
- 如果 0.70 拦不够 → 升 0.75（更严过滤）

### Phase 3 — 周期重训
- 每周 retrain on 7 天滚动窗口
- KS 漂移监控自动触发重训（KS > 0.10 任一特征）
- 用 `ml/ks_drift_monitor.py` 已有工具

---

## 7. 风险与回滚

| 风险 | 监控 | 回滚 |
|------|------|------|
| 推理 OOM / 崩溃 | logger 异常 | fallback_on_error=true 自动放行 |
| 端到端延迟超 5ms | log 延迟，告警 | config disable |
| LSTM 拦截后 acc 反而下降 | daily report 加 LSTM 拦截胜率 | config disable，回到纯规则 |
| KS 漂移导致模型失效 | KS 监控 | 重训 v5 / disable |

**红线**：连续 24h LSTM-allowed trades WR < 30% → 立即 disable。

---

## 8. 不做的事

- ❌ 不替代规则信号方向判定（LSTM 只是过滤器，不决定 UP/DOWN）
- ❌ 不在 compute_exit 里加 LSTM（出场仍用 HARD_SL + DD_TP + Entropy 持仓监控）
- ❌ 不动 D_KL / DD / vol_regime 等现有 gate（保留所有现有保护）
- ❌ 不接入 ARB / 1h 市场（只 5min/15min directional）

---

## 9. 验收指标

**Phase 0 影子模式（1-2 天）**：
- 收集 ≥ 20 个规则信号决策点
- 对比 LSTM 阴影 vs 规则信号 WR
- 期望：LSTM 阴影 WR ≥ 规则信号 WR + 10pp

**Phase 1 启用（3-5 天）**：
- ≥ 5 笔 LSTM 通过的 trade
- WR ≥ 55%
- 净 P&L ≥ 0
- 无 fallback 触发频率 > 5%

---

## 10. 实施分解

```
1. 写 FeatureBuffer + 单元测试       ~3h
2. 写 LSTMSignalFilter + 单元测试    ~2h
3. signal.py 集成（影子模式）        ~2h
4. main.py 注入依赖 + scan_loop push  ~1h
5. config.yaml + 部署                ~30min
6. Phase 0 观察 + 数据分析            1-2 天
7. Phase 1 启用 + 监控               3-5 天
```

总：纸面已完成。代码工作 ~9h，验证周期 1 周。

---

## 11. 与其他模块的关系

```
                          BTC tick + OB
                                │
                ┌───────────────┼───────────────┐
                ▼               ▼               ▼
        Lognormal FV        Chainlink        OBI 信号
                │               │               │
                └───────┬───────┴───────┬───────┘
                        ▼               ▼
                    规则信号融合 → direction (UP/DOWN)
                        │
        ┌───────────────┼───────────────┐
        ▼               ▼               ▼
       D_KL gate    DD gate    vol_regime  ← 现有过滤
        │               │               │
        └───────┬───────┴───────┬───────┘
                        ▼
                ★ LSTM v4 filter ★    ← 新增（最后一道入场过滤）
                        │
                        ▼
                       下单
```

LSTM 是**最后一道关**，所有现有规则 gate 通过后再问一次"LSTM 怎么看"。

---

## 12. 反馈循环

```
trades.csv → daily_report.sh 加 LSTM 拦截统计
           → ks_drift_monitor.py 每日跑特征漂移
           → 触发条件：
              - WR < 45% 5 天均值 → review LSTM 表现
              - KS > 0.10 任一特征 → retrain v5
              - p_up 校准漂移 (Brier > 0.30) → retrain
```
