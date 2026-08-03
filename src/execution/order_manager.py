"""
订单管理器：下单、撤单、刷新挂单。
维护当前活跃订单的状态映射。
支持方向性交易和无套利双边下单。

重要说明:
  - Polymarket API 的 OrderArgs.size = token 份额数（shares），不是 USDC 金额
  - 本模块内部用 USDC 做风控，在下单前转换为 shares
  - 公式: shares = usdc_amount / price; cost_usdc = shares * price
"""

import asyncio
import logging
import math
import time as _time
from dataclasses import dataclass, field
from typing import Optional

from py_clob_client.clob_types import OrderType

from src.client.polymarket import PolymarketClient, OrderResult
from src.data.orderbook import OrderbookManager
from src.execution.position_manager import PositionManager
from src.strategy.arbitrage import ArbitrageOpportunity
from src.execution.position_manager import Position
from src.strategy.signal import Signal

logger = logging.getLogger(__name__)

# Polymarket 最小下单量
MIN_ORDER_USDC = 2.5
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
    slug: str = ""      # 市场 slug

    @property
    def cost_usdc(self) -> float:
        """该订单占用的 USDC 金额。"""
        return self.price * self.size


@dataclass
class ActiveArbState:
    """套利双腿订单生命周期状态（May05 Polybot 模型移植）。

    Polybot 风格：双腿 GTC maker 挂单 + 主循环 tick 状态机管理：
      QUOTING       双腿都挂单等成交
      ONE_FILLED    一腿已成交，另一腿继续挂（可能 skew 升 1 tick）
      DONE          双腿都成交，已 record_fill
      TAKER_FB      超时切 taker 吃 ask
      CANCELLED     失败/超时撤销
    """
    market_id: str
    up_token_id: str
    down_token_id: str
    target_shares: int
    up_order_id: Optional[str] = None
    down_order_id: Optional[str] = None
    up_price: float = 0.0
    down_price: float = 0.0
    up_matched: float = 0.0
    down_matched: float = 0.0
    up_avg_fill: float = 0.0
    down_avg_fill: float = 0.0
    created_ts: float = 0.0
    last_repriced_ts: float = 0.0
    state: str = "QUOTING"
    slug: str = ""
    initial_total_cost: float = 0.0  # 初始报价总和（用于诊断）
    # 链上验证（May05 — 应对 Polymarket get_order_status 撮合 lag）
    up_tx_hashes: list = field(default_factory=list)    # CLOB 返回的 UP 腿成交 tx
    down_tx_hashes: list = field(default_factory=list)  # CLOB 返回的 DOWN 腿成交 tx
    # 单腿 timing（May05 第二轮 — Polybot spec 移植：单腿后 60s 触发 taker）
    first_fill_ts: float = 0.0       # 第一次发现单腿成交时间（用于 taker 触发计时）
    skew_count: int = 0               # 已 skew 次数（上限 3 防漂移过远）


@dataclass
class GtcOrderState:
    """GTC 挂单完整生命周期状态。"""
    order_id: str
    market_id: str
    token_id: str
    direction: str          # "UP" or "DOWN"
    price: float            # 挂单价（BUY DN=买入价；SELL UP=卖出UP的价格，P&L记账用1-price）
    size_shares: int        # 请求份额
    size_filled: float      # 已成交份额
    created_at: float       # time.time() 创建时间
    fair_value_at_create: float  # 创建时的 fair_value
    signal_score: float
    status: str = "LIVE"    # "LIVE" | "FILLED" | "PARTIAL" | "CANCELLED"
    slug: str = ""          # 市场 slug
    avg_fill_price: float = 0.0  # 轮询查到的实际平均成交价（0=未知，调用方用 price 兜底）
    entry_side: str = "BUY"     # "BUY"=正常买DN，"SELL"=卖空UP（等价做空）
    hold_to_settlement: bool = False  # May16 HTS / May26 LFE 强制 hold 标记
    signal_source: str = "microstructure"  # May26: 信号源传递到 record_fill
    model_version: str = ""  # May26 C: 模型版本 tag
    model_temperature: float = 1.0  # May26 C: 模型 T tag
    fill_favorable_since: float = 0.0  # 6-21: dry-run 成交持续性起算时间戳(0=当前盘口不利)

    @property
    def age_s(self) -> float:
        return _time.time() - self.created_at

    @property
    def fill_pct(self) -> float:
        return self.size_filled / self.size_shares if self.size_shares > 0 else 0.0

    @property
    def cost_usdc(self) -> float:
        effective_price = self.avg_fill_price if self.avg_fill_price > 0 else self.price
        return effective_price * self.size_filled


class OrderManager:
    """
    管理单个市场的挂单生命周期。
    策略：每个市场同时最多维持一个方向的限价单。
    若信号方向改变或价格偏移超过 refresh_threshold，则撤单重挂。
    """

    def __init__(self, config: dict, client: PolymarketClient, position_manager: PositionManager,
                 ob_manager: OrderbookManager = None, risk_manager=None):
        self.client = client
        self.pos_mgr = position_manager
        self.ob_manager = ob_manager
        # Hold-to-Settle 实验额度/计数器（May16 方案 A，通过 set_risk_manager 注入也可）
        self.risk_mgr = risk_manager
        self.order_size_usdc = config["execution"]["order_size_usdc"]
        # 固定股数实验(6-28): >0 时每单固定此股数, 绕过Kelly/高价缩仓/HTS sizing。0=用Kelly(默认)。凯利代码完整保留未删。
        self.fixed_order_shares = int(config["execution"].get("fixed_order_shares", 0))
        # 固定金额实验(6-29): >0 时每单≈此USD(绕过Kelly), 股数=int(usd/价)但不低于Polymarket 5股最低。优先级低于fixed_order_shares。
        self.fixed_order_usdc = float(config["execution"].get("fixed_order_usdc", 0.0))
        self.price_tick = config["execution"]["price_tick"]
        self.refresh_threshold = config["execution"]["refresh_threshold"]
        # 滞后狙击(7-12): stale-quote 捕获。依据 8天OB扫描 339次 WR70% 毛EV+0.169/股。
        _lag = config.get("lag_sniper", {}) or {}
        self.lag_snipe_min_ask = float(_lag.get("min_ask", 0.40))
        self.lag_snipe_max_ask = float(_lag.get("max_ask", 0.60))
        self.lag_snipe_order_usdc = float(_lag.get("order_usdc", 5.0))
        self.lag_snipe_cooldown_s = float(_lag.get("cooldown_s", 20.0))
        self._lag_snipe_last: dict[str, float] = {}  # market_id → 上次尝试时刻(成败均冷却)
        # 突破追踪(8-02): 大位移方向确认追单。依据 1256窗口回测 WR97-100% EV+0.23~0.44/股。
        _brk = config.get("breakout_entry", {}) or {}
        self.breakout_min_ask = float(_brk.get("min_ask", 0.50))
        self.breakout_max_ask = float(_brk.get("max_ask", 0.75))
        self.breakout_order_usdc = float(_brk.get("order_usdc", 5.0))
        self.breakout_cooldown_s = float(_brk.get("cooldown_s", 10.0))
        self._breakout_last: dict[str, float] = {}  # market_id → 上次尝试时刻
        # 入场价格上限 — 只在 token ≤ 此价格时入场（确保赔率平衡）
        self.max_entry_price = config["execution"].get("max_entry_price", 0.88)
        # 入场价格下限 — 低于此价市场共识不足（50/50区间），止损也难触发
        self.min_entry_price = config["execution"].get("min_entry_price", 0.0)
        # market_id → ActiveOrder
        self._active_orders: dict[str, ActiveOrder] = {}
        # GTC Maker 入场
        self.entry_mode = config["execution"].get("entry_mode", "fak")
        self.fak_edge_threshold = config["execution"].get("fak_edge_threshold", 0.15)  # 高 edge → 强制 FAK
        self.fak_retry_slippage = config["execution"].get("fak_retry_slippage", 0.08)  # FAK空书重试最大追价
        self.gtc_edge_buffer = config["execution"].get("gtc_edge_buffer", 0.03)
        self.gtc_max_age_s = config["execution"].get("gtc_max_age_s", 60)
        self.gtc_reprice_threshold = config["execution"].get("gtc_reprice_threshold", 0.03)
        self.gtc_min_fill_pct = config["execution"].get("gtc_min_fill_pct", 0.3)
        self.gtc_cancel_grace_s = config["execution"].get("gtc_cancel_grace_s", 15)
        # 6-21: dry-run 成交持续性(秒)。有利盘口须持续此时长才模拟成交, 修正止盈乐观(瞬时闪现的bid实盘抓不住)
        self.dry_run_fill_persist_s = config["execution"].get("dry_run_fill_persist_s", 1.0)
        # P0 mid_drift 撤单（May06 #2161394 教训）：
        # GTC 挂单期 mid 远离挂单价 → 市场已远走 → 再被成交 = 接 informed flow 抛盘
        # 默认 0.15（15c）：信号入场价 vs mid 现在偏离超过此值即撤单
        self.gtc_mid_drift_max = config["execution"].get("gtc_mid_drift_max", 0.15)
        self._gtc_orders: dict[str, GtcOrderState] = {}  # market_id → GtcOrderState (入场)
        # Maker 退出
        self._exit_gtc: dict[str, GtcOrderState] = {}   # market_id → GtcOrderState (退出 SELL)
        self.exit_gtc_fallback_time_s = config["execution"].get("exit_gtc_fallback_time_s", 30)
        self.exit_gtc_reprice_drift = config["execution"].get("exit_gtc_reprice_drift", 0.02)
        # Fix 2: FAK空书 edge 追踪 — 记录空书时的 edge，用于后续信号质量恶化检测
        self._fak_empty_book_edge: dict[str, float] = {}  # market_id → edge at FAK空书时刻
        # ARB GTC maker 模式（May05 Polybot 模型）— ARB 状态机
        self._active_arbs: dict[str, ActiveArbState] = {}  # market_id → ActiveArbState
        # ARB 配置
        arb_cfg = config.get("arbitrage", {})
        self.arb_max_age_s = float(arb_cfg.get("gtc_max_age_s", 180))      # GTC 最大存活时长
        self.arb_taker_fb_s = float(arb_cfg.get("taker_fallback_remaining_s", 60))  # 距结算多少秒切 taker
        self.arb_skew_tick = float(arb_cfg.get("skew_tick", 0.01))          # 一腿成交后另一腿提价
        # ActiveArbState 持久化（May05 防重启丢失 ONE_FILLED 状态导致单腿裸位）
        from pathlib import Path as _ArbPath
        self._arb_state_path = _ArbPath("logs/arb_state.json")
        self._load_arb_state()
        # 高价缩仓：入场价超过阈值时赔率不对称（赢面窄、输面宽），按乘数缩减仓位
        self.high_price_size_threshold = config["execution"].get("high_price_size_threshold", 0.70)
        self.high_price_size_multiplier = config["execution"].get("high_price_size_multiplier", 0.80)
        # Phase 4: Polygon RPC 链上验证（绕过 Polymarket CLOB 撒谎）
        try:
            from src.client.chain_verifier import ChainVerifier
            self.chain_verifier = ChainVerifier()
        except Exception as _e_cv:
            logger.warning(f"ChainVerifier 初始化失败，Phase 4 不可用: {_e_cv}")
            self.chain_verifier = None

    def _save_arb_state(self) -> None:
        """持久化 _active_arbs 到 JSON。每次状态变更后调用。"""
        import json as _json
        try:
            data = {}
            for mid, arb in self._active_arbs.items():
                data[mid] = {
                    "market_id": arb.market_id,
                    "up_token_id": arb.up_token_id,
                    "down_token_id": arb.down_token_id,
                    "target_shares": arb.target_shares,
                    "up_order_id": arb.up_order_id,
                    "down_order_id": arb.down_order_id,
                    "up_price": arb.up_price,
                    "down_price": arb.down_price,
                    "up_matched": arb.up_matched,
                    "down_matched": arb.down_matched,
                    "up_avg_fill": arb.up_avg_fill,
                    "down_avg_fill": arb.down_avg_fill,
                    "created_ts": arb.created_ts,
                    "last_repriced_ts": arb.last_repriced_ts,
                    "state": arb.state,
                    "slug": arb.slug,
                    "initial_total_cost": arb.initial_total_cost,
                    "first_fill_ts": arb.first_fill_ts,
                    "skew_count": arb.skew_count,
                }
            self._arb_state_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._arb_state_path, "w") as f:
                _json.dump(data, f, indent=2)
        except Exception as e:
            logger.warning(f"[ARB] _save_arb_state 失败: {e}")

    def _load_arb_state(self) -> None:
        """启动时恢复 _active_arbs。重启后继续 lifecycle 推进，避免单腿裸位丢失。"""
        import json as _json
        if not self._arb_state_path.exists():
            return
        try:
            with open(self._arb_state_path, "r") as f:
                data = _json.load(f)
            count = 0
            for mid, info in data.items():
                if info.get("state") == "DONE":
                    continue  # 已完成的不恢复
                # ★ GAP #5 fix：过期检查（May01 教训，参考 _load_positions）
                slug = info.get("slug", "")
                if slug:
                    try:
                        from src.execution.position_manager import PositionManager
                        import time as _t_load
                        res_ts = PositionManager._slug_resolution_ts(slug)
                        if res_ts > 0 and _t_load.time() > res_ts + 300:
                            logger.info(
                                f"[ARB] 启动时丢弃过期 ARB state 市场={mid[:16]} "
                                f"slug={slug} (结算时间已过{(_t_load.time() - res_ts)/60:.0f}min)"
                            )
                            continue
                    except Exception as _e_exp:
                        logger.debug(f"[ARB] _load_arb_state 过期检查异常: {_e_exp}")
                arb = ActiveArbState(
                    market_id=info["market_id"],
                    up_token_id=info["up_token_id"],
                    down_token_id=info["down_token_id"],
                    target_shares=info["target_shares"],
                    up_order_id=info.get("up_order_id"),
                    down_order_id=info.get("down_order_id"),
                    up_price=info.get("up_price", 0.0),
                    down_price=info.get("down_price", 0.0),
                    up_matched=info.get("up_matched", 0.0),
                    down_matched=info.get("down_matched", 0.0),
                    up_avg_fill=info.get("up_avg_fill", 0.0),
                    down_avg_fill=info.get("down_avg_fill", 0.0),
                    created_ts=info.get("created_ts", 0.0),
                    last_repriced_ts=info.get("last_repriced_ts", 0.0),
                    state=info.get("state", "QUOTING"),
                    slug=info.get("slug", ""),
                    initial_total_cost=info.get("initial_total_cost", 0.0),
                    first_fill_ts=info.get("first_fill_ts", 0.0),
                    skew_count=info.get("skew_count", 0),
                )
                self._active_arbs[mid] = arb
                count += 1
            if count > 0:
                logger.warning(
                    f"[ARB] 从磁盘恢复 {count} 个 ActiveArbState，下一次 tick_arb_lifecycle 将继续推进"
                )
        except Exception as e:
            logger.warning(f"[ARB] _load_arb_state 失败: {e}")

    def _high_price_size_mult(self, price: float) -> float:
        """高价入场仓位乘数：入场价超过阈值时返回缩仓比例，否则返回 1.0。"""
        if price > self.high_price_size_threshold:
            return self.high_price_size_multiplier
        return 1.0

    def get_active_order(self, market_id: str) -> Optional[ActiveOrder]:
        return self._active_orders.get(market_id)

    async def refresh_orders(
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
                await self._cancel_order(market_id)
            return None

        # 信号为 NONE → 撤销所有挂单
        if signal.direction == "NONE":
            if existing:
                await self._cancel_order(market_id)
            return None

        if signal.direction == "UP":
            token_id = market.token_id_up
        else:
            token_id = market.token_id_down

        if signal.target_price > 0:
            target_price = signal.target_price
        elif signal.direction == "UP":
            target_price = self._calc_limit_price(signal.fair_value_up, signal.direction)
        else:
            target_price = self._calc_limit_price(1.0 - signal.fair_value_up, signal.direction)

        if target_price > self.max_entry_price:
            if existing:
                await self._cancel_order(market_id)
            logger.info(
                f"入场价 {target_price:.2f} > 上限 {self.max_entry_price:.2f}，"
                f"赔率不足，跳过 市场={market_id[:20]}"
            )
            return None

        if self.min_entry_price > 0 and target_price < self.min_entry_price:
            if existing:
                await self._cancel_order(market_id)
            logger.info(
                f"入场价 {target_price:.2f} < 下限 {self.min_entry_price:.2f}，"
                f"市场共识不足，跳过 市场={market_id[:20]}"
            )
            return None

        # 6-22 补漏: target_price 是限价, 但若实时 best_ask < 下限, BUY 会以 ask 成交(price improvement)
        # → 漏入便宜桶(<0.45 方向准确率仅36%, Gamma实测反指)。检查实时 ask, 低于下限则跳过。
        if self.min_entry_price > 0 and self.ob_manager is not None:
            _bk = self.ob_manager.get_book(token_id)
            if _bk is not None and _bk.best_ask is not None and 0 < _bk.best_ask < self.min_entry_price:
                if existing:
                    await self._cancel_order(market_id)
                logger.info(
                    f"实时ask {_bk.best_ask:.2f} < 下限 {self.min_entry_price:.2f}，"
                    f"便宜桶规避(防price-improvement漏入)，跳过 市场={market_id[:20]}"
                )
                return None

        existing_pos = self.pos_mgr.get_position(market_id)
        if existing_pos and existing_pos.direction != signal.direction:
            logger.info(
                f"方向翻转保护: 市场={market_id[:20]} "
                f"已持仓={existing_pos.direction} 新信号={signal.direction} → 保持持仓等待结算"
            )
            if existing:
                await self._cancel_order(market_id)
            return None

        # Fix 2: FAK空书 edge 恶化检测 — 空书后 edge 减半则阻断入场
        if market_id in self._fak_empty_book_edge and not existing_pos:
            prior_edge = self._fak_empty_book_edge[market_id]
            cur_edge = getattr(signal, 'edge', 0.0) or 0.0
            if prior_edge > 0 and cur_edge < prior_edge * 0.5:
                logger.info(
                    f"[FAK空书警戒] edge恶化阻断: 空书时edge={prior_edge:.4f} "
                    f"当前edge={cur_edge:.4f} (<50%)，本窗口不再入场 市场={market_id[:20]}"
                )
                return None

        if existing:
            price_drift = abs(existing.price - target_price)
            direction_changed = existing.direction != signal.direction
            if direction_changed or price_drift >= self.refresh_threshold:
                logger.info(
                    f"刷新挂单 市场={market_id[:20]} "
                    f"方向变化={direction_changed} 价格漂移={price_drift:.3f}"
                )
                await self._cancel_order(market_id)
            else:
                return existing

        # 固定sizing目标股数: fixed_order_shares优先, 否则 fixed_order_usdc/价(≥Polymarket 5股最低); 0=用Kelly
        _fixed_tgt = self.fixed_order_shares if self.fixed_order_shares > 0 else (max(5, int(self.fixed_order_usdc / target_price)) if self.fixed_order_usdc > 0 and target_price > 0 else 0)
        _fixed = _fixed_tgt > 0
        _fixed_eff = 0
        if _fixed:
            # 固定sizing(6-28股数/6-29金额): 绕过Kelly, 固定股数(仍受风控 allowed_size_usdc 上限)。凯利逻辑保留在else, 两开关都0时恢复。
            _fixed_eff = min(_fixed_tgt, int(allowed_size_usdc / target_price)) if target_price > 0 else 0
            size_usdc = _fixed_eff * target_price
        else:
            kelly_usdc = getattr(signal, 'kelly_size_usdc', 0.0)
            if kelly_usdc > 0:
                size_usdc = min(kelly_usdc, allowed_size_usdc)
            else:
                size_usdc = min(self.order_size_usdc, allowed_size_usdc)

        # Hold-to-Settle 实验（May16 方案 A）：覆盖仓位、检查额度、否则取消 HTS 标记
        # May26 修：LFE (signal_source=lstm_fallback) 走独立路径, 不受 HTS 实验 quota 限制
        _hts_signal = bool(getattr(signal, 'hold_to_settlement', False))
        _is_lfe = (getattr(signal, 'signal_source', '') == 'lstm_fallback')
        _hts_active = False
        if not _fixed and _hts_signal and _is_lfe:
            # LFE 路径: 保持 hold_to_settlement 标记, 不消耗 HTS 实验额度
            _hts_active = True
            logger.info(
                f"[LFE_HTS] LSTM fallback 强制 hold 入场 市场={market_id[:20]} size=${size_usdc:.2f}"
            )
        elif not _fixed and _hts_signal:
            _quota = self.risk_mgr.hts_quota_remaining() if hasattr(self, 'risk_mgr') and self.risk_mgr else 0
            if _quota <= 0:
                logger.info(
                    f"[HTS] 实验额度已用完 → 按普通信号入场（无止损豁免）市场={market_id[:20]}"
                )
                signal.hold_to_settlement = False  # 清标记
            else:
                _hts_per = float(self.risk_mgr.hts_per_trade_usdc)
                size_usdc = min(_hts_per, allowed_size_usdc)
                _hts_active = True
                logger.warning(
                    f"[HTS] 实验入场：仓位={size_usdc:.2f} USDC (剩余额度 {_quota}) "
                    f"市场={market_id[:20]}"
                )

        # 高价缩仓：入场价 > threshold 时赔率不对称，按乘数缩减仓位
        # （HTS 实验信号刻意要 ask≥0.55 — 不缩，保留全额测试 EV）
        if not _hts_active and not _fixed:
            hp_mult = self._high_price_size_mult(target_price)
            if hp_mult < 1.0:
                size_usdc *= hp_mult
                logger.info(
                    f"高价缩仓(FAK): 入场价{target_price:.2f} > {self.high_price_size_threshold:.2f} "
                    f"→ 仓位×{hp_mult:.0%} ({size_usdc:.2f} USDC) 市场={market_id[:20]}"
                )
        # HTS 实验仓位（May16 方案 A）允许低至 $1.5（Polymarket 限价单 5 股最低，$0.30 价位 = $1.5）
        # 普通策略仍受 $2.5 floor 保护
        _min_order_eff = 1.5 if _hts_active else MIN_ORDER_USDC
        if size_usdc < _min_order_eff or target_price <= 0:
            if _hts_active:
                logger.warning(
                    f"[HTS] 仓位 {size_usdc:.2f} < {_min_order_eff} USDC 仍拦截 市场={market_id[:20]}"
                )
            else:
                logger.debug(f"风控限制，允许金额 {allowed_size_usdc:.2f} < {MIN_ORDER_USDC} USDC，跳过下单")
            return None

        shares = _fixed_eff if _fixed else int(size_usdc / target_price)
        if shares < MIN_SHARES:
            if _hts_active:
                logger.warning(
                    f"[HTS] 计算份额 {shares} < {MIN_SHARES} 仍拦截 市场={market_id[:20]} "
                    f"(size=${size_usdc:.2f} price={target_price:.3f})"
                )
            else:
                logger.debug(f"计算份额 {shares:.2f} < {MIN_SHARES}，跳过下单")
            return None

        if self.ob_manager:
            book = self.ob_manager.get_book(token_id)
            if book is None or not book.asks:
                logger.info(f"订单簿为空，跳过下单: token={token_id[:16]}")
                return None
            current_ask = book.best_ask
            if current_ask is None:
                logger.info(f"无 ask 价，跳过下单: token={token_id[:16]}")
                return None
            if not self.client.dry_run:
                # FAK 对齐: 优先使用信号计算时的 ask 价格（与 edge 计算一致）
                # WS 频繁断线会导致 book.best_ask 陈旧，若实时 ask 比信号 ask 低超过 10c
                # 则认为数据陈旧，改用信号时的 ask 避免低价出单无人接
                signal_ask = signal.ask_up if signal.direction == "UP" else signal.ask_dn
                if signal_ask > 0 and signal_ask > current_ask + 0.10:
                    logger.debug(
                        f"实时ask={current_ask:.2f} 疑似陈旧（信号ask={signal_ask:.2f}），使用信号ask"
                    )
                    current_ask = signal_ask
                actual_buy_price = min(current_ask + 0.01, self.max_entry_price)
                if actual_buy_price > self.max_entry_price:
                    logger.info(
                        f"实时ask {current_ask:.2f} + 1c > 上限 {self.max_entry_price:.2f}，跳过"
                    )
                    return None
                shares = _fixed_eff if _fixed else int(size_usdc / actual_buy_price)
                if shares < MIN_SHARES:
                    logger.debug(f"实时价重算份额 {shares} < {MIN_SHARES}，跳过")
                    return None
                logger.info(
                    f"FAK 对齐: 信号价={target_price:.2f} → 实时ask={current_ask:.2f} "
                    f"→ 出价={actual_buy_price:.2f} shares={shares}"
                )
                target_price = actual_buy_price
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

        result = await self.client.place_limit_order(
            token_id=token_id,
            side="BUY",
            price=target_price,
            size=shares,
        )

        if result:
            filled_shares = result.size_matched if result.size_matched > 0 else shares
            actual_fill_price = (
                result.avg_fill_price if result.avg_fill_price > 0 else target_price
            )
            market_slug = getattr(market, 'slug', '') or ''
            order = ActiveOrder(
                order_id=result.order_id,
                market_id=market_id,
                token_id=token_id,
                side="BUY",
                price=actual_fill_price,
                size=filled_shares,
                direction=signal.direction,
                signal_score=signal.combined_score,
                slug=market_slug,
            )
            self._active_orders[market_id] = order
            if not existing_pos:
                self.pos_mgr.record_fill(
                    market_id=market_id,
                    token_id=token_id,
                    direction=signal.direction,
                    shares=filled_shares,
                    fill_price=actual_fill_price,
                    slug=market_slug,
                    hold_to_settlement=_hts_active,
                    signal_source=getattr(signal, "signal_source", "microstructure"),
                    model_version=getattr(signal, "model_version", ""),
                    model_temperature=getattr(signal, "model_temperature", 1.0),
                )
                if _hts_active and self.risk_mgr is not None:
                    self.risk_mgr.hts_increment()
            else:
                logger.debug(
                    f"刷新挂单（不重复记仓）: 市场={market_id[:20]} "
                    f"{signal.direction} {shares:.2f}份 @{target_price:.3f}"
                )
            return order

        # FAK 失败 → Fix 1: REST 刷新 OB，若有真实 ask 则重试一次
        last_err = self.client.last_error_msg or ""
        cur_edge = getattr(signal, 'edge', 0.0) or 0.0

        if "no orders found to match" in last_err and not self.client.dry_run:
            logger.info(
                f"FAK空书→REST刷新OB: {signal.direction} 市场={market_id[:20]}"
            )
            # 记录空书时的 edge（Fix 2 使用）
            self._fak_empty_book_edge[market_id] = cur_edge
            try:
                rest_book = self.client.get_order_book(token_id)
                rest_asks = getattr(rest_book, "asks", None) or []
                if rest_asks:
                    real_ask = min(
                        (float(getattr(a, "price", 0) or 0) for a in rest_asks if getattr(a, "price", 0)),
                        default=0.0,
                    )
                    if 0 < real_ask <= self.max_entry_price and real_ask >= self.min_entry_price:
                        # 6-30 修便宜桶漏入: FAK空书REST重试原只卡max不卡min, real_ask<0.45仍成交(实测0.40漏入)。
                        retry_price = min(real_ask + 0.01, self.max_entry_price)
                        retry_price = round(retry_price / self.price_tick) * self.price_tick
                        retry_shares = _fixed_eff if _fixed else int(size_usdc / retry_price)
                        if retry_shares >= MIN_SHARES:
                            logger.info(
                                f"FAK空书REST重试: 真实ask={real_ask:.3f} → 重试@{retry_price:.2f} "
                                f"shares={retry_shares} 市场={market_id[:20]}"
                            )
                            result2 = await self.client.place_limit_order(
                                token_id=token_id,
                                side="BUY",
                                price=retry_price,
                                size=retry_shares,
                            )
                            if result2:
                                # 重试成功 — 清除空书警戒
                                self._fak_empty_book_edge.pop(market_id, None)
                                filled_shares = result2.size_matched if result2.size_matched > 0 else retry_shares
                                actual_fill = result2.avg_fill_price if result2.avg_fill_price > 0 else retry_price
                                market_slug = getattr(market, 'slug', '') or ''
                                order = ActiveOrder(
                                    order_id=result2.order_id,
                                    market_id=market_id,
                                    token_id=token_id,
                                    side="BUY",
                                    price=actual_fill,
                                    size=filled_shares,
                                    direction=signal.direction,
                                    signal_score=signal.combined_score,
                                    slug=market_slug,
                                )
                                self._active_orders[market_id] = order
                                if not existing_pos:
                                    self.pos_mgr.record_fill(
                                        market_id=market_id,
                                        token_id=token_id,
                                        direction=signal.direction,
                                        shares=filled_shares,
                                        fill_price=actual_fill,
                                        slug=market_slug,
                                        hold_to_settlement=_hts_active,
                                        signal_source=getattr(signal, "signal_source", "microstructure"),
                                        model_version=getattr(signal, "model_version", ""),
                                        model_temperature=getattr(signal, "model_temperature", 1.0),
                                    )
                                    if _hts_active and self.risk_mgr is not None:
                                        self.risk_mgr.hts_increment()
                                return order
                            else:
                                logger.info(
                                    f"FAK空书REST重试也失败，放弃入场 市场={market_id[:20]}"
                                )
                        else:
                            logger.info(
                                f"FAK空书REST重试份额不足: retry={retry_price:.2f} "
                                f"shares={retry_shares}，放弃 市场={market_id[:20]}"
                            )
                    else:
                        _why = ("低于下限(便宜桶)" if 0 < real_ask < self.min_entry_price
                                else "超上限或无效")
                        logger.info(
                            f"FAK空书REST确认: ask={real_ask:.3f} {_why}，放弃 市场={market_id[:20]}"
                        )
                else:
                    logger.info(
                        f"FAK空书REST确认: ask侧真空，做市商已撤离，放弃入场 市场={market_id[:20]}"
                    )
            except Exception as _e:
                logger.warning(f"FAK空书REST刷新失败: {_e} 市场={market_id[:20]}")
        else:
            # 非空书原因失败，或 dry_run 模式
            if cur_edge > 0:
                self._fak_empty_book_edge[market_id] = cur_edge
            logger.info(
                f"FAK失败→放弃入场: {signal.direction} err={last_err[:60]} "
                f"市场={market_id[:20]}"
            )
        return None

        # 以下为已禁用的放宽重试逻辑（保留备查）
        # noinspection PyUnreachableCode
        if not self.client.dry_run and not self.pos_mgr.is_settled(market_id) and not existing_pos:
            fv = signal.fair_value_up if signal.direction == "UP" else (1.0 - signal.fair_value_up)
            signal_ask = signal.ask_up if signal.direction == "UP" else signal.ask_dn
            # 重试价 = 信号ask + 最大追价幅度，但不超过 FV - 10c（保留有意义的 edge）
            retry_price = signal_ask + self.fak_retry_slippage
            retry_price = min(retry_price, fv - 0.10, self.max_entry_price)
            retry_price = round(retry_price / self.price_tick) * self.price_tick
            if retry_price > signal_ask and retry_price >= 0.01 and signal_ask >= self.min_entry_price:  # 6-30: FAK放宽重试也卡min_entry下限(防便宜桶漏入)
                token_id = market.token_id_up if signal.direction == "UP" else market.token_id_down
                retry_shares = _fixed_eff if _fixed else int(size_usdc / retry_price)
                if retry_shares >= MIN_SHARES:
                    logger.info(
                        f"FAK空书→放宽重试: {signal.direction} 信号ask={signal_ask:.2f} "
                        f"→ 重试@{retry_price:.2f} FV={fv:.3f} edge={fv - retry_price:.3f} "
                        f"市场={market_id[:20]}"
                    )
                    result2 = await self.client.place_limit_order(
                        token_id=token_id,
                        side="BUY",
                        price=retry_price,
                        size=retry_shares,
                    )
                    if result2:
                        filled_shares = result2.size_matched if result2.size_matched > 0 else retry_shares
                        actual_fill = result2.avg_fill_price if result2.avg_fill_price > 0 else retry_price
                        market_slug = getattr(market, 'slug', '') or ''
                        order = ActiveOrder(
                            order_id=result2.order_id,
                            market_id=market_id,
                            token_id=token_id,
                            side="BUY",
                            price=actual_fill,
                            size=filled_shares,
                            direction=signal.direction,
                            signal_score=signal.combined_score,
                            slug=market_slug,
                        )
                        self._active_orders[market_id] = order
                        self.pos_mgr.record_fill(
                            market_id=market_id,
                            token_id=token_id,
                            direction=signal.direction,
                            shares=filled_shares,
                            fill_price=actual_fill,
                            slug=market_slug,
                            hold_to_settlement=_hts_active,
                            signal_source=getattr(signal, "signal_source", "microstructure"),
                            model_version=getattr(signal, "model_version", ""),
                            model_temperature=getattr(signal, "model_temperature", 1.0),
                        )
                        if _hts_active and self.risk_mgr is not None:
                            self.risk_mgr.hts_increment()
                        return order
                    else:
                        logger.info(
                            f"FAK重试也失败，放弃入场: {signal.direction} @{retry_price:.2f} "
                            f"市场={market_id[:20]}"
                        )
                else:
                    logger.info(
                        f"FAK重试价格过高份额不足，放弃: retry={retry_price:.2f} shares={retry_shares} "
                        f"市场={market_id[:20]}"
                    )
            else:
                logger.info(
                    f"FAK重试价格无效（ask={signal_ask:.2f} FV={fv:.3f}），放弃入场 "
                    f"市场={market_id[:20]}"
                )

        return None

    async def cancel_market_orders(self, market_id: str) -> None:
        """撤销指定市场的所有挂单（包括套利订单和 GTC）。"""
        if market_id in self._gtc_orders:
            await self._cancel_gtc(self._gtc_orders[market_id], reason="market_cancel")
        keys_to_remove = [
            k for k, o in self._active_orders.items()
            if k == market_id or k.startswith(f"{market_id}_") or o.market_id == market_id
        ]
        for k in keys_to_remove:
            order = self._active_orders.pop(k, None)
            if order and order.order_id != "dry_run":
                await self.client.cancel_order(order.order_id)

    async def cancel_all(self) -> None:
        """退出时撤销所有挂单（包括 GTC）。"""
        for state in list(self._gtc_orders.values()):
            await self._cancel_gtc(state, reason="cancel_all")
        self._gtc_orders.clear()
        await self.client.cancel_all()
        self._active_orders.clear()

    async def _cancel_order(self, market_id: str) -> None:
        order = self._active_orders.pop(market_id, None)
        if order and order.order_id != "dry_run":
            await self.client.cancel_order(order.order_id)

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
    # 套利下单（GTC maker 模式 — Polybot 移植 May05）
    # ------------------------------------------------------------------
    def _calc_arb_maker_quote(self, book) -> Optional[float]:
        """计算 BUY GTC maker 报价：min(best_bid + 1 tick, mid)，永不越 ask。

        Polybot 设计：报在 bid 内侧 1 tick（吃便宜单 + 让 maker rebate），
        但限制不越 mid（防过度激进），且 < ask（不变成 taker）。
        """
        if book is None:
            return None
        bid = getattr(book, "best_bid", None)
        ask = getattr(book, "best_ask", None)
        if bid is None or ask is None or bid <= 0 or ask <= 0:
            return None
        mid = (bid + ask) / 2
        # bid + 1 tick，但不越 mid
        improved = bid + self.price_tick
        quote = min(improved, mid)
        # 严格：永不到达或越过 ask
        if quote >= ask:
            quote = ask - self.price_tick
        # tick 取整 + 边界
        quote = round(quote / self.price_tick) * self.price_tick
        return max(0.01, min(0.99, quote))

    async def init_arb_quotes(
        self,
        opp: ArbitrageOpportunity,
        market,
        allowed_size_usdc: float,
    ) -> bool:
        """Polybot 风格：双腿 GTC maker 同时挂单。

        Lifecycle 由 tick_arb_lifecycle 接管。
        返回 True = 已挂双腿，False = 失败/跳过。
        """
        import asyncio as _asyncio
        # 同市场不重复挂
        if opp.market_id in self._active_arbs:
            return False

        exec_usdc = min(opp.max_executable, allowed_size_usdc)
        if exec_usdc < MIN_ORDER_USDC:
            return False

        # 取 OB 计算 maker 报价
        book_up = self.ob_manager.get_book(market.token_id_up) if self.ob_manager else None
        book_down = self.ob_manager.get_book(market.token_id_down) if self.ob_manager else None
        if book_up is None or book_down is None:
            logger.debug(f"[ARB] OB 不全，跳过 init_arb_quotes 市场={opp.market_id[:16]}")
            return False
        up_quote = self._calc_arb_maker_quote(book_up)
        down_quote = self._calc_arb_maker_quote(book_down)
        if up_quote is None or down_quote is None:
            return False

        total_cost = up_quote + down_quote
        # maker 报价后必须仍有套利空间（含手续费 buffer）
        # min profit % comes from arb config (passed via opp). 保守用 1c 安全垫
        if total_cost >= 0.97:  # 至少 3% 毛利空间（覆盖 fee + 滑点）
            logger.debug(
                f"[ARB] maker 报价后空间不足: up={up_quote:.3f} dn={down_quote:.3f} "
                f"sum={total_cost:.3f} ≥ 0.97 市场={opp.market_id[:16]}"
            )
            return False

        # shares
        shares = int(exec_usdc / total_cost)
        if shares < MIN_SHARES:
            return False

        # 同时下双腿 GTC（asyncio.gather 减少时间差）
        up_task = self.client.place_limit_order(
            token_id=market.token_id_up, side="BUY",
            price=up_quote, size=shares, order_type=OrderType.GTC,
        )
        down_task = self.client.place_limit_order(
            token_id=market.token_id_down, side="BUY",
            price=down_quote, size=shares, order_type=OrderType.GTC,
        )
        # ★ GAP #4 fix：入场前 USDC snapshot（gengar P0-1 ghost-fill 防御）
        bal_before_init = None
        try:
            bal_before_init = await self.client._balance_snapshot("arb_init_pre")
        except Exception:
            pass

        res_up, res_down = await _asyncio.gather(up_task, down_task, return_exceptions=True)

        up_ok = isinstance(res_up, OrderResult) and res_up.order_id
        down_ok = isinstance(res_down, OrderResult) and res_down.order_id

        # 任一失败 → 撤另一腿（best effort）
        if not up_ok and not down_ok:
            logger.warning(f"[ARB] 双腿 GTC 都失败，放弃 市场={opp.market_id[:16]}")
            # ★ ghost-fill 兜底（双腿都失败但钱可能花了）
            if bal_before_init is not None:
                try:
                    await _asyncio.sleep(0.5)
                    bal_after = await self.client._balance_snapshot("arb_init_ghost_check")
                    if bal_after is not None and (bal_before_init - bal_after) > 0.5:
                        logger.error(
                            f"[ARB] 🚨 GHOST_FILL_INIT: 双腿 API 失败但 USDC -{bal_before_init - bal_after:.3f} "
                            f"→ 可能 ghost 成交，需人工介入 市场={opp.market_id[:16]}"
                        )
                except Exception:
                    pass
            return False
        if not up_ok:
            logger.warning(f"[ARB] UP 腿 GTC 失败，撤销 DOWN 腿 市场={opp.market_id[:16]}")
            try:
                await self.client.cancel_order(res_down.order_id)
            except Exception:
                pass
            # ★ ghost-fill 兜底（UP 失败但 DOWN 可能立即成交了）
            if bal_before_init is not None:
                try:
                    await _asyncio.sleep(0.5)
                    bal_after = await self.client._balance_snapshot("arb_init_ghost_check")
                    if bal_after is not None and (bal_before_init - bal_after) > 0.5:
                        logger.error(
                            f"[ARB] 🚨 GHOST_FILL_INIT: UP 失败但 USDC -{bal_before_init - bal_after:.3f} "
                            f"(DOWN 可能立即成交) → 需人工介入 市场={opp.market_id[:16]}"
                        )
                except Exception:
                    pass
            return False
        if not down_ok:
            logger.warning(f"[ARB] DOWN 腿 GTC 失败，撤销 UP 腿 市场={opp.market_id[:16]}")
            try:
                await self.client.cancel_order(res_up.order_id)
            except Exception:
                pass
            # ★ ghost-fill 兜底（DOWN 失败但 UP 可能立即成交了）
            if bal_before_init is not None:
                try:
                    await _asyncio.sleep(0.5)
                    bal_after = await self.client._balance_snapshot("arb_init_ghost_check")
                    if bal_after is not None and (bal_before_init - bal_after) > 0.5:
                        logger.error(
                            f"[ARB] 🚨 GHOST_FILL_INIT: DOWN 失败但 USDC -{bal_before_init - bal_after:.3f} "
                            f"(UP 可能立即成交) → 需人工介入 市场={opp.market_id[:16]}"
                        )
                except Exception:
                    pass
            return False

        # 创建 ActiveArbState 加入生命周期
        import time as _t
        self._active_arbs[opp.market_id] = ActiveArbState(
            market_id=opp.market_id,
            up_token_id=market.token_id_up,
            down_token_id=market.token_id_down,
            target_shares=shares,
            up_order_id=res_up.order_id,
            down_order_id=res_down.order_id,
            up_price=up_quote,
            down_price=down_quote,
            created_ts=_t.time(),
            last_repriced_ts=_t.time(),
            state="QUOTING",
            slug=getattr(market, "slug", ""),
            initial_total_cost=total_cost,
        )
        # 立刻 ghost-fill 检测（FAK 路径里有，GTC 也可能立即成交）
        if isinstance(res_up, OrderResult) and getattr(res_up, "size_matched", 0) >= 1:
            self._active_arbs[opp.market_id].up_matched = float(res_up.size_matched)
            self._active_arbs[opp.market_id].up_avg_fill = float(res_up.avg_fill_price or up_quote)
        if isinstance(res_down, OrderResult) and getattr(res_down, "size_matched", 0) >= 1:
            self._active_arbs[opp.market_id].down_matched = float(res_down.size_matched)
            self._active_arbs[opp.market_id].down_avg_fill = float(res_down.avg_fill_price or down_quote)
        # 捕获 tx_hashes 用于后续链上验证（May05 — Phase 4 移植到 ARB）
        if isinstance(res_up, OrderResult):
            up_tx = getattr(res_up, "tx_hashes", None) or []
            if up_tx:
                self._active_arbs[opp.market_id].up_tx_hashes = list(up_tx)
        if isinstance(res_down, OrderResult):
            down_tx = getattr(res_down, "tx_hashes", None) or []
            if down_tx:
                self._active_arbs[opp.market_id].down_tx_hashes = list(down_tx)
        logger.info(
            f"[ARB] GTC 双腿挂单成功 市场={opp.market_id[:20]} | "
            f"UP @{up_quote:.3f}({shares}份) + DOWN @{down_quote:.3f} = {total_cost:.3f} | "
            f"预期净利率 {(1.0 - total_cost) * 100:.1f}%"
        )
        self._save_arb_state()  # 持久化（防重启丢失）
        return True

    async def tick_arb_lifecycle(self, market_lookup_fn=None) -> None:
        """主循环每个 tick 调用：状态机推进所有 active arbs。

        market_lookup_fn(market_id) → market 对象（用来查 seconds_remaining）
        """
        if not self._active_arbs:
            return
        import asyncio as _asyncio
        import time as _t
        now = _t.time()
        completed = []

        for mid, arb in list(self._active_arbs.items()):
            if arb.state == "DONE":
                completed.append(mid)
                continue
            try:
                # 查双腿成交状态
                if arb.up_order_id:
                    up_st = await self.client.get_order_status(arb.up_order_id)
                    if up_st:
                        m = float(up_st.get("size_matched", 0) or 0)
                        if m > arb.up_matched:
                            arb.up_matched = m
                            arb.up_avg_fill = self._parse_avg_fill_from_status(up_st, m, arb.up_price, "BUY")
                if arb.down_order_id:
                    dn_st = await self.client.get_order_status(arb.down_order_id)
                    if dn_st:
                        m = float(dn_st.get("size_matched", 0) or 0)
                        if m > arb.down_matched:
                            arb.down_matched = m
                            arb.down_avg_fill = self._parse_avg_fill_from_status(dn_st, m, arb.down_price, "BUY")

                # 都成交（≥ 95% target）→ 完成
                done_thresh = arb.target_shares * 0.95
                if arb.up_matched >= done_thresh and arb.down_matched >= done_thresh:
                    await self._finalize_arb(arb, mid, completed)
                    continue

                # 检测单腿状态（May05 第二轮 — Polybot spec 移植）
                one_filled = (arb.up_matched > 0) ^ (arb.down_matched > 0)  # XOR
                age = now - arb.created_ts
                # 第一次发现单腿成交 → 记录时间戳（用于 60s taker 触发）
                if one_filled and arb.first_fill_ts == 0.0:
                    arb.first_fill_ts = now
                    logger.info(
                        f"[ARB] 一腿成交，开始 60s taker 倒计时 "
                        f"(UP={arb.up_matched:.0f}/{arb.target_shares} DOWN={arb.down_matched:.0f}/{arb.target_shares}) "
                        f"市场={mid[:16]}"
                    )

                # Skew 触发条件（May05 优化）：
                # - 单腿成交 + 距上次 skew ≥ 15s（之前 30s 太慢）
                # - skew_count < 3（防 maker 价漂移过远，超过累计 3 ticks 应该 taker）
                if (
                    one_filled
                    and (now - arb.last_repriced_ts) > 15
                    and arb.skew_count < 3
                ):
                    if arb.up_matched > 0 and arb.down_matched == 0:
                        new_dn = round(arb.down_price + self.arb_skew_tick, 2)
                        if new_dn < 0.99 and (arb.up_avg_fill + new_dn) < 0.97:
                            await self._cancel_and_replace_arb_leg(arb, "DOWN", new_dn)
                            arb.skew_count += 1
                            arb.last_repriced_ts = now
                    elif arb.down_matched > 0 and arb.up_matched == 0:
                        new_up = round(arb.up_price + self.arb_skew_tick, 2)
                        if new_up < 0.99 and (new_up + arb.down_avg_fill) < 0.97:
                            await self._cancel_and_replace_arb_leg(arb, "UP", new_up)
                            arb.skew_count += 1
                            arb.last_repriced_ts = now

                # Taker fallback 触发条件（May05 优化）：
                # 1. 总年龄 > arb_max_age_s（180s 整体超时）
                # 2. 临近结算 < arb_taker_fb_s（60s）
                # 3. 单腿成交后 60s 仍未补齐（新增，源自 Polybot spec 3-120s 区间）
                market_obj = market_lookup_fn(mid) if market_lookup_fn else None
                time_to_settle = getattr(market_obj, "seconds_remaining", 999) if market_obj else 999
                age_too_old = age > self.arb_max_age_s
                close_to_settle = time_to_settle < self.arb_taker_fb_s
                single_leg_too_long = (
                    one_filled
                    and arb.first_fill_ts > 0
                    and (now - arb.first_fill_ts) > 60
                )

                if age_too_old or close_to_settle or single_leg_too_long:
                    if single_leg_too_long and not (age_too_old or close_to_settle):
                        logger.warning(
                            f"[ARB] 单腿成交 60s+ 仍未补齐 → 提前进 taker fallback 市场={mid[:16]}"
                        )
                    await self._taker_fallback_or_cancel(arb, mid, completed)
                    continue
            except Exception as e:
                logger.warning(f"[ARB] lifecycle 异常 {mid[:16]}: {e}")

        # 清理已完成
        for mid in completed:
            self._active_arbs.pop(mid, None)
        if completed or self._active_arbs:
            self._save_arb_state()  # 持久化每次 tick 状态变化

    def _parse_avg_fill_from_status(self, status: dict, matched: float, fallback: float, side: str) -> float:
        """从 get_order_status 响应解析 VWAP（taking/making）。失败兜底用 limit。"""
        try:
            taking = float(status.get("takingAmount", 0) or status.get("taking_amount", 0) or 0)
            making = float(status.get("makingAmount", 0) or status.get("making_amount", 0) or 0)
            if matched > 0 and taking > 0 and making > 0:
                if side.upper() == "BUY":
                    vwap = making / taking  # USDC / shares
                else:
                    vwap = taking / making
                if 0.01 <= vwap <= 0.99:
                    return vwap
        except Exception:
            pass
        return fallback

    async def _cancel_and_replace_arb_leg(self, arb: "ActiveArbState", leg: str, new_price: float) -> None:
        """撤单一腿 + 重新挂 GTC（skew 时用）

        May05 fix（GAP #1，复刻 May01 #2125607 GTC 撤单竞争条件）：
        cancel 后必须 re-poll get_order_status，捕获撤单瞬间 taker 成交，
        防"旧腿成交丢失 + 新腿裸挂 → 双倍持仓"。
        """
        if leg == "UP":
            old_oid = arb.up_order_id
            tok = arb.up_token_id
        else:
            old_oid = arb.down_order_id
            tok = arb.down_token_id

        try:
            await self.client.cancel_order(old_oid)
        except Exception:
            pass

        # ★ cancel 后 re-poll：捕获撤单瞬间的竞争成交（May01 教训）
        try:
            st = await self.client.get_order_status(old_oid)
            if st:
                m = float(st.get("size_matched", 0) or 0)
                if leg == "UP" and m > arb.up_matched:
                    arb.up_matched = m
                    arb.up_avg_fill = self._parse_avg_fill_from_status(st, m, arb.up_price, "BUY")
                    logger.warning(
                        f"[ARB-SKEW-RACE] cancel 瞬间 UP 已成交 {m}份 @ {arb.up_avg_fill:.3f} "
                        f"→ 跳过 replace 市场={arb.market_id[:20]}"
                    )
                elif leg == "DOWN" and m > arb.down_matched:
                    arb.down_matched = m
                    arb.down_avg_fill = self._parse_avg_fill_from_status(st, m, arb.down_price, "BUY")
                    logger.warning(
                        f"[ARB-SKEW-RACE] cancel 瞬间 DOWN 已成交 {m}份 @ {arb.down_avg_fill:.3f} "
                        f"→ 跳过 replace 市场={arb.market_id[:20]}"
                    )
        except Exception as e:
            logger.debug(f"[ARB-SKEW] cancel 后 re-poll 失败: {e}")

        # 重算剩余（race 后可能不需要 replace）
        if leg == "UP":
            shares_left = arb.target_shares - int(arb.up_matched)
        else:
            shares_left = arb.target_shares - int(arb.down_matched)
        if shares_left < MIN_SHARES:
            # race 已填充足够，老 order 已 cancel → 清空 order_id
            if leg == "UP":
                arb.up_order_id = None
            else:
                arb.down_order_id = None
            return

        res = await self.client.place_limit_order(
            token_id=tok, side="BUY", price=new_price,
            size=shares_left, order_type=OrderType.GTC,
        )
        if res and res.order_id:
            if leg == "UP":
                arb.up_order_id = res.order_id
                arb.up_price = new_price
            else:
                arb.down_order_id = res.order_id
                arb.down_price = new_price
            logger.info(f"[ARB-SKEW] {leg} 重报价 → {new_price:.3f} 市场={arb.market_id[:20]}")

    async def _finalize_arb(self, arb: "ActiveArbState", mid: str, completed: list) -> None:
        """双腿都成交：USDC 余额校验 + 撤剩余 + record_fill 单 ARB position

        May05 重要 fix：Polymarket API 实战出现 status=MATCHED matched=5 但实际链上未成交
        （#2153676 案例：UP API 报双腿但 USDC 余额变化只够 DOWN 单腿）
        必须用 USDC 实际花费 cross-check API 报告的成交。
        """
        eff_shares = min(arb.up_matched, arb.down_matched)
        expected_cost = eff_shares * (arb.up_avg_fill + arb.down_avg_fill)

        # === Phase 4 链上验证：tx_hashes receipt（精确，无 mempool 延迟）===
        # GAP #2 fix：directional 已用 verify_by_tx_hashes，ARB 之前捕获了
        # tx_hashes 但从未调用，等于 Phase 4 在 ARB 路径完全闲置。
        up_chain_filled = False
        dn_chain_filled = False
        proxy = None
        try:
            proxy = self.client._client.builder.funder
        except Exception:
            pass

        if self.chain_verifier and getattr(self.chain_verifier, "enabled", False) and proxy:
            if arb.up_tx_hashes:
                try:
                    up_chain = await self.chain_verifier.verify_by_tx_hashes(arb.up_tx_hashes, proxy)
                    up_chain_filled = bool(up_chain and up_chain.get("filled_count", 0) > 0)
                    if up_chain_filled:
                        logger.info(
                            f"[ARB] 📡 CHAIN_TX_OK UP receipt 确认 "
                            f"filled_count={up_chain.get('filled_count')} 市场={mid[:16]}"
                        )
                    else:
                        logger.warning(
                            f"[ARB] ⛓️ CHAIN_CONFIRM_NO_FILL_TX UP receipt 无我方 OrderFilled "
                            f"(API 撒谎或 tx 失败) 市场={mid[:16]}"
                        )
                except Exception as e:
                    logger.warning(f"[ARB] verify_by_tx_hashes UP 异常: {e}")
            if arb.down_tx_hashes:
                try:
                    dn_chain = await self.chain_verifier.verify_by_tx_hashes(arb.down_tx_hashes, proxy)
                    dn_chain_filled = bool(dn_chain and dn_chain.get("filled_count", 0) > 0)
                    if dn_chain_filled:
                        logger.info(
                            f"[ARB] 📡 CHAIN_TX_OK DOWN receipt 确认 "
                            f"filled_count={dn_chain.get('filled_count')} 市场={mid[:16]}"
                        )
                    else:
                        logger.warning(
                            f"[ARB] ⛓️ CHAIN_CONFIRM_NO_FILL_TX DOWN receipt 无我方 OrderFilled 市场={mid[:16]}"
                        )
                except Exception as e:
                    logger.warning(f"[ARB] verify_by_tx_hashes DOWN 异常: {e}")

        # === GAP #3 fix：fill price 4 层防御仲裁（替代 _parse_avg_fill_from_status 单源信任）===
        # _resolve_fill_price 走 VWAP / tx_hashes / orderHash / token reconcile 4 层
        if arb.up_matched > 0 and arb.up_order_id and arb.up_avg_fill > 0:
            try:
                up_resolved = await self._resolve_fill_price(
                    order_id=arb.up_order_id,
                    avg_fill_price=arb.up_avg_fill,
                    limit_fallback=arb.up_price,
                    market_id=arb.market_id,
                    tx_hashes=arb.up_tx_hashes if arb.up_tx_hashes else None,
                )
                if 0.01 <= up_resolved <= 0.99 and abs(up_resolved - arb.up_avg_fill) > 0.01:
                    logger.warning(
                        f"[ARB] UP fill price 校正 {arb.up_avg_fill:.3f} → {up_resolved:.3f} 市场={mid[:16]}"
                    )
                    arb.up_avg_fill = up_resolved
            except Exception as e:
                logger.debug(f"[ARB] _resolve_fill_price UP 异常: {e}")
        if arb.down_matched > 0 and arb.down_order_id and arb.down_avg_fill > 0:
            try:
                dn_resolved = await self._resolve_fill_price(
                    order_id=arb.down_order_id,
                    avg_fill_price=arb.down_avg_fill,
                    limit_fallback=arb.down_price,
                    market_id=arb.market_id,
                    tx_hashes=arb.down_tx_hashes if arb.down_tx_hashes else None,
                )
                if 0.01 <= dn_resolved <= 0.99 and abs(dn_resolved - arb.down_avg_fill) > 0.01:
                    logger.warning(
                        f"[ARB] DOWN fill price 校正 {arb.down_avg_fill:.3f} → {dn_resolved:.3f} 市场={mid[:16]}"
                    )
                    arb.down_avg_fill = dn_resolved
            except Exception as e:
                logger.debug(f"[ARB] _resolve_fill_price DOWN 异常: {e}")

        # === USDC 余额校验（May05 — 防 API 撒谎双腿成交，作为 receipt 缺失时的兜底）===
        # 查链上 token 余额作为终极仲裁
        actual_up_balance = 0.0
        actual_down_balance = 0.0
        try:
            actual_up_balance = await asyncio.to_thread(
                self.client.get_token_balance, arb.up_token_id
            )
            actual_down_balance = await asyncio.to_thread(
                self.client.get_token_balance, arb.down_token_id
            )
        except Exception as e:
            logger.warning(f"[ARB] finalize 链上余额查询失败 {mid[:16]}: {e}")

        # 综合判定：tx_hashes receipt 优先信，token balance 兜底
        # - receipt 确认成交 → 真
        # - receipt 不可用（无 tx_hashes / verifier disabled）→ 用 token balance 50% 阈值
        # - receipt 明确报无成交 + token balance 也少 → 假
        up_real = up_chain_filled or (actual_up_balance >= eff_shares * 0.5)
        dn_real = dn_chain_filled or (actual_down_balance >= eff_shares * 0.5)

        # 撤剩余（如有）
        try:
            if arb.up_order_id:
                await self.client.cancel_order(arb.up_order_id)
            if arb.down_order_id:
                await self.client.cancel_order(arb.down_order_id)
        except Exception:
            pass

        if up_real and dn_real:
            # 双腿真的成交 → 标准 ARB 合成 position
            combined_unit_cost = arb.up_avg_fill + arb.down_avg_fill
            synthetic_token = f"ARB:{arb.up_token_id[:12]}+{arb.down_token_id[:12]}"
            self.pos_mgr.record_fill(
                market_id=arb.market_id,
                token_id=synthetic_token,
                direction="ARB",
                shares=eff_shares,
                fill_price=combined_unit_cost,
                slug=arb.slug,
            )
            logger.info(
                f"[ARB] ✅ 完成! 市场={arb.market_id[:20]} | "
                f"{eff_shares:.0f} 对 @ {combined_unit_cost:.3f}/对 "
                f"(UP={arb.up_avg_fill:.3f}+{actual_up_balance:.0f}链上 + DOWN={arb.down_avg_fill:.3f}+{actual_down_balance:.0f}链上) "
                f"预期净利={eff_shares * (1.0 - combined_unit_cost):.3f}"
            )
        elif up_real:
            # API 报双腿但链上只有 UP → DOWN 是 API 撒谎
            real_shares = max(MIN_SHARES, actual_up_balance)
            self.pos_mgr.record_fill(
                market_id=arb.market_id, token_id=arb.up_token_id,
                direction="ARB_UP_LEG", shares=real_shares,
                fill_price=arb.up_avg_fill, slug=arb.slug,
            )
            logger.error(
                f"[ARB] 🚨 API 撒谎: API 报双腿但链上只有 UP {actual_up_balance:.0f}/{eff_shares:.0f} "
                f"DOWN={actual_down_balance:.0f}/{eff_shares:.0f} → record ARB_UP_LEG (单腿赌 UP) 市场={mid[:20]}"
            )
        elif dn_real:
            # API 报双腿但链上只有 DOWN
            real_shares = max(MIN_SHARES, actual_down_balance)
            self.pos_mgr.record_fill(
                market_id=arb.market_id, token_id=arb.down_token_id,
                direction="ARB_DOWN_LEG", shares=real_shares,
                fill_price=arb.down_avg_fill, slug=arb.slug,
            )
            logger.error(
                f"[ARB] 🚨 API 撒谎: API 报双腿但链上只有 DOWN {actual_down_balance:.0f}/{eff_shares:.0f} "
                f"UP={actual_up_balance:.0f}/{eff_shares:.0f} → record ARB_DOWN_LEG (单腿赌 DOWN) 市场={mid[:20]}"
            )
        else:
            # 链上一侧都没有（极端情况，可能市场结算了或撤销了）
            logger.error(
                f"[ARB] 🚨 链上都没有 token: UP={actual_up_balance:.0f} DOWN={actual_down_balance:.0f} "
                f"但 API 报双腿成交 → 跳过 record（避免错误持仓）市场={mid[:20]}"
            )
        arb.state = "DONE"
        completed.append(mid)

    async def _taker_fallback_or_cancel(self, arb: "ActiveArbState", mid: str, completed: list) -> None:
        """超时：撤单 + 重新查 + 链上验证（多层保险避免 Polymarket get_order_status lag）"""
        # Step 0: 余额快照（用于 USDC 余额变化检测真实成交，类似 directional GHOST_FILL）
        bal_before = None
        try:
            bal_before = await self.client._balance_snapshot("arb_finalize_pre")
        except Exception:
            pass

        # Step 1: 尝试撤双腿（已 MATCHED 的会失败但不影响）
        try:
            if arb.up_order_id:
                await self.client.cancel_order(arb.up_order_id)
            if arb.down_order_id:
                await self.client.cancel_order(arb.down_order_id)
        except Exception:
            pass

        # Step 2: cancel 后重新查双腿状态（关键 fix — Polymarket 撮合 lag 几分钟）
        # 实战：DOWN 订单 polling 时一直 matched=0，cancel 后查询变成 status=MATCHED matched=5
        import asyncio as _aio
        await _aio.sleep(1.5)  # 等 Polymarket 撮合状态同步
        try:
            if arb.up_order_id:
                up_st = await self.client.get_order_status(arb.up_order_id)
                if up_st:
                    m = float(up_st.get("size_matched", 0) or 0)
                    if m > arb.up_matched:
                        arb.up_matched = m
                        arb.up_avg_fill = self._parse_avg_fill_from_status(up_st, m, arb.up_price, "BUY")
                        logger.warning(
                            f"[ARB] 🚨 cancel 后查到 UP 实际已成交 {m}份 @ {arb.up_avg_fill:.3f} 市场={mid[:20]}"
                        )
            if arb.down_order_id:
                dn_st = await self.client.get_order_status(arb.down_order_id)
                if dn_st:
                    m = float(dn_st.get("size_matched", 0) or 0)
                    if m > arb.down_matched:
                        arb.down_matched = m
                        arb.down_avg_fill = self._parse_avg_fill_from_status(dn_st, m, arb.down_price, "BUY")
                        logger.warning(
                            f"[ARB] 🚨 cancel 后查到 DOWN 实际已成交 {m}份 @ {arb.down_avg_fill:.3f} 市场={mid[:20]}"
                        )
        except Exception as e:
            logger.warning(f"[ARB] cancel 后重查失败: {e}")

        # Step 2.5: USDC 余额变化交叉验证（GHOST_FILL pattern — 对付 get_order_status 仍说 0 的情况）
        # 如果 USDC 跌了但两腿 matched 都 0 → API 在撒谎，至少一腿成交了
        if bal_before is not None:
            try:
                await _aio.sleep(0.5)
                bal_after = await self.client._balance_snapshot("arb_finalize_post")
                if bal_after is not None:
                    spent = bal_before - bal_after
                    expected_max = arb.target_shares * (arb.up_price + arb.down_price)
                    # 如果 USDC 减少 ≥ 0.5 但两腿 matched 仍 0 → 强制按比例反推
                    if spent > 0.5 and arb.up_matched == 0 and arb.down_matched == 0:
                        logger.warning(
                            f"[ARB] 🚨 余额异常: USDC -{spent:.3f} 但 API 报双腿 matched=0 "
                            f"→ 强制按 up_price 反推 UP 成交（保守，防完全丢失追踪）市场={mid[:20]}"
                        )
                        # 最保守假设：钱花在 UP 腿（因为 UP 通常深度更厚）
                        if spent <= expected_max:
                            arb.up_matched = max(1.0, round(spent / max(arb.up_price, 0.05)))
                            arb.up_avg_fill = arb.up_price
            except Exception as _e_bal:
                logger.debug(f"[ARB] 余额 cross-check 异常: {_e_bal}")

        # Step 2.7: 单腿成交时尝试 IOC taker 补另一腿（May05 真正的 taker fallback）
        # 之前函数名"taker_fallback"但实际只 cancel 不补腿 → ARB_*_LEG 单腿赌方向 50% LOSS
        # 现在：如果单腿成交，立即 IOC BUY 另一腿 @ ask（接受滑点完成 ARB）
        if (arb.up_matched >= MIN_SHARES) ^ (arb.down_matched >= MIN_SHARES):
            # XOR：单腿成交（有 UP 无 DOWN，或反之）
            shares_filled = arb.up_matched if arb.up_matched > 0 else arb.down_matched
            need_token = arb.down_token_id if arb.up_matched > 0 else arb.up_token_id
            need_label = "DOWN" if arb.up_matched > 0 else "UP"
            filled_avg = arb.up_avg_fill if arb.up_matched > 0 else arb.down_avg_fill
            # 查 ask 决定 IOC 价格（必须保证仍 < 1.0 - filled_avg 才有套利空间）
            book = self.ob_manager.get_book(need_token) if self.ob_manager else None
            ask = getattr(book, "best_ask", None) if book else None
            max_acceptable = 1.0 - filled_avg - 0.005  # 0.5% 净利底线（覆盖 fee）
            if ask is not None and ask <= max_acceptable:
                # 还有套利空间 → IOC 吃 ask（FAK 模式立即成交）
                taker_price = min(ask + 0.01, max_acceptable)
                logger.warning(
                    f"[ARB-TAKER-FB] 单腿成交补另一腿: {need_label} IOC BUY @{taker_price:.3f} "
                    f"(ask={ask:.3f}, filled_avg={filled_avg:.3f}, max_acceptable={max_acceptable:.3f}) "
                    f"市场={mid[:20]}"
                )
                try:
                    res_fb = await self.client.place_limit_order(
                        token_id=need_token, side="BUY",
                        price=taker_price, size=int(shares_filled),
                        order_type=OrderType.FAK,
                    )
                    if isinstance(res_fb, OrderResult) and getattr(res_fb, "size_matched", 0) >= 1:
                        m_fb = float(res_fb.size_matched)
                        avg_fb = float(res_fb.avg_fill_price or taker_price)
                        if arb.up_matched > 0:
                            arb.down_matched = m_fb
                            arb.down_avg_fill = avg_fb
                        else:
                            arb.up_matched = m_fb
                            arb.up_avg_fill = avg_fb
                        logger.warning(
                            f"[ARB-TAKER-FB] ✅ 补腿成功 {need_label} {m_fb}份 @ {avg_fb:.3f} → ARB 完整成交"
                        )
                    else:
                        logger.warning(
                            f"[ARB-TAKER-FB] ❌ {need_label} IOC 失败 → 单腿裸位继续 (ARB_*_LEG)"
                        )
                except Exception as _e_fb:
                    logger.warning(f"[ARB-TAKER-FB] {need_label} IOC 异常: {_e_fb}")
            else:
                logger.warning(
                    f"[ARB-TAKER-FB] ❌ 跳过补腿: {need_label} ask={ask} > max_acceptable={max_acceptable:.3f} "
                    f"(filled_avg={filled_avg:.3f}) → 已无套利空间，记单腿 ARB_*_LEG 市场={mid[:20]}"
                )

        # Step 3: 根据实际成交情况记账
        eff_shares = min(arb.up_matched, arb.down_matched)
        if eff_shares >= MIN_SHARES:
            # 双腿都有成交 → 合成 ARB position
            combined_unit_cost = arb.up_avg_fill + arb.down_avg_fill
            synthetic_token = f"ARB:{arb.up_token_id[:12]}+{arb.down_token_id[:12]}"
            self.pos_mgr.record_fill(
                market_id=arb.market_id, token_id=synthetic_token,
                direction="ARB", shares=eff_shares,
                fill_price=combined_unit_cost, slug=arb.slug,
            )
            logger.info(
                f"[ARB] ⏱️ 超时但双腿有成交，record {eff_shares:.0f} 对 @ {combined_unit_cost:.3f} 市场={mid[:20]}"
            )
        elif arb.up_matched >= MIN_SHARES:
            # 只有 UP 单腿成交（taker fallback 失败后）→ 单腿赌 UP 方向
            # 注：compute_exit 仍跳过 ARB_*_LEG，但 SL 由专门的 ARB leg SL 处理（待加）
            self.pos_mgr.record_fill(
                market_id=arb.market_id, token_id=arb.up_token_id,
                direction="ARB_UP_LEG", shares=arb.up_matched,
                fill_price=arb.up_avg_fill, slug=arb.slug,
            )
            logger.warning(
                f"[ARB] ⚠️ 仅 UP 单腿成交 {arb.up_matched}份 @{arb.up_avg_fill:.3f} → "
                f"单腿赌 UP 方向 P(WIN)≈{arb.up_avg_fill:.0%} 市场={mid[:20]}"
            )
        elif arb.down_matched >= MIN_SHARES:
            # 只有 DOWN 单腿成交 → 单腿赌 DOWN 方向
            self.pos_mgr.record_fill(
                market_id=arb.market_id, token_id=arb.down_token_id,
                direction="ARB_DOWN_LEG", shares=arb.down_matched,
                fill_price=arb.down_avg_fill, slug=arb.slug,
            )
            logger.warning(
                f"[ARB] ⚠️ 仅 DOWN 单腿成交 {arb.down_matched}份 @{arb.down_avg_fill:.3f} → "
                f"单腿赌 DOWN 方向 P(WIN)≈{arb.down_avg_fill:.0%} 市场={mid[:20]}"
            )
        else:
            logger.info(f"[ARB] ⏱️ 超时全无成交，放弃 市场={mid[:20]}")

        arb.state = "DONE"
        completed.append(mid)

    # 兼容旧名（main.py 引用）→ 直接转发到新 GTC maker 接口
    async def execute_arbitrage(
        self,
        opp: ArbitrageOpportunity,
        market,
        allowed_size_usdc: float,
    ) -> bool:
        """兼容老 API：转发到 init_arb_quotes（GTC maker 模式）。

        实战发现 FAK + 1c slippage 仍频繁失配，已改成 Polybot 风格 GTC maker：
        - 双腿同时挂 GTC limit BUY @ min(bid+1c, mid)
        - tick_arb_lifecycle 状态机管理（poll/skew/taker fallback）
        - 单 ARB position 跟踪（direction='ARB'，hold to settlement）
        """
        return await self.init_arb_quotes(opp, market, allowed_size_usdc)

    # ------------------------------------------------------------------
    # P&L 记账辅助：解析真实成交价（防 limit 兜底导致虚高 P&L）
    # ------------------------------------------------------------------
    async def _resolve_fill_price(
        self,
        order_id: str,
        avg_fill_price: float,
        limit_fallback: float,
        market_id: str = "",
        tx_hashes: Optional[list] = None,
        token_id: str = "",
        side: str = "",
        position_shares_before: float = 0.0,
        claimed_size_filled: float = 0.0,
    ) -> float:
        """获取真实成交价。优先级：
        1. avg_fill_price（如果 order result 已轮询到）
        2. VWAP from Polymarket /data/trades API（实际成交记录）
        3. limit_fallback（最后兜底，记 warning，P&L 可能不准）

        Bug 修复（2026-05-02 复盘 #2132927 -$5.12 误差）：
        原代码 `avg_fill_price > 0 else limit_price` 在 GTC 被反向冲击后
        FAK 重定价场景下，记录的是过期的 limit price。导致 P&L 虚高/虚低。

        Phase 4 长期方案（2026-05-03 复盘 #2138312 false-negative）：
        verify_order_filled 的 ABI 不匹配导致 process_receipt 返回空 → 真成交被
        判定为 CHAIN_CONFIRM_NO_FILL → record_sell 被跳过 → positions.json
        与链上严重失联。改用 verify_by_tx_hashes（receipt + topic 过滤）精确验证。
        """
        # Phase 3 (2026-05-03 复盘 #2136382): 强制 VWAP 二次验证
        # 原 Phase 2 仅在 avg_fill_price=0 时查 VWAP。但 Polymarket CLOB 会撒谎：
        # 返回 avg_fill_price=0.52 size_matched=11.23（伪装成功），但 /data/trades 无记录
        # → Phase 2 信任正值漏检，导致虚假 SELL 记入 trades.csv
        # 修复：每次都查 VWAP，与 avg_fill_price 交叉验证
        vwap = 0.0
        if order_id and not order_id.startswith(("dry_", "ghost-")):
            try:
                vwap = await self.client.get_trades_vwap(order_id)
            except Exception as e:
                logger.debug(f"get_trades_vwap 失败 order={order_id[:16]}: {e}")

        # 情况 1: avg_fill 和 VWAP 都有 → 一致性检查
        if avg_fill_price > 0 and vwap > 0:
            diff_ratio = abs(vwap - avg_fill_price) / avg_fill_price
            if diff_ratio > 0.10:
                logger.warning(
                    f"FILL_PRICE_DIVERGENCE: avg_fill={avg_fill_price:.3f} vs "
                    f"VWAP={vwap:.3f} 差 {diff_ratio*100:.1f}% > 10% → 信 VWAP "
                    f"市场={market_id[:20] if market_id else '?'}"
                )
                return vwap
            return avg_fill_price  # 一致，可信

        # 情况 2: ★ 关键 — CLOB 报有 avg_fill 但 VWAP 无记录（撒谎或索引延迟）
        # Phase 4: 调用链上验证作为最终仲裁
        if avg_fill_price > 0 and vwap == 0:
            chain_resolved = await self._chain_resolve_fill(
                tx_hashes=tx_hashes,
                order_id=order_id,
                avg_fill_price=avg_fill_price,
                market_id=market_id,
            )
            if chain_resolved is not None:
                return chain_resolved
            # ChainVerifier 不可用或失败，保守视为虚假
            logger.error(
                f"⚠️ FILL_LIE: order={order_id[:16] if order_id else '?'} "
                f"CLOB 报 avg_fill={avg_fill_price:.3f} 但 VWAP=0 且链上无法核实。"
                f"视为虚假成交，跳过 record_sell。市场={market_id[:20] if market_id else '?'}"
            )
            return -1.0

        # 情况 3: avg_fill 无 但 VWAP 有 → 用 VWAP
        if avg_fill_price <= 0 and vwap > 0:
            return vwap

        # 情况 4: 双源都无（典型场景：GTC poll 时 CLOB 报 size_matched > 0 但 price_matched = 0）
        # Phase 5 — 链上 token balance 对账救场（最强兜底，不依赖任何 CLOB 字段）
        chain_recon = await self._chain_position_reconcile(
            token_id=token_id, side=side,
            position_shares_before=position_shares_before,
            claimed_size_filled=claimed_size_filled,
            limit_fallback=limit_fallback,
            market_id=market_id, order_id=order_id,
        )
        if chain_recon is not None:
            return chain_recon

        # 双源 + chain 全失败：保守视为虚假
        logger.error(
            f"⚠️ FILL_VERIFY_FAIL: order={order_id[:16] if order_id else '?'} "
            f"既无 avg_fill_price 也无 VWAP，链上对账也无果，limit={limit_fallback:.3f} 不可信。"
            f"调用方应跳过 record_sell。市场={market_id[:20] if market_id else '?'}"
        )
        return -1.0

    async def _chain_position_reconcile(
        self,
        token_id: str,
        side: str,
        position_shares_before: float,
        claimed_size_filled: float,
        limit_fallback: float,
        market_id: str,
        order_id: str,
    ) -> Optional[float]:
        """Phase 5: 用链上 token balance 对账救场。

        典型场景：GTC poll 时 CLOB 报 size_matched=7 但 price_matched=0 → 没有
        avg_fill 也没有 tx_hashes 也没有可用 VWAP。此时唯一可信的真相是链上
        token 持仓变化。

        逻辑：
        - SELL：检查链上 token 是否减少 ≥ 90% × claimed_size_filled
        - BUY：检查链上 token 是否增加 ≥ 90% × claimed_size_filled
        - 一致 → 真成交，返回 limit_fallback 作为估算价
        - 不一致 → CLOB 撒谎，返回 None（保守拒绝）

        Returns:
            float: 链上确认成交，使用 limit 估算价（loud warning）
            None: 无法对账 / 链上未确认 / 缺参数
        """
        if not token_id or not side:
            return None
        if claimed_size_filled <= 0:
            return None
        if not hasattr(self.client, "get_token_balance"):
            return None
        try:
            chain_bal = await asyncio.to_thread(self.client.get_token_balance, token_id)
        except Exception as e:
            logger.debug(f"[POSITION_RECON] chain 查询异常: {e}")
            return None
        if chain_bal < 0:
            return None

        is_sell = side.upper() == "SELL"
        # 至少要兑现 90% 声称量才算真实成交（容忍并发交易等小幅噪音）
        threshold = claimed_size_filled * 0.9

        if is_sell:
            # SELL：链上应少 ≥ threshold 份额
            actual_decrease = position_shares_before - chain_bal
            confirmed = actual_decrease >= threshold
            tag = "SELL"
        else:
            # BUY：链上应多 ≥ threshold 份额
            actual_increase = chain_bal - position_shares_before
            confirmed = actual_increase >= threshold
            tag = "BUY"

        if confirmed:
            change = chain_bal - position_shares_before
            logger.warning(
                f"⚖️ POSITION_RECON_{tag}: order={order_id[:16] if order_id else '?'} "
                f"链上 token={chain_bal:.4f} pre={position_shares_before:.2f} "
                f"change={change:+.2f}份 claimed={claimed_size_filled:.2f}份 "
                f"→ 真实成交（CLOB 未报 price），用 limit={limit_fallback:.3f} 估算 "
                f"市场={market_id[:20] if market_id else '?'}"
            )
            return limit_fallback

        logger.error(
            f"⚖️ POSITION_RECON_REJECT_{tag}: order={order_id[:16] if order_id else '?'} "
            f"链上 token={chain_bal:.4f} pre={position_shares_before:.2f} "
            f"claimed={claimed_size_filled:.2f}份 → 链上未变化，判定虚假成交 "
            f"市场={market_id[:20] if market_id else '?'}"
        )
        return None

    async def _chain_resolve_fill(
        self,
        tx_hashes: Optional[list],
        order_id: str,
        avg_fill_price: float,
        market_id: str,
    ) -> Optional[float]:
        """链上验证 fill。返回 avg_fill_price 表示链上确认成交、-1.0 表示链上确认未成交、
        None 表示链上验证不可用（调用方按保守策略处理）。

        优先级：
        1. tx_hashes（CLOB 返回的 transactionsHashes）→ verify_by_tx_hashes
           精确读 receipt + topic 过滤，不依赖 ABI / 索引延迟
        2. order_id（hash 兜底）→ verify_order_filled
           仅当 tx_hashes 缺失时尝试，可能因 ABI 不匹配返回 false negative
        """
        if self.chain_verifier is None or not self.chain_verifier.enabled:
            return None
        # 跳过非真实订单（dry_run 占位、ghost-fill 估算）
        if order_id and order_id.startswith(("dry_", "ghost-")):
            return None

        # 优先级 1: tx_hashes receipt 验证（精确）
        if tx_hashes:
            try:
                proxy = self.client.get_proxy_wallet() if hasattr(self.client, "get_proxy_wallet") else None
                if proxy:
                    chain = await self.chain_verifier.verify_by_tx_hashes(tx_hashes, proxy)
                    if chain is not None and chain.get("filled_count", 0) > 0:
                        logger.warning(
                            f"📡 CHAIN_TX_OK: order={order_id[:16] if order_id else '?'} "
                            f"VWAP=0 但 receipt 中我方 OrderFilled×{chain['filled_count']} "
                            f"(tx={tx_hashes[0][:16] if tx_hashes else '?'}) → "
                            f"信 avg_fill={avg_fill_price:.3f} 市场={market_id[:20] if market_id else '?'}"
                        )
                        return avg_fill_price
                    if chain is None:
                        # receipt 中无我方 OrderFilled → CLOB 撒谎
                        logger.error(
                            f"⛓️ CHAIN_CONFIRM_NO_FILL_TX: order={order_id[:16] if order_id else '?'} "
                            f"tx={tx_hashes[0][:16] if tx_hashes else '?'} receipt 无我方 OrderFilled。"
                            f"判定虚假成交，跳过 record_sell。市场={market_id[:20] if market_id else '?'}"
                        )
                        return -1.0
            except Exception as e:
                logger.warning(f"verify_by_tx_hashes 异常 {e}，回退 verify_order_filled")

        # 优先级 2: orderHash 兜底（仅当 tx_hashes 缺失或失败时）
        if order_id and not tx_hashes:
            try:
                chain_result = await self.chain_verifier.verify_order_filled(order_id)
                if chain_result is not None and chain_result.get("filled_count", 0) > 0:
                    logger.warning(
                        f"📡 CHAIN_OVERRIDE: order={order_id[:16]} "
                        f"VWAP=0 但链上有 {chain_result['filled_count']} 笔成交 → "
                        f"信 avg_fill={avg_fill_price:.3f} 市场={market_id[:20] if market_id else '?'}"
                    )
                    return avg_fill_price
                logger.error(
                    f"⛓️ CHAIN_CONFIRM_NO_FILL: order={order_id[:16] if order_id else '?'} "
                    f"CLOB 报 avg_fill={avg_fill_price:.3f}，VWAP=0，链上 hash 查询无果。"
                    f"判定虚假成交，跳过 record_sell。市场={market_id[:20] if market_id else '?'}"
                )
                return -1.0
            except Exception as e:
                logger.warning(f"verify_order_filled 异常 {e}")
        return None

    # ------------------------------------------------------------------
    # 主动卖出（提前退出）
    # ------------------------------------------------------------------
    async def place_exit_order(
        self,
        signal: Signal,
        market,
        position: Position,
    ) -> bool:
        """
        执行提前退出：优先用 GTC maker SELL 挂单，时间不足时回退到 FAK 市价单。
        返回 True 表示本轮已完成卖出，False 表示 GTC 挂单等待中或失败。
        """
        market_id = signal.market_id

        # 已有退出 GTC → 管理其生命周期
        if market_id in self._exit_gtc:
            return await self._manage_exit_gtc(signal, market, position)

        # 时间充足且非 dry_run → GTC maker 退出（止损类紧急退出直接 FAK，不挂 GTC）
        remaining = getattr(market, 'seconds_remaining', 0)
        _urgent_exit_reasons = {
            "bayesian_flip", "chainlink_stop", "reversal_stop",
            "btc_reversal_loss_stop", "model_reversal_stop",  # 2026-05-02 新增
            "hard_sl", "force_flatten", "underwater_timeout",  # 2026-05-03 P0 风控加固
            "ev_reversed",  # 2026-05-04 Homerun Escape Pod (EV 翻负立即逃)
            "trailing_tp",  # 2026-05-04 Homerun Trailing TP (从 peak 回撤)
        }
        is_urgent = getattr(signal, 'exit_reason', '') in _urgent_exit_reasons
        if not self.client.dry_run and remaining > self.exit_gtc_fallback_time_s and not is_urgent:
            status = await self._place_exit_gtc(signal, market, position)
            if status == "filled":
                return True   # 立即成交
            if status == "live":
                return False  # GTC 已挂，等成交

        # 时间不足 / dry_run / GTC 挂单失败 / 紧急止损 → FAK
        if is_urgent:
            logger.info(
                f"[紧急退出→FAK] 原因={signal.exit_reason} T={remaining:.0f}s 跳过GTC "
                f"市场={market_id[:20]}"
            )
        return await self._place_exit_fak(signal, market, position)

    async def _place_exit_gtc(self, signal: Signal, market, position: Position) -> str:
        """
        挂 GTC SELL 单（maker 退出）。
        返回: "filled"=立即成交, "live"=挂单等待, "failed"=失败
        """
        market_id = signal.market_id

        # 先撤销该市场的入场单
        await self._cancel_order(market_id)

        if not self.ob_manager:
            return "failed"
        book = self.ob_manager.get_book(position.token_id)
        if not book or not book.mid_price:
            return "failed"

        is_sell_up = getattr(position, 'entry_side', 'BUY') == "SELL"
        shares = int(round(position.shares))
        if shares < 1:
            return "failed"

        if is_sell_up:
            # SELL UP 空头退出：买回 UP（挂 BUY 单，价格略高于 mid 以吸引 maker）
            min_price = max(0.01, position.avg_price * 0.05)  # avg_price 是 1-sell_price，很小
            exit_price = round((book.mid_price + self.price_tick) / self.price_tick) * self.price_tick
            exit_price = min(exit_price, self.max_entry_price)
            exit_side = "BUY"
        else:
            # 正常 BUY DN 退出：卖出 DN（挂 SELL 单，略低于 mid）
            min_price = max(position.avg_price * 0.30, 0.05)
            exit_price = round((book.mid_price - self.price_tick) / self.price_tick) * self.price_tick
            exit_price = max(exit_price, min_price)
            exit_side = "SELL"

        result = await self.client.place_limit_order(
            token_id=position.token_id,
            side=exit_side,
            price=exit_price,
            size=shares,
            order_type=OrderType.GTC,
        )
        if result is None:
            return "failed"

        # slug 字段借用存退出原因（供成交后 record_sell 使用）
        state = GtcOrderState(
            order_id=result.order_id,
            market_id=market_id,
            token_id=position.token_id,
            direction=position.direction,
            price=exit_price,
            entry_side=getattr(position, 'entry_side', 'BUY'),
            size_shares=shares,
            size_filled=result.size_matched,
            created_at=_time.time(),
            fair_value_at_create=signal.fair_value_up,
            signal_score=0.0,
            slug=signal.exit_reason,  # 借用存退出原因
        )

        # 立即全量成交（被 taker 扫单）
        if result.size_matched >= shares:
            real_price = await self._resolve_fill_price(
                result.order_id, result.avg_fill_price, exit_price, market_id,
                tx_hashes=result.tx_hashes,
                token_id=position.token_id,
                side=exit_side,
                position_shares_before=position.shares,
                claimed_size_filled=result.size_matched,
            )
            # Phase 2 + Fix #2: 虚假成交检测 → 立刻取消订单防止重复轮询
            # 复盘 (2026-05-03 00:37): 同一 order_id 重复触发 FILL_VERIFY_FAIL 3 次,
            # 因为旧代码保留 state 让下轮 poll → CLOB 又报 matched → 又触发 FAIL → 死循环
            if real_price < 0:
                logger.error(
                    f"虚假成交检测（立即）：取消订单 {result.order_id[:16]} 并放弃 "
                    f"市场={market_id[:20]}"
                )
                try:
                    await self.client.cancel_order(result.order_id)
                except Exception as _e_cancel:
                    logger.warning(
                        f"取消虚假订单失败 {result.order_id[:16]}: {_e_cancel}"
                    )
                # 不加入 _exit_gtc，下轮 compute_exit 会重新评估并下新单
                return "failed"
            # SELL UP 退出：传 1-buy_up_price 作为 DN 等价退出价，确保 P&L 计算正确
            record_exit_price = (1.0 - real_price) if is_sell_up else real_price
            self.pos_mgr.record_sell(market_id, record_exit_price, signal.exit_reason)
            await self.cancel_market_orders(market_id)
            logger.info(
                f"退出 GTC 立即成交: {position.direction} {shares}份 "
                f"{'买回UP' if is_sell_up else 'SELL'}@{real_price:.3f} "
                f"原因={signal.exit_reason} 市场={market_id[:20]}"
            )
            return "filled"

        state.status = "LIVE"
        self._exit_gtc[market_id] = state
        logger.info(
            f"退出 GTC 挂单: {'买回UP' if is_sell_up else 'SELL'} {shares}份 @{exit_price:.2f} "
            f"mid={book.mid_price:.2f} 原因={signal.exit_reason} 市场={market_id[:20]}"
        )
        return "live"

    async def _manage_exit_gtc(self, signal: Signal, market, position: Position) -> bool:
        """
        管理已挂退出 GTC 的生命周期。
        返回 True 表示本轮完成卖出（成交或已回退 FAK），False 表示继续等待。
        """
        market_id = signal.market_id
        state = self._exit_gtc.get(market_id)
        if state is None:
            return False

        # 1. 查询成交
        await self._poll_gtc_fill(state)

        if state.size_filled >= state.size_shares:
            # GTC 轮询场景：CLOB 不返 tx_hashes；avg_fill_price 也常为 0
            # 优先 verify_order_filled (orderHash 兜底)；最终 Phase 5 chain token 对账
            # state.entry_side="BUY" 表示是 SELL UP 买回 DN（异常路径）
            # 默认 GTC 是 exit SELL（SELL token 换 USDC）
            _gtc_side = "BUY" if state.entry_side == "SELL" else "SELL"
            real_price = await self._resolve_fill_price(
                state.order_id, state.avg_fill_price, state.price, market_id,
                tx_hashes=None,
                token_id=state.token_id,
                side=_gtc_side,
                position_shares_before=position.shares,
                claimed_size_filled=state.size_filled,
            )
            # Phase 2 + Fix #2: 虚假成交检测 → 取消订单 + 清理 state 防止死循环
            # 复盘 (2026-05-03 00:37): 旧代码 state.size_filled=0 + return 让下轮 poll
            # 仍然返回相同 matched 值 → 同一 order_id 重复触发 FAIL 3 次浪费配额。
            # 现在立刻 cancel 订单清除 CLOB 端状态 + pop 本地 state，让下轮 compute_exit
            # 重新评估并下新单（如果 position 仍需退出）。
            if real_price < 0:
                logger.error(
                    f"虚假成交检测（polled）：取消订单 {state.order_id[:16]} 清理 state "
                    f"市场={market_id[:20]}"
                )
                try:
                    await self.client.cancel_order(state.order_id)
                except Exception as _e_cancel:
                    logger.warning(
                        f"取消虚假订单失败 {state.order_id[:16]}: {_e_cancel}"
                    )
                self._exit_gtc.pop(market_id, None)  # 清除 state 防止重复 poll
                return False
            exit_reason = state.slug or signal.exit_reason  # 从 slug 还原退出原因
            is_sell_up_exit = getattr(state, 'entry_side', 'BUY') == "SELL"
            record_exit_price = (1.0 - real_price) if is_sell_up_exit else real_price
            self.pos_mgr.record_sell(market_id, record_exit_price, exit_reason)
            await self.cancel_market_orders(market_id)
            self._exit_gtc.pop(market_id, None)
            logger.info(
                f"退出 GTC 成交: {state.direction} {state.size_shares}份 "
                f"{'买回UP' if is_sell_up_exit else 'SELL'}@{real_price:.3f} "
                f"原因={exit_reason} 市场={market_id[:20]}"
            )
            return True

        remaining = getattr(market, 'seconds_remaining', 0)

        # 2. 时间不足 → 取消退出 GTC，立即 FAK
        if remaining <= self.exit_gtc_fallback_time_s:
            logger.info(
                f"退出 GTC 超时回退 FAK: T={remaining:.0f}s 市场={market_id[:20]}"
            )
            await self.client.cancel_order(state.order_id)
            self._exit_gtc.pop(market_id, None)
            return await self._place_exit_fak(signal, market, position)

        # 3. mid 漂移过大 → 撤单，下轮重新挂
        if self.ob_manager:
            book = self.ob_manager.get_book(position.token_id)
            if book and book.mid_price:
                new_target = round((book.mid_price - self.price_tick) / self.price_tick) * self.price_tick
                if abs(new_target - state.price) >= self.exit_gtc_reprice_drift:
                    logger.info(
                        f"退出 GTC 改价: {state.price:.2f} → {new_target:.2f} "
                        f"mid={book.mid_price:.2f} 市场={market_id[:20]}"
                    )
                    await self.client.cancel_order(state.order_id)
                    self._exit_gtc.pop(market_id, None)
                    return False  # 下轮 place_exit_order 会重新挂

        logger.debug(
            f"退出 GTC 等待: {state.size_filled}/{state.size_shares}份 "
            f"@{state.price:.2f} age={state.age_s:.0f}s T={remaining:.0f}s"
        )
        return False

    async def _place_exit_fak(
        self,
        signal: Signal,
        market,
        position: Position,
    ) -> bool:
        """
        FAK 市价退出（原 place_exit_order 逻辑）。
        """
        market_id = signal.market_id

        # 先撤销该市场的所有买单
        await self._cancel_order(market_id)

        sell_price = signal.target_price
        shares = position.shares

        if shares <= 0 or sell_price <= 0:
            logger.warning(f"退出失败: shares={shares:.2f} sell_price={sell_price:.3f}")
            return False

        # ====== 多轮递减价格 SELL（v5.2 — 余额感知 + 激进退出）======
        # v5.1 教训：GTC 双重记录导致 sell_shares 是实际余额的 2 倍
        # API 返回 "not enough balance" 后应立即用实际余额重试
        # 同时 OB 数据可能过时（WS 频繁重连），bid 不可靠
        # 止损类退出允许火速甩卖到极低价，目标价类退出维持正常底线
        _stop_reasons = {
            "chainlink_stop", "bayesian_flip", "reversal_stop", "time_exit",
            "closing_loss_stop",
            "btc_reversal_loss_stop", "model_reversal_stop",  # 2026-05-02 新增
            "hard_sl", "force_flatten", "underwater_timeout",  # 2026-05-03 P0 风控加固
            "ev_reversed",  # 2026-05-04 Homerun Escape Pod
        }
        is_stop_exit = signal.exit_reason in _stop_reasons
        is_sell_up = getattr(position, 'entry_side', 'BUY') == "SELL"

        if is_sell_up:
            # SELL UP 空头退出：买回 UP token（平空）
            return await self._place_exit_fak_buy_up(signal, market, position, is_stop_exit)

        # Fix B (2026-05-02 复盘 #2132230)：SOFT exit 提高 min_acceptable
        # 之前 soft exit 底线 = avg_price × 0.30 太低（如 0.69 entry → 底线 0.207）
        # 导致 revert_exit 触发后 GTC 回退 FAK 时被市场扫到 0.23（接近 0.207 底线）
        # 实际损失 -$3.22，但留住的话本可结算 WIN +$2.20（净差 $5.42）
        # 收紧到 ×0.50 = 0.345：avoid grinding 进入大亏区域
        # HARD exit (chainlink/bayesian/reversal/closing_loss/time_exit) 仍用 0.02 不变
        min_acceptable = 0.02 if is_stop_exit else max(position.avg_price * 0.50, 0.05)
        result = None
        actual_sell_price = sell_price
        # ★ Fix: 以 98.5% 记录份额作为初始卖出量
        # 根因：Polymarket CLOB 约扣 1.5-3% 手续费（从 token 数量而非 USDC 中扣除），
        # 导致 position.shares（记录请求量）> 实际到账量。
        # 若以 100% 份额起步必然首次失败 → 触发 error-parse 修正 → 浪费一次 retry。
        # 98.5% 缓冲覆盖已观察到的最大缺口（~3%），消除系统性首次失败。
        sell_shares = math.floor(shares * 0.985 * 100) / 100  # 向下取整，避免超出token余额
        balance_adjusted = False  # 是否已根据链上余额调整
        actual_sell_price = sell_price  # 默认值，循环内会覆盖
        _override_bid: Optional[float] = None  # REST校正bid缓存：一旦设置，后续迭代优先使用，防WS覆盖

        # ★ 改进1: 止损退出前先用 REST 查询真实 bid
        # 规避 WS 报价滞后问题：结果趋向明朗时做市商撤单，WS 快照残留老报价，
        # 导致首次 FAK 基于虚高 bid 定价，必然失败，浪费宝贵的退出窗口。
        _rest_true_bid: Optional[float] = None
        if is_stop_exit and not self.client.dry_run:
            try:
                _rb = self.client.get_order_book(position.token_id)
                _rb_bids = getattr(_rb, "bids", None) or []
                if _rb_bids:
                    _b = max((float(getattr(x, "price", 0) or 0) for x in _rb_bids), default=0.0)
                    if _b > 0:
                        _rest_true_bid = _b
                        logger.info(
                            f"SELL 止损预查 REST: 真实bid={_b:.3f} 市场={market_id[:20]}"
                        )
            except Exception as _e:
                logger.debug(f"SELL 止损 REST 预查失败: {_e}")

        for attempt in range(8):  # 增加到 8 轮（留余量给余额调整后重试）
            # 每轮都刷新订单簿获取最新 bid（包括首次）
            if self.ob_manager and not self.client.dry_run:
                book = self.ob_manager.get_book(position.token_id)
                if book and book.best_bid:
                    ws_bid = book.best_bid
                    # 优先使用缓存的REST校正bid（防止WS陈旧报价每轮覆盖REST修正结果）
                    # Bug根因：continue后下一轮重读WS bid，会覆盖"no orders found"分支设置的REST价格
                    if _override_bid is not None:
                        fresh_bid = _override_bid
                    elif _rest_true_bid is not None and ws_bid - _rest_true_bid > 0.05:
                        logger.info(
                            f"SELL WS bid高估: WS={ws_bid:.2f} REST={_rest_true_bid:.2f}，"
                            f"使用REST真实bid 市场={market_id[:20]}"
                        )
                        fresh_bid = _rest_true_bid
                        _override_bid = _rest_true_bid  # 缓存，后续迭代也用
                    else:
                        fresh_bid = ws_bid
                    undercut = fresh_bid - 0.01 * (attempt + 1)
                    actual_sell_price = max(undercut, min_acceptable)
                    if attempt == 0:
                        logger.info(
                            f"SELL 实时定价: bid={fresh_bid:.2f} → 卖价={actual_sell_price:.2f} "
                            f"份额={sell_shares:.2f} 市场={market_id[:20]}"
                        )
                else:
                    actual_sell_price = max(sell_price - 0.03 * (attempt + 1), min_acceptable)
            elif attempt > 0:
                actual_sell_price = max(actual_sell_price - 0.02, min_acceptable)

            if actual_sell_price < min_acceptable:
                logger.info(
                    f"SELL 价格 {actual_sell_price:.2f} < 底线 {min_acceptable:.2f}，"
                    f"持仓到结算 市场={market_id[:20]}"
                )
                break

            result = await self.client.place_limit_order(
                token_id=position.token_id,
                side="SELL",
                price=actual_sell_price,
                size=sell_shares,
            )
            if result is not None:
                break

            # ★ v5.2 核心修复：检查是否余额不足，提取实际余额
            last_err = self.client.last_error_msg or ""
            if "not enough balance" in last_err and not balance_adjusted:
                actual_bal = self._parse_balance_from_error(last_err)
                # balance=0：token不存在（已结算/错误token），继续重试无意义
                # 根因：外部结算已清空token，pos_mgr仍持有记录，每5s触发一次重试
                # 直接清理内存持仓并返回，等待结算回调更新pos_mgr
                if actual_bal is not None and actual_bal == 0:
                    logger.warning(
                        f"SELL 检测到 balance=0：token已结算或不存在，"
                        f"停止重试并清理内存持仓 市场={market_id[:20]}"
                    )
                    self.pos_mgr._settled_ids.add(market_id)
                    # 用当前报价记录强制平仓，避免持仓永久残留在TUI
                    _force_price = _rest_true_bid or actual_sell_price or sell_price
                    self.pos_mgr.record_sell(
                        market_id, _force_price, exit_reason="balance_zero_force_close"
                    )
                    break
                old_shares = sell_shares
                if actual_bal is not None and actual_bal > 0:
                    # 能解析出真实余额 → 精确修正
                    sell_shares = math.floor(actual_bal * 0.99 * 100) / 100  # 向下取整，避免再次超余额
                    logger.warning(
                        f"SELL 余额精确修正: 记录={old_shares:.2f} 实际={actual_bal:.4f} "
                        f"→ 调整为 {sell_shares:.2f}份 市场={market_id[:20]}"
                    )
                    # 修正 position_manager 中的份额记录
                    if position.shares > actual_bal * 1.5:
                        # Bug 修复（2026-05-03 复盘 #2139260）:
                        # 链上余额骤降说明前序 SELL 真成交但 record_sell 被
                        # FILL_VERIFY_FAIL / CHAIN_CONFIRM_NO_FILL 等路径漏记。
                        # 直接 position.shares = actual_bal 会让 trades.csv
                        # 永远缺这笔 SELL 收入（实测 #2139260 漏记 $3.34）。
                        # 修复：强制 record_sell 把缺失的份额记账。
                        missing_sold = position.shares - actual_bal
                        fallback_price = (
                            _rest_true_bid if (_rest_true_bid and _rest_true_bid > 0)
                            else (actual_sell_price if actual_sell_price > 0 else sell_price)
                        )
                        logger.warning(
                            f"持仓份额修正: {position.shares:.2f} → {actual_bal:.4f} "
                            f"(检测到链上余额骤降，前序 SELL 真成交但漏记) "
                            f"→ 强制 record_sell 漏掉的 {missing_sold:.2f}份 "
                            f"@{fallback_price:.3f} 市场={market_id[:20]}"
                        )
                        self.pos_mgr.record_sell(
                            market_id, fallback_price,
                            exit_reason="chain_drift_force_record",
                            sold_shares=missing_sold,
                        )
                        # record_sell 已更新 pos.shares 或删除 pos；不再手动调
                else:
                    # 无法解析余额（API格式变化） → 保守降5%重试
                    sell_shares = round(sell_shares * 0.95, 2)
                    logger.warning(
                        f"SELL 余额格式未知，降5%重试: {old_shares:.2f} → {sell_shares:.2f}份 "
                        f"市场={market_id[:20]} err={last_err[:80]}"
                    )
                balance_adjusted = True
                continue  # 用修正后的份额立即重试，不降价

            # ★ v5.3: FAK "no orders found" → 用 REST API 获取实时 OB
            if "no orders found to match" in last_err:
                try:
                    rest_book = self.client.get_order_book(position.token_id)
                    # py-clob-client 返回 OrderBookSummary dataclass，bids 是 OrderSummary 列表
                    rest_bids = getattr(rest_book, "bids", None) or []
                    if rest_bids:
                        # 不假设排序方向，取所有 bid 中的最高价
                        real_bid = max(
                            (float(getattr(b, "price", 0) or 0) for b in rest_bids),
                            default=0.0,
                        )
                        if real_bid > min_acceptable:
                            _override_bid = real_bid  # 缓存REST真实bid，防止下次迭代被WS覆盖
                            actual_sell_price = max(real_bid - 0.01, min_acceptable)
                            logger.info(
                                f"SELL REST 刷新: 实际bid={real_bid:.3f} → 卖价={actual_sell_price:.2f} "
                                f"市场={market_id[:20]}"
                            )
                            continue  # 用真实价格重试
                    # REST 也无 bid → 订单簿真的空了
                    if is_stop_exit:
                        # 止损场景：逐档火速甩卖（FAK），争取任意成交
                        for fire_price in [0.10, 0.05, 0.02]:
                            if fire_price < min_acceptable:
                                break
                            logger.info(
                                f"SELL 火速甩卖: 无bid → 尝试 {fire_price:.2f} "
                                f"市场={market_id[:20]}"
                            )
                            result = await self.client.place_limit_order(
                                token_id=position.token_id,
                                side="SELL",
                                price=fire_price,
                                size=sell_shares,
                            )
                            if result is not None:
                                break
                        # FAK 全部失败（流动性完全枯竭）→ 挂 GTC @ 0.02 作为 book anchor
                        # GTC 留在订单簿中，任何投机买家（如买 0.02 彩票）都能成交
                        # 2012527 复盘：FAK 8次失败后持仓卡死，GTC anchor 可在恢复流动性时自动成交
                        if result is None:
                            try:
                                anchor_price = max(0.02, min_acceptable)
                                logger.warning(
                                    f"SELL GTC兜底: FAK全部失败，挂GTC@{anchor_price:.2f} "
                                    f"等待流动性恢复 市场={market_id[:20]}"
                                )
                                result = await self.client.place_limit_order(
                                    token_id=position.token_id,
                                    side="SELL",
                                    price=anchor_price,
                                    size=sell_shares,
                                    order_type=OrderType.GTC,
                                )
                            except Exception as _gtc_e:
                                logger.error(f"SELL GTC兜底失败: {_gtc_e} 市场={market_id[:20]}")
                        break  # 无论是否成交，不再继续主循环
                    else:
                        logger.info(
                            f"SELL 放弃: REST 确认无 bid（订单簿空）→ 持仓到结算 "
                            f"市场={market_id[:20]}"
                        )
                        break
                except Exception as e:
                    logger.warning(f"SELL REST 查询失败: {e}")

            # 减量重试（链上余额可能被手续费扣减）
            sell_shares = round(sell_shares * 0.95, 2)
            if sell_shares < 1:
                break
            logger.info(
                f"SELL 重试: {sell_shares:.2f}份 @{actual_sell_price:.2f} "
                f"(attempt {attempt+2}) 市场={market_id[:20]}"
            )

        if result:
            # 实际成交价：先 avg_fill_price，再 VWAP API，最后 limit 兜底（防虚高 P&L）
            real_sell_price = await self._resolve_fill_price(
                result.order_id, result.avg_fill_price, actual_sell_price, market_id,
                tx_hashes=result.tx_hashes,
                token_id=position.token_id,
                side=result.side or "SELL",
                position_shares_before=position.shares,
                claimed_size_filled=result.size_matched,
            )
            # Phase 2: 虚假成交检测 → 不 record_sell，position 保留待真实成交或结算
            if real_sell_price < 0:
                logger.error(
                    f"FAK 虚假成交检测：跳过 record_sell，position 保留 "
                    f"市场={market_id[:20]}"
                )
                return False
            # FAK 部分成交：传入实际成交份额，剩余份额留仓等待结算
            actual_matched = result.size_matched if result.size_matched > 0 else None
            self.pos_mgr.record_sell(
                market_id=market_id,
                sell_price=real_sell_price,
                exit_reason=signal.exit_reason,
                sold_shares=actual_matched,
            )
            await self.cancel_market_orders(market_id)
            matched_str = f" 成交={actual_matched:.2f}份" if actual_matched else ""
            logger.info(
                f"退出执行: {position.direction} {shares:.2f}份{matched_str} "
                f"limit={actual_sell_price:.3f} 实际={real_sell_price:.3f} "
                f"原因={signal.exit_reason} status={result.status} 市场={market_id[:20]}"
            )
            # 部分成交后立即扫尾，防止残余仓位成为幽灵持仓
            if actual_matched is not None:
                await self._sweep_residual(market_id, real_sell_price, signal.exit_reason)
            return True

        logger.error(f"退出下单失败（8轮重试）: 市场={market_id[:20]}")
        return False

    async def _place_exit_fak_buy_up(
        self,
        signal: Signal,
        market,
        position: Position,
        is_stop_exit: bool,
    ) -> bool:
        """
        SELL UP 空头仓位的 FAK 平仓：买回 UP token（反向平空）。
        P&L 以等价 DN 价格计算：record_sell(price=1-buy_up_price)
        """
        market_id = signal.market_id
        shares = position.shares
        if shares <= 0:
            return False

        # 用 UP token 的 ask 价定价（买回 UP）
        max_buy_price = self.max_entry_price  # 不超过入场上限
        actual_buy_price = max_buy_price
        result = None

        for attempt in range(4):
            if self.ob_manager and not self.client.dry_run:
                book = self.ob_manager.get_book(position.token_id)
                if book and book.best_ask:
                    actual_buy_price = min(book.best_ask + 0.01 * attempt, max_buy_price)
            elif attempt > 0:
                actual_buy_price = min(actual_buy_price + 0.02, max_buy_price)

            if actual_buy_price > max_buy_price:
                logger.info(f"买回UP价格 {actual_buy_price:.2f} > 上限 {max_buy_price:.2f}，持仓到结算 市场={market_id[:20]}")
                break

            result = await self.client.place_limit_order(
                token_id=position.token_id,
                side="BUY",
                price=actual_buy_price,
                size=int(round(shares)),
            )
            if result is not None:
                break

        if result is None:
            logger.warning(f"买回UP失败，持仓到结算 市场={market_id[:20]}")
            return False

        real_buy_price = await self._resolve_fill_price(
            result.order_id, result.avg_fill_price, actual_buy_price, market_id,
            tx_hashes=result.tx_hashes,
            token_id=position.token_id,
            side="BUY",
            position_shares_before=position.shares,
            claimed_size_filled=result.size_matched,
        )
        # Phase 2: 虚假成交检测（买回 UP 路径）→ 跳过 record_sell
        if real_buy_price < 0:
            logger.error(
                f"SELL UP 买回虚假成交检测：跳过 record_sell 市场={market_id[:20]}"
            )
            return False
        # P&L：record_sell 使用等价 DN 退出价 = 1 - buy_up_price
        dn_equiv_exit = 1.0 - real_buy_price
        self.pos_mgr.record_sell(
            market_id=market_id,
            sell_price=dn_equiv_exit,
            exit_reason=signal.exit_reason,
        )
        await self.cancel_market_orders(market_id)
        logger.info(
            f"买回UP退出: {position.direction} {shares:.0f}份 "
            f"买UP@{real_buy_price:.3f} ≡DN退出@{dn_equiv_exit:.3f} "
            f"原因={signal.exit_reason} 市场={market_id[:20]}"
        )
        return True

    async def _sweep_residual(
        self,
        market_id: str,
        last_sell_price: float,
        exit_reason: str,
    ) -> None:
        """
        FAK 部分成交后扫尾，防止残余仓位（>= 0.05份）成为幽灵持仓阻塞风控。

        判断逻辑：
          - 残余 × avg_price < MIN_ORDER_USDC → 价值过小无法上 CLOB，直接强制清零
          - 残余 × avg_price >= MIN_ORDER_USDC → 一次激进 FAK（low price 底线），失败兜底清零
        """
        pos = self.pos_mgr.get_position(market_id)
        if pos is None or pos.shares < 0.05:
            return  # 尘埃清理已处理，或无残余

        residual = pos.shares
        residual_value = residual * pos.avg_price

        if residual_value < MIN_ORDER_USDC:
            # 残余价值过小，CLOB 会拒绝，直接强制清零（接受微小财务损失）
            # Phase 1 fix (2026-05-02 复盘 #2132927)：原代码用 last_sell_price 记账
            # 导致虚增 P&L（残余从未真实卖出，但记录为"以 limit 价格成功卖出"）。
            # 改为用 0 记账：保守反映"残余作废"。Trade-off: 若残余实际 settle=\$1 (WIN)，
            # 我们误记为全损。但残余 < \$2.5，单次最大误差 \$2.5；累积统计上更准确。
            logger.warning(
                f"[扫尾] 残余 {residual:.4f}份 价值≈{residual_value:.3f}USDC < {MIN_ORDER_USDC} "
                f"无法上CLOB，按 0 强制清零（last_sell={last_sell_price:.3f} 不再用于记账）"
                f" 市场={market_id[:20]}"
            )
            self.pos_mgr.record_sell(
                market_id=market_id,
                sell_price=0.0,  # 保守记账：未真实卖出 → 视为零回收
                exit_reason=f"{exit_reason}_sweep_force",
            )
            return

        # 价值足够 → 一次激进 FAK（比最后成交价低 3c，最低 0.02）
        sweep_price = max(last_sell_price - 0.03, 0.02)
        sweep_shares = math.floor(residual * 0.99 * 100) / 100
        logger.info(
            f"[扫尾] 残余 {residual:.4f}份 价值≈{residual_value:.3f}USDC → "
            f"FAK@{sweep_price:.2f} 市场={market_id[:20]}"
        )
        try:
            sweep_result = await self.client.place_limit_order(
                token_id=pos.token_id,
                side="SELL",
                price=sweep_price,
                size=sweep_shares,
            )
            if sweep_result is not None:
                real_price = sweep_result.avg_fill_price if sweep_result.avg_fill_price > 0 else sweep_price
                matched = sweep_result.size_matched if sweep_result.size_matched > 0 else None
                self.pos_mgr.record_sell(
                    market_id=market_id,
                    sell_price=real_price,
                    exit_reason=f"{exit_reason}_sweep",
                    sold_shares=matched,
                )
                logger.info(
                    f"[扫尾] 成功: {residual:.4f}份@{real_price:.3f} 市场={market_id[:20]}"
                )
            else:
                logger.warning(
                    f"[扫尾] FAK失败（无流动性），强制清零残余 {residual:.4f}份 市场={market_id[:20]}"
                )
                self.pos_mgr.record_sell(
                    market_id=market_id,
                    sell_price=last_sell_price,
                    exit_reason=f"{exit_reason}_sweep_force",
                )
        except Exception as e:
            logger.error(f"[扫尾] 异常，强制清零: {e} 市场={market_id[:20]}")
            self.pos_mgr.record_sell(
                market_id=market_id,
                sell_price=last_sell_price,
                exit_reason=f"{exit_reason}_sweep_force",
            )
        # 若仍有残余（极低概率二次部分成交），最终强制清零
        pos2 = self.pos_mgr.get_position(market_id)
        if pos2 is not None and pos2.shares >= 0.05:
            logger.warning(
                f"[扫尾] 二次残余 {pos2.shares:.4f}份，最终强制清零 市场={market_id[:20]}"
            )
            self.pos_mgr.record_sell(
                market_id=market_id,
                sell_price=last_sell_price,
                exit_reason=f"{exit_reason}_sweep_force2",
            )

    @staticmethod
    def _parse_balance_from_error(err_msg: str) -> Optional[float]:
        """
        从 Polymarket API 的 'not enough balance' 错误中提取实际链上余额。
        错误格式: "...balance: 8992221, order amount: 17980000"
        余额单位: 6 位小数（与 USDC 相同）
        """
        import re
        m = re.search(r'balance:\s*(\d+)', err_msg)
        if m:
            raw = int(m.group(1))
            return raw / 1_000_000  # 6 decimal places → float shares
        return None

    def all_active_orders(self) -> list[ActiveOrder]:
        return list(self._active_orders.values())

    def all_gtc_order_market_ids(self) -> set:
        """返回所有有 LIVE GTC 挂单的市场 ID，用于风控计数。"""
        return {mid for mid, s in self._gtc_orders.items() if s.status == "LIVE"}

    # ==================================================================
    # GTC Maker 入场（方向 C）
    # ==================================================================

    async def try_lag_snipe(self, market, move_pct: float, allowed_size_usdc: float) -> bool:
        """滞后狙击入场(7-12): 窗口后段 BTC 已动而顺向 token 报价未跟上 → FAK 立即吃单。

        依据: 8天OB全量扫描(2180窗口) 可买区339次 WR70% 均价0.53 毛EV+0.169/股;
        最严稳健性(新鲜度≤2s+剔贴线) 249次 WR75% EV+0.220。历史实盘同型24单22胜。
        自带闸门(价带/深度/冷却/持仓查重), 不走信号/DD/fv路径; 风控 allowed_size 由调用方传入。
        时窗(elapsed 150-270s)与 move 阈值由 main.py 调用方把关。
        """
        market_id = market.market_id
        if self.pos_mgr.is_settled(market_id) or self.pos_mgr.get_position(market_id):
            return False
        if market_id in self._active_orders or market_id in self._gtc_orders:
            return False
        now = _time.time()
        if now - self._lag_snipe_last.get(market_id, 0.0) < self.lag_snipe_cooldown_s:
            return False
        if move_pct == 0.0:
            return False  # review二审: 零位移无方向(config把min_move_pct设0时的护栏)
        direction = "UP" if move_pct > 0 else "DOWN"
        token_id = market.token_id_up if direction == "UP" else market.token_id_down
        book = self.ob_manager.get_book(token_id) if self.ob_manager else None
        if not book or not book.best_ask:
            return False
        ask = float(book.best_ask)
        if not (self.lag_snipe_min_ask <= ask <= self.lag_snipe_max_ask):
            # <min=市场强烈反对(扫描WR仅36%); >max=已price-in(EV仅+0.03)。DEBUG防刷屏。
            logger.debug(
                f"[LAG_SNIPE] ask={ask:.2f} 出价带[{self.lag_snipe_min_ask:.2f},"
                f"{self.lag_snipe_max_ask:.2f}] 市场={market_id[:16]}"
            )
            return False
        # 深度: ask+1c 内可吃量必须覆盖目标股数
        price = round(min(ask + 0.01, self.lag_snipe_max_ask) / self.price_tick) * self.price_tick
        size_usdc = min(float(allowed_size_usdc), self.lag_snipe_order_usdc)
        shares = int(size_usdc / price) if price > 0 else 0
        if shares < MIN_SHARES or shares * price < MIN_ORDER_USDC:
            return False
        depth = sum(
            float(lvl.size) for lvl in (book.asks or [])
            if float(lvl.price) <= price  # review#4: 用封顶后的下单价, 不多算1c外的不可吃深度
        )
        if depth < shares:
            logger.info(
                f"[LAG_SNIPE] 深度不足 depth={depth:.0f} < {shares} 市场={market_id[:16]}"
            )
            self._lag_snipe_last[market_id] = now
            return False
        self._lag_snipe_last[market_id] = now  # 成败均冷却, 防每tick重试
        logger.info(
            f"[LAG_SNIPE] 触发: {direction} move={move_pct:+.3f}% ask={ask:.2f} "
            f"→ FAK {shares}份 @{price:.2f} 市场={market_id[:16]}"
        )
        result = await self.client.place_limit_order(
            token_id=token_id,
            side="BUY",
            price=price,
            size=shares,
        )  # 默认 OrderType.FAK: 立即成交, 剩余取消
        if not result:
            logger.info(f"[LAG_SNIPE] FAK 未成交/失败 市场={market_id[:16]}")
            return False
        if result.size_matched <= 0:
            # review#7: 上游place_limit_order按约定zero-fill返回None; 若约定破坏, 拒绝虚假记仓
            logger.error(f"[LAG_SNIPE] result非None但size_matched=0, 拒绝记仓 市场={market_id[:16]}")
            return False
        filled_shares = result.size_matched
        actual_price = result.avg_fill_price if result.avg_fill_price > 0 else price
        market_slug = getattr(market, "slug", "") or ""
        order = ActiveOrder(
            order_id=result.order_id,
            market_id=market_id,
            token_id=token_id,
            side="BUY",
            price=actual_price,
            size=filled_shares,
            direction=direction,
            signal_score=move_pct,
            slug=market_slug,
        )
        self._active_orders[market_id] = order
        self.pos_mgr.record_fill(
            market_id=market_id,
            token_id=token_id,
            direction=direction,
            shares=filled_shares,
            fill_price=actual_price,
            slug=market_slug,
            hold_to_settlement=True,   # 狙击单持有到结算(窗口只剩<150s, 无退出空间)
            signal_source="lag_sniper",
        )
        logger.info(
            f"[LAG_SNIPE] ✅成交: {direction} {filled_shares}份 @{actual_price:.3f} "
            f"市场={market_id[:16]}"
        )
        return True

    async def try_momentum_snipe(self, market, mr_signal, allowed_size_usdc: float) -> bool:
        """OB Momentum Rider 入场: 窗口内价格动量追踪 → FAK 买入持有到结算。

        依据: 30天OB回测 精炼参数 WR78.3% EV+0.231/股。
        与 lag_snipe 类似但信号源不同: lag=报价滞后, momentum=定价不足。
        """
        market_id = market.market_id
        if self.pos_mgr.is_settled(market_id) or self.pos_mgr.get_position(market_id):
            return False
        if market_id in self._active_orders or market_id in self._gtc_orders:
            return False

        direction = mr_signal.direction
        token_id = mr_signal.token_id
        book = self.ob_manager.get_book(token_id) if self.ob_manager else None
        if not book or not book.best_ask:
            return False

        ask = float(book.best_ask)
        # 价格带检查(与回测参数一致)
        if not (0.48 <= ask <= 0.62):  # 略宽于回测参数, 容忍实时滑动
            logger.debug(f"[MOMENTUM] ask={ask:.3f} 超出价带 市场={market_id[:16]}")
            return False

        # 深度检查
        price = round(min(ask + 0.01, 0.62) / self.price_tick) * self.price_tick
        size_usdc = min(float(allowed_size_usdc), 10.0)
        shares = int(size_usdc / price) if price > 0 else 0
        if shares < MIN_SHARES or shares * price < MIN_ORDER_USDC:
            return False
        depth = sum(
            float(lvl.size) for lvl in (book.asks or [])
            if float(lvl.price) <= price
        )
        if depth < shares:
            logger.info(f"[MOMENTUM] 深度不足 depth={depth:.0f} < {shares} 市场={market_id[:16]}")
            return False

        logger.info(
            f"[MOMENTUM] 触发: {direction} v={mr_signal.velocity:.3f} ask={ask:.3f} "
            f"streak={mr_signal.streak} → FAK {shares}份 @{price:.2f} 市场={market_id[:16]}"
        )
        result = await self.client.place_limit_order(
            token_id=token_id,
            side="BUY",
            price=price,
            size=shares,
        )
        if not result:
            logger.info(f"[MOMENTUM] FAK 未成交/失败 市场={market_id[:16]}")
            return False
        if result.size_matched <= 0:
            logger.error(f"[MOMENTUM] result非None但size_matched=0 市场={market_id[:16]}")
            return False

        filled_shares = result.size_matched
        actual_price = result.avg_fill_price if result.avg_fill_price > 0 else price
        market_slug = getattr(market, "slug", "") or ""
        order = ActiveOrder(
            order_id=result.order_id,
            market_id=market_id,
            token_id=token_id,
            side="BUY",
            price=actual_price,
            size=filled_shares,
            direction=direction,
            signal_score=mr_signal.velocity,
            slug=market_slug,
        )
        self._active_orders[market_id] = order
        self.pos_mgr.record_fill(
            market_id=market_id,
            token_id=token_id,
            direction=direction,
            shares=filled_shares,
            fill_price=actual_price,
            slug=market_slug,
            hold_to_settlement=True,
            signal_source="momentum_rider",
        )
        logger.info(
            f"[MOMENTUM] ✅成交: {direction} {filled_shares}份 @{actual_price:.3f} "
            f"市场={market_id[:16]}"
        )
        return True

    async def try_breakout_entry(self, market, move_pct: float, allowed_size_usdc: float) -> bool:
        """突破追踪入场(8-02): BTC大位移后方向确认, 顺向token已调价但仍可追 → FAK买入持有到结算。

        依据: 1256窗口回测(8天OB) BTC move≥0.03%@t=225s, 顺向WR=97-100% EV+0.23~0.44/股。
        与lag_snipe互补: lag打ask≤0.49(MM打盹); breakout打ask 0.50-0.75(方向确定)。
        自带闸门(价带/深度/冷却/持仓查重), 不走信号路径。
        """
        market_id = market.market_id
        if self.pos_mgr.is_settled(market_id) or self.pos_mgr.get_position(market_id):
            return False
        if market_id in self._active_orders or market_id in self._gtc_orders:
            return False
        now = _time.time()
        if now - self._breakout_last.get(market_id, 0.0) < self.breakout_cooldown_s:
            return False
        if move_pct == 0.0:
            return False
        direction = "UP" if move_pct > 0 else "DOWN"
        token_id = market.token_id_up if direction == "UP" else market.token_id_down
        book = self.ob_manager.get_book(token_id) if self.ob_manager else None
        if not book or not book.best_ask:
            return False
        # OB新鲜度门(8-02 复盘修): 顺向token必须在最近10s内有更新, 否则报价不可信
        _ob_age = now - getattr(book, 'last_update', 0.0)
        if _ob_age > 10.0:
            logger.info(
                f"[BREAKOUT] OB陈旧 age={_ob_age:.0f}s > 10s 市场={market_id[:16]}"
            )
            return False
        if getattr(book, 'from_rest', False):
            logger.debug(f"[BREAKOUT] OB仅REST无WS 市场={market_id[:16]}")
            return False
        ask = float(book.best_ask)
        if not (self.breakout_min_ask <= ask <= self.breakout_max_ask):
            return False
        # 深度: ask+1c 内可吃量必须覆盖目标股数
        price = round(min(ask + 0.01, self.breakout_max_ask) / self.price_tick) * self.price_tick
        size_usdc = min(float(allowed_size_usdc), self.breakout_order_usdc)
        shares = int(size_usdc / price) if price > 0 else 0
        if shares < MIN_SHARES or shares * price < MIN_ORDER_USDC:
            return False
        depth = sum(
            float(lvl.size) for lvl in (book.asks or [])
            if float(lvl.price) <= price
        )
        if depth < shares:
            logger.info(
                f"[BREAKOUT] 深度不足 depth={depth:.0f} < {shares} 市场={market_id[:16]}"
            )
            self._breakout_last[market_id] = now
            return False
        self._breakout_last[market_id] = now
        logger.info(
            f"[BREAKOUT] 触发: {direction} move={move_pct:+.3f}% ask={ask:.2f} "
            f"→ FAK {shares}份 @{price:.2f} 市场={market_id[:16]}"
        )
        result = await self.client.place_limit_order(
            token_id=token_id,
            side="BUY",
            price=price,
            size=shares,
        )
        if not result:
            logger.info(f"[BREAKOUT] FAK 未成交/失败 市场={market_id[:16]}")
            return False
        if result.size_matched <= 0:
            logger.error(f"[BREAKOUT] result非None但size_matched=0 市场={market_id[:16]}")
            return False
        filled_shares = result.size_matched
        actual_price = result.avg_fill_price if result.avg_fill_price > 0 else price
        market_slug = getattr(market, "slug", "") or ""
        order = ActiveOrder(
            order_id=result.order_id,
            market_id=market_id,
            token_id=token_id,
            side="BUY",
            price=actual_price,
            size=filled_shares,
            direction=direction,
            signal_score=move_pct,
            slug=market_slug,
        )
        self._active_orders[market_id] = order
        self.pos_mgr.record_fill(
            market_id=market_id,
            token_id=token_id,
            direction=direction,
            shares=filled_shares,
            fill_price=actual_price,
            slug=market_slug,
            hold_to_settlement=True,
            signal_source="breakout_entry",
        )
        logger.info(
            f"[BREAKOUT] ✅成交: {direction} {filled_shares}份 @{actual_price:.3f} "
            f"市场={market_id[:16]}"
        )
        return True

    def _calc_gtc_price(self, signal: Signal, token_id: str) -> Optional[float]:
        """
        GTC 挂单价 = ask + 1 tick（吃单式挂单，确保能成交）。
        ask 来自 Signal 携带的实时数据（已做陈旧度检测）。
        """
        if signal.direction == "UP":
            ask_price = signal.ask_up
            fair_value = signal.fair_value_up
        else:
            ask_price = signal.ask_dn
            fair_value = 1.0 - signal.fair_value_up

        if ask_price <= 0:
            logger.debug(f"GTC ask_price=0，跳过: direction={signal.direction}")
            return None

        # 挂在 ask + 1 tick，确保能成交（taker-style maker）
        price = round((ask_price + self.price_tick) / self.price_tick) * self.price_tick
        price = max(0.01, min(price, self.max_entry_price))

        # 6-23 根治便宜桶: 此路径(hold主入场)原只卡max不卡min, 致<0.45漏入(实测21单29%WR拖累)。
        # gtc_price=ask+tick≈成交价, 故卡此处=卡成交价。<0.45 方向准确率仅29%(Gamma)→跳过。
        if self.min_entry_price > 0 and price < self.min_entry_price:
            logger.info(f"GTC 价格 {price:.2f} < 下限 {self.min_entry_price:.2f}(便宜桶规避)，跳过")
            return None

        # 挂单价必须 < fair_value（否则无 edge）
        if price >= fair_value:
            # 7-7 诊断: 原为 DEBUG(不写盘)致此"无edge静默跳过"隐形, 无法定位量崩根因。
            # 提级 INFO 并附 ask/fv/gap, 以量化"下单时刻 ask 顶破 fv"的发生频率与幅度。
            logger.info(
                f"GTC 无edge跳过(≥FV): {signal.direction} price={price:.3f} >= FV={fair_value:.3f} "
                f"ask={ask_price:.3f} gap={price - fair_value:+.3f} 市场={signal.market_id[:20]}"
            )
            return None

        return price

    async def place_gtc_entry(
        self,
        signal: Signal,
        market,
        allowed_size_usdc: float,
        price_override: Optional[float] = None,
    ) -> Optional[GtcOrderState]:
        """以 GTC 限价单入场。不追价，挂单等成交。
        price_override: 若指定，直接使用此价格（FAK 降级场景用 fv-buffer 替代 ask+1tick）。
        """
        market_id = signal.market_id

        if self.pos_mgr.is_settled(market_id):
            return None
        if signal.direction == "NONE":
            return None

        # 方向翻转保护
        existing_pos = self.pos_mgr.get_position(market_id)
        if existing_pos and existing_pos.direction != signal.direction:
            logger.info(f"GTC 方向翻转保护: {market_id[:20]}")
            return None

        # 已有 GTC 挂单 → 由 manage_gtc_lifecycle 处理
        if market_id in self._gtc_orders:
            return self._gtc_orders[market_id]

        # 已有持仓 → 不重复入场
        if existing_pos:
            return None

        # 确定 token
        token_id = market.token_id_up if signal.direction == "UP" else market.token_id_down

        # 计算挂单价（price_override 优先，用于 FAK 降级场景）
        if price_override is not None:
            gtc_price = round(price_override / self.price_tick) * self.price_tick
            gtc_price = max(0.01, min(gtc_price, self.max_entry_price))
            # 6-23 便宜桶规避(override路径同样卡min)
            if self.min_entry_price > 0 and gtc_price < self.min_entry_price:
                gtc_price = None
        else:
            gtc_price = self._calc_gtc_price(signal, token_id)
        if gtc_price is None:
            # SELL UP 备选：DOWN 信号 + DN ask 超过公平价 → 尝试卖 UP token（等价做空）
            if signal.direction == "DOWN" and price_override is None:
                if self.fixed_order_shares > 0 or self.fixed_order_usdc > 0:
                    return None  # 固定sizing实验: 不走SELL UP备选(其sizing=Kelly, 与固定不一致)
                kelly_usdc = getattr(signal, 'kelly_size_usdc', 0.0)
                _size_usdc = min(kelly_usdc if kelly_usdc > 0 else self.order_size_usdc, allowed_size_usdc)
                return await self._try_sell_up_entry(signal, market, _size_usdc)
            return None

        if gtc_price > self.max_entry_price:
            logger.info(f"GTC 价格 {gtc_price:.2f} > 上限 {self.max_entry_price:.2f}，跳过")
            return None

        # Ask 偏离检查：GTC 挂单价被 max_entry_price 压低后，若当前 ask 远高于挂单价，
        # 市场已偏离（价格大幅上涨/下跌超出入场区间），挂单永远不会成交，直接跳过。
        _GTC_ASK_GAP_MAX = 0.10  # ask 超过 gtc_price 超过此值视为无效挂单
        if self.ob_manager:
            _entry_book = self.ob_manager.get_book(token_id)
            if _entry_book and _entry_book.best_ask:
                _ask_gap = _entry_book.best_ask - gtc_price
                if _ask_gap > _GTC_ASK_GAP_MAX:
                    logger.info(
                        f"GTC 跳过: ask={_entry_book.best_ask:.2f} >> gtc={gtc_price:.2f} "
                        f"(偏离{_ask_gap:.2f}>{_GTC_ASK_GAP_MAX:.2f}) 市场={market_id[:20]}"
                    )
                    return None

        # USDC → shares
        _fixed_tgt = self.fixed_order_shares if self.fixed_order_shares > 0 else (max(5, int(self.fixed_order_usdc / gtc_price)) if self.fixed_order_usdc > 0 and gtc_price > 0 else 0)
        if _fixed_tgt > 0:
            # 固定sizing(6-28股数/6-29金额): 绕过Kelly+高价缩仓, 固定股数(仍受风控 allowed_size_usdc 上限)。凯利逻辑保留在else, 两开关都0时恢复。
            shares = min(_fixed_tgt, int(allowed_size_usdc / gtc_price)) if gtc_price > 0 else 0
            size_usdc = shares * gtc_price
            if size_usdc < MIN_ORDER_USDC:
                return None
        else:
            kelly_usdc = getattr(signal, 'kelly_size_usdc', 0.0)
            size_usdc = min(kelly_usdc if kelly_usdc > 0 else self.order_size_usdc, allowed_size_usdc)
            # 高价缩仓：GTC 挂单价 > threshold 时赔率不对称，按乘数缩减仓位
            hp_mult = self._high_price_size_mult(gtc_price)
            if hp_mult < 1.0:
                size_usdc *= hp_mult
                logger.info(
                    f"高价缩仓(GTC): 挂单价{gtc_price:.2f} > {self.high_price_size_threshold:.2f} "
                    f"→ 仓位×{hp_mult:.0%} ({size_usdc:.2f} USDC) 市场={market_id[:20]}"
                )
            if size_usdc < MIN_ORDER_USDC:
                return None
            shares = int(size_usdc / gtc_price)
        if shares < MIN_SHARES:
            return None

        # 下 GTC 单
        result = await self.client.place_limit_order(
            token_id=token_id,
            side="BUY",
            price=gtc_price,
            size=shares,
            order_type=OrderType.GTC,
        )
        if result is None:
            return None

        fv = signal.fair_value_up if signal.direction == "UP" else 1.0 - signal.fair_value_up
        market_slug = getattr(market, 'slug', '') or ''
        state = GtcOrderState(
            order_id=result.order_id,
            market_id=market_id,
            token_id=token_id,
            direction=signal.direction,
            price=gtc_price,
            size_shares=shares,
            size_filled=result.size_matched,
            created_at=_time.time(),
            fair_value_at_create=fv,
            signal_score=signal.combined_score,
            slug=market_slug,
            hold_to_settlement=getattr(signal, "hold_to_settlement", False),
            signal_source=getattr(signal, "signal_source", "microstructure"),
            model_version=getattr(signal, "model_version", ""),
            model_temperature=getattr(signal, "model_temperature", 1.0),
        )

        # GTC 立即全量成交（罕见）
        if result.size_matched >= shares:
            state.status = "FILLED"
            await self._on_gtc_filled(state)
        else:
            state.status = "LIVE"

        self._gtc_orders[market_id] = state
        logger.info(
            f"GTC 挂单: {signal.direction} {shares}份 @{gtc_price:.2f} "
            f"FV={fv:.3f} edge={fv - gtc_price:.3f} "
            f"市场={market_id[:20]} id={result.order_id[:20]}"
        )
        return state

    async def _try_sell_up_entry(
        self,
        signal: Signal,
        market,
        size_usdc: float,
    ) -> Optional[GtcOrderState]:
        """
        DOWN 信号备选入场：卖空 UP token（等价于买 DN token）。
        当 DN token asks 过高（买入价超公平价）时启用。

        原理：SELL UP @bid_up ≡ BUY DN @(1-bid_up)
          - 收到 bid_up USDC/份，锁定 (1-bid_up) USDC/份作抵押
          - DOWN 结算：取回抵押，净利润 = bid_up/份
          - 等价 DN 成本 = 1 - bid_up（用于 P&L 记账）

        触发条件（二选一）：
          ① UP 侧 bid 有深度 → 挂 GTC SELL UP 等待匹配
          ② UP 侧 ask 可接受（ask_up < 1 - fv_dn）→ 直接 FAK SELL UP
        """
        market_id = signal.market_id
        up_token = market.token_id_up

        if not self.ob_manager:
            return None

        up_book = self.ob_manager.get_book(up_token)
        if not up_book or not up_book.bids:
            logger.debug(f"SELL UP 备选：UP bid 为空，跳过 市场={market_id[:20]}")
            return None

        bid_up = up_book.best_bid
        if bid_up is None or bid_up <= 0:
            return None

        # edge 检查：等价 DN 成本 < 公平价
        fv_dn = 1.0 - signal.fair_value_up
        equiv_dn_cost = 1.0 - bid_up
        if equiv_dn_cost >= fv_dn:
            logger.debug(
                f"SELL UP 无 edge: 等价DN成本 {equiv_dn_cost:.2f} >= FV_dn {fv_dn:.2f} "
                f"市场={market_id[:20]}"
            )
            return None

        # UP bid 价不超过入场上限（防止在 UP=0.90 时卖空，胜率已低）
        if bid_up > self.max_entry_price:
            logger.debug(f"SELL UP bid_up {bid_up:.2f} > max_entry {self.max_entry_price:.2f}，跳过")
            return None

        sell_price = round(bid_up / self.price_tick) * self.price_tick
        if size_usdc < MIN_ORDER_USDC:
            return None
        shares = int(size_usdc / equiv_dn_cost)  # 按等价DN成本计算份额
        if shares < MIN_SHARES:
            return None

        # 检查 UP bid 侧深度
        available_bid = sum(lvl.size for lvl in up_book.bids if lvl.price >= sell_price - 0.01)
        if available_bid < MIN_SHARES:
            logger.debug(f"SELL UP bid 深度不足: {available_bid:.1f} 市场={market_id[:20]}")
            return None

        # Inventory 检查：必须持有足够 UP token 份额才能 SELL
        # 否则 Polymarket 返回 400 "balance: 0"。复盘（2026-05-02 06:23）：
        # 系统持仓为空时走 SELL UP 路径，下单被拒，污染日志且错过真实 DOWN 入场机会。
        up_inv = self.client.get_token_balance(up_token)
        if up_inv < 0:
            logger.warning(
                f"SELL UP token 余额查询失败，保守跳过 市场={market_id[:20]}"
            )
            return None
        if int(up_inv) < shares:
            logger.info(
                f"SELL UP 跳过: UP token 持仓不足 {up_inv:.1f} < 需要 {shares} 份 "
                f"市场={market_id[:20]}"
            )
            return None

        result = await self.client.place_limit_order(
            token_id=up_token,
            side="SELL",
            price=sell_price,
            size=shares,
            order_type=OrderType.GTC,
        )
        if result is None:
            return None

        market_slug = getattr(market, 'slug', '') or ''
        state = GtcOrderState(
            order_id=result.order_id,
            market_id=market_id,
            token_id=up_token,
            direction="DOWN",
            price=sell_price,        # 实际 UP 卖出价（_on_gtc_filled 中转换为 1-price 记账）
            entry_side="SELL",
            size_shares=shares,
            size_filled=result.size_matched,
            created_at=_time.time(),
            fair_value_at_create=fv_dn,  # 以 FV_dn 做漂移检测
            signal_score=signal.combined_score,
            slug=market_slug,
        )

        if result.size_matched >= shares:
            state.status = "FILLED"
            await self._on_gtc_filled(state)
        else:
            state.status = "LIVE"

        self._gtc_orders[market_id] = state
        logger.info(
            f"GTC 卖UP入场: DOWN {shares}份 SELL_UP@{sell_price:.2f} "
            f"≡DN成本@{equiv_dn_cost:.2f} FV_dn={fv_dn:.3f} edge={fv_dn - equiv_dn_cost:.3f} "
            f"市场={market_id[:20]} id={result.order_id[:20]}"
        )
        return state

    async def manage_gtc_lifecycle(self, signal: Signal, market) -> Optional[GtcOrderState]:
        """
        管理已挂 GTC 订单的生命周期。每个交易循环调用一次。
        决策：成交检测 → 部分成交 → 信号消失/翻转 → 超时 → 结算临近 → FV 漂移改价。
        """
        market_id = signal.market_id if signal else market.market_id
        state = self._gtc_orders.get(market_id)
        if state is None:
            return None
        if state.status in ("FILLED", "PARTIAL", "CANCELLED"):
            # 已完成的 GTC 从映射中移除，防止每轮重复触发
            self._gtc_orders.pop(market_id, None)
            return state

        # 1. 查询成交状态
        await self._poll_gtc_fill(state)

        if state.size_filled >= state.size_shares:
            state.status = "FILLED"
            await self._on_gtc_filled(state)
            self._gtc_orders.pop(market_id, None)
            logger.info(
                f"GTC 全量成交: {state.direction} {state.size_shares}份 @{state.price:.2f} "
                f"市场={market_id[:20]}"
            )
            return state

        # 2. 部分成交足够多 → 接受
        if state.size_filled > 0 and state.fill_pct >= self.gtc_min_fill_pct:
            await self._cancel_gtc(state, reason="partial_fill_ok")
            state.status = "PARTIAL"
            await self._on_gtc_filled(state)
            logger.info(
                f"GTC 部分成交接受: {state.size_filled:.0f}/{state.size_shares}份 "
                f"({state.fill_pct:.0%}) @{state.price:.2f}"
            )
            return state

        # 3. 信号消失（宽限期内保留挂单，防止短暂数据抖动引发无谓撤单）
        if signal and signal.direction == "NONE":
            # 额外保护：若挂单价仍接近当前 ask（≤3c 差距），说明市场尚未完全离开，
            # 有可能被成交，延长宽限至 gtc_max_age_s（超时由步骤5处理）
            if self.ob_manager:
                _book = self.ob_manager.get_book(state.token_id)
                _cur_ask = _book.best_ask if (_book and _book.best_ask) else None
                if _cur_ask is not None and state.price >= _cur_ask - 0.03:
                    logger.debug(
                        f"GTC 信号消失但价格仍具竞争力 "
                        f"(price={state.price:.2f} ask={_cur_ask:.2f} diff={_cur_ask-state.price:.2f}c)，保留"
                    )
                    return state  # 价格竞争力强，跳过 signal_none 撤单，交给超时兜底
            if state.age_s >= self.gtc_cancel_grace_s:
                await self._cancel_gtc(state, reason="signal_none")
                return state
            # 宽限期内：暂不撤单，下轮继续观察
            logger.debug(f"GTC 信号消失但在宽限期内 ({state.age_s:.0f}s < {self.gtc_cancel_grace_s}s)，保留挂单")

        # 4. 方向翻转
        if signal and signal.direction != state.direction:
            await self._cancel_gtc(state, reason="direction_flip")
            return state

        # 5. 超时
        if state.age_s > self.gtc_max_age_s:
            if state.size_filled > 0:
                state.status = "PARTIAL"
                await self._cancel_gtc(state, reason="timeout_partial")
                await self._on_gtc_filled(state)
            else:
                await self._cancel_gtc(state, reason="timeout")
            return state

        # 6. 市场即将结算
        remaining = getattr(market, 'seconds_remaining', 999)
        if remaining < 30:
            if state.size_filled > 0:
                state.status = "PARTIAL"
                await self._on_gtc_filled(state)
            await self._cancel_gtc(state, reason="near_settlement")
            return state

        # 6.5. ★ mid_drift 硬撤单（May06 #2161394 教训）
        # GTC 挂单期 mid 远离挂单价 → 市场已远走 → 再被成交 = 接 informed flow 抛盘
        # 单 3 实战：GTC @0.40 挂 3min，mid 飙到 0.73 后跌回 0.40 时被吃 → 立刻 SL -$0.90
        # 修复：mid 偏离挂单价 > 15c 立即撤单（不重挂，因为信号已陈旧）
        if self.ob_manager:
            _book_mid = self.ob_manager.get_book(state.token_id)
            if _book_mid and _book_mid.best_bid and _book_mid.best_ask:
                _mid_now = (_book_mid.best_bid + _book_mid.best_ask) / 2.0
                _mid_drift_abs = abs(_mid_now - state.price)
                if _mid_drift_abs > self.gtc_mid_drift_max:
                    logger.warning(
                        f"GTC mid_drift 撤单: 挂单@{state.price:.3f} mid_now={_mid_now:.3f} "
                        f"drift={_mid_drift_abs:.3f} > {self.gtc_mid_drift_max} "
                        f"({state.direction}) 市场={market_id[:20]} → 防接 informed flow 抛盘"
                    )
                    if state.size_filled > 0:
                        state.status = "PARTIAL"
                        await self._on_gtc_filled(state)
                    await self._cancel_gtc(state, reason="mid_drift_far")
                    return state

        # 7. FV 漂移 → 改价（撤旧，下轮自动挂新）
        # T<90s 时跳过改价：晚窗口 GTC 要么成交要么到期，逐秒改价只会触发反复撤挂循环
        # 根因：ChainlinkModel 每 3s 更新 fv，drift≥3c 即触发，导致同市场 4 连发入场
        if signal and remaining >= 90:
            current_fv = signal.fair_value_up if state.direction == "UP" else 1.0 - signal.fair_value_up
            fv_drift = abs(current_fv - state.fair_value_at_create)
            if fv_drift >= self.gtc_reprice_threshold:
                logger.info(
                    f"GTC 改价: FV漂移 {fv_drift:.3f} >= {self.gtc_reprice_threshold} "
                    f"市场={market_id[:20]}"
                )
                await self._cancel_gtc(state, reason="reprice")
                # ★ 撤单后等 1.5s 再重挂：CLOB 需要时间释放已冻结担保金
                # 不等待会导致新单立即报 "balance: 0"（担保仍计入旧订单）
                import asyncio as _asyncio_gtc
                await _asyncio_gtc.sleep(1.5)
                return None  # 下轮 place_gtc_entry 会重新挂

        return state

    async def _poll_gtc_fill(self, state: GtcOrderState) -> float:
        """查询 GTC 成交量。Dry-run 基于订单簿模拟，实盘查 API。"""
        if self.client.dry_run:
            return self._simulate_gtc_fill(state)

        order_data = await self.client.get_order_status(state.order_id)
        if order_data is None:
            return 0.0

        new_filled = float(order_data.get("size_matched") or order_data.get("sizeMatched", 0))
        delta = new_filled - state.size_filled
        if delta > 0:
            state.size_filled = new_filled
            logger.info(
                f"GTC 成交更新: +{delta:.0f}份 (总{new_filled:.0f}/{state.size_shares}) "
                f"limit={state.price:.3f}"
            )
        return delta

    def _simulate_gtc_fill(self, state: GtcOrderState) -> float:
        """
        Dry-run GTC 成交模拟。
        BUY DN: best_ask <= 挂单价 → 有人以更低价卖 → 成交
        SELL UP: best_bid >= 卖出价 → 有人以更高价买UP → 成交

        6-21 (B): 加持续性+延迟。有利盘口须连续保持 >= dry_run_fill_persist_s 秒才成交,
        模拟实盘撮合耗时——瞬时闪现的 bid/ask(实盘挂单成交前就消失/被informed flow撤走)
        不予成交。修正 dry-run 止盈乐观(原逻辑任一tick盘口有利即瞬时全量落袋, 实盘抓不住)。
        """
        if self.ob_manager is None:
            return 0.0
        book = self.ob_manager.get_book(state.token_id)
        if book is None:
            return 0.0

        # 判定当前盘口是否有利
        if state.entry_side == "SELL":
            favorable = bool(book.bids) and book.best_bid is not None and book.best_bid >= state.price
        else:
            favorable = bool(book.asks) and book.best_ask is not None and book.best_ask <= state.price

        now = _time.time()
        if not favorable:
            state.fill_favorable_since = 0.0   # 有利条件消失 → 重置(瞬时闪现不成交)
            return 0.0

        # 有利:要求持续 >= persist_s 秒才成交(持续性 + 延迟)
        if state.fill_favorable_since == 0.0:
            state.fill_favorable_since = now   # 刚出现, 起算, 本 tick 不成交(延迟)
            return 0.0
        held = now - state.fill_favorable_since
        if held < self.dry_run_fill_persist_s:
            return 0.0                          # 持续不足, 继续等

        # 持续达标 → 成交
        if state.entry_side == "SELL":
            available = sum(lvl.size for lvl in book.bids if lvl.price >= state.price)
            can_fill = min(available, state.size_shares - state.size_filled)
            if can_fill > 0:
                state.size_filled += can_fill
                logger.info(
                    f"[DRY] GTC 卖UP模拟成交: {can_fill:.0f}份 @{state.price:.2f} "
                    f"(bid={book.best_bid:.2f}>=卖出价, 持续{held:.1f}s)"
                )
                return can_fill
        else:
            available = sum(lvl.size for lvl in book.asks if lvl.price <= state.price)
            can_fill = min(available, state.size_shares - state.size_filled)
            if can_fill > 0:
                state.size_filled += can_fill
                logger.info(
                    f"[DRY] GTC 模拟成交: {can_fill:.0f}份 @{state.price:.2f} "
                    f"(ask={book.best_ask:.2f}<=挂单价, 持续{held:.1f}s)"
                )
                return can_fill
        return 0.0

    async def _cancel_gtc(self, state: GtcOrderState, reason: str) -> None:
        """撤销 GTC 挂单。撤单前后各查一次成交，防止竞争条件下成交被丢失。"""
        if state.status == "LIVE":
            if state.order_id and not state.order_id.startswith("dry"):
                await self._poll_gtc_fill(state)  # 撤单前：更新 size_filled
                await self.client.cancel_order(state.order_id)
                await self._poll_gtc_fill(state)  # 撤单后：捕获竞争条件下的成交
            state.status = "CANCELLED"

        # 如果撤单时已有部分成交，必须记录到持仓（否则成为幽灵持仓）
        # 注意：若持仓已被 record_sell 删除（在 sell_cooldown 中），不再重复补录
        if state.size_filled > 0:
            existing_pos = self.pos_mgr.get_position(state.market_id)
            recently_exited = state.market_id in self.pos_mgr._sell_cooldown
            if not existing_pos and not recently_exited:
                logger.warning(
                    f"GTC 撤单前有成交未记录: {state.size_filled:.0f}份 @{state.price:.2f} "
                    f"→ 补录持仓"
                )
                await self._on_gtc_filled(state)

        self._gtc_orders.pop(state.market_id, None)
        logger.info(
            f"GTC 撤单: 原因={reason} 市场={state.market_id[:20]} "
            f"已成交={state.size_filled:.0f}份"
        )

    async def _on_gtc_filled(self, state: GtcOrderState) -> None:
        """GTC 成交后记录持仓。防止重复调用导致份额翻倍。"""
        filled = state.size_filled
        if filled <= 0:
            return
        existing = self.pos_mgr.get_position(state.market_id)
        if existing and existing.shares >= filled * 0.99:
            logger.info(
                f"GTC 成交已记录（{existing.shares:.2f}份），跳过重复 "
                f"市场={state.market_id[:20]}"
            )
            return

        # SELL UP 入场：用 1-price 作为等价DN成本记账；BUY DN 正常记账
        actual_price = state.avg_fill_price if state.avg_fill_price > 0 else state.price
        if state.entry_side == "SELL":
            record_price = 1.0 - actual_price  # 等价 DN 成本 = 1 - UP卖出价
        else:
            record_price = actual_price
        self.pos_mgr.record_fill(
            market_id=state.market_id,
            token_id=state.token_id,
            direction=state.direction,
            shares=filled,
            fill_price=record_price,
            slug=state.slug,
            entry_side=state.entry_side,
            hold_to_settlement=state.hold_to_settlement,
            signal_source=state.signal_source,
            model_version=state.model_version,
            model_temperature=state.model_temperature,
        )
        self._active_orders[state.market_id] = ActiveOrder(
            order_id=state.order_id,
            market_id=state.market_id,
            token_id=state.token_id,
            side=state.entry_side,
            price=state.price,
            size=filled,
            direction=state.direction,
            signal_score=state.signal_score,
            slug=state.slug,
        )
        entry_label = f"SELL_UP@{state.price:.3f}≡DN@{record_price:.3f}" if state.entry_side == "SELL" else f"BUY@{record_price:.3f}"
        logger.info(
            f"GTC 入场记录: {state.direction} {filled:.0f}份 "
            f"{entry_label} 成本=${filled * record_price:.2f}（VWAP 补录中）"
        )

        # 异步获取 VWAP，完成后更新持仓均价
        if not self.client.dry_run and state.order_id and not state.order_id.startswith("dry"):
            order_id = state.order_id
            market_id = state.market_id
            pos_mgr = self.pos_mgr
            client = self.client

            async def _update_vwap():
                vwap = await client.get_trades_vwap(order_id)
                if vwap > 0:
                    pos = pos_mgr.get_position(market_id)
                    if pos is not None and pos.shares > 0:
                        pos.avg_price = vwap
                        logger.info(
                            f"GTC VWAP 更新: 市场={market_id[:20]} "
                            f"limit={record_price:.3f} → VWAP={vwap:.3f}"
                        )
                        # 同步回写 CSV，使记录与 Polymarket 网页一致
                        pos_mgr.update_buy_price(market_id, vwap)

            import asyncio as _asyncio
            try:
                loop = _asyncio.get_running_loop()
                loop.create_task(_update_vwap())
            except RuntimeError:
                pass

    def get_gtc_order(self, market_id: str) -> Optional[GtcOrderState]:
        return self._gtc_orders.get(market_id)
