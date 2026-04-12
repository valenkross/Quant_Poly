# @noisyb0y1 (Noisy) 的推文

**正文** 
> Article: The spread never lies. This is how we trade it and make $10,000 in a week 
> 
> You have at least 120 opportunities every day to make money on predict markets from platform mistakes but you're not doing it 
> 
> you'll understand how big players find these mistakes quickly analyze them and make more than $10,000 a week 
> 
> **Before we start – save this post and follow** 
> Every day we post alpha on Polymarket and more 

## Phase 1 – How predict markets create inefficiencies 

Some contracts can't live independently. 

例子: 
- “Will the Fed cut rates in March?” – 34% 
- “Will the Fed cut rates in June?” – 71% 

如果 3 月降息，6 月几乎也会降息。市场知道这一点，两个合约会一起移动。 
但新闻出现时，只有一个合约先反应，另一个没有，出现价差——这就是我们的机会。

## Phase 2 – Spurious correlation vs Cointegration 

同时增长的两个合约看起来有关联，但可能只是巧合——两者都因市场乐观而上涨，这是假关联。 
真正的关联表现为： 

```python
yt - β × xt = I(0)
``` 

如果在适当的比例下，两者的差分是平稳的（I(0)），则它们是 **协整** 的。出现偏离时会回归。

## Phase 3 – Finding β 

β 表示一个合约相对于另一个合约应移动的比例。 

```python
model = LinearRegression()
model.fit(price_B.reshape(-1,1), price_A)
beta = model.coef_[0]
spread = price_A - beta * price_B
``` 

β = 0.45 意味着：如果 6 月合约涨 10%，3 月合约应涨 4.5%。若仅涨 2%，就产生了价差。

## Phase 4 – Test: is the connection real? 

仅凭图表无法判断。**Engle‑Granger** 检验判断价差是否平稳。 

```python
score, pvalue, _ = coint(price_A, price_B)
# pvalue < 0.05 → 关联真实 → 交易
# pvalue > 0.05 → 仅是巧合 → 放弃
```

## Phase 5 – Z‑score: when to enter 

在真实关联的前提下，观察价差的 Z‑score。 

```python
z = (spread - mean) / std
``` 

Z = -2.4 表示 3 月合约相对于 6 月合约过于便宜 → 买入 3 月合约。

## Phase 6 – Gaussian Process: will it close? 

Z‑score 只能告诉我们价差存在，却无法预测何时收敛。 
**Gaussian Process (GP)** 为价差路径提供概率分布。 
- 宽置信区间 → 市场不确定，避免入场。 
- 窄区间且指向零 → GP 对收敛非常自信 → 入场。

## Phase 7 – Three conditions for a trade 

```text
1. coint pvalue < 0.05 ← 关联真实
2. |z| > 2.0 ← 价差足够大
3. GP 置信区间窄且指向零 ← 收敛概率高
```

只有三者同时满足时才执行。

## Phase 8 – Full system 

```python
score, pvalue, _ = coint(price_A, price_B)
beta = LinearRegression().fit(price_B.reshape(-1,1), price_A).coef_[0]
spread = price_A - beta * price_B
z = (spread - spread.mean()) / spread.std()
mean_pred, std_pred = gp.predict(X_pred, return_std=True)

if pvalue < 0.05 and abs(z[-1]) > 2.0 and std_pred[-1] < 0.5:
    buy(underpriced_contract)
```

- **协整** 找到配对 
- **Z‑score** 确定进场时机 
- **GP** 确认价差会收敛 

## Phase 9 – Final 

这不是在猜测利率涨跌，而是赌市场会纠正两个相关合约之间的定价错误，从而获利。很多玩家靠此策略每月赚 **$10k‑$20k**。

---

*如果觉得有价值，请关注并加入我的 Telegram 频道 → https://t.me/noisyclub01* 

**元信息** 
- **发布时间**：Thu Mar 26 09:40:22 +0000 2026 
- **原链接**：https://x.com/noisyb0y1/status/2037102348531597381 
- **点赞**：305 
- **转推**：22 
- **回复**：4