"""
公允价值模型：对数正态 BTC 收益分布下的 P(Up) 估算。

公式：
  P(Up) = N( ln(S / S0) / (σ * √T) )

  S0  = 市场开盘时 BTC 价格
  S   = 当前 BTC 价格
  T   = 剩余时间（年化，秒 / 31536000）
  σ   = 年化已实现波动率
  N() = 标准正态 CDF
"""

import math
import logging
from scipy.stats import norm

logger = logging.getLogger(__name__)

SECONDS_PER_YEAR = 365 * 24 * 3600


class FairValueModel:
    """对数正态二元期权公允价值计算器。"""

    def __init__(self, config: dict):
        self.vol_fallback = config["strategy"].get("vol_fallback", 0.80)
        self.min_time_s = 5.0  # 最小剩余时间（秒），避免除零

    def estimate_prob_up(
        self,
        start_price: float,
        current_price: float,
        time_remaining_s: float,
        vol_annual: float,
        drift: float = 0.0,
    ) -> float:
        """
        返回 P(BTC 在周期结束时 >= 开盘价) ∈ [0.01, 0.99]。

        参数：
          start_price     : 市场开盘时的 BTC 价格
          current_price   : 当前 BTC 价格（Binance 实时）
          time_remaining_s: 距结算的剩余秒数
          vol_annual      : 年化波动率（如 0.80）
          drift           : 漂移修正项（来自动量信号，默认 0 = 旧逻辑）
        """
        if start_price <= 0 or current_price <= 0:
            return 0.5

        T = max(time_remaining_s, self.min_time_s) / SECONDS_PER_YEAR
        vol = vol_annual if vol_annual > 0 else self.vol_fallback

        try:
            # d = (ln(S/S0) + drift * T) / (σ * √T)
            d = (math.log(current_price / start_price) + drift * T) / (vol * math.sqrt(T))
            prob = float(norm.cdf(d))
        except Exception as e:
            logger.warning(f"公允价值计算异常: {e}")
            prob = 0.5

        # 夹逼到合理范围
        return max(0.01, min(0.99, prob))

    def estimate_prob_down(
        self,
        start_price: float,
        current_price: float,
        time_remaining_s: float,
        vol_annual: float,
    ) -> float:
        return 1.0 - self.estimate_prob_up(
            start_price, current_price, time_remaining_s, vol_annual
        )

    def edge(
        self,
        start_price: float,
        current_price: float,
        time_remaining_s: float,
        vol_annual: float,
        market_price_up: float,
    ) -> float:
        """
        计算做多 Up token 的 edge = P(Up) - market_price_up。
        正值 → 市场低估 Up，应买入；负值 → 市场高估 Up，应买入 Down。
        """
        prob_up = self.estimate_prob_up(
            start_price, current_price, time_remaining_s, vol_annual
        )
        return prob_up - market_price_up
