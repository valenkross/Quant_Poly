"""
Async ARB v2 executor (May05) - replaces old maker GTC dual-leg ARB.

Lifecycle (decoupled from detector):
  1. enter_expensive_leg: IOC BUY expensive @ ask (FAK; immediate fill or skip)
     - Slippage check (real ask vs detect ask diff > max_slippage_c -> abort)
     - Chain verification of token balance (anti ghost-fill / API lying)
     - Create ActiveArbV2State, persist
  2. tick_arb_v2_lifecycle: per-tick state machine
     - cheap_ask + expensive_cost <= target_max_cost -> IOC BUY cheap -> DONE
     - now > deadline_ts -> fail_exit
  3. fail_exit: FAK SELL expensive @ best_bid, retry N times (2nd retry -2c)
     - All retries fail -> mark ARB_V2_LEG_FAILED, settlement path handles cleanup

References:
  - Task prompt (P8 May05)
  - Polymarket bot research (gengar balance-verified, joicodev abstention)
  - chain_verifier.verify_by_tx_hashes (receipt-based arbitration)
"""

import asyncio
import json
import logging
import os
import time as _t
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from py_clob_client.clob_types import OrderType

logger = logging.getLogger(__name__)


@dataclass
class ActiveArbV2State:
    """Single async_arb_v2 state (persisted to logs/async_arb_v2_state.json)."""
    market_id: str
    expensive_token_id: str
    cheap_token_id: str
    expensive_cost: float = 0.0
    expensive_shares: float = 0.0
    expensive_tx_hashes: list = field(default_factory=list)
    cheap_cost: float = 0.0
    cheap_shares: float = 0.0
    cheap_tx_hashes: list = field(default_factory=list)
    entry_ts: float = 0.0
    deadline_ts: float = 0.0
    state: str = "WAITING_CHEAP"
    slug: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class AsyncArbExecutor:
    """async_arb_v2 executor.

    Independent from OrderManager._active_arbs (legacy ARB):
      - Independent _active_arbs field (on this class instance)
      - Independent state file logs/async_arb_v2_state.json
      - Independent direction names ARB_V2 / ARB_V2_LEG_FAILED
      - Independent circuit breaker / daily loss tracking

    Integration (main.py):
      - TradingEngine.__init__ instantiation
      - run_trading_loop ticks tick_arb_v2_lifecycle
      - Guard C checks _active_arbs to block directional entries
    """

    def __init__(self, config: dict, client, position_manager, ob_manager):
        self.client = client
        self.pos_mgr = position_manager
        self.ob_manager = ob_manager
        cfg = config.get("async_arb_v2", {})
        self.enabled: bool = bool(cfg.get("enabled", False))
        self.dry_run: bool = bool(cfg.get("dry_run", True))
        self.share_per_trade: int = int(cfg.get("share_per_trade", 5))
        self.deadline_s: float = float(cfg.get("deadline_s", 150))
        self.target_max_cost: float = float(cfg.get("target_max_cost", 0.90))
        self.max_slippage_c: float = float(cfg.get("max_slippage_c", 3))
        self.max_concurrent: int = int(cfg.get("max_concurrent", 1))
        self.fail_exit_retries: int = int(cfg.get("fail_exit_retries", 2))
        self.fail_exit_price_adjust: float = float(cfg.get("fail_exit_price_adjust", -0.01))
        self.fail_exit_retry_adjust: float = float(cfg.get("fail_exit_retry_adjust", -0.02))

        self._state_path = Path("logs/async_arb_v2_state.json")
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._active_arbs: dict[str, ActiveArbV2State] = {}
        self._load_state()

        self._consecutive_failures = 0
        self._max_consecutive_failures = int(cfg.get("max_consecutive_failures", 3))
        self._daily_loss_limit = float(cfg.get("daily_loss_limit", 5.0))
        self._daily_loss = 0.0
        self._daily_loss_reset_day: Optional[int] = None
        self._circuit_paused_until_ts: float = 0.0
        self._circuit_pause_min: float = float(cfg.get("circuit_pause_min", 15.0))

        self.chain_verifier = None
        try:
            from src.client.chain_verifier import ChainVerifier
            self.chain_verifier = ChainVerifier()
            if not getattr(self.chain_verifier, "enabled", False):
                logger.info("[ARB_V2] ChainVerifier unavailable (POLYGON_RPC_URL not set), skipping chain arbitration")
                self.chain_verifier = None
        except Exception as e:
            logger.warning(f"[ARB_V2] ChainVerifier init failed: {e}")
            self.chain_verifier = None

    # ------------------------------------------------------------------
    # State persistence
    # ------------------------------------------------------------------
    def _save_state(self) -> None:
        try:
            data = {mid: arb.to_dict() for mid, arb in self._active_arbs.items()}
            with open(self._state_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.warning(f"[ARB_V2] _save_state failed: {e}")

    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        try:
            with open(self._state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not data:
                return
            now_ts = _t.time()
            for mid, info in data.items():
                deadline_ts = float(info.get("deadline_ts", 0.0))
                state = info.get("state", "WAITING_CHEAP")
                if deadline_ts > 0 and now_ts > deadline_ts + 600 and state != "DONE":
                    logger.warning(
                        f"[ARB_V2] startup skipping expired active_arb: market={mid[:20]} "
                        f"state={state} deadline={deadline_ts:.0f} "
                        f"(expired {(now_ts - deadline_ts)/60:.1f}min ago)"
                    )
                    continue
                arb = ActiveArbV2State(
                    market_id=info.get("market_id", mid),
                    expensive_token_id=info.get("expensive_token_id", ""),
                    cheap_token_id=info.get("cheap_token_id", ""),
                    expensive_cost=float(info.get("expensive_cost", 0.0)),
                    expensive_shares=float(info.get("expensive_shares", 0.0)),
                    expensive_tx_hashes=list(info.get("expensive_tx_hashes", [])),
                    cheap_cost=float(info.get("cheap_cost", 0.0)),
                    cheap_shares=float(info.get("cheap_shares", 0.0)),
                    cheap_tx_hashes=list(info.get("cheap_tx_hashes", [])),
                    entry_ts=float(info.get("entry_ts", 0.0)),
                    deadline_ts=deadline_ts,
                    state=state,
                    slug=info.get("slug", ""),
                )
                self._active_arbs[mid] = arb
            if self._active_arbs:
                logger.warning(
                    f"[ARB_V2] restored {len(self._active_arbs)} ActiveArbV2State from disk"
                )
        except Exception as e:
            logger.warning(f"[ARB_V2] _load_state failed: {e}")

    # ------------------------------------------------------------------
    # Circuit breaker
    # ------------------------------------------------------------------
    def _reset_daily_loss_if_needed(self) -> None:
        today = datetime.now(timezone.utc).date().toordinal()
        if self._daily_loss_reset_day != today:
            self._daily_loss_reset_day = today
            self._daily_loss = 0.0

    def _check_circuit_breaker(self) -> bool:
        """True = pass (entry allowed), False = circuit-paused."""
        self._reset_daily_loss_if_needed()
        now_ts = _t.time()
        if now_ts < self._circuit_paused_until_ts:
            return False
        if self._consecutive_failures >= self._max_consecutive_failures:
            self._circuit_paused_until_ts = now_ts + self._circuit_pause_min * 60
            logger.error(
                f"[ARB_V2-CIRCUIT] consecutive {self._consecutive_failures} failures -> "
                f"pause {self._circuit_pause_min}min (until ts={self._circuit_paused_until_ts:.0f})"
            )
            return False
        if self._daily_loss <= -self._daily_loss_limit:
            logger.error(
                f"[ARB_V2-CIRCUIT] daily loss ${self._daily_loss:.2f} <= -${self._daily_loss_limit:.2f} -> pause"
            )
            return False
        return True

    def _record_failure(self, reason: str, loss_usdc: float = 0.0) -> None:
        self._consecutive_failures += 1
        self._daily_loss += loss_usdc
        logger.warning(
            f"[ARB_V2] failure_count +1 -> {self._consecutive_failures}/{self._max_consecutive_failures} "
            f"daily_loss={self._daily_loss:+.2f} reason={reason}"
        )

    def _record_success(self) -> None:
        self._consecutive_failures = 0

    # ------------------------------------------------------------------
    # Entry: expensive leg
    # ------------------------------------------------------------------
    async def enter_expensive_leg(self, market, opp: dict) -> Optional[ActiveArbV2State]:
        """Enter expensive leg.

        Args:
            market: discovery.Market
            opp: detector.should_enter return dict

        Returns:
            ActiveArbV2State if entered, None otherwise.
        """
        market_id = opp["market_id"]

        # Guard 1: circuit breaker
        if not self._check_circuit_breaker():
            logger.debug(f"[ARB_V2] circuit-paused, skip entry market={market_id[:20]}")
            return None

        # Guard 2: max_concurrent
        if len(self._active_arbs) >= self.max_concurrent:
            logger.debug(
                f"[ARB_V2] reached max_concurrent={self.max_concurrent}, skip entry"
            )
            return None

        # Guard 3: this market already has active_arb
        if market_id in self._active_arbs:
            logger.debug(f"[ARB_V2] market {market_id[:20]} already has active_arb, skip")
            return None

        # Guard 4: this market already has any position (directional / legacy ARB)
        if self.pos_mgr.get_position(market_id) is not None:
            logger.debug(
                f"[ARB_V2] market {market_id[:20]} already has position (dir/legacy ARB), skip entry"
            )
            return None

        expensive_token_id = opp["expensive_token_id"]
        cheap_token_id = opp["cheap_token_id"]
        detect_ask = float(opp["expensive_ask"])
        slug = opp.get("slug", "")

        # Pre-entry ask slippage check (real-time OB recheck vs detect_ask)
        try:
            book = self.ob_manager.get_book(expensive_token_id)
            current_ask = book.best_ask if book is not None else None
        except Exception:
            current_ask = None
        if current_ask is None:
            logger.warning(
                f"[ARB_V2] entry abort: expensive OB unavailable market={market_id[:20]}"
            )
            return None
        slippage = (current_ask - detect_ask) * 100  # cents
        if slippage > self.max_slippage_c:
            logger.warning(
                f"[ARB_V2] ARB_V2_SLIPPAGE entry abort: detect_ask={detect_ask:.3f} "
                f"current_ask={current_ask:.3f} slip={slippage:.1f}c > {self.max_slippage_c:.1f}c "
                f"market={market_id[:20]}"
            )
            return None

        # Compute deadline_ts: T-150s
        remaining = float(opp.get("remaining_s", market.seconds_remaining))
        now_ts = _t.time()
        deadline_ts = now_ts + max(0.0, remaining - self.deadline_s)
        if deadline_ts <= now_ts + 30:
            logger.info(
                f"[ARB_V2] entry abort: insufficient time (remaining={remaining:.0f}s, "
                f"deadline {deadline_ts - now_ts:.0f}s from now < 30s)"
            )
            return None

        dry_tag = "(DRY)" if self.dry_run else ""
        logger.info(
            f"[ARB_V2-ENTER] {dry_tag} BUY expensive "
            f"token={expensive_token_id[:20]}... @ {current_ask:.3f} "
            f"size={self.share_per_trade} market={market_id[:20]} "
            f"slug={slug} vol={opp.get('vol', 0):.4f}"
        )

        if self.dry_run:
            arb = ActiveArbV2State(
                market_id=market_id,
                expensive_token_id=expensive_token_id,
                cheap_token_id=cheap_token_id,
                expensive_cost=current_ask,
                expensive_shares=float(self.share_per_trade),
                expensive_tx_hashes=[],
                entry_ts=now_ts,
                deadline_ts=deadline_ts,
                state="WAITING_CHEAP",
                slug=slug,
            )
            self._active_arbs[market_id] = arb
            self._save_state()
            logger.info(
                f"[ARB_V2-ENTER] DRY simulated entry success market={market_id[:20]} "
                f"deadline={self.deadline_s:.0f}s"
            )
            return arb

        # Live trading: IOC BUY
        try:
            res = await self.client.place_limit_order(
                token_id=expensive_token_id,
                side="BUY",
                price=current_ask,
                size=self.share_per_trade,
                order_type=OrderType.FAK,
            )
        except Exception as e:
            logger.error(f"[ARB_V2-ENTER] place_limit_order exception: {e}")
            self._record_failure("enter_exception")
            return None

        if res is None or res.size_matched <= 0:
            logger.warning(
                f"[ARB_V2-ENTER] FAK no fill market={market_id[:20]} "
                f"detect_ask={detect_ask:.3f} current_ask={current_ask:.3f}"
            )
            return None

        actual_cost = float(res.avg_fill_price or current_ask)
        actual_shares = float(res.size_matched)
        tx_hashes = list(getattr(res, "tx_hashes", None) or [])

        # Chain verification (anti ghost-fill)
        if self.chain_verifier is not None and tx_hashes:
            try:
                proxy = getattr(self.client._client.builder, "funder", None)
                if proxy:
                    chain_result = await self.chain_verifier.verify_by_tx_hashes(
                        tx_hashes, proxy
                    )
                    if chain_result is None or chain_result.get("filled_count", 0) == 0:
                        logger.error(
                            f"[ARB_V2] ARB_V2_GHOST_FILL: receipt has no our OrderFilled "
                            f"market={market_id[:20]} tx_count={len(tx_hashes)} "
                            f"-> treat as fake fill, do not create active_arb"
                        )
                        self._record_failure("ghost_fill")
                        return None
            except Exception as e:
                logger.warning(f"[ARB_V2-ENTER] chain verify exception (non-blocking): {e}")

        # Create active state
        arb = ActiveArbV2State(
            market_id=market_id,
            expensive_token_id=expensive_token_id,
            cheap_token_id=cheap_token_id,
            expensive_cost=actual_cost,
            expensive_shares=actual_shares,
            expensive_tx_hashes=tx_hashes,
            entry_ts=now_ts,
            deadline_ts=deadline_ts,
            state="WAITING_CHEAP",
            slug=slug,
        )
        self._active_arbs[market_id] = arb
        self._save_state()

        # Record to PositionManager (direction=ARB_V2_LEG_FAILED placeholder;
        # upgrade to ARB_V2 after cheap leg success in _try_complete_cheap_leg)
        try:
            self.pos_mgr.record_fill(
                market_id=market_id,
                token_id=expensive_token_id,
                direction="ARB_V2_LEG_FAILED",
                shares=actual_shares,
                fill_price=actual_cost,
                slug=slug,
                entry_side="BUY",
            )
        except Exception as e:
            logger.error(f"[ARB_V2-ENTER] record_fill exception: {e}")

        logger.info(
            f"[ARB_V2-ENTER] live filled market={market_id[:20]} "
            f"shares={actual_shares:.2f} cost={actual_cost:.3f} "
            f"tx={len(tx_hashes)} deadline={self.deadline_s:.0f}s"
        )
        return arb

    # ------------------------------------------------------------------
    # Main loop tick: advance all active arbs
    # ------------------------------------------------------------------
    async def tick_arb_v2_lifecycle(self, market_lookup_fn=None) -> None:
        """Per trading-loop tick, advance all active arbs."""
        if not self._active_arbs:
            return

        completed: list[str] = []
        now_ts = _t.time()

        for mid, arb in list(self._active_arbs.items()):
            if arb.state in ("DONE", "FAILED", "TIMEOUT_EXIT", "TIMEOUT_HOLD"):
                completed.append(mid)
                continue

            if arb.state == "WAITING_CHEAP":
                # 1) deadline check
                if now_ts >= arb.deadline_ts:
                    logger.warning(
                        f"[ARB_V2-TIMEOUT] market={mid[:20]} past deadline "
                        f"({(now_ts - arb.deadline_ts):.0f}s ago), trigger fail_exit"
                    )
                    await self._fail_exit(arb, "deadline_timeout")
                    completed.append(mid)
                    continue

                # 2) cheap_ask check
                try:
                    book = self.ob_manager.get_book(arb.cheap_token_id)
                    cheap_ask = book.best_ask if book is not None else None
                except Exception:
                    cheap_ask = None
                if cheap_ask is None:
                    continue
                total_cost = arb.expensive_cost + cheap_ask
                if total_cost <= self.target_max_cost:
                    logger.info(
                        f"[ARB_V2] cheap leg condition met market={mid[:20]} "
                        f"exp_cost={arb.expensive_cost:.3f} cheap_ask={cheap_ask:.3f} "
                        f"total={total_cost:.3f} <= {self.target_max_cost:.3f}"
                    )
                    await self._try_complete_cheap_leg(arb, cheap_ask)
                    if arb.state in ("DONE", "FAILED"):
                        completed.append(mid)

        if completed:
            for mid in completed:
                self._active_arbs.pop(mid, None)
            self._save_state()

    # ------------------------------------------------------------------
    # Cheap leg success path
    # ------------------------------------------------------------------
    async def _try_complete_cheap_leg(self, arb: ActiveArbV2State, cheap_ask: float) -> None:
        """IOC BUY cheap @ cheap_ask to complete hedge."""
        dry_tag = "(DRY)" if self.dry_run else ""
        logger.info(
            f"[ARB_V2-COMPLETE] {dry_tag} BUY cheap "
            f"token={arb.cheap_token_id[:20]}... @ {cheap_ask:.3f} "
            f"size={int(arb.expensive_shares)} market={arb.market_id[:20]}"
        )

        if self.dry_run:
            arb.cheap_cost = cheap_ask
            arb.cheap_shares = arb.expensive_shares
            arb.cheap_tx_hashes = []
            arb.state = "DONE"
            self._record_success()
            ev = 1.0 - (arb.expensive_cost + cheap_ask)
            logger.info(
                f"[ARB_V2-COMPLETE] DRY both legs filled market={arb.market_id[:20]} "
                f"total_cost={arb.expensive_cost + cheap_ask:.3f} "
                f"expected EV ~ ${ev:.3f} x {arb.expensive_shares:.0f} share"
            )
            self._save_state()
            return

        try:
            res = await self.client.place_limit_order(
                token_id=arb.cheap_token_id,
                side="BUY",
                price=cheap_ask,
                size=int(arb.expensive_shares),
                order_type=OrderType.FAK,
            )
        except Exception as e:
            logger.error(f"[ARB_V2-COMPLETE] cheap leg order exception: {e}")
            res = None

        if res is None or res.size_matched <= 0:
            logger.warning(
                f"[ARB_V2-COMPLETE] cheap leg FAK no fill market={arb.market_id[:20]} "
                f"-> retry next tick or deadline triggers fail_exit"
            )
            return

        actual_cheap_cost = float(res.avg_fill_price or cheap_ask)
        actual_cheap_shares = float(res.size_matched)
        cheap_tx_hashes = list(getattr(res, "tx_hashes", None) or [])

        if self.chain_verifier is not None and cheap_tx_hashes:
            try:
                proxy = getattr(self.client._client.builder, "funder", None)
                if proxy:
                    chain_result = await self.chain_verifier.verify_by_tx_hashes(
                        cheap_tx_hashes, proxy
                    )
                    if chain_result is None or chain_result.get("filled_count", 0) == 0:
                        logger.error(
                            f"[ARB_V2] ARB_V2_GHOST_FILL: cheap leg receipt has no our OrderFilled "
                            f"market={arb.market_id[:20]} -> still record, settlement chain arbitration corrects"
                        )
            except Exception as e:
                logger.warning(f"[ARB_V2-COMPLETE] chain verify exception: {e}")

        arb.cheap_cost = actual_cheap_cost
        arb.cheap_shares = actual_cheap_shares
        arb.cheap_tx_hashes = cheap_tx_hashes
        arb.state = "DONE"

        # Upgrade direction in PositionManager: ARB_V2_LEG_FAILED -> ARB_V2
        # record_fill rejects direction merge conflicts, so directly modify pos fields
        pos = self.pos_mgr.get_position(arb.market_id)
        if pos is not None:
            pos.direction = "ARB_V2"
            pos.token_id = f"ARB_V2:{arb.expensive_token_id[:8]}+{arb.cheap_token_id[:8]}"
            try:
                self.pos_mgr._save_positions()
            except Exception:
                pass
            logger.info(f"[ARB_V2-COMPLETE] direction upgraded to ARB_V2")

        self._record_success()
        total_cost = arb.expensive_cost + actual_cheap_cost
        net = 1.0 - total_cost
        logger.info(
            f"[ARB_V2-COMPLETE] live both legs filled market={arb.market_id[:20]} "
            f"total_cost={total_cost:.3f} expected net ~ ${net:.3f}/share x "
            f"{arb.expensive_shares:.0f} share"
        )
        self._save_state()

    # ------------------------------------------------------------------
    # Failure exit: FAK SELL expensive
    # ------------------------------------------------------------------
    async def _fail_exit(self, arb: ActiveArbV2State, reason: str) -> None:
        """超时/失败：保留 expensive leg 持仓 hold 到结算（不 SELL）。

        May06 实战教训：4 笔 ARB_V2 全亏 -$5，根因 _fail_exit FAK SELL @ best_bid 锁定
        spread 损失（笔 3 expensive 实际是 winner 但被 SELL @0.39 锁定 -$0.65；
        若 hold 到 settlement 应得 +$0.49）。

        新设计：
          - cancel 任何 pending 挂单
          - 标记 arb.state = "TIMEOUT_HOLD"（区分于旧 TIMEOUT_EXIT）
          - 从 _active_arbs 移除（由 tick_arb_v2_lifecycle 的 completed list 处理）
          - 持仓保留为 ARB_V2_LEG_FAILED，由 settle 路径链上仲裁处理（main.py
            _apply_gamma_settlement / _settle_expired_market 已有 ARB_V2_LEG_FAILED 分支）
          - 不调用 record_sell（持仓保留）
          - 仍计入 _consecutive_failures + 检查熔断（防止持续 timeout 占资金）
          - 不更新 _daily_loss（结算时才知实际损失）
        """
        logger.warning(
            f"[ARB_V2-TIMEOUT_HOLD] market={arb.market_id[:20]} reason={reason} "
            f"shares={arb.expensive_shares:.2f} entry_cost={arb.expensive_cost:.3f} "
            f"-> 持仓等结算（不 SELL，由 settle 路径链上仲裁单腿胜负）"
        )

        # cancel 任何 pending 挂单（expensive 已成交但 cheap leg 可能还挂着）
        for oid_attr in ("expensive_order_id", "cheap_order_id"):
            oid = getattr(arb, oid_attr, None)
            if oid:
                try:
                    await self.client.cancel_order(oid)
                except Exception:
                    pass

        # 标记状态（tick_arb_v2_lifecycle 看到此 state 会从 _active_arbs 移除）
        arb.state = "TIMEOUT_HOLD"

        # 熔断保护：连续 timeout 也算 failure（防止持续占用资金 + 频繁亏损）
        self._consecutive_failures += 1
        logger.info(
            f"[ARB_V2] failure_count +1 -> {self._consecutive_failures}/"
            f"{self._max_consecutive_failures} (TIMEOUT_HOLD reason={reason})"
        )
        if self._consecutive_failures >= self._max_consecutive_failures:
            self._circuit_paused_until_ts = _t.time() + self._circuit_pause_min * 60
            logger.error(
                f"[ARB_V2-CIRCUIT] consecutive {self._consecutive_failures} failures "
                f"(含 timeout_hold) -> pause {self._circuit_pause_min}min"
            )

        self._save_state()

    # ------------------------------------------------------------------
    # Debug / monitoring
    # ------------------------------------------------------------------
    def get_active_count(self) -> int:
        return len(self._active_arbs)

    def get_state_summary(self) -> dict:
        return {
            "active_count": len(self._active_arbs),
            "consecutive_failures": self._consecutive_failures,
            "daily_loss": self._daily_loss,
            "circuit_paused_until": self._circuit_paused_until_ts,
        }
