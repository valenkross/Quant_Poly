# MiroFish 预测-edge 前瞻测试 (B 路径)

## 假设
在 Polymarket 事件/叙事市场上, **MiroFish(LLM agent 模拟)生成的预测能持续打败人群市价** —— 不是"市场校准错"(流动市场已证有效), 而是"更强的预测者能超越有效的人群价"。这是零售在预测市场唯一可持续的 edge 来源。

## 为什么用前瞻测试(不是回测)
MiroFish 用 LLM agent, **回测有 lookahead bias**(LLM 可能已"知道"已发生事件的结果)。所以只能**前瞻**: 对 open 市场用**当前可得信息**预测 → 记录 → 等结算 → 验证。

## 工作流
1. **基线**(已生成 `slate_2026-07-05.csv`): 17 个 open 事件市场, 记录了 2026-07-05 的市价(market_price_yes)、结算日、token。
2. **你跑 MiroFish**: 对每个市场, 用 MiroFish 生成 P(YES) 预测(0-1), 填入 `mirofish_forecast` 列。
   - 只用结算前可得的信息(MiroFish 的种子材料截止到今天)。
3. **等结算**: 到 resolution_date 后, 填 `outcome_yes`(1=YES赢, 0=NO赢)。我会用 Gamma 自动核对填充。
4. **我分析**(下方指标)。

## 分析指标(结算后)
- **① 可交易 edge(核心)**: 对 |mirofish − market| > 10pt 的"分歧单", 顺 MiroFish 方向下注, 看残差 EV = Σ(outcome − market_price)。**>0 且覆盖费(~2-4pt)= MiroFish 的分歧是赚钱的 = 真 edge。**
- **② Brier 分对比**: MiroFish 的 Brier(预测vs结果) vs 市场的 Brier(市价vs结果)。MiroFish 更低 = 更好的预测者。
- **③ 分歧方向命中率**: MiroFish 和市场分歧时, 谁更接近真相。

## 诚实的约束(必须认清)
- **17 个市场是 PILOT, 不是定论**。前瞻测试样本积累慢(等结算数周-数月), 17 个统计功效不足。
- **需要持续多批**(每周/每两周出新 slate 累积), 到 ~50-100 个已结算分歧单才有说服力。
- MiroFish 慢/贵(每次预测=上千 agent), 实际能跑几个决定批量。**建议先跑这 17 个里你觉得最有把握/MiroFish 最擅长的一批(比如 5-10 个)做 pilot, 跑通流程 + 拿早期信号。**

## 判定标准
- 若累积到足够样本, **分歧单残差 EV 稳定 >+3-4pt(覆盖费)** → MiroFish 有真 edge, 值得建自动化 + 上小额实盘;
- 若 ≈0 或负 → MiroFish 也打不过人群价, B 这条也证伪, 回到"收手"。

## 文件
- `slate_YYYY-MM-DD.csv`: 每批基线(市价快照 + 待填预测/结果)。
- 结算后我跑分析脚本, 出上述三个指标。
