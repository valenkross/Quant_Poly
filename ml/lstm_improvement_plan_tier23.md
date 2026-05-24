# LSTM 改进计划 — Tier 2 & Tier 3 备忘

记录于 2026-05-24。Tier 1 正在执行中（详见 git commits）。
Tier 2/3 待 Tier 1 完成且证明有效后启动。

---

## Tier 1 进展跟踪（执行中）

| Day | 任务 | 状态 |
|---|---|---|
| 1 | Walk-forward T 拟合 | 🟡 进行中 |
| 2-3 | time-of-day + 多尺度 vol 特征 | ⏳ |
| 6-7 | cross-asset (ETH/SOL log_ret) | ⏳ |
| 9 | 延长 lookback 60s→120s | ⏳ |

预期总收益：conf≥0.75 WR 从 57% 拉到 65-72%

---

## Tier 2: 中等投入实质改善（1 周/项）

启动条件：Tier 1 后实战 WR ≥ 65% 但仍不到 75%

### T2.1 Bagging within day
**思路**：同一天数据用 K 个不同 seed 各训一个模型，inference 时平均。  
**期望**：减方差 +2-3pp WR，校准更稳。  
**工作量**：1 周  
**实现要点**：
- `rolling_retrain.py` 增加 `--seed` 参数，循环 K 次产 K 个 model
- 改 ensemble 加载逻辑：bagging models 都用 primary 标识
- consensus_min 提高到 K-out-of-K（同 seed 一致 = 高信号）
**风险**：训练时间 ×K（当前 9min × 5 = 45min，超过 cron buffer）→ 需并行训练或降 epoch

### T2.2 Class-balanced loss
**思路**：UP/DOWN 标签每天不平衡，BCE 默认权重相等导致模型偏向多数类。  
**期望**：修 DOWN 系统失败问题（19 笔 47% WR）。  
**工作量**：3 天  
**实现要点**：
- `rolling_retrain.py` 训练前统计 y_train UP/DOWN 比例
- 用 `pos_weight = N_neg / N_pos` 加权 BCE
- val_acc 监控两类分别准确率
**风险**：小数据量下加权可能 overfit minority class

### T2.3 Multi-task learning
**思路**：除了 p_up，同时输出 vol_regime（trending/chop/extreme）的 softmax。共享 LSTM backbone。  
**期望**：regime-aware 决策；shared representation 提升泛化。  
**工作量**：1 周  
**实现要点**：
- LSTM 输出层加 fork：fc1 (1→p_up) + fc2 (3→regime)
- Loss = BCE(p_up) + α × CE(regime)
- α 调参：0.1 起步
**风险**：regime label 怎么定义（需要历史 BTC vol 分类规则）

### T2.4 Per-market scaler
**思路**：当前 scaler 全市场共用。但不同市场（5min/15min/不同价位）的特征分布不同。  
**期望**：消除 cross-market 干扰。  
**工作量**：3 天  
**实现要点**：
- 训练时按 market_type 分组拟合 N 个 scaler
- 推理时按当前 market 类型选 scaler
**风险**：每个 scaler 训练样本变少；新市场 cold start

---

## Tier 3: 大投入架构升级（2-4 周/项）

启动条件：Tier 1 + Tier 2 后仍卡在 70% 上不去

### T3.1 Attention/Transformer 架构
**思路**：用 self-attention 替换 LSTM，更好捕捉长距离依赖。  
**期望**：可能 +5pp AUC，但小数据下容易 overfit。  
**工作量**：2-3 周  
**实现要点**：
- 2 层 Transformer encoder，d_model=64，nhead=4
- 输入：(120, 8) → positional encoding → encoder → mean pool → fc
- 训练 hyperparams 需重新搜（lr / warmup / dropout）
**风险**：参数量 ×5（~80K），3000 样本可能不够；推理 latency 增 3-5x

### T3.2 Conditional ensemble (regime router)
**思路**：训一个 regime classifier，根据 regime 路由到不同 specialty model。  
- Router: BTC vol/trend → regime label (trending_up/trending_down/chop/extreme)  
- Specialists: 每个 regime 一个 LSTM
**期望**：避免单模型对所有 regime 都 mediocre。  
**工作量**：3 周  
**实现要点**：
- 历史数据按 regime 切分子集
- 各子集训练 specialty model
- 推理：先 router 出 regime，再选 specialist
**风险**：每个 specialist 训练样本少；regime 切换瞬间不稳

### T3.3 CEX 订单流增强
**思路**：Polymarket OB 信息有限，接 Binance/Coinbase L2 + trade tick 作为新特征。  
**期望**：真正的"市场资金流"信号 — 大单 / 主动方向 / 大户持仓变化。  
**工作量**：2-3 周（数据接入 + 特征工程）  
**实现要点**：
- 新增 `src/data/cex_feed.py`：Binance WS L2 + agg trade
- 特征：1s/5s/30s OBI、large_order_ratio、buy_volume_ratio
- 共 5-8 个新特征
**风险**：Binance API 速率限制；数据存储增大（OB tick 几 GB/天）

### T3.4 Cox proportional hazards 模型
**思路**：从分类问题转生存分析。预测"BTC 何时穿越当前价 ±X bps"。  
**期望**：直接建模 time-to-event，比 binary outcome 信息量大。  
**工作量**：3-4 周（理论 + 实现）  
**实现要点**：
- 重新构建数据集：(features, time_to_event, event_observed)
- lifelines / pycox 库实现
- 推理：在 market resolution time 计算 P(event before T)
**风险**：实施难度大；training stability 需调试

---

## Tier 4: 战略转向（待 Tier 1-3 都做完且不够）

详见 `memory/postmortem_may24` (TBD) — 包括转 1h 市场、market making、mean reversion 等。

---

## How to use this plan

- Tier 2/3 项目**任何时候**都可以选择启动，不必按顺序
- 启动前 check：当前实战 WR + 哪些方面最弱
- 实现完后回到这里**勾选 + 写实战结果**
- 如果 Tier 1 已经达标（conf≥0.75 ≥ 75% WR）→ 直接进入 Step 3 实盘，不必跑 Tier 2/3
