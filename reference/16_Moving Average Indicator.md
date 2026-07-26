---
title: "Moving Average Indicator"
source: "https://x.com/KoroushAK/status/2029183810596946412"
author:
  - "[[@KoroushAK]]"
published: 2026-03-04
created: 2026-07-26
description: "One of the most profitable indicators I've used in my 9 years of trading.Full guide below with real examples, not just theory.What you’ll ha..."
tags:
  - "clippings"
---
![Image](https://pbs.twimg.com/media/HIxuafEXQAA1Bey?format=jpg&name=large)

One of the most profitable indicators I've used in my 9 years of trading.

Full guide below with real examples, not just theory.

What you’ll have when you’re done here:

- **Lesson 1:** Market Conditions
- **Lesson 2:** Setting Up the 30 SMMA and Reading Crossovers
- **Lesson 3:** Classifying Momentum Conditions
- **Lesson 4:** Classifying Mean Reversion Conditions

Let's begin:

# Lesson 1: Market Conditions

**Every strategy has an environment where it thrives and an environment where it bleeds**.

- A momentum trade in a choppy range gets stopped out.
- A mean reversion trade in a clean trend gets run over.

The main problem is that “conditions” feel subjective.

**After reading this, you will be able to classify any chart as ideal, average, or poor conditions for your trading style.**

First, let's understand the tool that enables classification:

## Moving Averages

**Raw price action is noisy.**

Two traders can look at the same chart and disagree about whether it’s trending or choppy.

**A moving average solves this by compressing recent price history into a single line.**

More specifically, we focus on the **30SMMA.**

## Why 30 Specifically?

![Image](https://pbs.twimg.com/media/HCLURIkXQAErQJH?format=jpg&name=large)

**After testing multiple periods, 30 provides the best balance between responsiveness and stability.**

- **Shorter periods** (like 7) react too quickly and create noise in the indicator itself.
- **Longer periods** (like 100) react too slowly and miss changes in conditions.

**The 30MA sits in the middle**. It paints a clear picture of when trends start, flatten, and reverse, without overreacting to every candle.

## How does the 30SMMA work?

The 30 Smoothed Moving Average (30 SMMA) calculates the average closing price of the last 30 candles.

> It takes the close of each of those 30 candles, adds them together, and divides by 30

The result is a single point on the chart.

As each new candle closes, the oldest candle drops off, and the newest one enters the calculation.

This creates a continuously updating line.

The 30MA **uses only price data in its formula.**

![Image](https://pbs.twimg.com/media/HCLRZk8WMAE8ti5?format=jpg&name=large)

The 30MA is a price-derived indicator.

This distinguishes it from counting indicators like volume or open interest, which measure market activity independent of price.

## What the 30MA Shows You

**The 30MA filters short-term noise and reveals the general direction of price.**

![Image](https://pbs.twimg.com/media/HCLRjfBasAAZLuh?format=jpg&name=large)

**Think of it like viewing a river from a helicopter instead of standing in it:**

- While standing in the river, every ripple feels significant.
- From above, you see only the overall direction of flow.
- The MA smooths out the ripples so you can see where the price is generally heading.

## What does the "30" mean?

The “30” means 30 candles, but what those candles represent depends on your chart timeframe.

- **On a 1-minute chart**, the 30MA shows the average price over the **last 30 minutes.**
- **On a 1-hour chart**, the same indicator shows the average price over the **last 30 hours.**

The calculation is identical, but the timeframe changes what those 30 candles represent.

![Image](https://pbs.twimg.com/media/HCLSiB2XAAEYERy?format=jpg&name=large)

## The Three MA Directions

In its simplest form, the 30MA shows you the smoothed price direction. There are only three possibilities:

- **Upward:** The line slopes up. Price has generally been rising.
- **Sideways:** The line is flat or nearly flat. No clear direction.
- **Downward**: The line slopes down. Price has generally been falling.

![Image](https://pbs.twimg.com/media/HCLSnc6XkAE5eV5?format=jpg&name=large)

**Common mistake:** Many traders expect the MA to tell them where price will go next.

**It won’t.**

The MA only summarises what already happened.

## Lesson 1 Summary🎓

- The 30MA averages the last 30 candle closes, giving you a smoothed view of recent price direction.
- Your timeframe changes its meaning. 30 candles on a 1-minute chart cover 30 minutes. On a 1-hour chart, 30 hours.
- It shows where the price has been, not where it’s going. Use it to assess conditions and not to predict outcomes.

# Lesson 2: Setting Up the 30 SMMA and Reading Crossovers

You now understand what the 30MA is and why it matters.

**Next, we will cover:**

1. How to configure it correctly on TradingView
2. How to count crossovers, the specific measurement you’ll use to classify conditions in Lessons 3 and 4

By the end, you will be able to set up the 30 SMMA with the correct settings and count crossovers on any chart using standardised rules.

## Follow these steps exactly for the Setup:

1. Click the “Indicators” button on TradingView.
2. Search for “SMMA.”
3. Select “Smoothed Moving Average” and add it to your chart.
4. Click the settings gear icon on the indicator.
5. Change “Length” from the default to 30.
6. Verify “Source” is set to Close.
7. Verify “Timeframe” is set to Chart (not a fixed timeframe).
8. Click OK.

<video preload="none" tabindex="-1" playsinline="" aria-label="Embedded video" poster="https://pbs.twimg.com/amplify_video_thumb/2028478958950318080/img/S97V0r9nrMgNKUfR.jpg" style="width: 100%; height: 100%; position: absolute; background-color: black; top: 0%; left: 0%; transform: rotate(0deg) scale(1.005);"><source type="video/mp4"></video>

![](https://pbs.twimg.com/amplify_video_thumb/2028478958950318080/img/S97V0r9nrMgNKUfR.jpg?name=large)

**Remember:** Always verify length = 30 after adding the indicator. This setting is "7" by default, and using this will change your MA.

Now that your MA is setup, let's explore what it's behaviour means:

## What Is a Crossover?

**A crossover occurs when price moves from one side of the 30MA to the other.**

- If price is above the MA and moves below it, that’s one crossover.
- If price then moves back above, that’s another.

![Image](https://pbs.twimg.com/media/HCLVJe_bkAAxEz1?format=jpg&name=large)

Each yellow circle represents one crossover. The total count on this chart is three.

**Crossovers matter because they measure how much price is fighting the MA versus respecting it**.

- A low count means price is staying on one side. One group (buyers or sellers) is in control.
- A high count means price keeps switching sides. Neither group has control.

That distinction is the foundation of the classification system you’ll learn next.

## Cross Counting Rules

These rules ensure every trader counts crossovers the same way:

1. **Dwell time matters.** If price crosses the MA and stays on the other side for 10 or more minutes, count it as a full cross, even if the move looks small. Brief touches that immediately reverse still count too.
2. **Start counting after structure breaks, not during consolidation.** When price is moving sideways in a tight range, it will naturally cross the MA repeatedly. These crosses don’t tell you anything useful. Begin your count **only after** price breaks out of the consolidation and starts trending.

## Visual Marking System

When analysing charts, **use a highlighter tool** to mark each crossover point.

This makes your count verifiable and helps you spot patterns. Yellow highlights or circles work well.

## Lesson 2 Summary🎓

- **Correct MA settings are non-negotiable.** Use these on TradingView: Length: 30, Source: close, Timeframe: chart-based.
- **Start counting after structure breaks** and not during consolidation. Ignore crosses during sideways consolidation.

## Action Step✍️:

1. **Open TradingView and add a moving average.**

Watch how the line’s slope changes as you scroll through different periods of price action. Notice how it lags behind actual price turns. That lag is a feature, not a bug. It filters out the noise you don’t need.

**2\. Practice counting crossovers.**

Open a chart and mark each crossover you see with a yellow circle or highlighter, then count them up.

You’ll use that number in the next two lessons:

# Lesson 3: Classifying Momentum Conditions

**You can now count crossovers and identify MA direction.**

Next, let's combine the two to classify whether conditions are ideal, average, or poor for momentum trades.

This will finally let you look at a chart and determine if your momentum strategy will make money on it or not.

## The Core Logic🧠

**Momentum trading means trading with the trend.** You’re betting that price will continue in its current direction.

For this to work, you need two things:

- **A clear trend** (the MA slopes in one direction).
- **Minimal back-and-forth** (price stays on one side of the MA).

**👉****Fewer crossovers** means one side (buyers or sellers) is clearly winning.

**👉****More crossovers** mean price keeps switching sides and neither side has control.

**Remember:** A trending MA confirms that direction exists and a sideways MA means there’s no trend to ride.

## The Crossover Count

Your first input is how many times price crossed the 30MA since the last structure break.

![Image](https://pbs.twimg.com/media/HCLW2yLXUAsImtR?format=jpg&name=large)

This count is only one-half of the classification.

The other half is the **direction of the MA.**

Look at the 30MA line itself.

Is it:

- **Trending:** Sloping upward or downward. Price is moving directionally.
- **Sideways**: Flat or nearly flat. No clear direction.

![Image](https://pbs.twimg.com/media/HCLW_uMXUAEb1hO?format=jpg&name=large)

You need both pieces of information (cross count + MA direction) to classify conditions.

## The Momentum Spectrum

**Before looking at the full table, understand the spectrum.**

Conditions range from best to worst for momentum based on both variables together.

<video preload="auto" tabindex="-1" playsinline="" aria-label="Embedded video" poster="https://pbs.twimg.com/tweet_video_thumb/HCLXNZdaUAAwi7d.jpg" src="https://video.twimg.com/tweet_video/HCLXNZdaUAAwi7d.mp4" type="video/mp4" style="width: 100%; height: 100%; position: absolute; background-color: black; top: 0%; left: 0%; transform: rotate(0deg) scale(1.005);"></video>

![](https://pbs.twimg.com/tweet_video_thumb/HCLXNZdaUAAwi7d.jpg?name=large)

GIF

The further right you go, the worse the conditions are for momentum.

Use this spectrum the next time you're trying to "**grade**" the conditions of your momentum setup.

## The Momentum Classification Table

Combine your cross count with the MA direction:

![Image](https://pbs.twimg.com/media/HCLXl0GXUAQzZpQ?format=jpg&name=large)

**Notice two patterns:**

- **Sideways MA = automatically poor for momentum.** If there’s no trend, there’s nothing to ride. It doesn’t matter how few crosses there are.
- **7+ crosses = automatically poor for momentum.** Too much back-and-forth means the trend isn’t clean enough to trade with confidence.

## Why Each Classification Makes Sense

- **Ideal (0-3 crosses, trending MA):** This looks like a slow, grindy staircase where each leg behaves similarly. Price is staying on one side of the MA while the MA slopes in a clear direction. Momentum trades have the highest probability here✅
- **Average (4-6 crosses, trending MA):** There’s a trend, but it’s not perfectly clean. Some back-and-forth is happening. Momentum trades can still work, but expect tighter management✍️
- **Poor (sideways MA or 7+ crosses):** Either there’s no trend to ride, or the trend is so choppy that momentum entries will get stopped out repeatedly. Avoid momentum trades in these conditions❌

## How to Use This

Before taking any momentum trade:

1. Add the 30MA to your chart.
2. Identify where the current trend started (structure break from consolidation).
3. Count crossovers from that point to now.
4. Check MA direction (trending or sideways).
5. Classify using the table above.
6. If conditions are poor, skip the trade or look for a different setup.

## Momentum Trade Examples

**Ideal Conditions:**

- Price stays predominantly on one side of the 30MA.
- The MA slopes clearly in one direction.
- Crossover count is low.

![Image](https://pbs.twimg.com/media/HCLX8QKXUAIDgcl?format=jpg&name=large)

This is where momentum trades thrive✅

**Average Conditions:**

- There’s still a trend, but you can see more interaction with the MA and more crosses.
- Momentum trades can work here, but require more patience and tighter management.

![Image](https://pbs.twimg.com/media/HCLYHoXW0AA3d4P?format=jpg&name=large)

**Poor Conditions:**

- Price crosses the MA constantly while the MA is flat.
- Neither buyers nor sellers have control. Momentum trades in these conditions will get chopped up.

![Image](https://pbs.twimg.com/media/HCLYSd7aIAAgayG?format=jpg&name=large)

## Common mistakes to avoid with Momentum trades

1. **Taking momentum trades when the MA is sideways.** You might see a “breakout” and jump in, but without a trending MA, you’re trading into range-bound conditions. **Do this instead:** Confirm the MA is sloping in your trade direction before entering.
2. **Ignoring repeated rejections at highs or lows.** If price keeps failing to break through a level, that’s a sign of choppy conditions, even if your cross count looks okay. **Do this instead:** Combine cross-counting with visual assessment. Repeated rejections signal mean reversion conditions, not momentum.
3. **Forcing momentum trades in 7+ cross environments because you “see a trend.”** High cross counts mean the trend isn’t clean. Your edge is diminished. **Do this instead:** Accept that some trends aren’t tradable with momentum strategies. Wait for cleaner conditions or switch to mean reversion.

## Lesson 3 Summary🎓

- **Momentum trades need a trending MA + low crosses**. One side must be clearly winning with minimal back-and-forth for high-quality momentum trades.
- **Sideways MA = automatic skip for momentum** because no trend means nothing to ride.
- **7+ crosses = automatic skip for momentum.** Too much chop will destroy your momentum edge.

Before your next momentum trade, run the classification:

- Count crosses
- Check the MA direction
- Only proceed if conditions are ideal or average

# Lesson 4: Classifying Mean Reversion Conditions

Now that you now know how to classify momentum conditions, it's simpler to classify mean reversion conditions.

Mean reversion uses the same two inputs (crossover count and MA direction) but with **opposite logic.**

## The Core Logic🧠

**Mean reversion trading means trading against the current move**. You’re betting that price will snap back after an extreme push.

For this to work, you need:

- **Range-bound conditions** (price bouncing between levels).
- Lots of **back-and-forth** (price crossing the MA repeatedly).

More crossovers mean the price keeps reverting to the mean. It pushes one direction, then snaps back. Pushes the other direction, snaps back again. This is exactly what mean reversion strategies exploit.

**A sideways MA confirms there’s no dominant trend:**

Price is oscillating around a central point rather than marching in one direction. This is ideal for **buying dips and selling rips.**

## The Mean Reversion Spectrum

The spectrum is the mirror image of momentum.

<video preload="auto" tabindex="-1" playsinline="" aria-label="Embedded video" poster="https://pbs.twimg.com/tweet_video_thumb/HCaJKpfbwAAeIYh.jpg" src="https://video.twimg.com/tweet_video/HCaJKpfbwAAeIYh.mp4" type="video/mp4" style="width: 100%; height: 100%; position: absolute; background-color: black; top: 0%; left: 0%; transform: rotate(0deg) scale(1.005);"></video>

![](https://pbs.twimg.com/tweet_video_thumb/HCaJKpfbwAAeIYh.jpg?name=large)

GIF

What was worst for momentum is now best for mean reversion. What was best for momentum is now worst for mean reversion.

## The Mean Reversion Classification Table

![Image](https://pbs.twimg.com/media/HCLZYgsXUAQaTXu?format=png&name=large)

Notice how this is the opposite of momentum?

- **More crosses = better for mean reversion** (opposite of momentum).
- **Sideways MA = ideal for mean reversion** (opposite of momentum).
- **0-3 crosses = poor for mean reversion regardless of MA direction** (ideal for momentum).

## Why Each Classification Makes Sense

- **Ideal (7+ crosses, sideways MA):** Price is bouncing back and forth constantly with no directional trend, and every push gets faded. Mean reversion trades have the highest probability here✅
- **Average (7+ crosses trending, or 4-6 crosses sideways):** There’s reversion behaviour, but it’s not perfectly clean. Either there’s a slight trend making reversions less reliable, or the range isn’t fully established yet✍️
- **Poor (0-3 crosses, or 4-6 with trending MA):** Price is trending cleanly. Trying to fade moves in these conditions means fighting the trend. You’ll get run over❌

## The Key Insight: Opposite Conditions

This means the same chart can be classified differently depending on which strategy you’re considering.

A “terrible” momentum chart might be a “perfect” mean reversion chart.

![Image](https://pbs.twimg.com/media/HCLZ6gFaAAAfzGy?format=jpg&name=large)

## How to Use This

Before taking any mean reversion trade:

1. Add the 30MA to your chart
2. Count crossovers over the relevant period
3. Check MA direction (trending or sideways)
4. Classify using the table above
5. If conditions are poor, skip the trade or look for a different setup

## Mean Reversion Trade Examples:

**Ideal Conditions (7+ Crosses, Sideways MA):**

- Price crosses the MA constantly and the MA is flat.
- Every push in one direction gets faded.

![Image](https://pbs.twimg.com/media/HCLaHBcXUAIczT0?format=jpg&name=large)

This is where mean reversion trades thrive✅

**Average Conditions (7+ Crosses, Trending MA):**

- There’s reversion behaviour, but the MA direction is trending rather than sideways.
- Mean reversion can work, but setups need to be higher quality.

![Image](https://pbs.twimg.com/media/HCLaPhNXUAQfqfX?format=jpg&name=large)

**Poor Conditions (0-3 Crosses, Trending MA)**

- Clean trend with few crossovers.
- Fading moves here means fighting a one-sided market.

![Image](https://pbs.twimg.com/media/HCLaY_kXUAUfkYp?format=jpg&name=large)

This is where mean reversion trades get run over❌

## Common Mean Reversion Mistakes

1. **Taking mean reversion trades in clean trending conditions (0-3 crosses, trending MA):** You’ll get stopped out repeatedly as the trend continues. **Do this instead:** Confirm the MA is sideways or that the cross count is high before fading moves.
2. **Applying momentum criteria to mean reversion trades.** Thinking “this chart is too choppy” when **choppiness is exactly what you want.** **Do this instead:** Remember, the criteria are **opposite**. Embrace the chop for mean reversion.
3. **Getting frustrated by choppy price action instead of recognising it as your ideal environment. Do this instead:** When you see a mess of crossovers and a flat MA, get excited. That’s your edge.

## Lesson 4 Summary🎓

- **Mean reversion needs sideways MA + high crosses.** You want the price bouncing back and forth with no dominant trend for the best Mean reversion trades.
- **0-3 crosses = automatic skip for mean reversion.** That’s a clean trend. Don’t fight it by trading mean reversion.
- **Momentum and mean reversion criteria are opposites.** The same chart classifies differently for each strategy.

**Before your next mean reversion trade, run the classification:**

If you see 7+ crosses and a sideways MA, you’re in ideal territory.

## Next Steps✍️

**Now it's your turn to test this article against your strategy:**

1. Add the 30MA to your charts using the setup instructions from Lesson 2.
2. Practice counting crossovers on 5-10 recent charts, marking each cross with a highlighter.
3. Classify each chart twice: once for momentum, once for mean reversion.
4. Before your next trade, run the classification and only proceed if conditions match your strategy type.

If you can do this, you will never make a mistake when aligning the perfect market environment with your strategy.

By the way, the opposite is also true:

When you skip trades that don't fit your strategy, your trading system becomes more profitable💵

Bookmark this article so you can revisit it and master these concepts until you're profitable.

# Final Summary🎓

**Lesson 1: Moving Averages 101**

- Moving averages compress noisy price action into a measurable reference point.
- The 30SMMA shows market conditions through slope and direction, not future predictions.
- Its purpose is to measure how price has behaved, not to signal entries.

**Lesson 2: Setting Up the 30SMMA & Reading Crossovers**

- Correct settings (Length 30, Source Close, Chart timeframe) are essential for consistency.
- Crossovers measure how much price respects or fights the trend.
- Standardised counting rules remove subjectivity from chart analysis.

**Lesson 3: Classifying Momentum Conditions**

- Momentum requires a trending MA with few crossovers.
- Sideways MAs or high crossover counts signal poor momentum environments.
- Always classify conditions before taking momentum trades.

**Lesson 4: Classifying Mean Reversion Conditions**

- Mean reversion thrives in sideways markets with frequent crossovers.
- Clean trends with few crosses are poor environments for fading moves.
- Momentum and mean reversion conditions are opposites.

If you found this article helpful and want more like this,

I'll release them soon with free PDF versions in my **Telegram** for you to download.

**Click** [here](https://go.koroushak.io/telegram) to join so you don't miss your free PDF downloads.

# Bonus Materials

## 1\. Momentum Trading Strategy

> Jan 28

## 2\. Volume Indicator Guide

> Jan 14

## 3\. Price action masterclass

> Jan 21