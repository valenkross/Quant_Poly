---
title: "The 2-Model Volatility Strategy That Rotates as Volatility Changes"
source: "https://x.com/QuantifiedStrat/status/2079634757764501640"
author:
  - "[[@QuantifiedStrat]]"
published: 2026-07-22
created: 2026-07-23
description: "Most volatility strategies rely on a single signal. This one takes a different approach.Instead of always following one model, it combines t..."
tags:
  - "clippings"
---
![Image](https://pbs.twimg.com/media/HNwLNOfXUAAwdLF?format=jpg&name=large)

Most volatility strategies rely on a single signal. This one takes a different approach.

Instead of always following one model, it combines two separate models that decide whether to hold a short-volatility ETF or rotate into a long-volatility ETF when market conditions deteriorate.

The goal is not to predict market crashes, but to adapt exposure as volatility conditions change while seeking to reduce losses during turbulent markets.

## How the 2-Model Volatility Strategy Works

The strategy uses two layers of decision-making. The primary model evaluates the shape of the VIX futures term structure, a commonly used measure of market expectations for future volatility.

When the model identifies favorable conditions, it holds a short-volatility ETF (SVOL). When conditions become unfavorable, it rotates into a long-volatility ETF (VIXY).

A second "meta model" sits on top of the primary model. Rather than looking directly at the market, it evaluates whether the primary model itself is performing well.

If the primary model enters a weak period, the meta model can override its signals and change the portfolio allocation.

This creates a dynamic framework that attempts to respond not only to changing market conditions but also to changes in the effectiveness of the underlying strategy.

![Image](https://pbs.twimg.com/media/HNwI9WEXsAA6aWM?format=png&name=large)

## Backtest Results of the Volatility Rotation Strategy

The authors tested the strategy on historical data covering multiple market environments, including periods of elevated volatility.

According to the paper, the two-model approach produced higher risk-adjusted returns than using the primary model alone.

It also reduced drawdowns and improved the consistency of performance across different market regimes.

![Image](https://pbs.twimg.com/media/HNwIAZ7WUAA3MK1?format=png&name=large)

An important point is that the strategy does **not** claim to forecast market crashes. Instead, it attempts to rotate exposure as volatility conditions evolve.

The added meta model estimates how likely the primary model is to be correct.

When confidence is low, it reduces directional exposure by allocating equally between SVOL and VIXY instead of fully following the primary signal.

Like all quantitative strategies, these results are based on historical testing. Future performance may differ, especially if market structure or volatility dynamics change.

![Image](https://pbs.twimg.com/media/HNwILY4WAAAsnKd?format=png&name=large)

The study provides an interesting example of how adding a second decision layer can improve a systematic trading strategy.

Rather than relying on a single model, the paper combines a volatility timing model, a meta model that evaluates the primary signal, and a trend-following allocation for unused capital.

Together, these components create a more adaptive approach to managing volatility exposure.

Source: Sheikh Sadik (SSRN) [https://papers.ssrn.com/sol3/papers.cfm?abstract\_id=4666899](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=4666899)