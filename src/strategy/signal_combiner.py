"""
多弱信号组合引擎 (Multi-Signal Combination Engine)

基于 Roan 框架 (IR = IC × √N)：
  - 收集 N 个弱信号 (IC ~0.05)
  - 去相关：过滤高相关性信号对
  - 加权组合为单一概率估计
  - 信号多样性 > 单一信号强度

信号来源分 5 大类（Roan 分类）：
  1. 价格与动量 (Price & Momentum)
  2. 均值回归 (Mean Reversion)
  3. 波动率建模 (Volatility)
  4. 因子信号 (Factors)
  5. 微观结构 (Microstructure)

设计原则：
  - 每个信号输出标准化为 [-1, +1]（+1 = 强 UP，-1 = 强 DOWN）
  - 信号分组，组内取最强信号（去相关）
  - 组间加权平均 → 综合分数
  - 综合分数 → 概率映射 → P(Up)
"""

import logging
import math
from dataclasses import dataclass, field
from typing import Optional

from src.data.btc_feed import BtcFeed
from src.data.orderbook import OrderbookManager
from src.discovery.market_scanner import Market
from src.strategy.obi import OBISignal

logger = logging.getLogger(__name__)


@dataclass
class WeakSignal:
    """单个弱信号"""
    name: str
    category: str       # "momentum", "reversion", "volatility", "factor", "microstructure"
    value: float         # ∈ [-1, +1]，+1 = UP, -1 = DOWN
    strength: float      # 信号强度/置信度 [0, 1]


@dataclass
class CombinedEstimate:
    """组合信号估计结果"""
    p_up: float                 # 综合估计的 P(Up)
    composite_score: float      # 综合分数 ∈ [-1, 1]
    n_signals: int              # 参与信号数
    n_effective: int            # 去相关后有效信号数
    category_scores: dict       # 各类别分数
    confidence: float           # 组合置信度
    signals: list[WeakSignal] = field(default_factory=list)


class SignalCombiner:
    """
    多弱信号组合引擎。

    收集来自不同来源的弱信号，去相关后加权组合，
    输出综合 P(Up) 估计。

    与现有 SignalAggregator 的关系：
      - SignalAggregator 负责最终入场/退出决策
      - SignalCombiner 提供一个额外的概率估计
      - 两者的 P(Up) 在 SignalAggregator 中加权融合
    """

    def __init__(self, config: dict):
        combo_cfg = config.get("strategy", {}).get("signal_combiner", {})

        # 类别权重（Roan 框架 5 大类）
        self.category_weights = combo_cfg.get("category_weights", {
            "momentum": 0.25,
            "reversion": 0.20,
            "volatility": 0.15,
            "factor": 0.15,
            "microstructure": 0.25,
        })

        # OBI 计算器
        self.obi_signal = OBISignal(depth=5)

        # 信号阈值
        self.min_signals = combo_cfg.get("min_signals", 4)
        # sigmoid 映射参数
        self.sigmoid_scale = combo_cfg.get("sigmoid_scale", 3.0)

    def estimate(
        self,
        market: Market,
        btc_feed: BtcFeed,
        ob_manager: OrderbookManager,
    ) -> Optional[CombinedEstimate]:
        """
        收集所有可用信号，组合后输出 P(Up)。
        """
        current_price = btc_feed.get_price()
        if current_price is None:
            return None

        start_price = market.start_price if market.start_price > 0 else current_price
        time_remaining = market.seconds_remaining
        if time_remaining <= 0:
            return None

        # ====== 收集信号 ======
        signals: list[WeakSignal] = []

        # --- 1. 价格与动量 (Momentum) ---
        self._collect_momentum_signals(signals, btc_feed)

        # --- 2. 均值回归 (Reversion) ---
        self._collect_reversion_signals(signals, btc_feed, start_price, time_remaining)

        # --- 3. 波动率 (Volatility) ---
        self._collect_volatility_signals(signals, btc_feed)

        # --- 4. 因子信号 (Factor) ---
        self._collect_factor_signals(signals, btc_feed, start_price, current_price, time_remaining)

        # --- 5. 微观结构 (Microstructure) ---
        self._collect_microstructure_signals(signals, market, ob_manager, btc_feed)

        if len(signals) < self.min_signals:
            return None

        # ====== 去相关 + 组合 ======
        effective_signals = self._decorrelate(signals)
        composite_score, category_scores = self._combine(effective_signals)

        # ====== 映射到概率 ======
        p_up = self._score_to_probability(composite_score)

        # ====== 置信度 ======
        confidence = self._compute_confidence(effective_signals, category_scores)

        return CombinedEstimate(
            p_up=p_up,
            composite_score=composite_score,
            n_signals=len(signals),
            n_effective=len(effective_signals),
            category_scores=category_scores,
            confidence=confidence,
            signals=effective_signals,
        )

    # ------------------------------------------------------------------
    # 信号收集器
    # ------------------------------------------------------------------

    def _collect_momentum_signals(self, signals: list, btc_feed: BtcFeed):
        """价格动量信号（多时间窗口）。"""
        windows = [
            ("mom_5s", 5),
            ("mom_15s", 15),
            ("mom_30s", 30),
            ("mom_60s", 60),
            ("mom_120s", 120),
        ]
        for name, sec in windows:
            chg = btc_feed.price_change_pct(sec)
            if chg is not None:
                # 归一化：0.1% BTC 变动 → ±1.0
                val = max(-1.0, min(1.0, chg / 0.10))
                strength = min(1.0, abs(chg) / 0.05)
                signals.append(WeakSignal(
                    name=name, category="momentum",
                    value=val, strength=strength,
                ))

        # 动量加速度：15s 动量 vs 60s 动量
        chg_15 = btc_feed.price_change_pct(15)
        chg_60 = btc_feed.price_change_pct(60)
        if chg_15 is not None and chg_60 is not None:
            accel = chg_15 - chg_60 / 4  # 15s rate vs 60s rate
            val = max(-1.0, min(1.0, accel / 0.05))
            signals.append(WeakSignal(
                name="acceleration", category="momentum",
                value=val, strength=min(1.0, abs(accel) / 0.03),
            ))

    def _collect_reversion_signals(
        self, signals: list, btc_feed: BtcFeed,
        start_price: float, time_remaining: float,
    ):
        """均值回归信号。"""
        current = btc_feed.get_price()
        if current is None or start_price <= 0:
            return

        # 位移百分比（距开盘价）
        disp_pct = (current - start_price) / start_price * 100

        # 均值回归期望：大位移后倾向回归
        # 负号 = 反向信号（偏离越大，回归概率越高）
        if abs(disp_pct) > 0.02:
            reversion_strength = min(1.0, abs(disp_pct) / 0.15)
            # 方向：偏离方向的反方向（回归力）
            reversion_val = max(-1.0, min(1.0, -disp_pct / 0.10))
            signals.append(WeakSignal(
                name="displacement_reversion", category="reversion",
                value=reversion_val, strength=reversion_strength * 0.5,  # 弱信号
            ))

        # 时间加权位移：越接近结算，位移越有意义（越不可能回归）
        time_weight = max(0.0, 1.0 - time_remaining / 300.0)  # 5min = 300s
        if abs(disp_pct) > 0.01:
            # 正向信号：时间越少 + 位移越大 → 当前方向越可能胜出
            trend_val = max(-1.0, min(1.0, disp_pct / 0.08))
            signals.append(WeakSignal(
                name="time_weighted_trend", category="reversion",
                value=trend_val, strength=time_weight * min(1.0, abs(disp_pct) / 0.05),
            ))

    def _collect_volatility_signals(self, signals: list, btc_feed: BtcFeed):
        """波动率信号。"""
        vol_short = btc_feed.get_volatility_short(30)
        vol_long = btc_feed.get_volatility_short(300)

        if vol_short is not None and vol_long is not None and vol_long > 0:
            vol_ratio = vol_short / vol_long

            # 波动率扩张：短期 vol > 长期 vol → 趋势可能在形成
            # 高 vol_ratio → 趋势环境（动量信号更可靠）
            # 低 vol_ratio → 均值回归环境
            if vol_ratio > 1.5:
                signals.append(WeakSignal(
                    name="vol_expansion", category="volatility",
                    value=0.0,  # 方向中性（只影响置信度）
                    strength=min(1.0, (vol_ratio - 1.0) / 2.0),
                ))
            elif vol_ratio < 0.7:
                signals.append(WeakSignal(
                    name="vol_contraction", category="volatility",
                    value=0.0,
                    strength=min(1.0, (1.0 - vol_ratio) / 0.5),
                ))

        # 实现波动率水平（高 vol = 不确定性大 → P(Up) 应更接近 0.5）
        vol_annual = btc_feed.get_volatility()
        if vol_annual is not None:
            # 低波动 (<40%) → 当前趋势更可靠
            # 高波动 (>100%) → 任何方向都可能翻转
            vol_signal = max(-1.0, min(1.0, (0.70 - vol_annual) / 0.50))
            signals.append(WeakSignal(
                name="vol_level", category="volatility",
                value=0.0,  # 方向中性
                strength=abs(vol_signal) * 0.5,
            ))

    def _collect_factor_signals(
        self, signals: list, btc_feed: BtcFeed,
        start_price: float, current_price: float, time_remaining: float,
    ):
        """因子信号（Carry、Value）。"""
        if start_price <= 0 or current_price <= 0:
            return

        # Carry 信号：如果 BTC 已在 UP 方向，持续 carry 有正期望
        disp_pct = (current_price - start_price) / start_price * 100

        # 时间衰减因子：越接近结算，carry 越确定
        time_decay = max(0.0, 1.0 - time_remaining / 300.0)

        if abs(disp_pct) > 0.02:
            carry_val = max(-1.0, min(1.0, disp_pct / 0.10))
            signals.append(WeakSignal(
                name="carry", category="factor",
                value=carry_val,
                strength=time_decay * min(1.0, abs(disp_pct) / 0.05),
            ))

        # 多窗口动量一致性（趋势质量因子）
        chg_5 = btc_feed.price_change_pct(5)
        chg_15 = btc_feed.price_change_pct(15)
        chg_60 = btc_feed.price_change_pct(60)

        if chg_5 is not None and chg_15 is not None and chg_60 is not None:
            # 所有窗口同方向 → 高质量趋势
            same_dir = (
                (chg_5 > 0 and chg_15 > 0 and chg_60 > 0)
                or (chg_5 < 0 and chg_15 < 0 and chg_60 < 0)
            )
            if same_dir:
                direction = 1.0 if chg_5 > 0 else -1.0
                signals.append(WeakSignal(
                    name="trend_quality", category="factor",
                    value=direction * 0.6,
                    strength=0.7,
                ))

    def _collect_microstructure_signals(
        self, signals: list, market: Market,
        ob_manager: OrderbookManager, btc_feed: BtcFeed,
    ):
        """微观结构信号。"""
        # OBI（订单簿失衡）
        obi_raw = self.obi_signal.compute(
            market.token_id_up, market.token_id_down, ob_manager
        )
        if abs(obi_raw) > 0.05:
            signals.append(WeakSignal(
                name="obi", category="microstructure",
                value=max(-1.0, min(1.0, obi_raw)),
                strength=min(1.0, abs(obi_raw)),
            ))

        # Tick 失衡
        tick_imb = btc_feed.get_tick_imbalance(15)
        if abs(tick_imb) > 0.05:
            signals.append(WeakSignal(
                name="tick_imbalance", category="microstructure",
                value=max(-1.0, min(1.0, tick_imb)),
                strength=min(1.0, abs(tick_imb)),
            ))

        # Spread 动态
        book_up = ob_manager.get_book(market.token_id_up)
        if book_up and book_up.spread is not None:
            # 窄 spread → 做市商有信心 → 信号更可靠
            spread_signal = max(0.0, min(1.0, (0.06 - book_up.spread) / 0.05))
            signals.append(WeakSignal(
                name="spread_quality", category="microstructure",
                value=0.0,  # 方向中性
                strength=spread_signal,
            ))

        # 市场定价偏差（Polymarket mid vs 0.50 的偏离 = 市场观点）
        if book_up and book_up.mid_price is not None:
            market_view = (book_up.mid_price - 0.50) * 2  # ∈ [-1, 1]
            signals.append(WeakSignal(
                name="market_consensus", category="microstructure",
                value=max(-1.0, min(1.0, market_view)),
                strength=min(1.0, abs(market_view)),
            ))

    # ------------------------------------------------------------------
    # 去相关
    # ------------------------------------------------------------------

    def _decorrelate(self, signals: list[WeakSignal]) -> list[WeakSignal]:
        """
        组内去相关：每个 category 内，保留 strength 最高的前 N 个信号。

        Roan 框架要求：50 个相关信号提纯为 10-15 个有效独立信号。
        我们的简化版本：每类保留最多 3 个最强信号。
        """
        from collections import defaultdict

        by_category: dict[str, list[WeakSignal]] = defaultdict(list)
        for s in signals:
            by_category[s.category].append(s)

        effective = []
        max_per_category = 3

        for _cat, group in by_category.items():
            # 按 strength 降序排列
            group.sort(key=lambda s: -s.strength)
            effective.extend(group[:max_per_category])

        return effective

    # ------------------------------------------------------------------
    # 加权组合
    # ------------------------------------------------------------------

    def _combine(
        self, signals: list[WeakSignal]
    ) -> tuple[float, dict[str, float]]:
        """
        加权组合信号。

        1. 按类别分组，每组计算加权平均分
        2. 类别间按 category_weights 加权

        Returns:
            (composite_score ∈ [-1, 1], category_scores dict)
        """
        from collections import defaultdict

        cat_values: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for s in signals:
            if s.strength > 0:
                cat_values[s.category].append((s.value, s.strength))

        category_scores = {}
        for cat, values in cat_values.items():
            if not values:
                continue
            # strength 加权平均
            total_w = sum(w for _, w in values)
            if total_w > 0:
                weighted_avg = sum(v * w for v, w in values) / total_w
            else:
                weighted_avg = 0.0
            category_scores[cat] = weighted_avg

        # 跨类别加权
        composite = 0.0
        total_weight = 0.0
        for cat, score in category_scores.items():
            w = self.category_weights.get(cat, 0.1)
            composite += score * w
            total_weight += w

        if total_weight > 0:
            composite /= total_weight

        return max(-1.0, min(1.0, composite)), category_scores

    # ------------------------------------------------------------------
    # 概率映射
    # ------------------------------------------------------------------

    def _score_to_probability(self, score: float) -> float:
        """
        综合分数 → P(Up)。

        使用 sigmoid 映射：
          P(Up) = 1 / (1 + exp(-scale * score))

        scale 控制灵敏度：
          - scale=3 → score ±0.5 映射到 P(Up) ~0.82/0.18
          - scale=5 → score ±0.5 映射到 P(Up) ~0.92/0.08
        """
        return 1.0 / (1.0 + math.exp(-self.sigmoid_scale * score))

    # ------------------------------------------------------------------
    # 置信度
    # ------------------------------------------------------------------

    def _compute_confidence(
        self, signals: list[WeakSignal], category_scores: dict
    ) -> float:
        """
        组合置信度。

        基于 3 个维度：
          1. 信号数量（更多信号 → 更高置信度，IR = IC × √N）
          2. 信号一致性（多数信号同方向 → 高置信度）
          3. 类别覆盖度（覆盖更多类别 → 高置信度）
        """
        # 1. 信号数量因子
        n = len(signals)
        quantity_factor = min(1.0, n / 10.0)  # 10 个信号 → 满分

        # 2. 一致性因子
        directional = [s.value for s in signals if abs(s.value) > 0.1]
        if directional:
            positive = sum(1 for v in directional if v > 0)
            negative = len(directional) - positive
            agreement = abs(positive - negative) / len(directional)
        else:
            agreement = 0.0

        # 3. 类别覆盖度
        categories_present = len(category_scores)
        coverage = min(1.0, categories_present / 4.0)  # 4 类 → 满分

        confidence = (
            0.3 * quantity_factor
            + 0.4 * agreement
            + 0.3 * coverage
        )

        return max(0.1, min(1.0, confidence))
