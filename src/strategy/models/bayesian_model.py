"""
M6: 贝叶斯序列更新模型

原理：
  与位移锁定模型的区别：
    - 位移模型：只看"当前位移大小"，查历史准确率表
    - 贝叶斯模型：追踪 CL 价格的**历史轨迹**，评估方向的持续性

  贝叶斯逻辑：
    prior P(UP) = 0.5（均匀先验）

    每次 Chainlink 更新：
      若更新方向与当前位移方向一致 → likelihood ratio > 1 → 后验升高
      若更新方向相反 → likelihood ratio < 1 → 后验降低

    连续 3 次 CL 更新均指向同一方向 → 后验 P(UP) >> 0.5 → 强信号
    CL 价格反复震荡（上上下下）→ 后验趋于 0.5 → 无信号

  实现方式：
    - 维护最近 N 次 CL 价格更新记录（ChainlinkFeed 已有 history）
    - 计算每次更新的方向（+/-）
    - 贝叶斯更新：P_new = P_old * L_up / (P_old * L_up + (1-P_old) * L_dn)
    - L_up = P(observe_this_move | UP scenario)
    - 简化版：L_up = 0.5 + 0.5 * move_sign_pct（CL 上涨说明更可能 UP）

适用场景：
  - T 在 30-180s 之间（CL 已有几次更新记录，但结算尚未定局）
  - BTC 波动较大时（小波动时每次 CL 更新噪声大）

  与 DisplacementModel 互补：
    - Displacement：当前位移"已经到了哪里"
    - Bayesian：方向是否在"持续加强"

局限：
  - 需要 ChainlinkFeed 暴露历史价格列表
  - 样本量少时（CL 只更新了 1-2 次），后验收敛慢

注意：
  set_chainlink_feed(feed) 由 ModelRegistry.set_chainlink_feed() 注入
"""

import logging
import math

from src.strategy.base_model import BaseSignalModel, ModelSignal

logger = logging.getLogger(__name__)

# 每次 CL 更新的 likelihood ratio（假设每次更新携带独立信息）
# 若 CL 更新幅度大，likelihood 更强；幅度小，接近 1（弱证据）
# 简化：likelihood = sigmoid(|delta| / scale)
CL_SIGNAL_SCALE = 30.0  # $30 移动给中等置信


def _sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def _likelihood_ratio(delta: float) -> float:
    """
    给定一次 CL 更新幅度 delta，返回 L(UP) / L(DN)
    delta > 0 → CL 上涨 → 支持 UP
    delta < 0 → CL 下跌 → 支持 DN
    """
    # 将 delta 映射到 [0.5, 1.5] 的 likelihood ratio（UP vs DN）
    # delta=$30 → ratio≈1.5, delta=-$30 → ratio≈0.67
    magnitude = abs(delta) / CL_SIGNAL_SCALE
    lr_raw = 1.0 + magnitude  # 1.0 + [0, ∞)
    if delta < 0:
        return 1.0 / lr_raw
    return lr_raw


def _bayesian_update(prior: float, lr: float) -> float:
    """贝叶斯更新：P_new = prior * lr / (prior * lr + (1-prior))"""
    numerator = prior * lr
    denominator = numerator + (1.0 - prior)
    if denominator == 0:
        return prior
    return numerator / denominator


class BayesianModel(BaseSignalModel):
    """贝叶斯序列 CL 更新模型"""

    name = "bayesian"

    def __init__(self, config: dict):
        cfg = config.get("signal_models", {}).get("bayesian", {})
        self.enabled = cfg.get("enabled", False)
        self.min_cl_updates = cfg.get("min_cl_updates", 2)       # 至少 2 次 CL 更新
        self.max_cl_history = cfg.get("max_cl_history", 8)       # 最多回溯 8 次更新
        self.min_posterior = cfg.get("min_posterior", 0.72)       # 后验 P(UP) > 0.72 才出信号
        self.min_edge = cfg.get("min_edge", 0.05)
        self.max_active_window_s = cfg.get("max_active_window_s", 240)
        self.min_active_window_s = cfg.get("min_active_window_s", 15)
        self._cl_feed = None

    def set_chainlink_feed(self, feed) -> None:
        self._cl_feed = feed

    def is_ready(self, market, btc_feed, orderbook) -> bool:
        if not self.enabled or self._cl_feed is None:
            return False
        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        if not (self.min_active_window_s < t <= self.max_active_window_s):
            return False
        if market.start_price <= 0:
            return False
        # ChainlinkFeed 需要有历史记录
        history = getattr(self._cl_feed, "_price_history", None)
        if not history or len(history) < self.min_cl_updates + 1:
            return False
        return True

    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        if not self.is_ready(market, btc_feed, orderbook):
            return self.none_signal("not ready")

        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        mid_up = getattr(market, "mid_up", 0.5)
        start_price = market.start_price

        # 获取 CL 历史价格列表（仅取窗口内的）
        history = getattr(self._cl_feed, "_price_history", [])
        # 取最近 max_cl_history 个价格点
        # _price_history 存储 (timestamp, price) 元组，兼容旧格式 float
        recent_raw = list(history)[-self.max_cl_history - 1:]
        recent = [r[1] if isinstance(r, tuple) else r for r in recent_raw]

        if len(recent) < 2:
            return self.none_signal("insufficient CL history")

        # 只看从开盘价之后的 CL 移动
        # 过滤：只保留价格有效的记录
        prices = [p for p in recent if p and p > 0]
        if len(prices) < 2:
            return self.none_signal("insufficient valid prices")

        # 贝叶斯序列更新
        prior = 0.5
        updates = []
        for i in range(1, len(prices)):
            delta = prices[i] - prices[i - 1]
            if abs(delta) < 1.0:  # 小于 $1 的变化忽略（数据误差）
                continue
            lr = _likelihood_ratio(delta)
            prior = _bayesian_update(prior, lr)
            updates.append((delta, lr, prior))

        if len(updates) < self.min_cl_updates:
            return self.none_signal(f"too few meaningful CL updates: {len(updates)}")

        posterior = prior  # 最终后验

        # 从开盘价看整体方向（起锚点）
        cl_now = self._cl_feed.get_price()
        if cl_now:
            anchor_delta = cl_now - start_price
            # 若后验方向与开盘后总位移方向一致 → 信号可靠
            posterior_up = posterior > 0.5
            anchor_up = anchor_delta > 0
            if posterior_up != anchor_up:
                # 贝叶斯后验与当前位移方向不一致 → 信号冲突，降权
                return self.none_signal(
                    f"posterior({posterior:.2f}) conflicts with anchor_delta={anchor_delta:+.0f}"
                )

        # 判断方向
        if posterior >= self.min_posterior:
            direction = "UP"
            p_up = posterior
        elif posterior <= 1.0 - self.min_posterior:
            direction = "DOWN"
            p_up = posterior
        else:
            return self.none_signal(f"posterior not decisive: {posterior:.3f}")

        if direction == "UP":
            edge = abs(p_up - mid_up)
        else:
            edge = abs((1.0 - p_up) - (1.0 - mid_up))

        if edge < self.min_edge:
            return self.none_signal(f"edge too small: {edge:.4f}")

        # 置信度：后验越极端 + 更新次数越多 = 越自信
        extremeness = abs(posterior - 0.5) * 2  # 0→1
        update_factor = min(len(updates) / 4.0, 1.5)  # 4次更新=满分
        confidence = min(extremeness * update_factor, 1.0)

        logger.info(
            f"[BayesianModel] {direction} posterior={posterior:.3f} "
            f"updates={len(updates)} edge={edge:.4f} conf={confidence:.2f} "
            f"T={t:.0f}s 市场={market.market_id}"
        )

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=edge,
            confidence=confidence,
            fair_value_up=p_up,
            metadata={
                "posterior": posterior,
                "n_updates": len(updates),
                "updates": [(f"{d:+.0f}", f"{lr:.2f}", f"{p:.3f}") for d, lr, p in updates[-5:]],
                "time_remaining_s": t,
                "mid_up": mid_up,
            },
        )
