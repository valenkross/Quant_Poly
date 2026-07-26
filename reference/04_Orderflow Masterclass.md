---
title: "Orderflow Masterclass"
source: "https://x.com/KoroushAK/status/2021579120077840700"
author:
  - "[[@KoroushAK]]"
published: 2026-02-11
created: 2026-07-24
description: "Orderflow doesn't need to be complicated. I'll use my 9 years of trading experience to give you the most practical orderflow guide on the in..."
tags:
  - "clippings"
---
![Image](https://pbs.twimg.com/media/HA4M6Pyb0AEgSUT?format=jpg&name=large)

## Orderflow doesn't need to be complicated.

I'll use my 9 years of trading experience to give you the most practical orderflow guide on the internet.

This article includes real trade applications, not just theory.

Instead, I'm giving you **5 in-depth lessons** that will actually change the way you trade. If you’re short on time, bookmark it and come back later.

- **Lesson 1: Order Flow Fundamentals**
- **Lesson 2: Reading the Bookmap Interface**
- **Lesson 3: DOM Patterns for Momentum Continuation**
- **Lesson 4: DOM Patterns for Mean Reversion**
- **Lesson 5: Applying Order Flow to Your Trading**

Let's begin.

# Lesson 1: Order Flow Fundamentals

Before using any order flow tool, you need to understand what’s actually happening **beneath the candlesticks** on your chart.

I will show you how price actually moves when market orders interact with limit orders.

## What Is Order Flow?

Order flow is the study of **price movement** in trading markets.

This study goes **deeper than what is visible in candlesticks,** and this is where you can build a real edge.

These price movements result from **interactions between the two main types of market participants.**

## Participant 1 -> Passive Participants

![Image](https://pbs.twimg.com/media/HAJNgPRWYAAPe97?format=jpg&name=large)

Passive participants place **limit orders that provide liquidity.**

A limit order is an instruction to buy or sell only at a specific price or better.

These traders are saying, “I’m willing to wait for the price to come to me.”

## Participant 2 -> Aggressive Participants

![Image](https://pbs.twimg.com/media/HAPZuVUWAAA84yb?format=jpg&name=large)

Aggressive participants place **market orders that take liquidity.**

A market order is an instruction to buy or sell **immediately** at whatever price is currently available.

These traders are saying, “I want in (or out) **right now**, and I’m willing to take whatever price the market offers me.”

## The Interaction Between Aggressive & Passive Participants

The basic idea here is the following:

- When an aggressive market buy order hits the market, it will be taking limit sells at that level.
- If there are not enough limit sells at the current price, then price moves up until it finds them.
- The opposite is also true for sells.

This is easier to understand if we consider price as a ladder.

## Price As a Ladder🪜

Think of the order book as a ladder with **price levels as the rungs.**

At each price level, there are limit orders waiting:

- Limit sell orders above the current price
- Limit buy orders below the current price

**Here’s a concrete example:**

At $10.00, there are 5 limit sell orders waiting.

At $10.01, there are 5 limit sell orders waiting.

At $10.02, there are 5 limit sell orders waiting.

![Image](https://pbs.twimg.com/media/HAOEtdPXUAA_xT9?format=jpg&name=large)

If a market buy order comes in for 6 coins, it will fill all 5 at $10 and 1 at $10.01. Then $10.01 will be the new price.

**This is critical:** Price is not bouncing off your magical lines on your chart, which you call support and resistance. Price moves to and from stacks of limit orders.

If you understand this concept, you can level up your understanding of **volume** also.

## Volume Doesn’t Always Equal Price Movement

Here’s where many traders get confused: **large volume doesn’t guarantee price movement.**

If 800,000 market buy orders hit a price level that has 900,000 limit sell orders waiting, you’ll see a massive volume spike on your chart, but the price won’t move.

![Image](https://pbs.twimg.com/media/HAOEyD8XkAAMXlE?format=jpg&name=large)

**Why?**

Because there was enough liquidity (limit orders) at that level to absorb all the aggressive buying.

**The key insight****💡****:** What matters isn’t just the size of the market order, but the size of the market order **relative to the limit orders waiting at that price level.**

## Thin vs Thick Order Books

The **order book** is a live list of all limit orders (buy and sell orders) waiting to be filled at different price levels for a specific asset.

Think of it as a two-sided menu:

- **The bid side** (buy side) lists all the limit buy orders **below** the current price, organised from highest to lowest. These are traders waiting to buy if the price drops to their level.
- **The ask side** (sell side) lists all the limit sell orders **above** the current price, organised from lowest to highest. These are traders waiting to sell if the price rises to their level.

That’s why the order book is also referred to as the **Depth of Market** (‘**DOM**’); it goes a level deeper than market price to reveal the depth of orders around that price.

![Image](https://pbs.twimg.com/media/HAOE3sWWoAA0KQc?format=jpg&name=large)

The order book is described as being “thick” or “thin”.

**Thick order book**.

- The order book is “thick” when there are many limit orders stacked at a price level.
- Requires more aggressive market orders to push through that level.

**Thin order book**.

- It’s “thin” when there are few limit orders.
- Easier for aggressive market orders to slice through.

![Image](https://pbs.twimg.com/media/HAPZ5MnW8AAZpOr?format=jpg&name=large)

**This is why you can’t just slam large market orders into the market without getting slipped.** If the order book is thin, your large market order will consume multiple price levels, and you’ll get filled at progressively worse prices.

So far, we have assumed that limit orders reflect **true demand.**

**In reality, many players use limit orders as more than a way to place orders.**

They use them as a decoy, almost, to hide true intentions.

Once you understand this, you no longer operate blind.

## Spoofing: The Fake-Out Game

<video preload="auto" tabindex="-1" playsinline="" aria-label="Embedded video" poster="https://pbs.twimg.com/tweet_video_thumb/HAPeNE_WYAAVuO9.jpg" src="https://video.twimg.com/tweet_video/HAPeNE_WYAAVuO9.mp4" type="video/mp4" style="width: 100%; height: 100%; position: absolute; background-color: black; top: 0%; left: 0%; transform: rotate(0deg) scale(1.005);"></video>

![](https://pbs.twimg.com/tweet_video_thumb/HAPeNE_WYAAVuO9.jpg?name=large)

GIF

Spoofing is the first example of limit orders as a tool.

It is when a trader **places a large limit order with no intention of letting it get filled**.

They’re advertising willingness to sell or buy a large amount, but they cancel the order before execution.

**Why do they do this?** **🤔**

To intimidate other market participants.

**Example:** Suddenly, a $1.5 million limit sell order appears on the order book. Other traders see this massive “wall” and think:

“Someone really wants to sell here, maybe I should sell too, or at least not buy.”

This creates a psychological game:

- Player A places the 1.5 million spoof.
- Player B (another large trader) sees it and thinks, “Are they serious, or is this a bluff?”
- It becomes a game of chicken: Who will blink first?

**The trap:** If you’re making trading decisions based on large limit orders you see on the order book, remember they can disappear (be cancelled) at any moment.

## Iceberg Order: Hiding Your True Size

If spoofing is the desire to display a **fake transaction to trigger nervousness in the market**, an iceberg order is the opposite.

It is the desire to **hide a real transaction, to avoid nervousness in the market**.

Each one drives individual trader agendas, just in different ways.

An iceberg order is when a trader **hides** a large order by only showing a portion of it on the order book.

![Image](https://pbs.twimg.com/media/HAPcqgnWUAAaUjn?format=jpg&name=large)

**Example:** A trader wants to sell $10 million, but they only show $1 million on the order book. When $900,000 of that 1 million gets filled, they immediately refresh it back to $1 million. Then $900,000 gets filled, and they refresh it again.

To other market participants, it looks like there’s only 1 million for sale at that level.

But in reality, there’s $10 million that they just can’t see.

**Why do they do this?****🤔**

To avoid scaring away buyers. If buyers saw the full $10 million, they might not be willing to buy.

But if they only see $1 million at a time, they keep buying, and the iceberg trader keeps selling to them.

## 🎓Lesson 1 Summary

- **Price moves from one stack of limit orders to the next, with market orders as the mechanism.** This is the foundation; everything else builds on this.
- **Large volume doesn’t guarantee price movement if there’s sufficient liquidity to absorb it.** Check the order book thickness, not just the volume.
- **Spoofing and iceberging mean the order book can be deceptive.** Don’t blindly trust what you see; orders can be cancelled or hidden.

Try observing the order book on your trading platform today and identify one instance where large volume hits a thick order book without moving price, that’s absorption in action.

## Lesson 2: Reading the Bookmap Interface

Now that you understand how market orders interact with limit orders, you need a tool to visualise this in real-time.

That’s where [@bookmap\_pro](https://x.com/@bookmap_pro) comes in.

## What Bookmap Shows You

![Image](https://pbs.twimg.com/media/HAOFIMYXUAAUarz?format=jpg&name=large)

Bookmap is a visualisation tool for order flow. It displays three key pieces of information simultaneously:

1. **Volume bubbles** (aggressive market orders)
2. **Heat map** (passive limit orders in the order book)
3. **Current order book depth** (right side panel)

Think of it like a weather radar map:

- **Traditional DOM/tape** = Reading a text-based weather report with numbers (temperature, wind speed, precipitation).
- **Bookmap** = Looking at a visual radar map with colours showing storm intensity and movement.

Both give you the same information, but the visual map makes it easier to spot patterns. You can instantly see where the storm is, how intense it is, and which direction it’s moving.

Bookmap does the same for **order flow.**

**Important:** Bookmap doesn’t give you different data than a traditional DOM or tape; it just presents the same data **visually** so you can spot patterns easier.

![Image](https://pbs.twimg.com/media/HAOFLT1XUAApzEr?format=jpg&name=large)

Volume bubbles represent individual **market orders**

Remember the **aggressive participants** from Lesson 1?

- **Green bubbles****🟢** = aggressive market buy orders (someone hitting the ask)
- **Red bubbles** 🔴= aggressive market sell orders (someone hitting the bid)

Each bubble represents an individual order at a specific price level and the size of the bubble corresponds to the size of the order.

**Bigger bubble = Bigger order.**

**Critical distinction:** These bubbles are NOT time-based like candlesticks. A candlestick shows you all the trading activity during a specific time period (e.g., 5 minutes, 1 hour).

A Bookmap bubble shows you **a single order at a specific price, regardless of when it happened.**

This means you might see multiple bubbles at the same price level if multiple orders hit that level at different times.

## Heat Map: Passive Participants

![Image](https://pbs.twimg.com/media/HAOFQJ5XcAAgqU6?format=jpg&name=large)

The heat map shows the limit orders sitting in the order book, the **passive participants** from Lesson 1.

The colour scale represents order book thickness (liquidity):

**Dark/Black** → **Blue** → **White** → **Yellow** → **Orange** → **Red**

As you move from dark to red, you’re seeing increasing liquidity (more limit orders stacked at that price level).

- **Red/orange lines** = thickest part of the order book (most resting limit orders)
- **Blue lines** = thinner order book areas (fewer resting limit orders)
- **Dark/black areas** = very thin or no limit orders

**Order placement logic:**

- Anything **above** the current price = limit sell orders (traders waiting to sell)
- Anything **below** the current price = limit buy orders (traders waiting to buy)

## The “Solar System” Appearance🪐

When you first open Bookmap, it often looks chaotic, like a solar system with planets (bubbles) scattered everywhere. This is normal.

<video preload="none" tabindex="-1" playsinline="" aria-label="Embedded video" poster="https://pbs.twimg.com/amplify_video_thumb/2018603636092174336/img/CyNxnxElEI9kh6ca.jpg" style="width: 100%; height: 100%; position: absolute; background-color: black; top: 0%; left: 0%; transform: rotate(0deg) scale(1.005);"><source type="video/mp4"></video>

![](https://pbs.twimg.com/amplify_video_thumb/2018603636092174336/img/CyNxnxElEI9kh6ca.jpg?name=large)

Your job isn’t to analyse every single bubble. Your job is to look for **patterns**:

- **Clusters of green bubbles = aggressive buying**
- **Clusters of red bubbles = aggressive selling**
- **Thick horizontal lines (red/orange/yellow) = areas where limit orders are stacked**
- **Thin areas (blue/dark) = areas with little liquidity**

Over time, you’ll start to see the story: “Buyers are aggressively hitting this level, but there’s a thick wall of limit sellers absorbing them; this might be a reversal.”

## Cancelled vs. Filled Orders

Here’s a critical distinction that trips up new Bookmap users:

**When thick order book areas disappear, those limit orders were cancelled, not necessarily filled.**

- If you see a thick red line (large limit sell orders) suddenly vanish without any green bubbles hitting it, that’s **spoofing** from Lesson 1; the order was **cancelled** before it could be filled.
- If you see a thick red line get hit by green bubbles and then disappear, those orders were likely **filled** (consumed by the market buyers).

**Why this matters:** If you’re making trading decisions based on “big walls” you see in the order book, you need to know whether those walls are **real** (will they hold?) or fake (will they get pulled?).

Bookmap helps you see this in real-time.

## 🎓Lesson 2 Summary

- **Bookmap visualises order flow with volume bubbles (aggressive market orders) and a heat map (passive limit orders).** Green bubbles = market buys, red bubbles = market sells, red/orange lines = thick order book.
- **Bubbles are not time-based; they represent individual orders at specific prices.** Don’t confuse them with candlesticks.
- **Disappearing order book thickness can mean cancelled orders (spoofing) or filled orders; check for volume bubbles to know which.** This helps you distinguish real walls from fake walls.

**IMPORTANT:** Before you continue to Lesson 3, open Bookmap and take the steps to log in.

- Pull up a liquid asset and spend 5 minutes just observing
- Identify thick vs thin areas, watch volume bubbles hit limit orders, and notice when limit orders get cancelled vs filled.
- If you can’t do this right away, bookmark this article and come back later. Just make sure you set up Bookmap before continuing.

## Lesson 3: DOM Patterns for Momentum Continuation

You now understand order flow mechanics and how to read Bookmap’s interface.

Next, you’ll learn how to **identify specific patterns** that signal momentum continuation, giving you confidence to hold positions or enter breakout trades.

## What You’re Looking For in Momentum

Momentum continuation requires **increasing aggression in the direction of the trend**.

![Image](https://pbs.twimg.com/media/HAOFbJiWcAEDD5h?format=jpg&name=large)

On Bookmap, this shows up as:

**1) Clusters of volume bubbles in the direction of the move**

**For bullish momentum:** Look for clusters of **green bubbles** (aggressive market buying) stacking as the price moves higher. These represent aggressive participants continuously hitting the ask, showing they’re willing to pay higher prices to get in.

**Key distinction:** You’re not looking for a single large green bubble; you’re looking for **sustained clusters** showing continuous aggression over multiple price levels.

**2) Limit orders trailing behind the price, providing support/resistance in the direction of the move**

This is one of the most powerful continuation signals on Bookmap.

**Bullish example:** Price is moving up from $10.00 to $10.05. As it rises, you see horizontal lines (limit buy orders) appearing at $10.01, then $10.02, then $10.03, following the price up.

**What this tells you:** Buyers are not just aggressively hitting market buys; they’re also placing limit buys at progressively higher levels. This shows **buyer confidence**.

They’re saying, “**If price dips even slightly, I want to buy more.**”

These trailing limit orders create **support behind the move**, absorbing any market sellers that step in. This is what allows momentum to continue; the aggressive buyers are driving the price higher, and the passive buyers are providing a safety net below.

**3) Thin order book ahead of price, showing less resistance in the direction of the move**

**Bullish momentum:** If the order book above the price is thin (blue/dark colours, few horizontal lines), there’s less resistance ahead. This means aggressive buyers can push prices higher without hitting thick walls of limit sellers.

**4) Increasing volume over time, confirming growing participation**

Momentum requires growing participation. As price creates a “**slow, grinding staircase**” pattern, volume should increase on average to confirm the setup.

Let’s walk through real momentum trades to see these patterns in action.

## Real Trade Example: $MERL Momentum Long

![Image](https://pbs.twimg.com/media/HAOFd-1XEAESg_r?format=jpg&name=large)

**Setup:** [$MERL](https://x.com/search?q=%24MERL&src=cashtag_click) was an outlier (moving up while BTC moved down), coming off a volatile week. The chart showed a potential momentum long, but the DOM gave extra confidence.

**What the Bookmap showed:**

1. **Increasing volume and aggressive market buying** Clusters of green bubbles stacking as the price moved higher, showing sustained buyer aggression.
2. **Limit buyers trailing price up** Horizontal lines (limit buy orders) appeared below the price at progressively higher levels. These buyers were “chasing” the price up, offering strong support to absorb any market sellers that stepped in.
3. **Thin ask side** The order book above price was thin (faded colors), showing less resistance ahead. This meant buyers could push price higher without hitting thick walls.

**Key lesson:** The chart showed a potential setup, but the DOM showed **why** it was high-probability, aggressive buyers were driving it, passive buyers were supporting it, and there was little resistance ahead.

## Real Trade Example: $TNSR Momentum Long

![Image](https://pbs.twimg.com/media/HAOFiPTWUAAKJ6q?format=jpg&name=large)

**Setup:** [$TNSR](https://x.com/search?q=%24TNSR&src=cashtag_click) was a big outlier with high volume and a very high negative funding rate. This suggested price would continue at least until funding was due.

**What the Bookmap showed:**

1. **Aggressive buying early** Green bubbles (market buys) driving price higher.
2. **DOM favoring buy side** More green bubbles than red, and limit buyers providing support below.
3. **Thin book until 0.088-0.09** The order book was relatively thin (easy path) until the 0.088-0.09 range, where thick orange/red lines appeared (big blocks of limit sell orders).

**What happened:** Buyers stepped in hard (large green bubbles) to push above 0.09, but they were quickly trapped offside as price rejected. The thick orange/red lines (limit sellers) absorbed the buying, and price reversed.

**Key lesson:** The DOM showed a clear path (thin book) until a specific level (thick wall). This allowed for target extension with a clear exit point, front-running the wall before aggressive buyers get trapped.

## Real Trade Example: $PIPPIN Momentum Short

![Image](https://pbs.twimg.com/media/HAOFlCXXUAAnjdr?format=jpg&name=large)

**Setup:** [$PIPPIN](https://x.com/search?q=%24PIPPIN&src=cashtag_click) was showing a high-quality momentum short setup. $0.05 was a psychological level and the previous 1hr support.

**What the Bookmap showed:**

1. **Big limit buyers at $0.05** Thick orange/red/yellow horizontal lines at the $0.05 level, showing large limit buy orders waiting at the psychological level.
2. **Thin book below $0.05** Below the $0.05 level, the order book was thinner (fewer limit buy orders), suggesting easy continuation lower if the level broke.

**What happened:** Price broke through $0.05, and the thin book below allowed for easy continuation lower.

**Key lesson:** Thick book AT a level + thin book BELOW the level = high-probability breakdown if the level fails. The DOM gave a clear risk/reward picture:

If $0.05 holds, cut quickly; if it breaks, thin book below means easy continuation.

## 🎓Lesson 3 Summary

- **Momentum continuation requires increasing aggression, look for clusters of volume bubbles, trailing limit orders, and thin book ahead.** All three together = high-probability continuation.
- **Limit buyers trailing up (or sellers trailing down) shows confidence and provides support/resistance behind the move.** This is one of the most powerful continuation signals on Bookmap.
- **Thin book ahead + aggressive participants driving = extend targets to the next thick area.** The path of least resistance is clear; take advantage of it.

## Action Step

Try identifying one momentum trade this week where you check the DOM before entering, look for green bubble clusters (or red for shorts), trailing limit orders, and thin book ahead.

Journal what you see and whether it confirms or contradicts your chart-based analysis.

# Lesson 4: DOM Patterns for Mean Reversion

This guide is turning out longer than I expected, and there's already plenty for you to start applying today.

For those of you who want **more**, I'll include a **free PDF** in my telegram including **Mean Reversion trading with orderflow.**

[Click here to get access](https://go.koroushak.io/orderflow_pdf) 👈

# Lesson 5: Applying Order Flow to Your Trading

You now understand:

- Order flow mechanics
- How to read Bookmap
- How to identify continuation and reversal patterns.

The final step is integrating this into your existing trading workflow **without overcomplicating your process**.

## Order Flow as Confirmation, Not Primary Signal

**Critical principle:** Use order flow to add confidence to setups you already identify using your chart-based strategy.

**Don’t use it as your primary signal.**

**Why?**

Because order flow is discretionary and subjective. Terms like “thick” and “thin” are **relative** and require judgment.

Your chart-based strategy gives you **objective** entry criteria (e.g., “price breaks above the 4-hour high with volume”).

The DOM gives you **subjective** confirmation (e.g., “the order book is thin above, and limit buyers are trailing up”).

**NOTE:** If you need objective entry criteria for momentum trades, check out the link at the end of this article. It’s my full breakout strategy.

Soon, I will be sharing my **mean reversion/reversal** strategy too. If you want to receive that, make sure to join my Telegram.

## The workflow

![Image](https://pbs.twimg.com/media/HAOFz1uX0AAvG3G?format=jpg&name=large)

1\. Identify setup using your existing strategy (chart-based)

2\. Check Bookmap for order flow confirmation

3\. Adjust conviction, position size, or targets based on what the DOM shows

**Never:** Open Bookmap **first** and try to find trades based solely on order flow patterns. That’s backwards.

## When to Use Order Flow?🤔

**Momentum trades:**

- Check for thin book ahead (less resistance in the direction of the move)
- Check for aggressive volume bubbles (green for longs, red for shorts)
- Check for trailing limit orders (support/resistance building behind the move)

**Use case:** You identify a momentum long setup on your chart. **Before** entering, you check Bookmap and see the thin book above, clusters of green bubbles, and limit buyers trailing up. This increases your conviction; you might increase position size or hold longer than usual.

**Mean reversion trades:**

- Check for thick book at the level (real liquidity, not just a line on your chart)
- Check for absorption patterns (volume hitting the level without movement)
- Check for decreasing volume (exhaustion signal)

**Use case:** You identify a mean reversion short at resistance. **Before** entering, you check Bookmap and see thick orange/red lines at resistance, green bubbles hitting it without price moving, and volume decreasing. This increases your conviction; you might increase position size or hold through choppy price action.

## 🎓Lesson 5 Summary

- **Use order flow as confirmation for setups you already identify using your chart-based strategy; don’t use it as your primary signal.** The workflow is: chart setup → DOM confirmation → adjust conviction.
- **When to use it: momentum trades (check for thin book ahead, aggressive bubbles, trailing limit orders) and mean reversion trades (check for thick book at level, absorption, exhaustion).** These are the highest-ROI applications.
- Try integrating order flow into just one trade this week, identify a setup using your chart-based strategy, check Bookmap for confirmation, and adjust your conviction based on what you see. Journal the process and whether the DOM added value or just noise.

# Immediate Next Steps✍️

1. Read my Breakout Trading Strategy article and learn how to trade momentum (link at end of article)
2. Log in to Bookmap and see if you can answer these questions:
- Is the order book **thin or thick ahead of price**?
- Do I see **aggressive volume bubbles** in my trade direction?
- Are **limit orders supporting the move** (trailing) or absorbing it?

3\. **Decide what the DOM changes** Does this increase conviction, reduce size, extend targets, or cancel the trade?

4\. Download the full PDF version of this article. You can read it offline or print it out if you prefer paper. You can grab your free PDF copy from my Telegram now.

If you made it this far into the article, I hope it helps you become a better trader.

**Bookmark** this so you can practice these concepts until they become second nature.

## All the best🤝

# Bonus guides

## 1\. My Breakout Trading Strategy

> Jan 28

## 2\. My TradingView Setup

> Feb 5

## 3\. Price Action Masterclass

> Jan 21

## 4\. Volume Analysis Masterclass

> Jan 14

## 5\. Support and Resistance Masterclass

> Jan 7