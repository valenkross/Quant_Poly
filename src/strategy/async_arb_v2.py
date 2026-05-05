"""
Async ARB v2 检测器（May05）— 替代旧双 maker GTC ARB 的"异步对冲"策略。

策略哲学（与旧 ARB 区别）：
  旧 ARB（已停用，arbitrage.enabled=false）：双腿同时挂 GTC maker，等价格回归。
    缺陷：5min 时窗短，单腿 GTC 等不到成交，导致裸位频繁。
  新 ARB v2：先用 IOC 吃下"贵的腿"（expensive leg）锁仓，再监控"便宜的腿"
    （cheap leg）ask 回落到 target_max_cost - expensive_cost 时补腿，构成对冲。
    若 T-150s 截止仍未补腿，FAK SELL expensive 强退。

回测验证（100 样本，5min 高 vol 市场）：
  - exp_cost ∈ [0.45, 0.55]
  - target_max_cost = 0.90
  - deadline = T-150s
  - share_per_trade = 5
  ⇒ EV +$0.131/笔（保守 +$0.10 含滑点）

数据驱动决策：
  - 不加动态价格止损（回测证明动态止损 EV 反而下降）
  - 仅 5min 市场（15min 回测 EV 较低）
  - vol_min 过滤横盘市场（趋势型市场更易补腿）

参考：CLAUDE.md/Polymarket bot 调研，6 轮回测决策。
"""

import logging
import math
import statistics
import time as _t
from collections import deque
from typing import Optional

logger = logging.getLogger(__name__)


class AsyncArbDetector:
    """异步 ARB v2 检测器（决策层）。

    职责：
      - 维护每个市场的 mid 历史（vol 计算用）
      - 在合适的时间窗口内（T+30s ±5s）检查 expensive leg 入场条件
      - 返回入场机会 dict 或 None

    不负责：
      - 执行下单（交给 AsyncArbExecutor）
      - 状态持久化（detector 是无状态的，重启时序列丢失但不影响安全性）
    """

    # 每个市场的 mid 历史窗口（用于 vol 计算）
    _MID_HISTORY_MAXLEN = 60  # ~30s 数据（按每秒采一次）

    def __init__(self, config: dict):
        cfg = config.get("async_arb_v2", {})
        self.enabled: bool = bool(cfg.get("enabled", False))
        self.dry_run: bool = bool(cfg.get("dry_run", True))
        self.market_intervals: list[int] = list(cfg.get("market_intervals", [5]))
        self.vol_min: float = float(cfg.get("vol_min", 0.012))
        exp_range = cfg.get("exp_cost_range", [0.45, 0.55])
        self.exp_cost_min: float = float(exp_range[0])
        self.exp_cost_max: float = float(exp_range[1])
        self.t1_offset_s: float = float(cfg.get("t1_offset_s", 30))
        self.t1_tolerance_s: float = float(cfg.get("t1_tolerance_s", 5))
        self.target_max_cost: float = float(cfg.get("target_max_cost", 0.90))
        self.deadline_s: float = float(cfg.get("deadline_s", 150))
        self.share_per_trade: int = int(cfg.get("share_per_trade", 5))
        self.max_concurrent: int = int(cfg.get("max_concurrent", 1))
        self.max_slippage_c: float = float(cfg.get("max_slippage_c", 3))  # cents

        # 每个市场的 mid 历史（按 token_up，UP/DOWN 是互补的所以单边即可）
        self._mid_history: dict[str, deque] = {}
        # 已触发入场的市场，避免同窗口重复触发（detector 层去重，executor 也会拦截）
        self._entered_markets: set[str] = set()
        # 诊断统计（hourly 聚合打印）
        self._stats = {
            "fail_vol": 0,
            "fail_exp_cost": 0,
            "fail_exp_cost_avg": 0.0,
            "match": 0,
        }
        self._stats_last_print_ts = 0.0

    # ------------------------------------------------------------------
    # 主接口
    # ------------------------------------------------------------------
    def should_enter(self, market, ob_manager, btc_feed) -> Optional[dict]:
        """检查市场是否应当入场 expensive leg。

        Args:
            market: discovery.Market 对象
            ob_manager: OrderbookManager
            btc_feed: BtcFeed (保留供未来扩展，当前未使用)

        Returns:
            None: 不满足入场条件
            dict: {
                "market_id": str,
                "expensive_token_id": str,
                "expensive_ask": float,
                "cheap_token_id": str,
                "cheap_ask": float,
                "vol": float,
                "elapsed_s": float,    # 距开窗时间
                "remaining_s": float,  # 距结算时间
            }
        """
        if not self.enabled:
            return None

        # 1) 市场类型过滤
        interval = getattr(market, "interval_minutes", 5)
        if interval not in self.market_intervals:
            return None

        # 2) ★ 始终更新 mid 历史（在时间过滤前，确保历史持续积累以便 vol 计算）
        # Bug 修复：之前 _push_mid 在时间窗口过滤之后，导致前 25s 不积累，永远没 10 样本
        book_up = ob_manager.get_book(market.token_id_up)
        book_dn = ob_manager.get_book(market.token_id_down)
        if book_up is None or book_dn is None:
            return None
        ask_up = book_up.best_ask
        ask_dn = book_dn.best_ask
        bid_up = book_up.best_bid
        bid_dn = book_dn.best_bid
        if ask_up is None or ask_dn is None or bid_up is None or bid_dn is None:
            return None

        mid_up = (ask_up + bid_up) / 2.0
        self._push_mid(market.token_id_up, mid_up)

        # 3) 时间窗口过滤
        remaining = market.seconds_remaining
        window_total = interval * 60
        elapsed = window_total - remaining  # 距开窗
        if elapsed < self.t1_offset_s - self.t1_tolerance_s:
            return None  # 还没到 T+30s
        if elapsed > self.t1_offset_s + self.t1_tolerance_s:
            return None  # 已经过了入场窗口（错过本周期）

        # 4) 已触发过本市场？（去重）
        if market.market_id in self._entered_markets:
            return None

        # 5) Spread 健康（双腿都需要 spread < 10c）
        if (ask_up - bid_up) > 0.10 or (ask_dn - bid_dn) > 0.10:
            return None

        # 6) Vol 检查
        vol = self.calc_market_vol(market)
        if vol is None or vol < self.vol_min:
            self._stats["fail_vol"] += 1
            self._maybe_print_stats()
            return None

        # 6) 选 expensive leg（ask 较高的那一侧）
        if ask_up >= ask_dn:
            expensive_token_id = market.token_id_up
            expensive_ask = ask_up
            cheap_token_id = market.token_id_down
            cheap_ask = ask_dn
        else:
            expensive_token_id = market.token_id_down
            expensive_ask = ask_dn
            cheap_token_id = market.token_id_up
            cheap_ask = ask_up

        # 7) expensive_cost ∈ [0.45, 0.55] 区间检查
        if expensive_ask < self.exp_cost_min or expensive_ask > self.exp_cost_max:
            self._stats["fail_exp_cost"] += 1
            self._stats["fail_exp_cost_avg"] = (
                self._stats["fail_exp_cost_avg"] * (self._stats["fail_exp_cost"] - 1)
                + expensive_ask
            ) / self._stats["fail_exp_cost"]
            self._maybe_print_stats()
            return None
        self._stats["match"] += 1
        logger.info(
            f"[ARB_V2-MATCH] 市场={market.market_id[:16]} exp_ask={expensive_ask:.3f} "
            f"cheap_ask={cheap_ask:.3f} vol={vol:.4f} elapsed={elapsed:.0f}s → 准备入场"
        )

        # 8) mid 接近 0.50 不确定性检查（已隐含在 exp_cost ∈ [0.45,0.55] 中，
        #    因为 mid_expensive ≈ exp_ask，所以这是冗余但安全的二次确认）
        # 这里用 ask_up 衡量 UP 的"市场定价"。如果 expensive=UP, mid_up≈exp_ask；
        # 双方接近 0.50 = 不确定性 = 趋势可能逆转 = 补腿机会大。

        return {
            "market_id": market.market_id,
            "expensive_token_id": expensive_token_id,
            "expensive_ask": expensive_ask,
            "cheap_token_id": cheap_token_id,
            "cheap_ask": cheap_ask,
            "vol": vol,
            "elapsed_s": elapsed,
            "remaining_s": remaining,
            "slug": getattr(market, "slug", ""),
        }

    def calc_market_vol(self, market) -> Optional[float]:
        """计算该市场近期 mid 的标准差作为 vol proxy。

        Args:
            market: discovery.Market

        Returns:
            float: stdev(mid_up) over recent ~30s
            None: 数据不足（< 10 个样本）
        """
        history = self._mid_history.get(market.token_id_up)
        if history is None or len(history) < 10:
            return None
        try:
            return statistics.stdev(history)
        except statistics.StatisticsError:
            return None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _push_mid(self, token_id: str, mid: float) -> None:
        if token_id not in self._mid_history:
            self._mid_history[token_id] = deque(maxlen=self._MID_HISTORY_MAXLEN)
        self._mid_history[token_id].append(mid)

    def _maybe_print_stats(self) -> None:
        """每 30 分钟打印一次聚合统计（替代每次 INFO log）。"""
        now = _t.time()
        if now - self._stats_last_print_ts < 1800:
            return
        s = self._stats
        total = s["fail_vol"] + s["fail_exp_cost"] + s["match"]
        if total < 5:
            return
        logger.info(
            f"[ARB_V2-STATS 30min] 总入场尝试={total} "
            f"vol不足={s['fail_vol']}({100*s['fail_vol']/total:.0f}%) "
            f"exp_cost出范围={s['fail_exp_cost']}({100*s['fail_exp_cost']/total:.0f}%, "
            f"avg_exp_ask={s['fail_exp_cost_avg']:.3f}) "
            f"匹配={s['match']}({100*s['match']/total:.0f}%)"
        )
        # 重置计数器
        self._stats = {"fail_vol": 0, "fail_exp_cost": 0, "fail_exp_cost_avg": 0.0, "match": 0}
        self._stats_last_print_ts = now

    # ------------------------------------------------------------------
    # 由 executor 通知"已入场"
    # ------------------------------------------------------------------
    def mark_entered(self, market_id: str) -> None:
        """executor 入场成功后通知 detector，避免同窗口重复触发。"""
        self._entered_markets.add(market_id)

    def mark_done(self, market_id: str) -> None:
        """executor 完成（成功/失败）后清理，但本次窗口仍不再入场。
        注：_entered_markets 保留到下个窗口（slug 不同），自然清空。
        """
        # 不主动清，依赖 cleanup_stale 或下个窗口（不同 market_id）
        pass

    def cleanup_stale(self, active_market_ids: set[str]) -> None:
        """清理已结算市场的状态，防止内存泄漏。"""
        # 清 mid 历史
        active_tokens: set[str] = set()
        # 注：detector 不持有 market 对象，这里保守不删除 _mid_history
        # 而是依靠 maxlen 自然循环；只清理 _entered_markets
        stale = self._entered_markets - active_market_ids
        self._entered_markets -= stale
