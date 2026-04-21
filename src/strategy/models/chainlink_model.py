"""
M1: Chainlink 结算价预测模型

核心洞察：
  Polymarket BTC 市场由 Chainlink oracle 结算（每 ~27s 更新一次）。
  T<90s 时最多还剩 1-3 次更新，当前 CL 价格几乎锁定了结算方向。

两层信号：
  Layer 1 — CL 位移方向（主信号）
    settlement_disp = cl_price - start_price
    如果 T<90s 且 |settlement_disp| > min_cl_disp：
      方向 = UP if settlement_disp > 0 else DOWN
      这 $X 的位移需要在剩余 T 秒内完全反转才会错误

  Layer 2 — CL vs Exchange 滞后（置信度调节）
    lag = spot_price - cl_price（如果 spot 可用）
    同向滞后 → 置信度提升（CL 可能继续向 spot 靠拢，强化方向）
    反向滞后 → 置信度降低（CL 可能反转，方向不确定）

Edge 计算：
  P_settle ≈ logistic(settlement_disp / scale, steepness)
  edge = |P_settle - market_mid|
"""

import logging
import time

from src.strategy.base_model import BaseSignalModel, ModelSignal

logger = logging.getLogger(__name__)

# Chainlink 标准更新间隔（秒）
CL_UPDATE_INTERVAL_S = 27.0


class ChainlinkModel(BaseSignalModel):
    """Chainlink 结算价预测信号模型（晚窗口专用）"""

    name = "chainlink"

    def __init__(self, config: dict):
        cfg = config.get("signal_models", {}).get("chainlink", {})
        self.enabled = cfg.get("enabled", True)
        self.active_window_s = cfg.get("active_window_s", 90)     # 仅最后 Xs 激活
        self.min_cl_disp = cfg.get("min_cl_disp", 50.0)           # CL 相对开盘价位移 > $50
        self.cl_disp_scale = cfg.get("cl_disp_scale", 300.0)      # edge 映射满分对应 $300 位移
        self.min_cl_age_s = cfg.get("min_cl_age_s", 15.0)         # Chainlink > 15s 未更新时 layer2 置信度高
        self.min_edge = cfg.get("min_edge", 0.05)                  # 最小有效 edge
        self._cl_feed = None  # 外部注入: set_chainlink_feed()

    def set_chainlink_feed(self, feed) -> None:
        """注入 ChainlinkFeed 实例"""
        self._cl_feed = feed

    def is_ready(self, market, btc_feed, orderbook) -> bool:
        if not self.enabled:
            return False
        if market is None or btc_feed is None:
            return False
        if market.time_remaining_s > self.active_window_s:
            return False  # 还不到晚窗口，不激活
        return True

    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        if not self.is_ready(market, btc_feed, orderbook):
            return self.none_signal("not in active window or disabled")

        import math

        # 获取 Chainlink 数据
        if self._cl_feed is None:
            return self.none_signal("chainlink_feed not injected")

        cl_price = self._cl_feed.get_price()
        cl_last_updated = self._cl_feed.get_last_updated()

        if cl_price is None or cl_price <= 0:
            return self.none_signal("no chainlink price")

        start_price = market.start_price
        if start_price <= 0:
            return self.none_signal("no start_price")

        # Layer 1: CL 相对开盘价位移（主信号）
        settlement_disp = cl_price - start_price  # 正 → UP，负 → DOWN

        if abs(settlement_disp) < self.min_cl_disp:
            return self.none_signal(f"cl_disp too small: {settlement_disp:+.0f}")

        direction = "UP" if settlement_disp > 0 else "DOWN"

        # Layer 2: CL vs spot 滞后（置信度调节）
        spot = btc_feed.get_price() if btc_feed else None
        cl_age = (time.time() - cl_last_updated) if cl_last_updated else 0.0
        lag_boost = 1.0
        if spot and spot > 0:
            spot_lag = spot - cl_price  # 正 → spot 高于 CL
            lag_aligned = (spot_lag > 0 and direction == "UP") or (spot_lag < 0 and direction == "DOWN")
            lag_boost = 1.2 if lag_aligned else 0.8  # 同向提升，反向降低

        # P(settle) 映射
        disp_norm = abs(settlement_disp) / self.cl_disp_scale
        p_settle = 0.5 + 0.5 * math.tanh(disp_norm * 2)  # 0.5~1.0

        mid_up = market.mid_up if hasattr(market, "mid_up") else 0.5

        if direction == "UP":
            p_up = p_settle
            edge = p_up - mid_up
        else:
            p_up = 1.0 - p_settle
            edge = (1.0 - p_up) - (1.0 - mid_up)

        edge = abs(edge)

        # 置信度：基于 p_settle（方向概率），加 lag 小幅修正
        # 修复：旧公式 disp_norm * lag_boost = (51/300)*1.2 = 0.20，永远不到 0.65
        # cl_disp_scale=300 对应 BTC $300 位移才满分，但 5min 典型位移仅 $30-80
        # 新公式：p_settle 已反映位移大小（$50→0.66，$100→0.74，$200→0.88），用作置信度基础
        lag_adj = 0.05 if lag_boost > 1.0 else -0.05  # lag 同向 +5%，反向 -5%
        confidence = min(max(p_settle + lag_adj, 0.0), 1.0)

        if edge < self.min_edge:
            return self.none_signal(f"edge too small: {edge:.4f}")

        meta = {
            "cl_price": cl_price,
            "start_price": start_price,
            "settlement_disp": settlement_disp,
            "cl_age_s": cl_age,
            "lag_boost": lag_boost,
            "p_up": p_up,
            "edge": edge,
            "time_remaining_s": market.time_remaining_s,
        }

        logger.info(
            f"[ChainlinkModel] {direction} settlement_disp={settlement_disp:+.0f} "
            f"cl_age={cl_age:.0f}s edge={edge:.4f} conf={confidence:.2f} "
            f"T={market.time_remaining_s:.0f}s 市场={market.market_id}"
        )

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=edge,
            confidence=confidence,
            fair_value_up=p_up,
            metadata=meta,
        )
