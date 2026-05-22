# Ensemble 方案调研 — 2026-05-22

## 1. 为什么 Ensemble 可能解决问题

**根本症结**：单模型 + 1 天 val set → 每天对不同 regime 过拟合
- v_2026-05-19 val=5-18（下跌段） → 在 5-19 下跌表现好
- v_2026-05-21 val=5-19（反弹段） → 谦虚保守（T 拟合需要锐化）
- v_2026-05-22 val=5-20（震荡段） → 在 5-22 下跌段方向预测反

**Ensemble 假设**：N 个模型的预测平均 → 降低对单一 regime 的过拟合，方差↓ AUC↑

但**前提是模型够多样**（correlation < 0.85）。如果模型只是参数微调（同架构、同特征、相似训练数据），ensemble 几乎没用。

## 2. 三种 Ensemble 变体

| 变体 | 描述 | 工作量 |
|---|---|---|
| **A. Rolling-N 滑动**| 取最近 N 天模型，简单均值 / 加权均值 | 小（1-2 day） |
| **B. Regime-specific** | 训练 K 个 model 分别针对 trending/chop/凌晨/欧美时段 | 大（1-2 周） |
| **C. Bagging 同一天** | 同一天数据用不同 seed 训 N 个 → 减方差 | 中（3-5 天） |

**短期建议：先试 A**。已有 5+ 模型在磁盘上（v_2026-05-18 到 v_2026-05-22），零成本验证。

## 3. 方案 A 的 4 个聚合策略

设 N 个模型的 p_up 为 $p_1, p_2, ..., p_N$，每个模型已经做过自己的 T 软化。

| 策略 | 公式 | 说明 |
|---|---|---|
| **A1. Simple mean** | $\bar{p} = \frac{1}{N}\sum p_i$ | 最简单，方差正比 $1/N$ |
| **A2. AUC-weighted** | $\bar{p} = \sum w_i p_i$, $w_i \propto auc_i$ | 给好模型更高权重 |
| **A3. Recency-weighted** | $w_i = \alpha^{(N-i)}$, $\alpha=0.7$ | 新模型权重高 (recent regime 优先) |
| **A4. Log-odds mean** | $\bar{l} = \frac{1}{N}\sum \log(p_i/(1-p_i))$ | 在 logit 空间平均（更适合概率） |

**初步推荐**：A4 (log-odds mean) — 概率空间平均会偏向中性 (0.5)，logit 空间更稳。

## 4. 评估方法

### 阶段 0（30 分钟）：模型多样性检查
- 加载最近 5 个模型 (v_2026-05-18 到 v_2026-05-22)
- 用 5-22 验证集（5-21 数据）跑预测
- 计算 5x5 correlation matrix
- **判定**：
  - 相关系数 > 0.9 → ensemble 没用，放弃 A，考虑 B/C
  - 相关系数 0.7-0.9 → ensemble 有空间
  - 相关系数 < 0.7 → ensemble 大概率有效

### 阶段 1（2-3 小时）：离线回测
- 用 5-22 val set 评估：
  - 每个单模型 AUC / Brier / 分桶 WR
  - 4 种 ensemble 变体（A1-A4）AUC / Brier / 分桶 WR
- **判定**：ensemble best > 任意单模型 best + 2pp WR → 上生产

### 阶段 2（半天）：生产部署
- 修改 `lstm_inference.py`：加载多个模型 + 加权聚合
- `rolling_retrain.py`：新模型加入时自动加入 ensemble pool（最近 N 个）
- SHADOW 数据收集 ≥48h 后再决定 Step 3 trigger

## 5. 复杂度 vs 收益分析

| 维度 | 单模型 | Ensemble (A) |
|---|---|---|
| 启动加载时间 | 0.5s | 2-3s |
| 推理 latency | p95=1.3ms | ~3-5ms（N=5） |
| 内存 | ~200KB | ~1MB |
| 代码复杂度 | 当前 | +50 行 |
| 预期 AUC 提升 | baseline | +0.01-0.03 |
| 预期 WR 稳定性 | 高方差 | 显著降低 |

风险点：
- 多模型加载失败容错（个别模型损坏不应导致主进程崩）
- meta.json schema 变更
- ensemble 跟 chop gate 的交互（gate 不变）

## 6. 我推荐的执行路径

**先做阶段 0（30 分钟）**，判定 ensemble 是否值得做：

```python
# 伪代码 ensemble_eval.py
models = load_models(['v_2026-05-18', ..., 'v_2026-05-22'])
val_data = load_val_data('2026-05-21')  # 最新 val
preds = {m: m.predict(val_data.X) for m in models}
corr = correlation_matrix(preds)
print("Correlation matrix:")
print(corr)
# 如果所有相关 > 0.9 → 说明模型 essentially 一样，ensemble 无用
```

阶段 0 结果决定：
- **相关高（>0.9）**：放弃 A，考虑 B（regime-specific）或 C（bagging）— 需要更大工作量
- **相关中等（0.7-0.9）**：进阶段 1
- **相关低（<0.7）**：直接进阶段 2，部署 ensemble

## 7. 决策点

请你选：
- **(i) 我跑阶段 0**（30 分钟，看模型多样性）
- **(ii) 跳过阶段 0，直接跑阶段 0+1**（一次性 2-3h 看完整结果）
- **(iii) 暂停，先观察 v_2026-05-22 多 12-24h 数据再决定**
