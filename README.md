# Quant_Poly

Automated quantitative trading system for BTC binary options on [Polymarket](https://polymarket.com). Trades 5-minute and 15-minute BTC Up/Down markets using real-time microstructure signals, multi-model signal fusion, and async order execution.

---

## Overview

Each Polymarket BTC market is a binary option: at expiry, the BTC price (per Chainlink Data Streams) is either above or below the opening price — UP or DOWN token pays $1.00, the other pays $0.00.

This system discovers active markets, computes a directional edge, places limit orders inside fair value, manages positions in real time, and settles via the Gamma API.

```
BtcFeed (OKX/Bybit/Binance WS)  ──┐
                                    ├─→ SignalAggregator ─→ RiskManager ─→ OrderManager ─→ PolymarketClient
OrderbookManager (Polymarket WS) ──┘
```

---

## Architecture

The system runs as a single `asyncio` event loop (`TradingEngine`) with two concurrent loops:

- **Scan loop** — discovers active BTC markets via Gamma API, subscribes to order books, locks opening prices
- **Trading loop** — computes signals, runs risk checks, refreshes limit orders, handles settlements

### Module map

| Module | Role |
|--------|------|
| `src/main.py` | `TradingEngine` — async orchestration, settlement logic, state machine |
| `src/client/polymarket.py` | CLOB client: auth (private key → API creds), order placement, balance queries |
| `src/data/btc_feed.py` | Multi-exchange WebSocket feed (OKX → Bybit → Binance failover); real-time price, realized vol, price change % |
| `src/data/orderbook.py` | Per-token order book state from Polymarket WebSocket; OBI metric |
| `src/data/chainlink_feed.py` | On-chain Chainlink aggregator polling (Polygon); used for opening price lock and feed-failure detection |
| `src/discovery/market_scanner.py` | Finds active BTC 5min/15min markets from Gamma API; `Market` dataclass with token IDs, resolution time, opening price |
| `src/strategy/signal.py` | `SignalAggregator` — combines all models into final `Signal`; entry filters, exit logic |
| `src/strategy/microstructure.py` | 6-feature microstructure model (momentum, acceleration, vol ratio, tick imbalance, displacement z-score, Polymarket lag) |
| `src/strategy/fair_value.py` | Lognormal fallback model: P(Up) = N((ln(S/S₀) + drift·T) / (σ√T)) |
| `src/strategy/model_registry.py` | Live model performance tracking; auto-weights models by recent win rate |
| `src/strategy/signal_combiner.py` | Weak-signal ensemble (momentum / reversion / volatility / microstructure categories) |
| `src/strategy/markov_mc.py` | Markov-chain Monte Carlo path simulation for P(Up) |
| `src/execution/order_manager.py` | Limit order placement and refresh; FAK order book defense |
| `src/execution/position_manager.py` | Fill tracking, settlement recording, P&L to CSV |
| `src/risk/risk_manager.py` | Pre-trade checks: max exposure, Kelly sizing (1/4 Kelly), stop-loss, near-expiry exit |
| `src/ui/dashboard.py` | Rich TUI: BTC price, active markets, signals, positions, cumulative P&L (1 Hz refresh) |

---

## Signal Pipeline

### Primary: Multi-model fusion

```
Lognormal FV (40%)  ──┐
Markov-MC    (30%)  ──┼─→ weighted P(Up) ─→ edge = P(Up) - ask
Signal combiner (30%)──┘
```

### Microstructure model (optional)

Six features extracted from BTC tick data, combined with regime-adaptive weights:

```
F1  Momentum         (5s / 15s / 60s z-score)
F2  Acceleration     (momentum rate of change)
F3  Vol ratio        (trend / ranging detection)
F4  Tick imbalance   (up-tick / down-tick ratio)
F5  Displacement z   (price displacement + momentum drift correction)
F6  Polymarket lag   (token mid vs fair value)
```

### Entry filters

Three-layer gate before any order is placed:

1. **Edge gate** — `edge > min_edge` (default 0.08)
2. **Confidence gate** — `confidence > min_confidence` (default 0.65)
3. **Consensus gate** — at least N models agree on direction

### Exit logic

| Mechanism | Trigger |
|-----------|---------|
| `exchange_stop` | Exchange price opposite direction, offset > 0.03% |
| `market_price_stop` | Token P&L < -20% |
| `bayesian_flip` | Opposing direction edge > 5c (belief reversal) |
| `reversal_stop` | BTC reversal > 0.05% + FV < 35% |
| `time_exit` | T ≤ 30s to expiry |
| `target_hit` | P&L ≥ 30% |

### Settlement

1. On expiry, query Gamma API for authoritative UP/DOWN outcome
2. If Gamma not yet ready (`closed=False`), background retry every 30s × 4 attempts
3. Only fall back to exchange price comparison after all retries fail

> **Note:** Polymarket settles using **Chainlink Data Streams** (sub-second updates), not the on-chain aggregator (updates every ~27s or 0.5% deviation). The on-chain aggregator can lag Data Streams by $100+. All settlement decisions use Gamma API as ground truth.

---

## Requirements

- Python 3.11+
- Polygon wallet with USDC (for live trading)
- Network proxy if needed (configurable)

```bash
pip install -r requirements.txt
```

---

## Configuration

Copy `.env.example` to `.env` and fill in your credentials:

```env
PRIVATE_KEY=your_polygon_private_key_here

# Optional — auto-derived from private key if omitted
POLY_API_KEY=
POLY_API_SECRET=
POLY_API_PASSPHRASE=
```

Key parameters in `config/config.yaml`:

```yaml
strategy:
  min_edge: 0.08          # Minimum edge to enter
  min_confidence: 0.65    # Minimum model confidence

risk:
  max_usdc_per_market: 5.0   # Max position size per market
  kelly_fraction: 0.25        # 1/4 Kelly sizing

execution:
  dry_run: true               # Paper trading mode (default)
```

---

## Running

```bash
# Paper trading (dry_run: true in config)
python -m src.main

# Custom config
python -m src.main --config path/to/config.yaml
```

The Rich TUI shows live BTC price, active markets, current signals, open positions, and cumulative P&L. In live mode, press `S` → `Y` to start trading, `Q`/`ESC` to emergency stop.

---

## Validation Suite

```bash
python -m tests.validate_1_connectivity   # Network + API connectivity
python -m tests.validate_2_discovery      # Market discovery
python -m tests.validate_3_signal         # Signal generation sanity check
python -m tests.validate_4_paper          # Paper trading loop
python -m tests.validate_5_live_small     # Small live order test
python -m tests.validate_6_winrate        # Win rate measurement (--minutes N)
```

---

## Key Design Decisions

- **Single-market enforcement**: Only the market whose 5-min window covers current UTC time is eligible for new orders. Others receive stop-loss checks only.
- **Direction flip protection**: If holding UP and signal flips DOWN, hold until settlement — never open opposing positions in the same market.
- **Exchange price for stop-loss**: The on-chain Chainlink aggregator does not track Chainlink Data Streams closely enough for reliable settlement prediction. Exchange price (OKX/Bybit, sub-second) is used instead.
- **Gamma API as settlement authority**: All WIN/LOSS determinations come from Gamma API outcome prices, not price comparisons.
- **All I/O is async**: `asyncio` + `aiohttp` + `websockets`. WebSocket connections auto-reconnect on failure.

---

## Logs

| File | Contents |
|------|----------|
| `logs/trades.csv` | All BUY / SELL / SETTLE records with P&L |
| `logs/system.log` | Full runtime log |
| `logs/model_performance.jsonl` | Per-model win rate tracking |

---

## Disclaimer

This software is for research and educational purposes. Prediction market trading involves significant financial risk. Always test in dry-run mode before deploying real capital.
