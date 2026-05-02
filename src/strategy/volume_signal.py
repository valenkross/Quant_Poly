"""
量能方向信号（Volume Signal S5）

核心思路：BTC 现货交易中，大资金的买/卖方向是领先于价格的信息。
  - buy_vol_ratio（taker 买量占比）持续偏高 → 主动买盘主导 → BTC 价格倾向上涨
  - buy_vol_ratio 持续偏低 → 主动卖盘主导 → BTC 价格倾向下跌
  - BVR 短期突变（量能动量）→ 方向切换，往往先于价格切换发生

多窗口设计：
  5s  权重 0.50 — 捕捉 spike/方向突变（最领先，噪声高）
  15s 权重 0.30 — 短期确认（领先性与稳定性平衡）
  60s 权重 0.20 — 趋势基线（消除噪声，验证持续性）

输出 P(Up) 通过 sigmoid 映射，量能越偏离中性（0.5）则 P(Up) 越极端。
"""

import logging
import math
from dataclasses import dataclass
from typing import Optional

from src.data.btc_feed import BtcFeed

logger = logging.getLogger(__name__)


@dataclass
class VolumeEstimate:
    p_up: float           # 量能估算的 P(Up) ∈ [0.05, 0.95]
    buy_pressure: float   # 多窗口加权 BVR ∈ [0, 1]，>0.5 买压主导
    vol_momentum: float   # 量能动量（短期 BVR - 长期 BVR）∈ [-1, 1]
    confidence: float     # 数据充分度 × 信号强度 ∈ [0, 1]


class VolumeSignal:
    """
    S5 量能方向策略。

    P(Up) 计算路径：
      1. 多窗口 BVR 加权均值 → buy_pressure
      2. BVR 动量（5s vs 60s 偏差）→ vol_momentum
      3. composite = buy_pressure + momentum_weight × vol_momentum
      4. sigmoid(k × (composite - 0.5)) → P(Up)
    """

    # BVR 窗口配置：(seconds, weight)
    _WINDOWS = [(5, 0.50), (15, 0.30), (60, 0.20)]

    def __init__(self, config: dict):
        vol_cfg = config.get("strategy", {}).get("volume_signal", {})
        # sigmoid 陡峭度：k=8 时 BVR=0.65 → P(Up)≈0.75；k=10 更激进
        self.sigmoid_k: float = vol_cfg.get("sigmoid_k", 8.0)
        # 量能动量在复合得分中的权重
        self.momentum_weight: float = vol_cfg.get("momentum_weight", 0.30)
        # 最低有效窗口数（数据不足时不输出）
        self.min_windows: int = vol_cfg.get("min_windows", 2)

    def estimate(self, btc_feed: BtcFeed) -> Optional[VolumeEstimate]:
        """
        计算量能方向估计。

        Returns:
            VolumeEstimate，数据不足时返回 None。
        """
        # 采集各窗口 BVR
        bvr_by_sec: dict[int, float] = {}
        for sec, _ in self._WINDOWS:
            val = btc_feed.buy_vol_ratio(sec)
            if val is not None:
                bvr_by_sec[sec] = val

        if len(bvr_by_sec) < self.min_windows:
            return None

        # 多窗口加权买压（归一化权重）
        total_w = sum(w for sec, w in self._WINDOWS if sec in bvr_by_sec)
        buy_pressure = sum(
            bvr_by_sec[sec] * w
            for sec, w in self._WINDOWS
            if sec in bvr_by_sec
        ) / total_w

        # 量能动量：5s 相对 60s 的偏差（正值 = 买压加速）
        vol_momentum = 0.0
        if 5 in bvr_by_sec and 60 in bvr_by_sec:
            vol_momentum = bvr_by_sec[5] - bvr_by_sec[60]
        elif 5 in bvr_by_sec and 15 in bvr_by_sec:
            vol_momentum = bvr_by_sec[5] - bvr_by_sec[15]

        # 复合得分（中性=0.5）
        composite = buy_pressure + self.momentum_weight * vol_momentum
        composite = max(0.0, min(1.0, composite))

        # sigmoid 映射 → P(Up)
        p_up = 1.0 / (1.0 + math.exp(-self.sigmoid_k * (composite - 0.5)))
        p_up = max(0.05, min(0.95, p_up))

        # 置信度：数据覆盖率 × 信号强度 × 窗口一致性
        coverage = len(bvr_by_sec) / len(self._WINDOWS)
        # 偏离 0.5 超过 0.10 才算有效信号，超过 0.20 为强信号
        signal_strength = min(1.0, abs(composite - 0.5) / 0.10)

        # 窗口一致性检测：5s/15s/60s BVR 互相打架时降低置信度
        # 复盘（2026-05-02 09:16）：BVR翻转幅度 0.96-1.00 高频出现，
        # S5 在 5s 卖压主导 + 60s 买压主导矛盾态下输出"满信心 DOWN"，
        # 导致 100% bayesian_flip 闪退 + 大额 reversal_stop 亏损。
        # 例：5s=0.15, 60s=0.89 → std≈0.37 → window_agreement≈0.26 → conf 大幅降低
        bvr_values = list(bvr_by_sec.values())
        if len(bvr_values) >= 2:
            bvr_mean = sum(bvr_values) / len(bvr_values)
            bvr_var = sum((x - bvr_mean) ** 2 for x in bvr_values) / len(bvr_values)
            bvr_std = math.sqrt(bvr_var)
            # std=0 → 完全一致 → factor=1.0；std≥0.5 → 极度分歧 → factor=0
            window_agreement = max(0.0, 1.0 - bvr_std * 2.0)
        else:
            window_agreement = 0.5  # 单窗口数据不可靠

        confidence = coverage * (0.4 + 0.6 * signal_strength) * window_agreement

        logger.info(
            f"[VolumeSignal] pressure={buy_pressure:.3f} momentum={vol_momentum:+.3f} "
            f"composite={composite:.3f} p_up={p_up:.3f} conf={confidence:.2f} "
            f"windows={list(bvr_by_sec.keys())}"
        )

        return VolumeEstimate(
            p_up=p_up,
            buy_pressure=buy_pressure,
            vol_momentum=vol_momentum,
            confidence=confidence,
        )
