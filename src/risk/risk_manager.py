"""
风控管理器：
  - 预交易检查（仓位上限、总敞口上限、市场数量上限）
  - Kelly 公式仓位计算
  - 止损检查
  - S8: VPIN 杀生开关（Roan 对冲基金架构 — VPIN > 0.6 暂停做市）
  - S11: 日内最大亏损次数限制（Kropanchik 交易纪律）
  - Layer 2: 活跃挂单已承诺资金计入敞口
  - Layer 3: USDC 余额硬限制（最后防线）
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Optional

from src.data.orderbook import OrderbookManager
from src.execution.position_manager import PositionManager

if TYPE_CHECKING:
    from src.execution.order_manager import OrderManager

logger = logging.getLogger(__name__)


class RiskManager:
    """
    风控规则：
    1. 单市场最大持仓（USDC）
    2. 跨市场总敞口上限
    3. 同时参与市场数量上限
    4. 止损：若持仓亏损超过阈值，返回平仓信号
    5. Kelly 公式计算最优仓位大小
    6. VPIN 杀生开关：知情交易者活跃时暂停下单
    7. 日内连续亏损限制
    """

    def __init__(
        self,
        config: dict,
        position_manager: PositionManager,
        order_manager: Optional[OrderManager] = None,
        balance_func: Optional[Callable[[], float]] = None,
    ):
        risk_cfg = config["risk"]
        # May26 LFE 实验: dry_run 模式下 bypass Sharpe pause (避免 -EV 历史拦截 SHADOW 数据收集)
        # dry_run 位于 execution 块下, 不是 root level
        self._dry_run: bool = bool(config.get("execution", {}).get("dry_run", False))
        self.max_position_usdc = risk_cfg["max_position_usdc"]
        self.max_total_usdc = risk_cfg["max_total_usdc"]
        self.kelly_fraction = risk_cfg["kelly_fraction"]
        self.stop_loss_pct = risk_cfg["stop_loss_pct"]
        self.max_markets = risk_cfg["max_markets"]
        self.pos_mgr = position_manager

        # Layer 2: 活跃挂单敞口追踪
        self.order_mgr = order_manager

        # Layer 3: 余额硬限制
        self._get_balance = balance_func
        self.min_balance_usdc = risk_cfg.get("min_balance_usdc", 10.0)

        # S8: VPIN 杀生开关
        self.vpin_kill_threshold = risk_cfg.get("vpin_kill_threshold", 0.60)
        self._vpin_killed = False  # 当前是否被 VPIN 杀生

        # S11: 日内亏损计数
        self.max_daily_losses = risk_cfg.get("max_daily_losses", 4)
        self._daily_loss_count = 0
        self._daily_loss_date: Optional[str] = None  # "YYYY-MM-DD"
        self._daily_killed = False

        # P1: 连续亏损缩量 — 连续亏损时按指数衰减 kelly
        # streak=2 → ×0.5；streak=3 → ×0.25（通常 < $5 min，实际跳过入场）
        self._consecutive_loss_count = 0

        # DrawdownController: 全局最大回撤熔断（可通过 drawdown_controller_enabled 开关）
        self.drawdown_enabled = risk_cfg.get("drawdown_controller_enabled", False)
        self.max_drawdown_pct = risk_cfg.get("max_drawdown_pct", 0.20)
        self._peak_balance: Optional[float] = None
        self._drawdown_killed = False

        # P1.2 Sharpe Ratio Pause（May08 — Dipper_pol Information Theory）
        sr_cfg = risk_cfg.get("sharpe_pause", {})
        self.sr_pause_enabled = bool(sr_cfg.get("enabled", False))
        self.sr_recent_hours = float(sr_cfg.get("recent_hours", 24.0))
        self.sr_pause_threshold = float(sr_cfg.get("pause_threshold", 0.5))
        self.sr_min_trades = int(sr_cfg.get("min_trades", 10))
        self.sr_cache_ttl_s = float(sr_cfg.get("cache_ttl_s", 30.0))
        self._sr_cache: tuple = (0.0, None)  # (cached_at, stats_dict)

        # 6-25 时段闸门: 16-20h UTC = -EV死区(dry-run 53% + live 55% 双印证)。
        # 仅实盘跳过新入场护真钱; dry-run 全天跑继续 OOS 验证时段模式。
        tod_cfg = risk_cfg.get("time_of_day_gate", {})
        self.tod_gate_enabled = bool(tod_cfg.get("enabled", False))
        self.tod_skip_hours: set = set()
        for _h in tod_cfg.get("skip_hours_utc", []):
            try:
                self.tod_skip_hours.add(int(_h))
            except (ValueError, TypeError):
                logger.warning(f"time_of_day_gate.skip_hours_utc 含非法值 {_h!r}, 已忽略")
        if self.tod_gate_enabled and not self.tod_skip_hours:
            logger.warning("time_of_day_gate.enabled=true 但 skip_hours_utc 为空, 闸门不生效")

        # Hold-to-Settle 实验计数器（May16 方案 A）
        import os as _os
        import json as _json
        hts_cfg = config.get("hold_to_settlement_experiment", {})
        self.hts_enabled: bool = bool(hts_cfg.get("enabled", False))
        self.hts_per_trade_usdc: float = float(hts_cfg.get("per_trade_usdc", 2.0))
        self.hts_max_trades: int = int(hts_cfg.get("max_trades", 20))
        self.hts_counter_path: str = hts_cfg.get("counter_file", "data/hold_experiment_counter.json")
        self._hts_counter: int = 0
        try:
            if _os.path.exists(self.hts_counter_path):
                with open(self.hts_counter_path, "r") as _f:
                    self._hts_counter = int(_json.load(_f).get("count", 0))
        except Exception as _e:
            logger.warning(f"[HTS] 计数器读取失败 from={self.hts_counter_path}: {_e}")
        if self.hts_enabled:
            logger.warning(
                f"[HTS] Hold-to-Settle 实验启用: 进度 {self._hts_counter}/{self.hts_max_trades} "
                f"per_trade=${self.hts_per_trade_usdc}"
            )

    # ------------------------------------------------------------------
    # S8: VPIN 计算与杀生开关
    # ------------------------------------------------------------------
    def compute_vpin(self, ob_manager: OrderbookManager, token_ids: list[str]) -> float:
        """
        简化版 VPIN：基于当前订单簿快照的买卖量失衡。
        VPIN = |V_buy - V_sell| / (V_buy + V_sell)
        ∈ [0, 1]，高值表示知情交易者活跃。

        完整 VPIN 需要滚动交易数据，此处用订单簿深度近似。
        """
        total_bid = 0.0
        total_ask = 0.0
        for tid in token_ids:
            book = ob_manager.get_book(tid)
            if book is None:
                continue
            total_bid += sum(level.size for level in book.bids[:10])
            total_ask += sum(level.size for level in book.asks[:10])
        total = total_bid + total_ask
        if total == 0:
            return 0.0
        return abs(total_bid - total_ask) / total

    def check_vpin(self, ob_manager: OrderbookManager, token_ids: list[str]) -> bool:
        """
        检查 VPIN 是否触发杀生开关。
        返回 True = 允许交易，False = 暂停交易。
        """
        vpin = self.compute_vpin(ob_manager, token_ids)
        if vpin >= self.vpin_kill_threshold:
            if not self._vpin_killed:
                logger.warning(
                    f"VPIN 杀生开关触发! VPIN={vpin:.3f} >= {self.vpin_kill_threshold} — 暂停下单"
                )
                self._vpin_killed = True
            return False
        if self._vpin_killed:
            logger.info(f"VPIN 恢复正常: {vpin:.3f} < {self.vpin_kill_threshold} — 恢复交易")
            self._vpin_killed = False
        return True

    @property
    def is_vpin_killed(self) -> bool:
        return self._vpin_killed

    # ------------------------------------------------------------------
    # S11: 日内亏损计数
    # ------------------------------------------------------------------
    def record_loss(self) -> None:
        """记录一笔亏损交易。当日亏损达上限时触发停机。"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._daily_loss_date != today:
            self._daily_loss_date = today
            self._daily_loss_count = 0
            self._daily_killed = False

        self._daily_loss_count += 1
        self._consecutive_loss_count += 1
        if self._daily_loss_count >= self.max_daily_losses:
            if not self._daily_killed:
                logger.warning(
                    f"日内亏损限制触发! 已亏损 {self._daily_loss_count} 笔 >= {self.max_daily_losses} — 今日停机"
                )
                self._daily_killed = True
        if self._consecutive_loss_count >= 5:
            logger.warning(
                f"连续亏损 {self._consecutive_loss_count} 笔 — "
                f"下单缩量×{'0.5' if self._consecutive_loss_count >= 8 else '0.7'}"
            )

    def record_win(self) -> None:
        """记录一笔盈利交易，重置连续亏损计数。"""
        self._consecutive_loss_count = 0

    @property
    def is_daily_killed(self) -> bool:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._daily_loss_date != today:
            return False
        return self._daily_killed

    # ------------------------------------------------------------------
    # DrawdownController: 全局最大回撤熔断
    # ------------------------------------------------------------------
    def update_balance(self, current_balance: float) -> None:
        """
        更新当前余额并检查最大回撤熔断。
        每次余额刷新时由主循环调用。
        """
        if not self.drawdown_enabled or current_balance <= 0:
            return
        if self._peak_balance is None or current_balance > self._peak_balance:
            self._peak_balance = current_balance
        drawdown = (self._peak_balance - current_balance) / self._peak_balance
        if drawdown >= self.max_drawdown_pct:
            if not self._drawdown_killed:
                logger.warning(
                    f"最大回撤熔断! 回撤={drawdown:.1%} >= {self.max_drawdown_pct:.1%} "
                    f"(峰值=${self._peak_balance:.2f} 当前=${current_balance:.2f}) — 暂停所有交易"
                )
                self._drawdown_killed = True
        elif self._drawdown_killed and drawdown < self.max_drawdown_pct * 0.7:
            # 回升到熔断线70%以下才解除，避免在阈值附近反复触发
            logger.info(
                f"最大回撤恢复: 回撤={drawdown:.1%} < {self.max_drawdown_pct * 0.7:.1%} — 恢复交易"
            )
            self._drawdown_killed = False

    @property
    def is_drawdown_killed(self) -> bool:
        return self._drawdown_killed

    def _cached_sharpe_stats(self) -> Optional[dict]:
        """缓存 sharpe_stats 调用（cache_ttl_s 内复用）— 防 100Hz 调用过载。"""
        import time as _t
        now = _t.time()
        cached_at, cached = self._sr_cache
        if cached is not None and (now - cached_at) < self.sr_cache_ttl_s:
            return cached
        try:
            stats = self.pos_mgr.sharpe_stats(recent_hours=self.sr_recent_hours)
            self._sr_cache = (now, stats)
            return stats
        except Exception as _e:
            logger.debug(f"sharpe_stats 计算失败: {_e}")
            return None

    # ------------------------------------------------------------------
    # 原有风控
    # ------------------------------------------------------------------
    def _count_active_markets(self) -> int:
        """
        实时计算当前活跃市场数 = 有持仓的市场 + 有挂单但无持仓的市场。
        每次调用都重新计算，避免循环内使用过期计数。
        """
        # 有持仓的市场
        pos_ids = {p.market_id for p in self.pos_mgr.all_positions()}
        market_ids = set(pos_ids)
        # 有活跃挂单但无持仓的市场（FAK 挂单 + GTC 待成交挂单）
        order_ids = set()
        if self.order_mgr:
            for o in self.order_mgr.all_active_orders():
                order_ids.add(o.market_id)
                market_ids.add(o.market_id)
            # GTC 挂单尚未成交时也占用市场槽位，必须计入
            for mid in self.order_mgr.all_gtc_order_market_ids():
                order_ids.add(mid)
                market_ids.add(mid)
        count = len(market_ids)
        # [DIAG] 临时诊断
        if count > 0 and not pos_ids:
            import time as _t
            _now = int(_t.time())
            if not hasattr(self, '_last_rc_diag') or _now - self._last_rc_diag >= 30:
                self._last_rc_diag = _now
                order_keys = list(self.order_mgr._active_orders.keys()) if self.order_mgr else []
                logger.info(
                    f"[RC-DIAG] count={count} pos={pos_ids} "
                    f"order_market_ids={order_ids} order_keys={order_keys}"
                )
        return count

    def check_order(
        self,
        market_id: str,
        requested_size: float,
    ) -> tuple[bool, float, str]:
        """
        预交易检查（三层防御）。
        返回 (allowed: bool, allowed_size: float, reason: str)

        注意: 市场计数在内部实时计算，不再依赖外部传入（防止循环内过期）。
        """
        # 0. VPIN / 日内亏损 / 最大回撤 杀生检查
        if self._vpin_killed:
            return False, 0.0, "VPIN 杀生开关已触发，暂停交易"
        if self.is_daily_killed:
            return False, 0.0, f"日内亏损已达 {self._daily_loss_count} 笔，今日停机"
        if self.drawdown_enabled and self._drawdown_killed:
            dd = (self._peak_balance - self._get_balance()) / self._peak_balance if self._peak_balance and self._get_balance else 0
            return False, 0.0, f"最大回撤熔断: 回撤={dd:.1%} >= {self.max_drawdown_pct:.1%}，暂停交易"

        # P1.2 Sharpe Ratio Pause: 信息论指标低于阈值时暂停新入场
        # May26: dry_run 模式下 bypass (LFE 实验需要收 SHADOW 数据, 不能被历史 -EV 卡死)
        if self.sr_pause_enabled and not self._dry_run:
            sr_stats = self._cached_sharpe_stats()
            if sr_stats and sr_stats["n_recent"] >= self.sr_min_trades:
                if sr_stats["recent_sr"] < self.sr_pause_threshold:
                    return False, 0.0, (
                        f"Sharpe 暂停: SR{self.sr_recent_hours:.0f}h="
                        f"{sr_stats['recent_sr']:.2f} < {self.sr_pause_threshold:.2f} "
                        f"(n={sr_stats['n_recent']}, μ={sr_stats['mean_r_recent']:.4f}, "
                        f"σ={sr_stats['std_r_recent']:.4f})"
                    )

        # 6-25 时段闸门: 16-20h UTC -EV死区, 仅实盘跳过新入场(dry-run 全天跑收数据)。
        # 只拦新入场, 不影响 check_stop_loss/结算。
        if self.tod_gate_enabled and not self._dry_run and self.tod_skip_hours:
            cur_hour = datetime.now(timezone.utc).hour
            if cur_hour in self.tod_skip_hours:
                return False, 0.0, (
                    f"时段闸门: {cur_hour:02d}h UTC 属-EV死区 {sorted(self.tod_skip_hours)} "
                    f"(仅实盘跳过新入场, dry-run全天)"
                )

        # Layer 3: USDC 余额硬限制 — 最后防线
        if self._get_balance is not None:
            balance = self._get_balance()
            # balance < 0 表示查询失败（RPC + CLOB 均不可达），放行不做硬拦截
            # 避免 RPC 瞬断导致所有交易被误拦截
            if balance < 0:
                pass  # 查询失败，跳过此层检查
            elif balance < self.min_balance_usdc:
                return False, 0.0, f"USDC 余额不足: ${balance:.2f} < ${self.min_balance_usdc:.2f}"

        # 1. 市场数量限制（实时计算，新市场才检查）
        existing_pos = self.pos_mgr.get_position(market_id)
        has_active_order = self.order_mgr and self.order_mgr.get_active_order(market_id) is not None
        if existing_pos is None and not has_active_order:
            current_market_count = self._count_active_markets()
            if current_market_count >= self.max_markets:
                return False, 0.0, f"已达市场数量上限 ({current_market_count}/{self.max_markets})"

        # 2. 单市场持仓上限（持仓 + 活跃挂单）
        current_exposure = self.pos_mgr.market_exposure(market_id) + self._committed_market_exposure(market_id)
        remaining_market = self.max_position_usdc - current_exposure
        if remaining_market <= 0:
            return False, 0.0, f"市场 {market_id[:16]} 已达仓位上限 (敞口=${current_exposure:.2f})"

        # 3. 总敞口上限（持仓 + 活跃挂单）
        total_exposure = self.pos_mgr.total_exposure() + self._committed_total_exposure()
        remaining_total = self.max_total_usdc - total_exposure
        if remaining_total <= 0:
            return False, 0.0, f"总敞口已达上限 (${total_exposure:.2f}/${self.max_total_usdc:.2f})"

        # 4. 计算实际允许金额（USDC）
        allowed = min(requested_size, remaining_market, remaining_total)
        if allowed < 2.5:
            return False, 0.0, "允许金额不足 2.5 USDC（Polymarket 最小下单量）"

        # P1: 连续亏损缩量（7-07 阈值 2/3→5/8: 连亏<5 保持满仓, 减少过早缩仓/清洁EV采样）
        #     streak≥5 → ×0.7；streak≥8 → ×0.5
        # 缩量后的最低限额用 2.5 USDC，配合 MIN_ORDER_USDC=2.5 确保订单能过最小额检查
        # 实际行为：连亏5笔 → $5×0.7=$3.50（继续交易，七成仓）
        #           连亏8笔 → $5×0.5=$2.50（继续交易，半仓）
        if self._consecutive_loss_count >= 5:
            streak_mult = 0.5 if self._consecutive_loss_count >= 8 else 0.7
            scaled = allowed * streak_mult
            streak_min = 2.5  # 缩量时允许低至 $2.5（配合 MIN_ORDER_USDC=2.5）
            if scaled < streak_min:
                return False, 0.0, (
                    f"连续亏损{self._consecutive_loss_count}笔缩量×{streak_mult}: "
                    f"有效额度${scaled:.1f} < ${streak_min:.1f}，跳过入场"
                )
            allowed = scaled

        return True, allowed, "OK"

    # ------------------------------------------------------------------
    # Layer 2: 活跃挂单已承诺资金
    # ------------------------------------------------------------------
    def _committed_market_exposure(self, market_id: str) -> float:
        """活跃挂单中该市场的已承诺资金（尚未成交但已占用额度）。"""
        if self.order_mgr is None:
            return 0.0
        # 如果 pos_mgr 已有该市场持仓（已通过 record_fill 记录），不重复计算
        if self.pos_mgr.get_position(market_id) is not None:
            return 0.0
        order = self.order_mgr.get_active_order(market_id)
        if order is None:
            return 0.0
        return order.cost_usdc  # price * shares = USDC

    def _committed_total_exposure(self) -> float:
        """所有活跃挂单的已承诺资金总和（排除已有持仓的市场避免重复计算）。"""
        if self.order_mgr is None:
            return 0.0
        total = 0.0
        for o in self.order_mgr.all_active_orders():
            if self.pos_mgr.get_position(o.market_id) is not None:
                continue  # 已在 pos_mgr 中计算
            total += o.cost_usdc  # price * shares = USDC
        return total

    def kelly_size(
        self,
        edge: float,
        win_prob: float,
        bankroll: float,
        odds: float = 1.0,
    ) -> float:
        """
        Kelly 公式：f* = (b*p - q) / b
          b = odds（净赔率，二元市场约为 1/price - 1）
          p = 胜率（win_prob）
          q = 1 - p

        返回建议仓位（USDC），已乘以 kelly_fraction 保守系数。
        """
        if edge <= 0 or win_prob <= 0 or win_prob >= 1:
            return 0.0
        q = 1.0 - win_prob
        b = odds if odds > 0 else 1.0
        kelly_pct = (b * win_prob - q) / b
        kelly_pct = max(0.0, kelly_pct)
        size = bankroll * kelly_pct * self.kelly_fraction
        return min(size, self.max_position_usdc)

    # ------------------------------------------------------------------
    # Hold-to-Settle 实验计数器（May16 方案 A）
    # ------------------------------------------------------------------
    def hts_quota_remaining(self) -> int:
        """剩余实验额度。0 表示已用完。"""
        if not self.hts_enabled:
            return 0
        return max(0, self.hts_max_trades - self._hts_counter)

    def hts_increment(self) -> None:
        """HTS 仓位真实创建后调用。持久化到磁盘以防重启丢失计数。"""
        import os as _os
        import json as _json
        self._hts_counter += 1
        logger.warning(
            f"[HTS] 计数器 +1 → {self._hts_counter}/{self.hts_max_trades} "
            f"({self.hts_max_trades - self._hts_counter} 笔剩余)"
        )
        try:
            _os.makedirs(_os.path.dirname(self.hts_counter_path) or ".", exist_ok=True)
            with open(self.hts_counter_path, "w") as _f:
                _json.dump({"count": self._hts_counter,
                            "max_trades": self.hts_max_trades}, _f)
        except Exception as _e:
            logger.warning(f"[HTS] 计数器写入失败: {_e}")

    def check_stop_loss(self, market_id: str) -> bool:
        """
        检查指定市场是否触发止损。
        返回 True 表示应当平仓（Stop Loss）。

        注意: 仅在 current_price > 0 时检查（价格未更新时跳过，避免 -100% 误触发）。
        """
        pos = self.pos_mgr.get_position(market_id)
        if pos is None:
            return False
        # Hold-to-Settle 实验仓位 → 绝不止损
        if getattr(pos, 'hold_to_settlement', False):
            return False
        # current_price 默认为 0，未更新前不触发止损
        if pos.current_price <= 0:
            return False
        if pos.unrealized_pnl_pct <= -self.stop_loss_pct:
            logger.warning(
                f"止损触发! 市场={market_id[:20]} "
                f"未实现亏损={pos.unrealized_pnl_pct:.1%}"
            )
            return True
        return False

    def should_close_near_resolution(self, market, position) -> bool:
        """
        若市场临近结算且持仓亏损，提前平仓锁定损失。
        （二元市场到期变为 0 或 1，临近时市场价即公允价）
        """
        if not market.is_near_resolution:
            return False
        if position.unrealized_pnl < 0 and position.current_price < position.avg_price * 0.5:
            return True
        return False

    def get_risk_summary(self) -> dict:
        pos_exp = self.pos_mgr.total_exposure()
        committed = self._committed_total_exposure()
        total_exp = pos_exp + committed
        return {
            "total_exposure": total_exp,
            "position_exposure": pos_exp,
            "committed_capital": committed,
            "max_total_usdc": self.max_total_usdc,
            "exposure_utilization": total_exp / self.max_total_usdc if self.max_total_usdc > 0 else 0,
            "active_markets": len(self.pos_mgr.all_positions()),
            "total_pnl": self.pos_mgr.total_pnl,
            "win_rate": self.pos_mgr.win_rate,
            "vpin_killed": self._vpin_killed,
            "daily_losses": self._daily_loss_count,
            "daily_killed": self.is_daily_killed,
            "drawdown_killed": self._drawdown_killed,
            "peak_balance": self._peak_balance,
        }
