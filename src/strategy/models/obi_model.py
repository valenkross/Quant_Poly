"""
M2: OBI 强信号跟随模型

原理：
  Polymarket 订单簿的大额定向挂单反映知情交易者仓位。
  当 OBI 强烈偏向某方向时，市场正在"聪明钱"引导下定价，
  跟随这个方向比用 BTC 微结构推断更直接。

信号逻辑：
  OBI = f(Up token OBI, Down token OBI) ∈ [-1, 1]
    正值 → 买方积极买入 UP → 倾向 UP
    负值 → 买方积极买入 DOWN → 倾向 DOWN

  仅在 |OBI| > min_obi_strength 时出信号（过滤噪声）。

  Edge 计算：
    P_up ≈ 0.5 + 0.5 * tanh(obi * steepness)
    Edge = |P_up - mid_up|（仅当 mid 未充分定价时有效）

适用窗口：
  T > 90s（晚窗口由 ChainlinkModel 覆盖，OBI 负责早/中段）

过滤条件：
  - |OBI| > min_obi_strength（强度门槛）
  - edge > min_edge（有套利空间）
  - mid 未过度反映 OBI 方向（避免追高）
"""

import logging
import math

from src.strategy.base_model import BaseSignalModel, ModelSignal
from src.strategy.obi import OBISignal

logger = logging.getLogger(__name__)


class OBIModel(BaseSignalModel):
    """OBI 强信号跟随模型"""

    name = "obi"

    def __init__(self, config: dict):
        cfg = config.get("signal_models", {}).get("obi", {})
        self.enabled = cfg.get("enabled", False)
        self.min_obi_strength = cfg.get("min_obi_strength", 0.65)
        self.steepness = cfg.get("steepness", 2.5)       # tanh 映射陡峭度
        self.min_edge = cfg.get("min_edge", 0.04)
        self.max_active_window_s = cfg.get("max_active_window_s", 270)  # T<270s 才激活（前 30s 无数据）
        self.min_active_window_s = cfg.get("min_active_window_s", 30)   # 最后 30s 让 CL 负责
        self._obi_signal = OBISignal(depth=cfg.get("obi_depth", 5))

    def is_ready(self, market, btc_feed, orderbook) -> bool:
        if not self.enabled or orderbook is None:
            return False
        t = market.time_remaining_s if hasattr(market, "time_remaining_s") else getattr(market, "seconds_remaining", 0)
        return self.min_active_window_s < t < self.max_active_window_s

    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        if not self.is_ready(market, btc_feed, orderbook):
            return self.none_signal("outside active window or disabled")

        # 计算 OBI
        up_id = market.token_id_up
        dn_id = market.token_id_dn if hasattr(market, "token_id_dn") else getattr(market, "token_id_down", "")
        obi_raw = self._obi_signal.compute(up_id, dn_id, orderbook)

        # 强度过滤
        if abs(obi_raw) < self.min_obi_strength:
            return self.none_signal(f"obi too weak: {obi_raw:.3f}")

        direction = "UP" if obi_raw > 0 else "DOWN"
        mid_up = market.mid_up if hasattr(market, "mid_up") else 0.5

        # P(UP) 映射
        p_up = 0.5 + 0.5 * math.tanh(obi_raw * self.steepness)

        # Edge：模型估值 vs 市场定价
        if direction == "UP":
            edge = p_up - mid_up
        else:
            edge = (1.0 - p_up) - (1.0 - mid_up)

        edge = abs(edge)

        # 避免追高：mid 已充分反映 OBI 方向
        mid_already_priced = (
            (direction == "UP" and mid_up > p_up - 0.02) or
            (direction == "DOWN" and (1.0 - mid_up) > (1.0 - p_up) - 0.02)
        )
        if mid_already_priced:
            return self.none_signal(f"mid already priced: mid={mid_up:.3f} p_up={p_up:.3f}")

        if edge < self.min_edge:
            return self.none_signal(f"edge too small: {edge:.4f}")

        confidence = min(abs(obi_raw) / self.min_obi_strength, 2.0)

        t = market.time_remaining_s if hasattr(market, "time_remaining_s") else getattr(market, "seconds_remaining", 0)
        logger.info(
            f"[OBIModel] {direction} obi={obi_raw:.3f} edge={edge:.4f} "
            f"conf={confidence:.2f} mid={mid_up:.3f} p_up={p_up:.3f} "
            f"T={t:.0f}s 市场={market.market_id}"
        )

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=edge,
            confidence=confidence,
            fair_value_up=p_up,
            metadata={
                "obi_raw": obi_raw,
                "mid_up": mid_up,
                "p_up": p_up,
                "edge": edge,
                "time_remaining_s": t,
            },
        )
