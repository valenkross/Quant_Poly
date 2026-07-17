---
title: "How Quants Predict the Market's With Markov Models (Full Framework)量化分析师如何利用马尔可夫模型预测市场（完整框架）"
source: "https://x.com/horizon_trade_x/status/2072725382995075471"
author:
  - "[[@horizon_trade_x]]"
published: 2026-07-03
created: 2026-07-07
description: "We are going to break down how quant desks use a piece of 120 year-old math to know when the market is about to change character before the ..."
tags:
  - "clippings"
---
![Image](https://pbs.twimg.com/media/HMPG3OUXEAEK0BY?format=jpg&name=large)

We are going to break down how quant desks use a piece of 120 year-old math to know when the market is about to change character before the chart shows it & share the exact framework you can run on your own strategies today.我们将深入剖析量化交易部门如何利用一段已有 120 年历史的数学原理，在图表显示之前就预知市场即将发生的变化，并分享您可以立即在自己的策略中运行的确切框架。

Let's get straight to it….让我们直入主题……

> **Bookmark this.** We are the team behind Horizon, the first agentic trading platform: you type a trading strategy in plain English, backtest it in minutes, and deploy it live to your broker. Writing a regime condition into your strategy is a one-sentence job here. Currently in closed beta, launching publicly on July 15. Join the waitlist at [horizon.trade](https://horizon.trade/) or DM [@horizon\_trade\_x](https://x.com/@horizon_trade_x) for early access.**请收藏此页面。** 我们是 Horizo​​n 背后的团队，Horizo​​n 是首个智能交易平台：您只需用简单的英语输入交易策略，几分钟内即可完成回测，然后将其部署到您的经纪商平台。在这里，只需一句话即可将交易条件写入您的策略。目前处于封闭测试阶段，将于 7 月 15 日正式上线。请加入候补名单。 [horizo​​n.trade](https://horizon.trade/) 或私信 [@horizo​​n\_trade\_x](https://x.com/@horizon_trade_x) 提前体验。

## Here is the roadmap:以下是路线图：

- The prediction quants actually make预测量化指标实际做出的预测
- Markov chains and the state you cannot see马尔可夫链和你看不见的状态
- How desks run this on live money交易员如何在实盘交易中运行这个
- Where Horizon runs thisHorizo​​n 运行此程序的地方
- How traders get this wrong交易员是如何犯这个错误的

## The prediction quants actually make预测量化指标实际做出的预测

Let's kill the myth first, because it is the payoff of this whole framework. Nobody on a desk predicts tomorrow's price. The prediction that works is one level up: what state is the market in, and how likely is that state to change. Markets spend long stretches in recognizable characters: a quiet grind higher, a violent selloff, a directionless range, and each character rewards a completely different strategy. Read the state correctly and an ordinary strategy prints. Misread it and a brilliant strategy bleeds. The 120-year-old math is a machine for reading the state.我们首先要打破这个迷思，因为它是整个框架的核心所在。没有人能坐在办公桌前预测明天的价格。真正有效的预测需要更高层次的理解：市场处于什么状态，以及这种状态发生变化的可能性有多大。市场会在一些可识别的状态中停留很长时间：缓慢上涨、剧烈抛售、方向不明的区间震荡，每种状态都对应着截然不同的策略。正确解读市场状态，普通的策略也能盈利；误判，即使是高明的策略也会蒙受损失。这套有着120年历史的数学模型，正是解读市场状态的利器。

## Markov chains in plain terms马尔可夫链的简明解释

The math is Andrey Markov's, published in 1906, and his idea fits in one sentence: the probability of the next state depends only on the current state. Weather makes it intuitive. If today is sunny, there might be an 80% chance tomorrow is sunny and 20% it rains. If today rains, maybe 60% it rains again. Write those numbers in a small table, the transition matrix, and you can compute the long-run behaviour of the entire system from that table alone.这段数学公式出自安德烈·马尔可夫，发表于1906年。他的想法可以用一句话概括：下一个状态的概率仅取决于当前状态。天气可以直观地说明这一点。如果今天晴朗，明天可能有80%的概率晴朗，20%的概率下雨。如果今天下雨，明天可能有60%的概率再次下雨。把这些数字写在一个简单的表格里，也就是转移矩阵，你就可以仅凭这个表格计算出整个系统的长期行为。

Swap sunny and rainy for market regimes, trend, chop, panic, and two properties of fitted market models do the heavy lifting.用市场机制、趋势、波动、恐慌来代替晴天和雨天，拟合市场模型的两个属性就能发挥重要作用。

**Regimes are sticky.** The most likely next state is almost always the current state. Volatile markets tend to stay volatile, quiet markets tend to stay quiet. This is why volatility clusters, and it means today's regime carries real information about tomorrow.**市场机制具有粘性。** 最有可能的下一个状态几乎总是当前状态。波动剧烈的市场往往会持续波动，平静的市场往往会持续平静。这就是波动集中出现的原因，也意味着今天的市场机制蕴含着关于明天的真实信息。

**Transitions are asymmetric.** The daily probability of jumping from calm to panic is small, but the jump happens fast when it comes. The road back from panic to calm is a slow grind over weeks. The matrix captures this asymmetry as numbers, which is something a moving average will never give you.**情绪转变是不对称的。** 从平静到恐慌的每日概率很小，但一旦发生，转变速度却非常快。而从恐慌到平静的恢复过程则是一个持续数周的缓慢过程。矩阵以数字形式捕捉了这种不对称性，这是移动平均值永远无法提供的。

![Image](https://pbs.twimg.com/media/HMPJ2liXcAARS41?format=jpg&name=large)

sticky regimes

## The catch: you cannot see the state问题在于：你无法看到该状态

Weather is observable. Market regimes are hidden. Nobody rings a bell when trend turns into chop, and you only see the outputs: returns, volatility, volume.天气是可以观测的，市场机制却是隐藏的。当趋势转为震荡时，没有人会敲响警钟，你只能看到最终的结果：收益率、波动率和成交量。

![Image](https://pbs.twimg.com/media/HMPKCq8XYAAjoBJ?format=jpg&name=large)

The hidden state

This is where the Hidden Markov Model comes in, and it is the version desks actually run. An HMM assumes the true state is invisible and infers it from what you can observe. Feed it a return series, tell it how many regimes to look for, and it hands back two things: the transition matrix between the hidden states, and a live probability that the market sits in each state right now.这就是隐马尔可夫模型（HMM）的用武之地，也是交易员实际运行的版本。HMM 假设真实状态是不可见的，并根据可观察的数据进行推断。输入一个收益率序列，告诉它要寻找多少种状态，它会返回两个结果：隐藏状态之间的转移矩阵，以及市场当前处于每种状态的实时概率。

That probability updates every bar. Yesterday it read 85% quiet trend. Today, after a 4% down candle on rising volume, it reads 55%. The regime call flips days before your drawdown would have forced the same conclusion on you.

## How desks run this on live money

Almost nobody trades the HMM output directly. It runs as a layer on top of existing strategies, in three standard patterns.

**Switching.** Trend-following runs while the model reads a trending regime. When probability shifts toward chop, the trend book winds down and mean reversion takes over. Each strategy only ever trades the environment it was built for.

**Sizing.** Exposure scales with regime confidence. Full size at 90% probability of a favourable state, half at 60%, flat below that. The on-off decision becomes a smooth curve instead of a coin flip.

**Kill switch.** Some desks use it purely for risk. When the probability of the panic state crosses a threshold, gross exposure gets cut, regardless of what every individual signal says.

Look at the current tape, and you can see why this layer earns its keep. Bitcoin printed a 21-month low, bounced back above $60K, and the entire timeline is arguing about whether the regime has turned. A desk with a fitted HMM reads a probability while everyone else reads opinions.

## Where Horizon runs this

You do not need to fit an HMM yourself to trade this way. In Horizon, you describe the regime logic in plain English, and the backtest shows what it is worth. This is the entire input:

![Image](https://pbs.twimg.com/media/HMPLgF3WoAA3fqu?format=jpg&name=large)

The pair of runs below is real. A Donchian breakout on BTC that kept shorting into the long-term uptrend finished at -50.68%, with an 81% max drawdown and the short book alone bleeding $75,836

![Image](https://pbs.twimg.com/media/HMPKUGAWcAAnsZt?format=jpg&name=large)

The same idea rebuilt for its regime, long only with a volatility condition written as one sentence, finished at +41.15%. Reading the regime wrong was most of the difference, and the rebuild took minutes, without a line of code.

![Image](https://pbs.twimg.com/media/HMPKK23XMAAoVdu?format=jpg&name=large)

## How traders get this wrong

Three failure modes cover almost every blown implementation. Adding states: five regimes fit the past better than two and predict the future worse, so desks stop at two or three and validate out of sample. Expecting tops: an HMM needs several bars of evidence before probabilities move, so it will never sell the exact high, and its actual job is catching the transition weeks before your equity curve does. Fitting once: a model trained on 2020 to 2023 learned regimes shaped by zero rates, and without refitting on a rolling window the matrix goes stale. Respect those three, and a 120 year-old idea will read the market's character better than your feed does.

Thanks for reading.

> **Before you go.** We are the team behind Horizon, the first agentic trading platform: you type a trading strategy in plain English, backtest it in minutes, and deploy it live to your broker. The regime rebuild you saw above took one sentence and a few minutes here. Currently in closed beta, launching publicly on July 15. Join the waitlist at [horizon.trade](https://horizon.trade/) or DM [@horizon\_trade\_x](https://x.com/@horizon_trade_x) for early access.