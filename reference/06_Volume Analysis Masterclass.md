---
title: "Volume Analysis Masterclass"
source: "https://x.com/KoroushAK/status/2011442735727976456"
author:
  - "[[@KoroushAK]]"
published: 2026-01-14
created: 2026-07-24
description: "You've been taught the wrong way to use volume.I've analyzed volume across 10,000+ trades. Built systems. Tested patterns. Watched traders m..."
tags:
  - "clippings"
---
![Image](https://pbs.twimg.com/media/G-h4hbLbQAA_aep?format=jpg&name=large)

## You've been taught the wrong way to use volume.

I've analyzed volume across 10,000+ trades. Built systems. Tested patterns. Watched traders make this exact mistake over and over, not because they're stupid, but because volume is the most misunderstood indicator in trading.

Today I'm giving you the complete system.

By the end, you'll know:

- **What volume actually measures** (and why everything else you've heard is wrong)
- The **one filter** that separates tradeable coins from slippage traps
- **Three patterns** that tell you exactly when your edge is active

Let's start by breaking down how you currently see volume.

# Lesson 1: What Volume Actually Is

I tell new traders to delete every indicator on their charts EXCEPT volume.

Here’s why.

**Most indicators are useless.**

Not intentionally, they just can't tell you anything new. Moving averages, RSI, ATR; **they're all calculated from price**. They take what you already see on your chart and show it to you differently.

A 7-period moving average is just the average close of the last 7 candles. You could calculate it yourself. The indicator acts only as a visual aid.

![Image](https://pbs.twimg.com/media/G-YuwZHbUAE5FO1?format=jpg&name=large)

Volume is different.

Volume doesn't come from price. It counts how many contracts changed hands during a timeframe.

![Image](https://pbs.twimg.com/media/G-YvbrHb0AA8KZK?format=jpg&name=large)

If volume shows **“2.05K” on a 1-minute candle**, that means **approximately 2,000 coins were exchanged during that minute**.

Now, let’s be precise about what exchanged hands means.

## The Pear Trading Example

- **Koroush, the humble pear trader, wants to sell 5 pears.**
- For his trade to execute, he needs a buyer.
- **Sam wants to buy 5 pears from Koroush.**
- They agree on a price.
- They trade.

What's the volume?

Most traders say 10. 5 bought + 5 sold

Wrong... **Volume = 5**

Every transaction has one buyer and one seller that creates one exchange.

There are never "more buys than sells."

## Misconception #1: Volume Bar Colors Mean Something

**The myth:** "Green bars are buy volume. Red bars are sell volume." **The reality:** Colors are purely aesthetic.

![Image](https://pbs.twimg.com/media/G-YvtQ1aYAAiMR6?format=png&name=large)

Green means the price went up during that candle. Red means price went down.

You cannot see "market buys" vs "market sells" in standard volume indicators.

Traders who believe the color myth invent narratives. They see three green bars and think "buyers are in control"

They enter long. Price reverses. They blame the market.

**Real Example:**

![Image](https://pbs.twimg.com/media/G-YwEOBbcAAk8KH?format=png&name=large)

**The idea:** A student saw large green volume bars before their entry. Entered long expecting continuation. Cut early (good risk management).

**What they missed:** the overall volume trend was flat. Not increasing. Flat volume signals exhaustion, not accumulation. (more on this later)

**The fix:** Ignore color. Focus on pattern increasing, decreasing, or flat. **Result:** This student's reversal trade accuracy improved significantly.

## Misconception #2: Large Volume = Large Candle

It's normal to see large volume with a small candle. Here's why.

![Image](https://pbs.twimg.com/media/G-cug_vbsAAw0ba?format=png&name=large)

Imagine $2M in market buys hitting a $5M limit sell wall.

Volume is large ($2M executed). But price barely moves, the buys only ate through part of the wall.

This is absorption.

![Image](https://pbs.twimg.com/media/G-dOvUlbQAAiaaS?format=jpg&name=large)

The trader with the $5M sell wall? On-side. Position held. The trader who bought $2M? Off-side. Price didn't move in their favor.

Volume tells you about activity. It does not predict price movement.

## 🎓Lesson 1 Summary

- Volume is a counting indicator measuring total contracts exchanged.
- Colors are aesthetic noise.
- Large volume doesn't mean large candles

But knowing what volume is doesn't tell you where to use it.

That requires a filter.

If you are enjoying this article, you can access more education like it for free in my telegram, [link here](https://go.koroushak.io/full_library) 👈

# Lesson 2: The Liquidity Gate

You understand volume measures participation. Now you need to know which coins have enough participation to trade, before slippage destroys your edge.

## The Problem With Raw Volume

Default volume shows contracts traded. Not USD value.

A coin at $0.50 with 1M contracts = $500K USD volume. A coin at $50 with 10K contracts = $500K USD volume.

Raw numbers (1M vs 10K) look completely different. Actual liquidity is identical.

This is why raw volume lies.

**The Solution: VolUSD**

Open TradingView. Click on indicators. Search "VolUSD" by niceboomer. Set MA length to 60.

![Image](https://pbs.twimg.com/media/G-cvFKJbYAAMTbY?format=jpg&name=large)

Now you see volume in USD terms with a blue average line.

## The $100K Rule

Only trade coins with at least $100,000 average VolUSD per 1-minute candle on Binance.

![Image](https://pbs.twimg.com/media/G-cvXrTasAA0WcS?format=jpg&name=large)

Check the blue MA line. Above $100K = tradeable. Below $100K = do not trade. Regardless of how perfect the setup looks.

Why $100K?

- Sufficient order book depth for clean execution
- Enough participants for follow-through
- Reduced risk of getting stuck with no exit liquidity

Why Binance? Market leader for altcoin perpetual futures volume.

Use it as your reference even if executing elsewhere.

## Why Slippage Destroys Edge

Here's the math that changed how I filter trades.

You have a strategy: 55% win rate, 1.5:1 R:R. Expected value: +$50 per trade.

**Without the liquidity filter:**

- Entry slips 0.3%.
- Stop slips 0.5%.
- Target slips 0.2%.
- Total slippage: ~1% of position = $10 on $1,000 risk.

**Your +$50 EV becomes +$40 EV** ‼️

Over 100 trades, you've lost $1,000 to slippage alone. A 20% reduction in edge, from an invisible tax you never saw.

**With the liquidity filter:** Only trade above $100K VolUSD. Slippage drops to 0.1-0.2%. Edge remains intact.

Slippage is not a minor inefficiency. It's a systematic drain on every statistical advantage you've built.

The liquidity filter is non-negotiable.

## 🎓 Lesson 2 Summary - The Liquidity Gate

- Raw volume is misleading because it shows **contracts, not USD liquidity.**
- Use **VolUSD (60 MA)** to measure real dollar participation.
- Only trade coins with [$100K+](https://x.com/search?q=%24100K%2B&src=cashtag_click) **average VolUSD per 1-minute candle on Binance.**
- Above $100K = tradeable. Below $100K = skip (with no exceptions).
- This filter protects execution quality and prevents slippage from eroding your edge.

Liquidity is the first filter. Only liquid coins deserve your attention.

## ✍️Your Assignment

Open 10 random Binance perpetual charts on the 1-minute timeframe. Add VolUSD with 60-period MA.

For each, record:

1. Average VolUSD
2. Meets $100K threshold?
3. Would you trade this coin on liquidity alone?

You should be able to filter in under 10 seconds per chart.

Now you have liquid coins. The final question: which volume pattern tells you to enter?

# Lesson 3: The Three Patterns

You’ve filtered for liquid coins. Now you need to know if the current volume pattern activates your edge or tells you to stand aside.

## Two Trading Styles

![Image](https://pbs.twimg.com/media/G-cy3mhacAAKnLr?format=jpg&name=large)

**Momentum Trading:**

- Betting price breaks through and continues
- Want follow-through, expansion, increasing participation
- Example: Buying breakout above resistance

**Mean Reversion Trading:**

- Betting price bounces or reverses from level
- Want exhaustion, contraction, decreasing participation
- Example: Shorting into resistance

💥**Critical insight:** Best momentum trades are worst mean reversion trades, and vice versa.

**Your job:** identify which environment you’re in.

## Pattern 1: Increasing Volume

![Image](https://pbs.twimg.com/media/G-czNcua0AAuSx_?format=jpg&name=large)

Consecutive volume bars growing in size.

**What it means:** Participation expanding. More traders entering. Interest building.

**For momentum traders:** ✅ This is your signal. **For mean reversion traders:** ❌ Stand aside.

Why momentum works here:

- More participants entering after you = fuel
- Trapped counter-traders forced to exit = more fuel
- Increasing volume creates accelerating price movement

**Real Example:**

![Image](https://pbs.twimg.com/media/G-c0fqlaMAA-lKE?format=png&name=large)

On the left side of the chart, volume is flat. As price approaches the first resistance level, volume shows a significant uptick.

Remember, ignore whether bars are red or green. The pattern is what matters: consistently increasing volume. This is the continuation signal.

## Pattern 2: Flat Volume

![Image](https://pbs.twimg.com/media/G-dUzpqawAAMFk2?format=jpg&name=large)

**Definition:** Volume bars neither increasing nor decreasing

**What it means:** Participation stagnant, market in equilibrium, no clear bias

**For momentum traders:** ❌ Stand aside. **For mean reversion traders:** ✅ This confirms your environment.

**Why momentum dies here:**

- Fewer participants entering = no follow-through
- Impatience builds = exits create counter-pressure
- Continuation fails without fresh fuel

Flat volume confirms the market isn't transitioning to a trending state. **Mean reversion traders operate best in this environment.**

**Real Example:**

![Image](https://pbs.twimg.com/media/G-h6oHBbcAAOax7?format=png&name=large)

Volume was flat before the spike appeared. Yes, it technically increases during the spike but we dismiss this. A sudden burst is likely one participant (or a small group) spreading market buys over time instead of hitting with one order. The underlying trend was flat. Mean reversion edge was active.

## Pattern 3: Volume Spike + Price Spike

![Image](https://pbs.twimg.com/media/G-h7b-IasAERAFy?format=jpg&name=large)

**Definition:** Sudden, sharp increase in volume paired with sharp price move

**What it means:** Climactic activity, surge of participants entering at extreme, marks exhaustion

**For momentum traders:** ❌ You're late. Stand aside. **For mean reversion traders:** ✅ This is your signal.

**Why reversals work here:**

- Trapped traders entered at the worst possible time
- The sudden burst marks the end of the move, not the beginning
- Large limit orders at the extreme absorb continuation attempts

**Important:** Volume spike without price spike is less reliable. The combination of both creates high-probability reversal setups.

**Real Example:**

![Image](https://pbs.twimg.com/media/G_A_YnvXAAAjw0I?format=png&name=large)

Totally flat volume followed by a huge spike: Accompanied by a large candle spike. This is the exact location where price mean reverts and presents a short opportunity with close to zero drawdown.

## 🎓Lesson 3 Summary

- **Increasing volume** → Momentum edge active
- **Flat volume** → Mean reversion edge active
- **Spike + spike** → Reversal setup

Fully systematised.

## What Happens Next

The next time you look at a chart, you'll see something different. No longer a useless indicator at the bottom of your chart.

But an actionable tool you can use to trade with and filter assets.

If you benefited from this article and want access to more articles like it

I have a full library in my telegram, [link here](https://go.koroushak.io/full_library).

## ✍️Your Final Assignment

Review your last 5 trades. For each one:

1. What was volume doing when you entered?
2. Did the pattern match your trade style?
3. Did you treat volume as predictive instead of descriptive?

Find the trade where you misread it.

That's the trade that teaches you.

# 🎓 Final Summary

**Lesson 1: What Volume Actually Is**

- Volume measures how many contracts were exchanged, not buying or selling pressure.
- Candle colors are aesthetic noise and do not represent order flow.
- Large volume does not guarantee large price movement - it often signals absorption.

**Lesson 2: The Liquidity Gate**

- Raw volume is misleading because it ignores USD value.
- Use VolUSD (60 MA) to measure real dollar participation.
- Only trade coins with [$100K+](https://x.com/search?q=%24100K%2B&src=cashtag_click) average VolUSD per 1-minute candle on Binance.

**Lesson 3: The Three Patterns**

- Increasing volume → Momentum edge active.
- Flat volume → Mean reversion edge active.
- Volume spike + price spike → Reversal setup.

Volume is not a prediction tool. It’s a system for filtering liquidity and identifying which edge is active.

Thanks for making it to the end of my article. I appreciate your attention.

Bookmark and revisit this article.

I'll see you for the next one.

Good luck.

# Further Study

## ZCT Support and Resistance

> Jan 7