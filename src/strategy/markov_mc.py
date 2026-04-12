"""
Markov-Monte Carlo 价格路径模拟器

基于 0xMovez 框架：
  1. 从 BTC 近期 tick 数据构建状态转移矩阵
  2. 蒙特卡洛模拟 N 条价格路径
  3. 统计 P(BTC >= start_price at settlement)

优势（相比 lognormal）：
  - 非参数化：不假设正态分布，捕捉 BTC 的厚尾和偏态
  - 自适应：转移矩阵反映近期市场微结构（趋势/震荡/跳跃）
  - 短周期友好：5min 二元期权中，近期惯性很重要

设计决策：
  - 状态离散化：将 5s 收益率分为 7 个桶（大跌/中跌/小跌/平/小涨/中涨/大涨）
  - 转移矩阵：从最近 ~10min 的 5s 收益率序列构建
  - 模拟步长：5s per step，模拟到市场结算
  - 模拟次数：5000（平衡精度和速度）
"""

import logging
import math
from dataclasses import dataclass
from typing import Optional

import numpy as np

from src.data.btc_feed import BtcFeed

logger = logging.getLogger(__name__)

# 状态定义：7 个收益率桶（对称 + 中心平坦区）
# 基于 BTC 5s 收益率分布（典型标准差 ~0.003-0.008%）
STATE_THRESHOLDS = [-0.015, -0.007, -0.002, 0.002, 0.007, 0.015]
N_STATES = 7  # 大跌 | 中跌 | 小跌 | 平 | 小涨 | 中涨 | 大涨

# 模拟参数
DEFAULT_N_SIMS = 5000
STEP_SECONDS = 5  # 每步 5 秒


@dataclass
class MarkovEstimate:
    """Markov-MC 估计结果"""
    p_up: float              # P(BTC >= start_price at settlement)
    n_sims: int              # 模拟次数
    n_steps: int             # 每条路径步数
    transition_samples: int  # 构建转移矩阵使用的样本数
    current_state: int       # 当前状态（最近一个 5s 收益率所在桶）
    confidence: float        # 置信度：样本充足度 [0, 1]


def _classify_return(ret_pct: float) -> int:
    """将收益率百分比分类到状态桶。"""
    for i, threshold in enumerate(STATE_THRESHOLDS):
        if ret_pct < threshold:
            return i
    return N_STATES - 1


def _build_transition_matrix(returns: list[float]) -> np.ndarray:
    """
    从收益率序列构建状态转移矩阵。

    Args:
        returns: 5s 收益率百分比序列

    Returns:
        T: shape (N_STATES, N_STATES)，行归一化概率矩阵
    """
    T = np.ones((N_STATES, N_STATES)) * 0.01  # Laplace 平滑

    states = [_classify_return(r) for r in returns]

    for i in range(len(states) - 1):
        T[states[i], states[i + 1]] += 1.0

    # 行归一化
    row_sums = T.sum(axis=1, keepdims=True)
    T = T / row_sums

    return T


def _state_to_return(state: int) -> float:
    """
    将状态映射回代表性收益率（取桶中点）。

    Returns:
        收益率百分比
    """
    # 桶边界: [-inf, -0.015, -0.007, -0.002, 0.002, 0.007, 0.015, +inf]
    midpoints = [-0.025, -0.011, -0.0045, 0.0, 0.0045, 0.011, 0.025]
    return midpoints[state]


class MarkovMCEstimator:
    """
    Markov-Monte Carlo 价格路径模拟器。

    使用方式：
        estimator = MarkovMCEstimator(config)
        result = estimator.estimate(btc_feed, start_price, time_remaining_s)
        if result:
            p_up = result.p_up  # 非参数化 P(Up)
    """

    def __init__(self, config: dict):
        mc_cfg = config.get("strategy", {}).get("markov_mc", {})
        self.n_sims = mc_cfg.get("n_sims", DEFAULT_N_SIMS)
        self.lookback_s = mc_cfg.get("lookback_s", 600)   # 回溯 10 min 构建矩阵
        self.min_samples = mc_cfg.get("min_samples", 30)   # 最少 30 个 5s 收益率
        self.step_seconds = mc_cfg.get("step_seconds", STEP_SECONDS)

    def estimate(
        self,
        btc_feed: BtcFeed,
        start_price: float,
        time_remaining_s: float,
    ) -> Optional[MarkovEstimate]:
        """
        估算 P(BTC >= start_price at settlement)。

        Args:
            btc_feed: BTC 数据源
            start_price: 市场开盘价
            time_remaining_s: 距结算剩余秒数

        Returns:
            MarkovEstimate 或 None（数据不足时）
        """
        if start_price <= 0 or time_remaining_s <= 0:
            return None

        current_price = btc_feed.get_price()
        if current_price is None:
            return None

        # 获取近期价格窗口
        prices_window = btc_feed.get_prices_window(self.lookback_s)
        if len(prices_window) < self.min_samples + 1:
            return None

        # 计算 5s 间隔的收益率
        returns = self._compute_returns(prices_window, self.step_seconds)
        if len(returns) < self.min_samples:
            return None

        # 构建转移矩阵
        T = _build_transition_matrix(returns)

        # 当前状态（最后一个收益率所在桶）
        current_state = _classify_return(returns[-1])

        # 模拟步数
        n_steps = max(1, int(time_remaining_s / self.step_seconds))

        # 蒙特卡洛模拟
        p_up = self._simulate(T, current_state, current_price, start_price, n_steps)

        # 置信度：样本越多越有信心
        confidence = min(1.0, len(returns) / (self.min_samples * 3))

        return MarkovEstimate(
            p_up=p_up,
            n_sims=self.n_sims,
            n_steps=n_steps,
            transition_samples=len(returns),
            current_state=current_state,
            confidence=confidence,
        )

    def _compute_returns(
        self, prices: list[tuple[float, float]], interval_s: int
    ) -> list[float]:
        """
        从 (timestamp, price) 列表计算固定间隔的收益率。

        将连续 tick 数据重采样为 interval_s 间隔的收益率序列。
        """
        if len(prices) < 2:
            return []

        # 按时间排序
        sorted_prices = sorted(prices, key=lambda x: x[0])

        # 重采样到 interval_s 间隔
        resampled = []
        t_start = sorted_prices[0][0]
        t_end = sorted_prices[-1][0]
        t = t_start

        price_idx = 0
        while t <= t_end:
            # 找到最接近 t 的价格
            while price_idx < len(sorted_prices) - 1 and sorted_prices[price_idx + 1][0] <= t:
                price_idx += 1
            resampled.append(sorted_prices[price_idx][1])
            t += interval_s

        # 计算收益率百分比
        returns = []
        for i in range(1, len(resampled)):
            if resampled[i - 1] > 0:
                ret = (resampled[i] - resampled[i - 1]) / resampled[i - 1] * 100
                returns.append(ret)

        return returns

    def _simulate(
        self,
        T: np.ndarray,
        current_state: int,
        current_price: float,
        start_price: float,
        n_steps: int,
    ) -> float:
        """
        蒙特卡洛模拟 N 条价格路径。

        每条路径：从 current_state 出发，按转移概率走 n_steps 步，
        累加收益率到 current_price，最终检查是否 >= start_price。
        """
        wins = 0

        # 预计算累积概率（加速 np.random.choice）
        cum_probs = np.cumsum(T, axis=1)

        rng = np.random.default_rng()

        for _ in range(self.n_sims):
            state = current_state
            price = current_price

            for _ in range(n_steps):
                # 按转移概率选下一状态
                r = rng.random()
                state = np.searchsorted(cum_probs[state], r)
                state = min(state, N_STATES - 1)

                # 累加收益率
                ret_pct = _state_to_return(state)
                price *= (1.0 + ret_pct / 100.0)

            if price >= start_price:
                wins += 1

        return wins / self.n_sims
