"""
M3: 实时 vol 校准对数正态模型

问题：
  现有 lognormal 使用 60min 滚动 vol（过于平滑），
  在低波动窗口里高估不确定性，导致 P(Up) 偏向 0.5，edge 虚高。
  在高波动窗口里，60min vol 又低估了当前风险。

改进：
  使用最近 5min 实现 vol 替代 60min 滚动 vol，
  精确描述当前市场状态下的价格分布，
  当 Polymarket mid 显著偏离统计公允价时入场。

信号逻辑：
  vol_5min = btc_feed.get_volatility_short(300)  # 5min 年化 vol
  P_up = lognormal_cdf(displacement, vol=vol_5min, T=remaining_s)
  edge = |P_up - mid_up|
  若 edge > min_edge → 入场

适用场景：
  - 低波动市场：60min vol 高估不确定性，本模型更保守
  - 突发波动：5min vol 快速响应，比 60min 更准确
  - 全时段均可激活（不与 Chainlink/OBI 时间冲突时）

定位（修正后）：
  - 不作为独立方向预测（CL 位移方向已有 89% 准确率，vol 添加噪声）
  - 作为"edge 校准层"：在其他模型确定方向后，用 5min vol 重新估算 edge 大小
  - 早期信号补充：T>90s 且 BTC 位移已足够大时，可以补充 Chainlink 未覆盖的时段
"""

import logging
import math

from scipy.stats import norm

from src.strategy.base_model import BaseSignalModel, ModelSignal

logger = logging.getLogger(__name__)

SECONDS_PER_YEAR = 365 * 24 * 3600


class VolStatModel(BaseSignalModel):
    """实时 vol 校准对数正态模型"""

    name = "vol_stat"

    def __init__(self, config: dict):
        cfg = config.get("signal_models", {}).get("vol_stat", {})
        self.enabled = cfg.get("enabled", False)
        self.vol_window_s = cfg.get("vol_window_s", 300)      # 5min 实现 vol
        self.vol_fallback = config["strategy"].get("vol_fallback", 0.80)
        self.vol_floor = cfg.get("vol_floor", 0.10)           # vol 下限（防除零）
        self.vol_cap = cfg.get("vol_cap", 3.0)                # vol 上限（过滤极端值）
        self.min_edge = cfg.get("min_edge", 0.06)             # 比其他模型略高（纯统计无信息优势）
        self.min_displacement_pct = cfg.get("min_displacement_pct", 0.02)  # BTC 至少移动 0.02%
        self.min_vol_samples = cfg.get("min_vol_samples", 20) # 最少 tick 数

    def is_ready(self, market, btc_feed, orderbook) -> bool:
        if not self.enabled or btc_feed is None:
            return False
        if market.start_price <= 0:
            return False
        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        return t > 15  # 最后 15s 无意义

    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        if not self.is_ready(market, btc_feed, orderbook):
            return self.none_signal("disabled or not ready")

        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        start_price = market.start_price
        current_price = btc_feed.current_price
        mid_up = getattr(market, "mid_up", 0.5)

        if not current_price or current_price <= 0:
            return self.none_signal("no current_price")

        # BTC 位移
        displacement_pct = abs(current_price - start_price) / start_price * 100
        if displacement_pct < self.min_displacement_pct:
            return self.none_signal(f"displacement too small: {displacement_pct:.4f}%")

        # 5min 实现 vol
        vol = btc_feed.get_volatility_short(self.vol_window_s)
        if vol is None:
            vol = self.vol_fallback
            vol_source = "fallback"
        else:
            vol = max(self.vol_floor, min(self.vol_cap, vol))
            vol_source = f"{self.vol_window_s}s"

        # 对数正态 P(Up)
        T = max(t, 5.0) / SECONDS_PER_YEAR
        try:
            d = math.log(current_price / start_price) / (vol * math.sqrt(T))
            p_up = float(norm.cdf(d))
            p_up = max(0.01, min(0.99, p_up))
        except Exception:
            return self.none_signal("lognormal calc failed")

        # Edge
        edge_up = p_up - mid_up
        edge_dn = (1.0 - p_up) - (1.0 - mid_up)

        if abs(edge_up) >= abs(edge_dn):
            direction = "UP"
            edge = edge_up
        else:
            direction = "DOWN"
            edge = edge_dn

        edge = abs(edge)

        if edge < self.min_edge:
            return self.none_signal(f"edge too small: {edge:.4f}")

        # 置信度：vol 数据越新、位移越大，置信度越高
        confidence = min(displacement_pct / 0.10, 1.0)  # 0.10% 位移 = 满置信

        logger.info(
            f"[VolStatModel] {direction} p_up={p_up:.3f} mid={mid_up:.3f} "
            f"edge={edge:.4f} vol={vol:.3f}({vol_source}) "
            f"disp={displacement_pct:.4f}% T={t:.0f}s 市场={market.market_id}"
        )

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=edge,
            confidence=confidence,
            fair_value_up=p_up,
            metadata={
                "vol": vol,
                "vol_source": vol_source,
                "displacement_pct": displacement_pct,
                "p_up": p_up,
                "mid_up": mid_up,
                "time_remaining_s": t,
            },
        )
