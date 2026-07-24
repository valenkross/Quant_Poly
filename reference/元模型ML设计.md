# ML 元模型设计 — 滞后狙击器 Meta-Labeling

> 目标: 把当前"可解释规则版元模型"(ER 阈值)升级为机器学习版, 用 López de Prado Meta-Labeling 方法。
> 理论背景见 `学习笔记_量化文章研读.md` 附录A。创建 2026-07-23(Opus 量化角色)。
> **核心纪律: 141 单是极小样本, 这是"路线图"不是"现在就建"。每一阶段用验证 gate 下一阶段, shadow 先行, 绝不裸上实盘。**

---

## 0. 一句话定义
```
主模型(已有): move ≥ min_move → 方向(UP/DOWN)        [给 side]
元模型(要建): 环境特征 → P(这单会赢)                  [给 size/要不要下]
下注: size = base × f(P), 或 P<阈值 跳过。
```
元模型的训练标签 y = **主模型这单对不对**(WIN=1/LOSS=0), 不是涨跌。学的是更简单的问题。

---

## 1. 数据

### 标签 y(现成, 干净)
`logs/trades.csv` 的 lag_sniper 每单 outcome(WIN/LOSS)。当前 141 单, ~7-10/天增长。
- 注意: 这比 LSTM 的标签干净——是**真实盘结果**, 不是"持有到结算的 counterfactual"。

### 特征 X(全部入场时可算 = 领先, 无 look-ahead)
分三组, 优先用已验证的:

| 组 | 特征 | 来源 | 状态 |
|---|---|---|---|
| **regime** | ER60, ER30(效率比 \|净位移\|/\|路径\|) | regime_price_history.csv | ✅ 已验证(ER60<0.15→-EV) |
| **盘口(λ)** | bid_support(近端买盘), spread, depth3c, best_ask, best_size | ob_history 归档 | ✅ bid_support 已验证是崩盘预测因子 |
| **move** | move_pct, \|move_pct\|, elapsed_s | trade slug + 入场ts + 价格 | 待测 |
| **波动** | 短/长实现波动比, 近 5/15/30min BTC 收益 | 价格序列 | 待测 |
| **趋势对齐** | move 方向是否与近 30-60min 趋势同向 | 价格序列 | 待测(机制上关键) |
| **时间** | hour-of-day(UTC), 是否美/亚盘时段 | ts | 待测 |
| **主模型近态**(慎用) | 近 N 单滚动 WR | trades.csv | 滞后特征, 防泄漏 |

原则: **先用 3-5 个已验证/机制清晰的特征**(ER60, bid_support, move_pct, spread, trend_align), 不要一上来堆 15 个——小样本堆特征=必过拟合。

### 特征矩阵构建(离线 pipeline)
join 三源: trades.csv(标签+时间+方向) × regime_price_history.csv(ER) × ob_history 归档(盘口, 按 token+时间取入场时刻快照)。
= 复用现有 `lambda_backtest.py`(读OB) + `regime_backtest.py`(算ER) 的代码拼一个 `build_meta_dataset.py`。

---

## 2. 模型选择(关键: 匹配样本量)

**不用深度学习**。LSTM 是给序列+大样本的; 元模型是 ~10 特征的**表格二分类**, 样本几百级。深度学习必过拟合。

| 阶段样本 | 推荐模型 | 理由 |
|---|---|---|
| 141(现在) | **正则化 Logistic Regression** | 可解释、小样本稳、输出近似校准概率; 只够做 POC |
| 300-600(2-4周) | LogReg 或 **浅层 GBM**(LightGBM max_depth=2-3, n_estimators 小, 强正则) | 能抓非线性交互但仍防过拟合 |
| 1000+(1-2月) | GBM + 概率校准(Platt/Isotonic) | 才谈得上稳定 ML 版 |

输出: `P(win | X)` ∈ [0,1] = 元概率。

---

## 3. 验证(小样本下这步最重要)

1. **时序 walk-forward**(不是随机 CV)。复用 `ml/walkforward_may08.py` 模式。狙击单跨不同 5min 窗口, 泄漏低, 但仍按时间切(训练早、测试晚)。
   - López de Prado 的 purged/embargo 对我们用处小(样本近独立), 但时序切不可省。
2. **指标**: AUC(区分度) + Brier(校准) + **最重要: EV-by-decile**——按元概率分十档, 看实盘 EV 是否单调递增。ML 版价值就在这条曲线。
3. **必须打败 ER-only 基线**: 单特征 ER 规则已能 45%→63%。ML 版若不能在**样本外**显著超过它, 就不值得引入复杂度。这是硬门槛。
4. **经济合理性**: 特征重要性/系数方向必须讲得通(ER 高→更可能赢=正; spread 大→更可能亏=负)。方向反了=过拟合噪声。

---

## 4. 防过拟合护栏(n 小的头号风险)
- 特征数 ≤ 样本/20(141 单 → ≤7 特征)。
- 强正则(LogReg 用 L2/L1 + 小 C; GBM 用浅树+early stop+subsample)。
- 每个特征入模前先单变量看 EV 梯度(像 ER/bid_support 那样), 没梯度的不进。
- 样本外必须打败 ER 基线, 否则不上。
- **绝不用现在 141 单训练就上实盘。** 先攒数据。

---

## 5. 部署(复用现有 LSTM infra)

现有基础设施可直接套用:
- **训练产物**: `meta_model.pkl`(或 .pt)+ `meta_scaler.pkl` + `meta_meta.json` —— 同 lstm_v* 三件套。
- **serving**: 仿 `signal.py:set_lstm_filter` 写一个 `MetaModel` 类, 在 `order_manager.try_lag_snipe` 入口(或 main.py 狙击钩子)算特征→`predict_proba`。
- **shadow 模式先行**(照搬 LSTM shadow): 算元概率但**不改交易**, 只 log `[META_SHADOW] prob=X would_size=Y actual=WIN/LOSS`。跑 2-3 周, 对比预测 vs 实际(EV-by-decile 在实盘复现吗)。
- **drift 监控**: 复用 `ml/ks_drift_monitor.py`——特征分布漂移则告警(regime 变了模型要重训)。
- **live-vs-offline 校验**: 复用 `ml/verify_live_vs_offline.py`——实盘算的特征必须与离线一致(防 1h buffer warmup/CL 采样差异)。

### 上线后的两层活体架构
```
Primary: move ≥ min_move → 方向
Meta:    特征 → P(win) →
           P<0.40      → 跳过(砍 -EV)
           0.40-0.55   → 半仓
           P>0.55      → 满仓
         (连续版: size = base × clip(P/0.55, 0, 1.5) —— 遵文章"连续调节")
```
注意: 触及 `order_manager`/`main`(禁区), Opus 亲自实现 + python-reviewer + dry-run。

---

## 6. 与现有 LSTM 的关系(别混淆)
| | 现有 LSTM filter | 新 Meta 模型 |
|---|---|---|
| 服务对象 | 传统信号路径(exclusive=true 下**不参与狙击**) | 狙击器专属 |
| 预测 | 方向 P(up)(是"主模型") | P(狙击单会赢)(是"元模型") |
| 输入 | OB tick 序列 | 入场时环境标量特征 |
复用它的**训练/serving/shadow/drift infra**, 但是**两个独立模型**。

---

## 7. 分阶段路线图(每阶段 gate 下阶段)
- **Phase 0(现在, POC 已跑 2026-07-23)**: harvester 收 regime 价格; `/tmp/meta_poc.py` 用 136 单(95训/41测)拼 6 特征(ER60/ER30/|move|/elapsed/fill/trend_align)跑 LogReg + 时序切。
  - **结果(印证纪律)**: LogReg 测试 AUC=**0.409**(比随机差) vs ER60 单规则 AUC=0.492; ML **未超基线(-0.083)**。测试集下注 EV: ER60≥0.15 过滤 **+0.129** > ML P≥0.5 **-0.034**。
  - **系数经济合理**(已验证特征方向对): fill **-0.257**(付价高→更易亏✓)、ER60 **+0.230**、ER30 +0.159(趋势→更易赢✓); trend_align/|move|/elapsed 小且含噪。
  - **结论**: **136 单太小, 多特征 ML 过拟合, 样本外输给单条 ER 规则。当前最佳"元模型"就是 ER 阈值规则本身。** POC 证明: (a) pipeline 通、特征可算、方向合理; (b) 但**现在不该建 ML 版**——先攒数据。ER-only 规则是 Phase 1 前的 interim 元模型(正在前向验证)。
- **Phase 1(2-4 周, ~300-500 单)**: 正式训练 + walk-forward, 硬门槛=样本外超 ER 基线。
- **Phase 2(再 2-3 周)**: shadow 模式部署, 实盘验证 EV-by-decile。
- **Phase 3**: shadow 确认 → 激活连续 size 调节。

**当前动作**: Phase 0。数据在积累, 先把 pipeline 搭好, 不急着上。

---

## 8. ER 前向验证方案(预注册 — 2026-07-23 定, 不许事后改)
> interim 元模型(ER 阈值规则)的 Phase 1 门槛。**判据现在定死, 防三周后 p-hacking 自证。**

### 验证什么
假设(07-12~23 的 141 单**样本内**拟合): 入场时 ER60<0.15(震荡)→ 狙击单 **-EV**; ER60≥0.15(趋势)→ 强 **+EV**。
必须用**没参与拟合的新数据(07-24 起)**复现, 否则可能是这段行情的偶然。

### 数据机制(已部署, 零交易代码风险)
- `infra/harvest_regime_price.py`(cron 每日 01:30): system.log 增量提 1min CL 价 → `logs/regime_price_history.csv`(防轮转; 初次 38345 点)。
- `logs/trades.csv` 新增 lag_sniper 单。两者 join 给每新单算 ER60。

### 时点 & 算法
- **时点**: ~2-3 周后(**目标 2026-08-06 ~ 08-13**)。依据: 震荡单 ~55%, ~7-10 单/天 → ~4-5 个 <0.15 单/天, 攒够 **≥40-50 个 <0.15 单**才有统计力。
- **算法**: **原样跑** `regime_backtest.py`(同一 ER60 定义=开窗前 1h), 只喂 **07-24 起新单**。输出两桶 WR + 近似 EV。

### 预注册判据
| 维度 | 通过 ✅ | 失败 ❌ |
|---|---|---|
| 主判据: <0.15 桶 EV | 前向仍负(或显著低于 ≥0.15 桶) | ≈0 或转正 |
| WR 差(≥0.15 − <0.15) | 仍 ≥10pp(样本内 18pp) | 塌缩 <5pp |
| <0.15 桶 WR | 低于盈亏平衡(~46%) | 站上 50%+ |
| 稳健性 | 跨多日都差 | 集中某一两天 |

**铁律: 不许在前向数据上重调 0.15 阈值**——用拟合期定死的 0.15(和 0.12)。挪阈值=又一次过拟合, 验证作废。
> 补充(7-24): 全历史158单细分桶显示真分水岭≈0.20(<0.20掷硬币, 0.20-0.40=71%), 见学习笔记附录C。**但前向验证仍用预注册的0.15/0.12, 不许改成0.20**——0.20要用得等前向独立确认, 不能拿拟合期观察改判据。

### 决策树
- **通过** → 实现 ER regime 元层(连续: ER≥0.20 满仓 / 0.12-0.20 半仓 / <0.12 跳过)。触禁区, Opus 亲实现 + python-reviewer + dry-run。
- **失败** → 放弃 ER 过滤, 记"样本内假象", 防日后重复踩。
- **边缘**(方向对未达判据) → 延长收集 或 只砍最极端 <0.10。

### 防坑
1. 前向单都在 v2.0+$10 稳定版下产生(比拟合期跨多配置更干净)。
2. 前向用拟合那份代码 = **复现**非**再优化**。
3. 与 ML 版共用同一批前向数据(ER 验证=Phase 1 门槛, 同时也是 ML 攒样本), 不重复劳动。
