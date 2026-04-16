"""
M1: Chainlink 结算价预测模型

原理：
  Polymarket BTC 市场由 Chainlink oracle 结算，更新周期 ~27s。
  T<90s 时，最多还有 1-2 次 Chainlink 更新。
  已知当前 Chainlink 价格 + 上次更新时间 + BTC spot，
  可以高概率预测最后一次更新的落点方向。

信号逻辑：
  cl_delta = spot - chainlink_price         （Chainlink 相对 spot 的滞后量）
  cl_age   = now - last_chainlink_update    （Chainlink 多久没更新）

  当 |cl_delta| > min_cl_delta AND cl_age > min_cl_age_s：
    - 下次 Chainlink 更新大概率向 spot 方向靠拢
    - 方向 = UP if cl_delta > 0 else DOWN
    - Edge ≈ f(cl_delta, cl_age, time_remaining)

  仅在 time_remaining < active_window_s 时激活（晚窗口专用）。

Edge 计算：
  confidence = min(cl_delta / cl_delta_max, 1.0)
             × min(cl_age / cl_update_interval, 1.0)
  edge = |P_settle - market_mid| — 其中 P_settle 由 cl_delta 映射

局限：
  - Chainlink 偶尔跳价（异常更新），需要结合 spot 合理性检查
  - T<15s 时 Chainlink 可能已完成最后更新，信号意义降低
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
        self.min_cl_delta = cfg.get("min_cl_delta", 100.0)        # Chainlink 滞后 > $100
        self.min_cl_age_s = cfg.get("min_cl_age_s", 15.0)         # Chainlink > 15s 未更新
        self.cl_delta_scale = cfg.get("cl_delta_scale", 500.0)    # edge 满分对应的滞后量 $500
        self.min_edge = cfg.get("min_edge", 0.05)                 # 最小有效 edge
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

        # 获取 Chainlink 数据（通过注入的 ChainlinkFeed）
        if self._cl_feed is None:
            return self.none_signal("chainlink_feed not injected")

        cl_price = self._cl_feed.get_price()
        cl_last_updated = self._cl_feed.get_last_updated()

        if cl_price is None or cl_price <= 0:
            return self.none_signal("no chainlink price")

        # 获取当前 BTC spot
        spot = btc_feed.current_price
        if spot is None or spot <= 0:
            return self.none_signal("no btc spot")

        # 计算 Chainlink 滞后
        cl_delta = spot - cl_price  # 正 → spot 高于 CL → 预期 UP 更新
        cl_age = (time.time() - cl_last_updated) if cl_last_updated else 0.0

        meta = {
            "cl_price": cl_price,
            "spot": spot,
            "cl_delta": cl_delta,
            "cl_age_s": cl_age,
            "time_remaining_s": market.time_remaining_s,
            "start_price": market.start_price,
        }

        # 滞后量太小 → 信号噪声
        if abs(cl_delta) < self.min_cl_delta:
            return self.none_signal(f"cl_delta too small: {cl_delta:.0f}")

        # Chainlink 更新太新 → 可能刚更新，下次还早
        if cl_age < self.min_cl_age_s:
            return self.none_signal(f"cl_age too small: {cl_age:.0f}s")

        # T<15s 时 Chainlink 可能已完成最后更新
        if market.time_remaining_s < 15:
            return self.none_signal("too close to settlement")

        # 方向判断
        direction = "UP" if cl_delta > 0 else "DOWN"

        # 市场 mid
        mid_up = market.mid_up if hasattr(market, "mid_up") else 0.5

        # P_settle 估算：CL 更新后会向 spot 靠拢
        # 简化：如果 spot > start_price，CL 更新后 >= start_price → UP
        # 使用 logistic 映射：cl_delta 越大，信心越高
        import math
        cl_delta_norm = abs(cl_delta) / self.cl_delta_scale  # 0~1
        cl_age_norm = min(cl_age / CL_UPDATE_INTERVAL_S, 1.5)  # 越老越需要更新

        # 置信度：滞后大 + 更新早 = 高置信
        confidence = min(cl_delta_norm * cl_age_norm, 2.0)

        # P(settle=UP)：基于 cl_delta 方向和大小
        if direction == "UP":
            p_up = 0.5 + 0.5 * math.tanh(cl_delta_norm * 2)
            edge = p_up - (1.0 - mid_up)  # 对比 UP token ask price
        else:
            p_up = 0.5 - 0.5 * math.tanh(cl_delta_norm * 2)
            edge = (1.0 - p_up) - mid_up  # DOWN 方向 edge

        edge = abs(edge)

        if edge < self.min_edge:
            return self.none_signal(f"edge too small: {edge:.4f}")

        meta.update({
            "cl_delta_norm": cl_delta_norm,
            "cl_age_norm": cl_age_norm,
            "p_up": p_up,
            "edge": edge,
        })

        logger.info(
            f"[ChainlinkModel] {direction} cl_delta={cl_delta:+.0f} "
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
