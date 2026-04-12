"""
订单管理器：下单、撤单、刷新挂单。
维护当前活跃订单的状态映射。
支持方向性交易和无套利双边下单。

重要说明:
  - Polymarket API 的 OrderArgs.size = token 份额数（shares），不是 USDC 金额
  - 本模块内部用 USDC 做风控，在下单前转换为 shares
  - 公式: shares = usdc_amount / price; cost_usdc = shares * price
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from src.client.polymarket import PolymarketClient, OrderResult
from src.data.orderbook import OrderbookManager
from src.execution.position_manager import PositionManager
from src.strategy.arbitrage import ArbitrageOpportunity
from src.execution.position_manager import Position
from src.strategy.signal import Signal

logger = logging.getLogger(__name__)

# Polymarket 最小下单量
MIN_ORDER_USDC = 5.0
MIN_SHARES = 1.0


@dataclass
class ActiveOrder:
    order_id: str
    market_id: str
    token_id: str
    side: str           # "BUY"
    price: float
    size: float         # token 份额数（shares），非 USDC
    direction: str      # "UP" or "DOWN"
    signal_score: float

    @property
    def cost_usdc(self) -> float:
        """该订单占用的 USDC 金额。"""
        return self.price * self.size


class OrderManager:
    """
    管理单个市场的挂单生命周期。
    策略：每个市场同时最多维持一个方向的限价单。
    若信号方向改变或价格偏移超过 refresh_threshold，则撤单重挂。
    """

    def __init__(self, config: dict, client: PolymarketClient, position_manager: PositionManager,
                 ob_manager: OrderbookManager = None):
        self.client = client
        self.pos_mgr = position_manager
        self.ob_manager = ob_manager
        self.order_size_usdc = config["execution"]["order_size_usdc"]
        self.price_tick = config["execution"]["price_tick"]
        self.refresh_threshold = config["execution"]["refresh_threshold"]
        # 入场价格上限 — 只在 token ≤ 此价格时入场（确保赔率平衡）
        self.max_entry_price = config["execution"].get("max_entry_price", 0.55)
        # market_id → ActiveOrder
        self._active_orders: dict[str, ActiveOrder] = {}

    def get_active_order(self, market_id: str) -> Optional[ActiveOrder]:
        return self._active_orders.get(market_id)

    def refresh_orders(
        self,
        signal: Signal,
        market,
        allowed_size_usdc: float,
    ) -> Optional[ActiveOrder]:
        """
        根据信号决定是否需要：
          1. 取消现有挂单（方向变化 / 价格漂移）
          2. 下新单

        allowed_size_usdc: 风控允许的最大下单金额（USDC）
        返回新挂单（如有），否则返回 None。
        """
        market_id = signal.market_id
        existing = self._active_orders.get(market_id)

        # 已结算市场不下单
        if self.pos_mgr.is_settled(market_id):
            if existing:
                self._cancel_order(market_id)
            return None

        # 信号为 NONE → 撤销所有挂单
        if signal.direction == "NONE":
            if existing:
                self._cancel_order(market_id)
            return None

        # 确定目标 token 和价格
        # v3.1: 使用 signal.target_price（= ask 价格，实际执行价）
        # 而非 fair_value（理论价，可能远高于 ask → 被 max_entry_price 误拦）
        if signal.direction == "UP":
            token_id = market.token_id_up
        else:
            token_id = market.token_id_down

        if signal.target_price > 0:
            target_price = signal.target_price  # ask 价格（更准确）
        elif signal.direction == "UP":
            target_price = self._calc_limit_price(signal.fair_value_up, signal.direction)
        else:
            target_price = self._calc_limit_price(1.0 - signal.fair_value_up, signal.direction)

        # ====== 入场价格上限 — 确保赔率平衡 ======
        # token > max_entry_price 时不入场（赔率太差）
        # 例: 买入 @0.70 → 赢 $3, 输 $7 → 需 70%+ 胜率
        # 限制 @0.55 → 赢 $4.5, 输 $5.5 → 只需 55% 胜率
        if target_price > self.max_entry_price:
            if existing:
                self._cancel_order(market_id)
            logger.debug(
                f"入场价 {target_price:.2f} > 上限 {self.max_entry_price:.2f}，"
                f"赔率不足，跳过 市场={market_id[:20]}"
            )
            return None

        # ====== 方向翻转保护 ======
        # 如果 pos_mgr 中已有该市场的持仓且方向不同，禁止翻转
        # 否则会出现 UP@51c + DOWN@50c = $1.01 保亏
        existing_pos = self.pos_mgr.get_position(market_id)
        if existing_pos and existing_pos.direction != signal.direction:
            logger.info(
                f"方向翻转保护: 市场={market_id[:20]} "
                f"已持仓={existing_pos.direction} 新信号={signal.direction} → 保持持仓等待结算"
            )
            if existing:
                self._cancel_order(market_id)
            return None

        # 检查是否需要刷新
        if existing:
            price_drift = abs(existing.price - target_price)
            direction_changed = existing.direction != signal.direction
            if direction_changed or price_drift >= self.refresh_threshold:
                logger.info(
                    f"刷新挂单 市场={market_id[:20]} "
                    f"方向变化={direction_changed} 价格漂移={price_drift:.3f}"
                )
                self._cancel_order(market_id)
            else:
                # 现有挂单仍然有效，不需要重挂
                return existing

        # ====== USDC → shares 转换（优先使用 Kelly 仓位）======
        kelly_usdc = getattr(signal, 'kelly_size_usdc', 0.0)
        if kelly_usdc > 0:
            size_usdc = min(kelly_usdc, allowed_size_usdc)
        else:
            size_usdc = min(self.order_size_usdc, allowed_size_usdc)
        if size_usdc < MIN_ORDER_USDC or target_price <= 0:
            logger.debug(f"风控限制，允许金额 {allowed_size_usdc:.2f} < {MIN_ORDER_USDC} USDC，跳过下单")
            return None

        shares = round(size_usdc / target_price, 2)
        if shares < MIN_SHARES:
            logger.debug(f"计算份额 {shares:.2f} < {MIN_SHARES}，跳过下单")
            return None

        # ====== 订单簿深度检查（FAK 前置校验）======
        # 确认目标价位有对手盘，避免无意义的 API 调用
        if self.ob_manager and not self.client.dry_run:
            book = self.ob_manager.get_book(token_id)
            if book is None or not book.asks:
                logger.info(f"订单簿为空，跳过下单: token={token_id[:16]}")
                return None
            current_ask = book.best_ask
            if current_ask is None or target_price < current_ask - 0.02:
                # 目标价远低于当前 ask，不可能成交
                logger.info(
                    f"目标价 {target_price:.2f} < 当前ask {current_ask} - 2c，"
                    f"无对手盘，跳过下单"
                )
                return None
            # 检查 ask 侧在目标价位的可用深度
            available = sum(
                lvl.size for lvl in book.asks
                if lvl.price <= target_price + 0.01
            )
            if available < MIN_SHARES:
                logger.info(
                    f"目标价 {target_price:.2f} 处深度不足: "
                    f"available={available:.1f} < {MIN_SHARES}，跳过下单"
                )
                return None
            logger.debug(
                f"订单簿确认: ask={current_ask} 深度={available:.1f} "
                f"目标价={target_price:.2f} shares={shares:.2f}"
            )

        # 下单（size 参数 = shares，非 USDC）
        result = self.client.place_limit_order(
            token_id=token_id,
            side="BUY",
            price=target_price,
            size=shares,
        )

        if result:
            # FAK 部分成交: 用实际成交量，不用请求量
            filled_shares = result.size_matched if result.size_matched > 0 else shares

            order = ActiveOrder(
                order_id=result.order_id,
                market_id=market_id,
                token_id=token_id,
                side="BUY",
                price=target_price,
                size=filled_shares,
                direction=signal.direction,
                signal_score=signal.combined_score,
            )
            self._active_orders[market_id] = order

            # 仅首次建仓时记录成交（刷新挂单不重复记录）
            if not existing_pos:
                self.pos_mgr.record_fill(
                    market_id=market_id,
                    token_id=token_id,
                    direction=signal.direction,
                    shares=filled_shares,
                    fill_price=target_price,
                )
            else:
                logger.debug(
                    f"刷新挂单（不重复记仓）: 市场={market_id[:20]} "
                    f"{signal.direction} {shares:.2f}份 @{target_price:.3f}"
                )
            return order

        return None

    def cancel_market_orders(self, market_id: str) -> None:
        """撤销指定市场的所有挂单（包括套利订单）。"""
        # 收集所有包含该 market_id 的 key（普通订单 + 套利订单）
        keys_to_remove = [
            k for k, o in self._active_orders.items()
            if k == market_id or k.startswith(f"{market_id}_") or o.market_id == market_id
        ]
        for k in keys_to_remove:
            order = self._active_orders.pop(k, None)
            if order and order.order_id != "dry_run":
                self.client.cancel_order(order.order_id)

    def cancel_all(self) -> None:
        """退出时撤销所有挂单。"""
        self.client.cancel_all()
        self._active_orders.clear()

    def _cancel_order(self, market_id: str) -> None:
        order = self._active_orders.pop(market_id, None)
        if order and order.order_id != "dry_run":
            self.client.cancel_order(order.order_id)

    def _calc_limit_price(self, fair_value: float, direction: str) -> float:
        """
        在公允价值的基础上略微让利挂单，以提高成交概率。
        做市商模式：挂在公允价值内侧半格。
        方向性模式：挂在公允价值处（直接挂）。
        """
        # 买入 Up/Down token 时，价格略低于公允价值以充当被动做市
        offset = self.price_tick * 0.5
        price = fair_value - offset
        # 四舍五入到 tick
        rounded = round(price / self.price_tick) * self.price_tick
        return max(0.01, min(0.99, rounded))

    # ------------------------------------------------------------------
    # 套利下单（含单腿保护 + 等量份额）
    # ------------------------------------------------------------------
    def execute_arbitrage(
        self,
        opp: ArbitrageOpportunity,
        market,
        allowed_size_usdc: float,
    ) -> bool:
        """
        执行无套利双边下单：同时买入 Up 和 Down token。

        核心修正：两腿必须买入相同份额数 N
          N = budget_usdc / (ask_up + ask_down)
          Up 腿成本  = N × ask_up
          Down 腿成本 = N × ask_down
          总成本      = N × (ask_up + ask_down)
          结算收入    = N × $1.00（必有一腿赢）
          净利        = N × (1 - ask_up - ask_down) - 手续费

        单腿保护策略（非原子执行的核心风险对冲）：
        ┌──────────────────────────────────────────────────────┐
        │ 场景 1: 两腿都下单成功          → 正常套利，等结算    │
        │ 场景 2: 第一腿失败              → 不下第二腿，零损失  │
        │ 场景 3: 第一腿成功，第二腿失败  → 立即撤销第一腿     │
        │ 场景 4: 第一腿成交，第二腿失败  → 转为方向性持仓管理  │
        └──────────────────────────────────────────────────────┘

        先下流动性更差的一腿（更可能失败的先试），成功后再下另一腿。
        """
        exec_usdc = min(opp.max_executable, allowed_size_usdc)
        if exec_usdc < MIN_ORDER_USDC:
            return False

        # ====== 等量份额计算 ======
        total_price = opp.ask_up + opp.ask_down
        if total_price <= 0 or total_price >= 1.0:
            logger.warning(f"[ARB] 无套利空间: ask_up + ask_down = {total_price:.3f} >= 1.00")
            return False

        shares = round(exec_usdc / total_price, 2)
        if shares < MIN_SHARES:
            return False

        actual_cost = shares * total_price
        actual_profit = shares * (1.0 - total_price)

        logger.info(
            f"[ARB] 发现套利: {opp.question} | "
            f"Up@{opp.ask_up:.2f} + Down@{opp.ask_down:.2f} = {total_price:.3f} | "
            f"份额={shares:.0f} 成本=${actual_cost:.2f} 预期净利=${actual_profit:.2f}"
        )

        # 策略：先下深度更浅（更难成交）的一腿
        if opp.size_up <= opp.size_down:
            first_token, first_price, first_dir = market.token_id_up, opp.ask_up, "ARB_UP"
            second_token, second_price, second_dir = market.token_id_down, opp.ask_down, "ARB_DOWN"
            first_label, second_label = "Up", "Down"
        else:
            first_token, first_price, first_dir = market.token_id_down, opp.ask_down, "ARB_DOWN"
            second_token, second_price, second_dir = market.token_id_up, opp.ask_up, "ARB_UP"
            first_label, second_label = "Down", "Up"

        # === 第一腿（shares 份额，非 USDC）===
        result_first = self.client.place_limit_order(
            token_id=first_token, side="BUY", price=first_price, size=shares,
        )
        if result_first is None:
            logger.info(f"[ARB] {first_label}侧下单失败，放弃套利（零损失）")
            return False

        # === 第二腿（相同 shares 份额）===
        result_second = self.client.place_limit_order(
            token_id=second_token, side="BUY", price=second_price, size=shares,
        )
        if result_second is None:
            logger.warning(
                f"[ARB] {second_label}侧下单失败! 立即撤销{first_label}侧 {result_first.order_id}"
            )
            cancel_ok = self.client.cancel_order(result_first.order_id)
            if cancel_ok:
                logger.info(f"[ARB] {first_label}侧已撤销，套利中止（零损失）")
            else:
                # 场景 4: 第一腿可能已成交，无法撤销 → 转为方向性持仓
                logger.warning(
                    f"[ARB] {first_label}侧撤单失败（可能已成交）! "
                    f"转为方向性持仓管理，由风控系统接管"
                )
                direction = "UP" if first_dir == "ARB_UP" else "DOWN"
                self.pos_mgr.record_fill(
                    market_id=opp.market_id,
                    token_id=first_token,
                    direction=direction,
                    shares=shares,
                    fill_price=first_price,
                )
                self._active_orders[opp.market_id] = ActiveOrder(
                    order_id=result_first.order_id,
                    market_id=opp.market_id,
                    token_id=first_token,
                    side="BUY",
                    price=first_price,
                    size=shares,
                    direction=direction,
                    signal_score=0.0,
                )
            return False

        # === 场景 1: 双腿都成功（等量 shares）===
        logger.info(
            f"[ARB] 双边下单成功! 份额={shares:.0f} "
            f"{first_label}={result_first.order_id[:16]} "
            f"{second_label}={result_second.order_id[:16]}"
        )
        # 记录套利双腿成交（等量份额）
        for tok, px, d in [
            (market.token_id_up, opp.ask_up, "ARB_UP"),
            (market.token_id_down, opp.ask_down, "ARB_DOWN"),
        ]:
            self.pos_mgr.record_fill(
                market_id=opp.market_id,
                token_id=tok,
                direction=d,
                shares=shares,
                fill_price=px,
            )
        self._active_orders[f"{opp.market_id}_arb_up"] = ActiveOrder(
            order_id=(result_first if first_dir == "ARB_UP" else result_second).order_id,
            market_id=opp.market_id,
            token_id=market.token_id_up,
            side="BUY",
            price=opp.ask_up,
            size=shares,
            direction="ARB_UP",
            signal_score=0.0,
        )
        self._active_orders[f"{opp.market_id}_arb_down"] = ActiveOrder(
            order_id=(result_first if first_dir == "ARB_DOWN" else result_second).order_id,
            market_id=opp.market_id,
            token_id=market.token_id_down,
            side="BUY",
            price=opp.ask_down,
            size=shares,
            direction="ARB_DOWN",
            signal_score=0.0,
        )
        return True

    # ------------------------------------------------------------------
    # 主动卖出（提前退出）
    # ------------------------------------------------------------------
    def place_exit_order(
        self,
        signal: Signal,
        market,
        position: Position,
    ) -> bool:
        """
        执行提前退出：卖出持有的 token。

        signal.target_price: 目标卖价（通常是 best_bid）
        signal.exit_reason: 退出原因

        返回 True 表示成功。
        """
        market_id = signal.market_id

        # 先撤销该市场的所有买单
        self._cancel_order(market_id)

        sell_price = signal.target_price
        shares = position.shares

        if shares <= 0 or sell_price <= 0:
            logger.warning(f"退出失败: shares={shares:.2f} sell_price={sell_price:.3f}")
            return False

        # 订单簿检查: 确认 bid 侧有买家
        if self.ob_manager and not self.client.dry_run:
            book = self.ob_manager.get_book(position.token_id)
            if book is None or not book.bids:
                logger.info(f"退出跳过: 订单簿无 bid，持仓到结算 市场={market_id[:20]}")
                return False
            current_bid = book.best_bid
            if current_bid is None or sell_price > current_bid + 0.02:
                logger.info(
                    f"退出跳过: 目标卖价 {sell_price:.2f} > 当前bid {current_bid} + 2c，"
                    f"无买家，持仓到结算"
                )
                return False

        # 下 SELL 限价单
        result = self.client.place_limit_order(
            token_id=position.token_id,
            side="SELL",
            price=sell_price,
            size=shares,
        )

        if result:
            # FOK 成交确认后才记录卖出
            self.pos_mgr.record_sell(
                market_id=market_id,
                sell_price=sell_price,
                exit_reason=signal.exit_reason,
            )
            # 清理该市场所有挂单（含套利双腿）
            self.cancel_market_orders(market_id)
            logger.info(
                f"退出执行: {position.direction} {shares:.2f}份 @{sell_price:.3f} "
                f"原因={signal.exit_reason} status={result.status} 市场={market_id[:20]}"
            )
            return True

        logger.error(f"退出下单失败（FOK 未成交）: 市场={market_id[:20]}")
        return False

    def all_active_orders(self) -> list[ActiveOrder]:
        return list(self._active_orders.values())
