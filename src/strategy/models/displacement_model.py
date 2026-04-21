"""
M4: 位移锁定模型

原理：
  BTC 在窗口内移动了 X%，它在剩余 T 秒内完全反转的概率有多大？
  基于历史实测数据（148个市场/3600+条 DIAG），建立分层阈值：

  实测准确率矩阵（CL位移 × 剩余时间）：
    位移       T>180s   T≤120s   T≤90s   T≤60s   T≤30s
    >0.20%     100%      97%      96%     100%    100%
    0.10-0.20%  82%      93%      96%      96%    100%
    0.05-0.10%  77%      78%      81%      91%     94%
    <0.05%      51-63%   46-85%   61-83%   58-77%  67-71%  ← 不可靠，跳过

  设计原则：
    - 越晚激活要求越低的位移门槛
    - T>180s 只有 >0.15% 才可靠（82%+）
    - T≤120s 只要 >0.10% 即可（93%+）
    - T≤90s 与 Chainlink 互补（CL≠位移方向时用本模型验证）

适用场景：
  - 全时段，但越晚越准确
  - Chainlink 无法激活时的备用（CL 数据缺失或 cl_disp 过小）
  - OBI 无方向信号时的方向补充

注意：
  - 使用 CL 价格（不是交易所价格）作为位移基准，与结算一致
  - 小位移（<0.05%）不出信号，noise 太多
"""

import logging
import math

from src.strategy.base_model import BaseSignalModel, ModelSignal

logger = logging.getLogger(__name__)

# 分层阈值表：{(T上限, 位移下限): 历史准确率}
# 越精确的桶优先匹配
TIERED_THRESHOLDS = [
    # (max_T, min_disp_pct, hist_accuracy)
    (30,  0.10, 1.00),   # T≤30s, disp>0.10%: 100%
    (30,  0.05, 0.94),   # T≤30s, disp>0.05%: 94%
    (60,  0.10, 0.96),   # T≤60s, disp>0.10%: 96%
    (60,  0.05, 0.91),   # T≤60s, disp>0.05%: 91%
    (90,  0.10, 0.96),   # T≤90s, disp>0.10%: 96%
    (90,  0.05, 0.81),   # T≤90s, disp>0.05%: 81%
    (120, 0.10, 0.93),   # T≤120s, disp>0.10%: 93%
    (120, 0.08, 0.85),   # T≤120s, disp>0.08%: ~85%（插值）
    (180, 0.10, 0.94),   # T≤180s, disp>0.10%: 94%
    (180, 0.08, 0.85),   # T≤180s, disp>0.08%: ~85%
    (300, 0.15, 0.82),   # T≤300s, disp>0.15%: 82%
    (300, 0.20, 1.00),   # T≤300s, disp>0.20%: 100%（实测样本少，保守）
]


class DisplacementModel(BaseSignalModel):
    """位移锁定模型 — 基于历史实测分层阈值"""

    name = "displacement"

    def __init__(self, config: dict):
        cfg = config.get("signal_models", {}).get("displacement", {})
        self.enabled = cfg.get("enabled", False)
        self.min_hist_accuracy = cfg.get("min_hist_accuracy", 0.82)  # 历史准确率下限
        self.min_edge = cfg.get("min_edge", 0.04)
        self.max_active_window_s = cfg.get("max_active_window_s", 300)  # 最早 5min 前激活

    def is_ready(self, market, btc_feed, orderbook) -> bool:
        if not self.enabled:
            return False
        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        return 5 < t <= self.max_active_window_s and market.start_price > 0

    def _lookup_tier(self, t: float, disp_pct: float):
        """查找最精确的匹配层级，返回 (hist_accuracy) 或 None"""
        # 按 T 从小到大排序，找最窄匹配
        for max_t, min_disp, hist_acc in sorted(TIERED_THRESHOLDS, key=lambda x: (x[0], -x[1])):
            if t <= max_t and disp_pct >= min_disp and hist_acc >= self.min_hist_accuracy:
                return hist_acc
        return None

    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        if not self.is_ready(market, btc_feed, orderbook):
            return self.none_signal("disabled or outside active window")

        t = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 0))
        start_price = market.start_price

        # 优先使用 CL 价格（与结算一致）
        cl_feed = getattr(self, "_cl_feed", None)
        if cl_feed:
            cl_price = cl_feed.get_price()
        else:
            cl_price = None

        # Fallback: 用 btc_feed 当前价格
        current_price = cl_price or (btc_feed.get_price() if btc_feed else None)
        if not current_price or current_price <= 0:
            return self.none_signal("no price data")

        disp_raw = current_price - start_price
        disp_pct = abs(disp_raw) / start_price * 100

        hist_acc = self._lookup_tier(t, disp_pct)
        if hist_acc is None:
            return self.none_signal(f"below threshold: disp={disp_pct:.4f}% T={t:.0f}s")

        direction = "UP" if disp_raw > 0 else "DOWN"
        mid_up = getattr(market, "mid_up", 0.5)

        # P(correct direction) = hist_acc
        # 转换为 P(Up)
        if direction == "UP":
            p_up = hist_acc
            edge = p_up - mid_up
        else:
            p_up = 1.0 - hist_acc
            edge = (1.0 - p_up) - (1.0 - mid_up)

        edge = abs(edge)

        if edge < self.min_edge:
            return self.none_signal(f"edge too small: {edge:.4f}")

        # 置信度：直接使用历史准确率
        # 修复：tier 系统已验证该 (T, disp) 组合的准确率，disp/0.15 惩罚因子是双重过滤
        # 旧公式: (hist_acc-0.5)*2 * (disp/0.15) → disp=0.07% 时 conf=0.40，永远不到 0.65
        # 新公式: hist_acc 本身就是置信度，94% hist_acc → conf=0.94
        confidence = min(hist_acc, 1.0)

        logger.info(
            f"[DisplacementModel] {direction} disp={disp_pct:.4f}% "
            f"hist_acc={hist_acc:.0%} edge={edge:.4f} conf={confidence:.2f} "
            f"T={t:.0f}s 市场={market.market_id}"
        )

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=edge,
            confidence=confidence,
            fair_value_up=p_up,
            metadata={
                "displacement_pct": disp_pct,
                "displacement_raw": disp_raw,
                "hist_accuracy": hist_acc,
                "time_remaining_s": t,
                "price_used": "CL" if cl_price else "exchange",
            },
        )

    def set_chainlink_feed(self, feed) -> None:
        self._cl_feed = feed
