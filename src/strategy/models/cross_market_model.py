"""
M5: 跨市场相对价值模型

原理：
  Polymarket 同时存在 5min 和 15min BTC 市场，两者的结算基准相同
  （Chainlink 喂价），但结算时间不同。

  若 15min 市场当前 mid_up = 0.72（强烈看涨），
  而同一窗口内 5min 市场 mid_up = 0.55（轻微看涨），
  则 5min 市场相对低估 → 买入 5min UP。

  核心逻辑（v2 — 经50条样本实测修正）：
    - 5min 市场反应更快，是领先指标；15min 市场更滞后
    - 当两市场出现价差时，跟随 5min 方向（当前市场），而非向 sibling 靠拢
    - 当 current_mid < sibling_mid → 当前市场更看跌 → 信号 DOWN
    - 当 current_mid > sibling_mid → 当前市场更看涨 → 信号 UP
    - Edge = |current_mid - sibling_mid| × correction_factor
    - 原"向 sibling 靠拢"逻辑胜率 36%，反转后实测 64%

适用场景：
  - 5min 市场结束前 1-3min（15min 市场共识已稳定）
  - sibling 市场有足够流动性（mid 可信）

局限：
  - 两个市场结算时间不同，结算价略有差异 → 相关性并非 1.0
  - sibling 市场本身可能也被错误定价
  - 若两市场均由同一做市商定价，则偏离可能永久存在（套利不成立）

  因此本模型作为辅助信号使用，权重偏低。

注意：
  sibling_mid_up 由主循环注入到 market_view（SimpleNamespace）中：
    market_view.sibling_mid_up = float | None
    market_view.sibling_interval = 5 | 15 | None
"""

import logging
import math

from src.strategy.base_model import BaseSignalModel, ModelSignal

logger = logging.getLogger(__name__)


class CrossMarketModel(BaseSignalModel):
    """跨市场相对价值模型"""

    name = "cross_market"

    def __init__(self, config: dict):
        cfg = config.get("signal_models", {}).get("cross_market", {})
        self.enabled = cfg.get("enabled", False)
        self.min_divergence = cfg.get("min_divergence", 0.08)     # 需要偏离 8c 以上
        self.correction_factor = cfg.get("correction_factor", 0.6) # 假设 60% 会纠偏
        self.min_edge = cfg.get("min_edge", 0.04)
        self.max_active_window_s = cfg.get("max_active_window_s", 240)
        self.min_active_window_s = cfg.get("min_active_window_s", 30)
        # sibling 可信度要求：sibling 市场剩余时间必须 > X 秒（太早的 sibling mid 不稳定）
        self.min_sibling_remaining_s = cfg.get("min_sibling_remaining_s", 120)
        # 当前市场需已开窗至少 X 秒：开窗早期价格发现未完成，mid 不可信（默认 90s）
        # 5min 市场：开窗 90s 内 mid_up 通常是流动性黑洞低价，而非真实预测信号
        self.min_time_since_open_s = cfg.get("min_time_since_open_s", 90)

    def is_ready(self, market, btc_feed, orderbook) -> bool:
        if not self.enabled:
            return False
        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        if not (self.min_active_window_s < t <= self.max_active_window_s):
            return False
        # 当前市场已开窗时间必须 >= min_time_since_open_s
        # 5min 市场开窗早期（<90s）mid 处于价格发现阶段，不能作为领先信号使用
        interval_s = getattr(market, "interval_minutes", 5) * 60
        time_since_open = interval_s - t
        if time_since_open < self.min_time_since_open_s:
            return False
        # 需要 sibling_mid_up 被注入
        sibling_mid = getattr(market, "sibling_mid_up", None)
        return sibling_mid is not None

    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        if not self.is_ready(market, btc_feed, orderbook):
            return self.none_signal("disabled or no sibling data")

        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        sibling_mid = getattr(market, "sibling_mid_up", None)
        sibling_remaining = getattr(market, "sibling_remaining_s", None)
        sibling_interval = getattr(market, "sibling_interval", None)

        if sibling_mid is None:
            return self.none_signal("no sibling_mid_up")

        # sibling 市场本身剩余时间不足 → 其 mid 已被推高/压低到结算边缘，噪声大
        if sibling_remaining is not None and sibling_remaining < self.min_sibling_remaining_s:
            return self.none_signal(f"sibling too close to expiry: {sibling_remaining:.0f}s")

        mid_up = getattr(market, "mid_up", 0.5)

        divergence = sibling_mid - mid_up

        if abs(divergence) < self.min_divergence:
            return self.none_signal(f"divergence too small: {abs(divergence):.3f}")

        # 方向：跟随当前市场（5min 反应更快，是领先指标；sibling 是滞后指标）
        # 当 current_mid < sibling_mid（当前市场更看跌）→ 跟随当前市场 → DOWN
        # 当 current_mid > sibling_mid（当前市场更看涨）→ 跟随当前市场 → UP
        # 原逻辑（向 sibling 靠拢）经50条样本验证胜率仅36%，反转后64%
        direction = "DOWN" if divergence > 0 else "UP"

        # 预期 edge：sibling 滞后于当前市场的偏差幅度
        expected_correction = abs(divergence) * self.correction_factor
        edge = expected_correction

        if direction == "UP":
            p_up = mid_up + expected_correction
        else:
            p_up = mid_up - expected_correction
        p_up = max(0.01, min(0.99, p_up))

        if edge < self.min_edge:
            return self.none_signal(f"edge too small: {edge:.4f}")

        # 置信度：偏离越大越自信，但有上限
        confidence = min(abs(divergence) / 0.15, 1.0)  # 15c 偏离 = 满置信

        interval_label = f"{sibling_interval}min" if sibling_interval else "sibling"

        logger.info(
            f"[CrossMarket] {direction} current_mid={mid_up:.3f} "
            f"{interval_label}_mid={sibling_mid:.3f} divergence={divergence:+.3f} "
            f"edge={edge:.4f} conf={confidence:.2f} T={t:.0f}s 市场={market.market_id}"
        )

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=edge,
            confidence=confidence,
            fair_value_up=p_up,
            metadata={
                "current_mid_up": mid_up,
                "sibling_mid_up": sibling_mid,
                "divergence": divergence,
                "sibling_interval": sibling_interval,
                "sibling_remaining_s": sibling_remaining,
                "time_remaining_s": t,
            },
        )
