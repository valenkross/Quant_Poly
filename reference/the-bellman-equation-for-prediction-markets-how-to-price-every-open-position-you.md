# The Bellman Equation for Prediction Markets: How to Price Every Open Position You Hold 

The Bellman Equation for Prediction Markets: How to Price Every Open Position You Hold

By Phosphen (@phosphenq) Published: April 19, 2026 Source: https://x.com/phosphenq/status/2045558709556744474


--------------------------------------------------------------------------------

One equation, four games, three centuries of math. Most traders never write it down. That's your edge.

There is a kind of trader who is right about events and still loses money.

Forecasts are accurate. Models are well-calibrated. The edge, measured in expected value, is real.

And she still underperforms a simpler trader who knows when to stop.

This is about why.

The math is older than prediction markets, older than Black-Scholes, older than modern portfolio theory. Richard Bellman formalized it in 1957, but the core was already embedded in a 1913 paper by Ernst Zermelo on chess. In prediction markets it turns out to be the single most consequential equation for actual PnL:

Every open position you hold on Polymarket is an instance of it. Most traders never write it down. That's the structural edge we're going to unpack.

What follows is a full, verified walkthrough. Four classical specializations of the equation, two of them solvable in 12 lines of Python, a worked end-to-end example on a synthetic prediction-market position, and a set of concrete rules you can apply to an open book tonight. Every formula has been fact-checked. Every number below was either derived on paper or computed with the solver alongside this piece.

1. Your open position is an optimal stopping problem

A Polymarket YES share pays $1 if the event resolves YES, $0 if NO. That's a European-payoff binary contract: the payoff rule is fixed at resolution date T.

But you can trade it continuously until T. At any moment you can hit the bid and walk away with the current market price M_t. You can also hold and face whatever market price or terminal payoff comes next.

Your position is therefore not a simple bet. It's a bet wrapped in a stopping problem.

The stopping problem looks like this. Let your private model estimate the probability of YES at time t as p_t. Define the continuation value V_t as the maximum of two things:

• Stop now: receive M_t.

• Continue: receive the expected value of Vt+1 under your model.

This is the Bellman recursion. The object V_t is called the Snell envelope of the reward process in the stopping-theory literature: the smallest supermartingale that dominates the stop payoff. It's the unique fair value of your position given your model.

Your trading edge comes from two things and only two things:

Information edge: your p_t is closer to the true probability than the market's.

Stopping edge: you solve the Bellman recursion and the market solves it badly.

The first is forecasting. The second is what this article is about. It's the one that scales with math.

2. Argentina bonds → a decoder for prices as probabilities

The first specialization. Imagine you have US Treasury forward rates iUSF and Argentine dollar-bond forwards iARGF. Both priced in dollars, both trade in the same market, both risk-free in everything except default. No-arbitrage forces the forward gap to encode the default probability exactly:

Derivation: a US zero has PV = 1/(1+i_US). An Argentine zero pays $1 with probability (1 − d) and $0 on default, so its PV is (1 − d)/(1 + i_US). Setting that equal to the observed price 1/(1 + i_ARG) and solving gives the formula above.

Worked example:

• US 1y forward: 4.2%

• ARG 1y forward: 12.8%

• 1 − d = 1.042 / 1.128 = 0.9238

• d ≈ 7.62% implied 1y default probability

First-order approximation when rates and defaults are small:

Spread IS probability. This is the entire content of the "credit spread" concept in fixed income.

Why a prediction-market trader cares.

A YES price of $0.67 on a binary market IS the market's risk-neutral probability of YES resolution. Every pair of correlated markets on Polymarket carries a default-probability structure relative to the other. Think "Trump wins" vs. "GOP takes popular vote", or "BTC ≥ $100k by Dec" vs. "BTC ≥ $120k by Dec".

When two such markets disagree in a way that can't be reconciled by any joint distribution, one of them is mispricing. You find these by computing the implied joint and comparing to what an arbitrage-free joint would require. Most traders never do this computation. Polymarket's basis inefficiencies are where a lot of the pure-arbitrage money has historically come from.

3. Zermelo 1913 → every finite game has a fair value

Second specialization. Ernst Zermelo proved in 1913 that chess has an optimal strategy, simply because it has a finite game tree. Every terminal position has a known value. By induction, every internal node has a value too:

You solve leaves first, propagate up, and the root has a unique value regardless of opponent strategy (under perfect play). Claude Shannon extended this in 1950 to depth-limited search with a positional evaluation function at the truncation boundary. This is the direct ancestor of how Stockfish computes moves today, and a structural cousin of what AlphaZero does with a neural evaluator.

Why a prediction-market trader cares.

Any position with a finite resolution horizon has a computable fair value, conditional on a specification of the transition dynamics. The tree is bigger than chess but not structurally different. Your edge is not "intuition." It's that your evaluation function at the pseudo-terminal nodes, where you stop computing and plug in an estimate, is better than the market's.

The region in (time, price) space where you choose to hold rather than stop is called the continuation region. Its boundary, the curve separating "hold" from "stop", is a free boundary. Solving the Bellman recursion is equivalent to finding that free boundary. That connection between optimal stopping and free boundary problems is why techniques from partial differential equations apply directly to trading problems in the continuous-time limit.

4. The red-black game → the option to stop has measurable value

Third specialization, this one quantitative. 52-card deck. 26 red, 26 black. Draw one at a time. Black pays +1, red pays −1. Quit whenever.

Naive analysis: expected value of a draw is zero. Skip it.

Actual optimal value: V(26, 26) = $2.6245.

The $2.6245 isn't coming from the cards. It's coming from the option to stop. Your downside is bounded below by zero (you can always play to the end of the deck, netting exactly zero). Your upside is not bounded (any favorable run lets you stop with a profit). Bounded downside plus unbounded upside plus the freedom to choose when to stop is a textbook free call option.

The Bellman recursion with g(x) = 0:

With boundaries V(0, R) = 0 and V(B, 0) = B. Solve in 12 lines of Python:

This is the simplest non-trivial optimal-stopping problem with a closed-form solver and immediate intuition. You should be able to derive it from scratch on a whiteboard. If you can, you understand optimal stopping.

5. The corollary most traders miss: the option is front-loaded

Here is where the lecture everyone cites on this problem gets truncated. The standard punch line is: "even when the deck is stacked against you, you should keep playing." Technically true. But the magnitudes tell a richer story. Run the solver at each state of a 5-black-run:

Yes, V(21, 26) is strictly positive, so optimal play says keep drawing. But it's $0.05. The option you held at the start was worth $2.62. After five favorable draws, 98% of the option's value has already been realized, not remaining. By the sixth black, the option is dead.

The real lesson.

The optionality in a stopping problem is front-loaded. Most of the value is captured in the first few decisions, not the last ones. A trader who enters early, at maximum uncertainty, holds the full option. A trader who chases a market after it has already drifted in the expected direction is buying what amounts to a deeply in-the-money position with almost no extrinsic value left. The edge is in early entry, not late conviction.

Polymarket translation.

A market at $0.50 on a binary event with 60 days to resolution has the most optionality. The same market at $0.85 with 5 days to resolution has almost none, regardless of how confident you are in YES. This is why "obvious" prediction-market positions pay so poorly: by the time it's obvious, the option has already been exercised by the tape.

6. The secretary problem → threshold decay

Fourth specialization. 1,000 candidates, each with i.i.d. Uniform(0, 1) suitability, sequential, no recall. The reward is the value of the accepted candidate. Reject all and your reward is zero.

Let V(t) be the value of optimal play with t candidates remaining. The recursion:

Simplify by expanding the second term: (1 − V(t−1)) · (1 + V(t−1))/2 = (1 − V(t−1)²) / 2. Add the first term V(t−1)² and you get:

Boundary: V(1) = 1/2 (you accept the last candidate unconditionally; her expected value is 1/2). The optimal threshold at step t is exactly V(t−1): accept the candidate iff her draw exceeds the value of all future play.

V(t) → 1 as t → ∞ (you're picking from an ocean). The convergence is slow: ε(t) ≈ 2/t + O(log t / t²), which means even at t = 1000 you're two-thousandths below the cap.

There's a famous near-identity. Asymptotically V(t) is close to (t − 1)/(t + 1), which is exactly the expected value of the second-highest order statistic of t uniform draws on [0, 1]:

For N = 1000, V(1000) ≈ 0.99802 and (N − 1)/(N + 1) ≈ 0.99800. They differ in the fifth decimal place. The poetic interpretation: on average, you end up with the second-best candidate you'd have seen. There is always one other person you regret not waiting for. The regret is baked into the math.

Polymarket translation.

Every Polymarket market has an implicit "secretary problem" structure because of the resolution countdown. Your reservation price, the price at which you'd sell, must decay as T approaches, for the same mathematical reason V(t) grows: the continuation value of waiting shrinks as the number of future states shrinks. A trader who uses a flat reservation price ("I sell at 60 cents") is throwing away PnL on every trade, because the fair threshold changes every day. The optimal rule is dynamic and computable.

7. Multiple stopping → scaling out is mathematically optimal

The single-stop problem is the first layer. In practice, a size-$50k position on a thin Polymarket book cannot be exited in one click without visible slippage. You scale out.

Kobylanski, Quenez, and Rouy-Mironescu (arXiv 0910.2788, published 2009) formalized the d-stop problem. Pick d stopping times τ1 < τ2 < … < τd and collect a reward:

Their main result is a reduction principle. The d-stop value function is the single-stop value of a transformed problem whose payoff is built from the (d − 1)-stop value:

In words: solve the 1-stop problem for the last clip, then recurse backward, each layer's reward being the next layer's expected continuation value. The d-stop value is strictly larger than d copies of the 1-stop value, because later clips benefit from information revealed by earlier ones.

Trading implication.

Scaling out of a Polymarket position in three clips at graduated prices dominates a one-shot exit in EV terms, provided the transitions are nontrivial. Each clip is its own stopping problem, conditioned on the history of previous clips. This is the formal justification for "laddering" exits that experienced traders already do by feel. The math says they're right.

8. A Polymarket worked example, end-to-end

Position: you hold 10,000 YES shares of a binary market. Cost basis $0.38. Current market $0.52. Your calibrated model says true resolution probability is 0.60. 60 days to resolution.

Step 1. Terminal values at resolution date T.

• VT(YES) = $1.00

• VT(NO) = $0.00

Step 2. Expected value at t = 0 under your model.

• V0 = 0.60 · 1.00 + 0.40 · 0.00 = $0.60

Step 3. Compare to market.

• Market $0.52 < V0 $0.60 → your fair value is above market → buy more.

Step 4. Exit rule with threshold decay.

• Flat rule: "sell at 0.65", greedy and ignores remaining time.

• Decaying rule: sell when market first hits a time-discounted fair value:

• At T, the threshold collapses to zero and the market decides for you.

Step 5. Multiple stopping for the 10k shares.

Split into three clips of roughly 3,300 shares each.

• Clip 1: exit when market first touches 0.56

• Clip 2: exit when market first touches 0.60

• Clip 3: hold to resolution or to 0.65, whichever first

Step 6. Simulate.

Average exit ~$0.60. Cost basis 0.38. Expected PnL per share ~0.22. On 10,000 shares: ~$2,200 expected PnL. The forecasting edge (true 0.60 vs market 0.52) is what creates the money. Backward induction and multi-clip exits are what let you realize it consistently instead of path-by-path.

Note the asymmetry: 60% of paths resolve YES, and on those your last clip reaches $1.00, but 40% resolve NO and the last clip is $0. The averaging across clips is what extracts the expected value of your edge while capping path-dependent variance. This is the Kobylanski result made real.

9. Seven rules

Write the Bellman. V = max(stop, continue). Every open position is an instance.

Solve terminals first. Resolution payoffs are known; everything else is induction backward.

Spread is probability. Gaps between correlated market prices encode joint-distribution information.

The option is front-loaded. Early entry at maximum uncertainty captures the most optionality. Late entry after drift captures almost none.

Threshold must decay. Flat reservation prices leak money because the continuation value changes every day.

Scale out. d-stop beats 1-stop by a non-trivial margin whenever transitions are informative.

Forecasting is half the job. Stopping is the other half. Most traders treat it as an afterthought. Don't.

Closing

Prediction markets are, at the deepest level, machines for aggregating stopping decisions.

You're not betting on whether an event will happen. The market is already pricing that, thousands of times a second, and doing a reasonable job. What you're betting on is when you'll act relative to everyone else. Whose stopping rule is closer to the true Bellman value at each node of the tree.

This is why two traders holding the same position at the same price can have radically different outcomes over time. The alpha in prediction markets isn't usually in being right. It's in being right enough, at the right moment, with the discipline to stop when the math tells you to.

The Bellman equation doesn't tell you what will happen. It tells you what to do when you don't know what will happen. In a world that sells confident forecasts as a product, that distinction is the product most people don't realize they need.

A forecaster predicts the future. A trader prices the option to wait for it. Most people think these are the same job. They aren't. The first is a talent. The second is a craft, and the craft has an equation.

Read the equation. Write the solver. Run it on a position tonight. Then decide whether the thing the market is selling you (the right to hold, exit, or add) is priced above or below what you now know it's worth.

That is the whole edge. Everything else is decoration.


--------------------------------------------------------------------------------

Source added by Web Clipper for NotebookLM Chrome Extension
