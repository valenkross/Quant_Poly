"""
BTC 微结构信号模型

基于 BTC 现货交易 tick 数据提取 6 个特征，通过自适应权重组合生成交易信号。
核心优势（相比旧的对数正态模型）：
  1. 延迟套利 — BTC 现货变动后 Polymarket 有 5-30s 滞后
  2. 动量预测 — BTC 短周期正自相关（非随机游走）
  3. 波动率切换 — 趋势/震荡行情自动切换权重

特征列表：
  F1 动量得分       — 多窗口价格动量 z-score
  F2 加速度         — 动量的一阶导（趋势加速/减速）
  F3 波动率比       — 短期 vol / 长期 vol（体制检测）
  F4 Tick 失衡      — 上涨 tick vs 下跌 tick 比例
  F5 位移 z-score   — 当前价相对开盘价的标准化偏移
  F6 Polymarket 滞后 — 我们的估值 vs 市场中间价
"""

import logging
import math
from dataclasses import dataclass
from typing import Optional

from scipy.stats import norm

from src.data.btc_feed import BtcFeed

logger = logging.getLogger(__name__)

SECONDS_PER_YEAR = 365 * 24 * 3600


@dataclass
class MicroFeatures:
    """微结构特征快照（用于调试/TUI 展示）。"""
    momentum: float = 0.0       # F1 [-1, 1]
    acceleration: float = 0.0   # F2 [-1, 1]
    vol_ratio: float = 1.0      # F3 (0, ∞)
    tick_imbalance: float = 0.0 # F4 [-1, 1]
    displacement_z: float = 0.0 # F5 z-score
    lag_signal: float = 0.0     # F6 [-1, 1]
    regime: str = "normal"      # "trending" / "ranging" / "normal"
    consensus: int = 0          # 方向一致的特征数
    raw_score: float = 0.0      # 组合原始得分


class MicrostructureModel:
    """
    BTC 微结构信号引擎。
    从 BtcFeed 的 tick 数据提取特征，输出：
      - fair_value_up: 我们估算的 P(Up)
      - edge: fair_value_up - market_mid_up
      - features: 特征快照
    """

    def __init__(self, config: dict):
        micro_cfg = config["strategy"].get("microstructure", {})
        self.enabled = micro_cfg.get("enabled", True)

        # 动量窗口
        self.momentum_windows = micro_cfg.get("momentum_windows", [5, 15, 60])
        self.tick_imb_window = micro_cfg.get("tick_imbalance_window_s", 30)

        # 波动率检测
        self.vol_short_s = micro_cfg.get("vol_ratio_short_s", 30)
        self.vol_long_s = micro_cfg.get("vol_ratio_long_s", 300)
        self.trending_threshold = micro_cfg.get("trending_vol_ratio", 1.5)
        self.ranging_threshold = micro_cfg.get("ranging_vol_ratio", 0.7)
        # 6-30 修regime CRITICAL bug: 真趋势阈值(trend_z=|真趋势斜率|/期望波动 > 此=真方向趋势)
        self.trend_z_enter = micro_cfg.get("trend_z_enter", 1.0)
        self.extreme_vol_ratio = micro_cfg.get("max_vol_ratio", 3.0)

        # 组合参数
        self.drift_coeff = micro_cfg.get("drift_coefficient", 0.5)
        self.sigmoid_k = micro_cfg.get("sigmoid_steepness", 3.0)
        self.min_consensus = micro_cfg.get("min_consensus", 2)
        self.max_disp_z = micro_cfg.get("max_displacement_z", 3.0)
        self.max_spread = micro_cfg.get("max_spread", 0.06)

        # 年化波动率 fallback
        self.vol_fallback = config["strategy"].get("vol_fallback", 0.80)

        # 体制迟滞（防抖动）
        self._last_regime = "normal"

    # ------------------------------------------------------------------
    # 特征计算
    # ------------------------------------------------------------------
    def _momentum_score(self, btc_feed: BtcFeed) -> float:
        """
        F1: 多窗口动量 z-score 组合。
        三个窗口一致方向时信号最强。
        返回 [-1, 1]。
        """
        changes = []
        for window_s in self.momentum_windows:
            pct = btc_feed.price_change_pct(window_s)
            if pct is not None:
                changes.append(pct)
            else:
                changes.append(0.0)

        if all(c == 0 for c in changes):
            return 0.0

        # 用最近 5 分钟的波动率做 z-score 归一化
        vol_short = btc_feed.get_volatility_short(300)
        if vol_short is None or vol_short <= 0:
            vol_short = self.vol_fallback

        # 期望 5s/15s/60s 的标准差（年化 vol → 秒级 std）
        scores = []
        weights = [0.5, 0.3, 0.2]
        for pct, window_s, w in zip(changes, self.momentum_windows, weights):
            expected_std_pct = vol_short * math.sqrt(window_s / SECONDS_PER_YEAR) * 100
            if expected_std_pct > 0:
                z = pct / expected_std_pct
                z_clipped = max(-3.0, min(3.0, z))
                scores.append(w * z_clipped / 3.0)  # 归一化到 [-1, 1] 范围
            else:
                scores.append(0.0)

        raw = sum(scores)

        # 一致性加成：三窗口方向一致时放大
        signs = [1 if c > 0 else (-1 if c < 0 else 0) for c in changes]
        nonzero_signs = [s for s in signs if s != 0]
        if len(nonzero_signs) >= 2 and all(s == nonzero_signs[0] for s in nonzero_signs):
            raw *= 1.3  # 30% 加成

        return max(-1.0, min(1.0, raw))

    def _acceleration(self, btc_feed: BtcFeed) -> float:
        """
        F2: 价格加速度（动量的变化率）。
        P3-1 (8-06): 改用更长窗口 + 多点采样平均，减少噪声。
        原实现仅比较 5s vs 10s 差分，单笔 tick 即可主导。
        新实现: 比较 10s 窗口 vs 前一个 10s 窗口，并取多个窗口对平均。
        返回 [-1, 1]。
        """
        # 多窗口对加速度估计: [recent_window, prev_window]
        # (10s vs 前10s), (15s vs 前15s), (20s vs 前20s)
        accel_estimates = []
        for half_s in [10, 15, 20]:
            mom_recent = btc_feed.price_change_pct(half_s)
            mom_full = btc_feed.price_change_pct(half_s * 2)
            if mom_recent is None or mom_full is None:
                continue
            mom_prev = mom_full - mom_recent  # 前一个 half_s 窗口的涨幅
            accel_estimates.append(mom_recent - mom_prev)

        if not accel_estimates:
            return 0.0

        # 多窗口平均（减少单窗口噪声）
        accel = sum(accel_estimates) / len(accel_estimates)

        # 归一化（用 30s 波动率做参考）
        vol_short = btc_feed.get_volatility_short(60)
        if vol_short and vol_short > 0:
            expected_std = vol_short * math.sqrt(15 / SECONDS_PER_YEAR) * 100
            if expected_std > 0:
                z = accel / expected_std
                return max(-1.0, min(1.0, z / 3.0))

        return max(-1.0, min(1.0, accel * 50))  # 粗糙归一化

    def _vol_regime(self, btc_feed: BtcFeed) -> tuple[float, str]:
        """
        F3: 波动活跃度(vol_ratio) + 真趋势体制判断。
        返回 (vol_ratio, regime_str)。

        6-30 修 CRITICAL bug: 原实现用 vol_ratio(短vol/长vol=波动加速)当"趋势"代理, 但
        波动放大 ≠ 方向趋势 —— 闪崩/剧烈双向震荡也会 vol_ratio 高 → 误判 trending(在最不该
        加动量权重时加); 缓慢单边趋势 vol_ratio≈1 → 判 normal 漏掉。现改用 trend_slope_pct
        (量能加权WLS斜率=真方向趋势), trend_z = |方向斜率| / 期望随机波动:
          trend_z > z_enter  → 方向性移动超过随机波动预期 = 真趋势(trending)
          vol活跃 但 trend_z 低 → 有波动无方向 = 震荡(ranging)
        vol_ratio 保留但仅表"活跃度", 不再当趋势。
        """
        vol_short = btc_feed.get_volatility_short(self.vol_short_s)
        vol_long = btc_feed.get_volatility_short(self.vol_long_s)

        # 冷启动/重连: vol 未就绪 → 保持上一体制(6-30: 加日志, 原来静默)
        if vol_short is None or vol_short <= 0 or vol_long is None or vol_long <= 0:
            logger.debug(
                f"vol 数据不足(short={vol_short}, long={vol_long}), regime 保持 {self._last_regime}"
            )
            return 1.0, self._last_regime

        ratio = vol_short / vol_long  # 波动活跃度(短vs长), 不是趋势

        # 真趋势度量: 量能加权斜率(方向性%) 相对 该窗口期望随机波动 归一化
        slope = btc_feed.trend_slope_pct(self.vol_long_s)
        exp_move = vol_long * math.sqrt(self.vol_long_s / SECONDS_PER_YEAR) * 100  # 期望|移动|%
        trend_z = (abs(slope) / exp_move) if (slope is not None and exp_move > 0) else 0.0

        # 迟滞: trending 进门需 z>z_enter, 留门放宽到 ×0.7(防抖)
        if self._last_regime == "trending":
            if trend_z > self.trend_z_enter * 0.7:
                regime = "trending"
            elif ratio > self.trending_threshold and trend_z < 0.5:
                regime = "ranging"
            else:
                regime = "normal"
        else:
            if trend_z > self.trend_z_enter:
                regime = "trending"
            elif ratio > self.trending_threshold and trend_z < 0.5:
                # 波动活跃(短vol远高于长vol)但方向性弱 = 剧烈震荡
                regime = "ranging"
            else:
                regime = "normal"

        self._last_regime = regime
        return ratio, regime

    def _tick_imbalance(self, btc_feed: BtcFeed) -> float:
        """F4: Tick 方向失衡 [-1, 1]。"""
        return btc_feed.get_tick_imbalance(self.tick_imb_window)

    def _displacement_z(
        self,
        current_price: float,
        start_price: float,
        vol_annual: float,
        time_remaining_s: float,
    ) -> float:
        """
        F5: 当前价格相对开盘价的标准化位移。
        z = ln(S/S0) / (σ√T_remaining)
        """
        if start_price <= 0 or current_price <= 0 or time_remaining_s <= 0:
            return 0.0
        vol = vol_annual if vol_annual > 0 else self.vol_fallback
        T = max(time_remaining_s, 5.0) / SECONDS_PER_YEAR
        denom = vol * math.sqrt(T)
        if denom <= 0:
            return 0.0
        return math.log(current_price / start_price) / denom

    def _lag_signal(
        self, implied_p_up: float, market_mid_up: float, btc_feed: BtcFeed
    ) -> float:
        """
        F6: Polymarket 滞后信号。
        衡量的是"最近 BTC 价格变动是否已被 Polymarket 市场定价"。
        仅在 BTC 最近 30s 有显著变动时才产生信号。

        逻辑：
          1. 计算 BTC 最近 30s 的涨跌幅（原始动量方向）
          2. 计算 Polymarket 市价 vs 我们估值的差距
          3. 只在两者同向时才输出信号（确认滞后存在）
          4. 用 BTC 移动幅度做归一化（而非固定 0.10）

        返回 [-1, 1]，0 表示无滞后。
        """
        if market_mid_up <= 0 or market_mid_up >= 1:
            return 0.0

        # BTC 最近 30s 的涨跌幅
        btc_chg = btc_feed.price_change_pct(30)
        if btc_chg is None or abs(btc_chg) < 0.01:
            return 0.0  # BTC 没有显著移动，无滞后可言

        gap = implied_p_up - market_mid_up

        # 方向一致性：BTC 涨 + gap>0 = 市场还没跟上涨; BTC 跌 + gap<0 同理
        if (btc_chg > 0 and gap <= 0) or (btc_chg < 0 and gap >= 0):
            return 0.0  # 市场已经跟上或过度反应

        # 归一化: 用 spread 大小做参考（合理 lag 应在 1-5 cents）
        # 0.05 的差距 → ±1.0
        normed = gap / 0.05
        return max(-1.0, min(1.0, normed))

    # ------------------------------------------------------------------
    # 信号组合
    # ------------------------------------------------------------------
    def compute_signal(
        self,
        current_price: float,
        start_price: float,
        time_remaining_s: float,
        btc_feed: BtcFeed,
        market_mid_up: float,
    ) -> tuple[float, float, MicroFeatures]:
        """
        计算微结构信号。

        返回:
          fair_value_up: 我们估算的 P(Up) ∈ [0.01, 0.99]
          edge: fair_value_up - market_mid_up
          features: 特征快照

        数据不足时返回 (0.5, 0.0, features)，由调用方决定 fallback。
        """
        features = MicroFeatures()

        # 数据不足检查：至少需要 60s 数据和 50 个 tick
        ticks_60s = btc_feed.get_prices_window(60)
        tick_count = len(btc_feed.get_prices_window(300))
        if tick_count < 50 or len(ticks_60s) < 20:
            logger.debug(f"微结构数据不足: 5min={tick_count}, 1min={len(ticks_60s)}，使用 fallback")
            return 0.5, 0.0, features

        # ====== 提取 6 个特征 ======
        vol_annual = btc_feed.get_volatility() or self.vol_fallback

        features.momentum = self._momentum_score(btc_feed)
        features.acceleration = self._acceleration(btc_feed)
        features.vol_ratio, features.regime = self._vol_regime(btc_feed)
        features.tick_imbalance = self._tick_imbalance(btc_feed)
        features.displacement_z = self._displacement_z(
            current_price, start_price, vol_annual, time_remaining_s
        )

        # F5 基础概率（对数正态）+ 动量漂移修正
        drift_adj = features.momentum * self.drift_coeff
        adjusted_z = features.displacement_z + drift_adj
        implied_p_up = float(norm.cdf(adjusted_z))

        features.lag_signal = self._lag_signal(implied_p_up, market_mid_up, btc_feed)

        # ====== 极端波动抑制 ======
        if features.vol_ratio > self.extreme_vol_ratio:
            logger.debug(f"极端波动 vol_ratio={features.vol_ratio:.2f}，信号抑制")
            return 0.5, 0.0, features

        # ====== 结果已定抑制 ======
        if abs(features.displacement_z) > self.max_disp_z:
            logger.debug(f"结果近乎确定 z={features.displacement_z:.2f}，不交易")
            return implied_p_up, 0.0, features

        # ====== 动量 vs 位移 交互分析 ======
        # 核心逻辑：
        #   动量和位移同方向 → 追趋势（高风险，可能反转）
        #   动量和位移反方向 → 均值回归（高价值机会）
        #   动量正 + 位移正 → BTC 涨了且还在涨（市场已定价）
        #   动量负 + 位移正 → BTC 在回落（可能回到开盘价 → DOWN 机会）
        mom_sign = 1 if features.momentum > 0.05 else (-1 if features.momentum < -0.05 else 0)
        disp_sign = 1 if features.displacement_z > 0.3 else (-1 if features.displacement_z < -0.3 else 0)
        is_mean_reversion = (mom_sign != 0 and disp_sign != 0 and mom_sign != disp_sign)
        is_trend_chasing = (mom_sign != 0 and disp_sign != 0 and mom_sign == disp_sign)

        # ====== 体制自适应权重 ======
        # 核心改进：降低 displacement 权重（市场已定价），提高动量权重
        if is_mean_reversion:
            # 均值回归机会 — 动量是主力信号（价格正在回归）
            w_mom, w_acc, w_tick, w_disp, w_lag = 0.40, 0.15, 0.20, 0.10, 0.15
        elif features.regime == "trending":
            w_mom, w_acc, w_tick, w_disp, w_lag = 0.35, 0.15, 0.20, 0.15, 0.15
        elif features.regime == "ranging":
            w_mom, w_acc, w_tick, w_disp, w_lag = 0.25, 0.10, 0.25, 0.20, 0.20
        else:
            w_mom, w_acc, w_tick, w_disp, w_lag = 0.30, 0.15, 0.20, 0.15, 0.20

        # 追趋势时大幅降低信心（市场已定价，追入风险高）
        confidence_mult = 1.0
        if is_trend_chasing and abs(features.displacement_z) > 1.0:
            confidence_mult = 0.5  # 半信号强度

        # ====== 方向一致性检查 ======
        directional = [
            features.momentum,
            features.acceleration,
            features.tick_imbalance,
            features.lag_signal,
        ]
        pos_count = sum(1 for d in directional if d > 0.05)
        neg_count = sum(1 for d in directional if d < -0.05)
        features.consensus = max(pos_count, neg_count)

        if features.consensus < self.min_consensus:
            logger.debug(
                f"特征不一致 consensus={features.consensus} < {self.min_consensus}，"
                f"mom={features.momentum:.3f} acc={features.acceleration:.3f} "
                f"tick={features.tick_imbalance:.3f} lag={features.lag_signal:.3f}"
            )
            return 0.5, 0.0, features

        # ====== 组合得分 ======
        # displacement 用 tanh 压缩避免极端 z 值主导
        disp_normed = math.tanh(features.displacement_z * 0.3)  # 进一步压缩

        raw_score = (
            w_mom * features.momentum
            + w_acc * features.acceleration
            + w_tick * features.tick_imbalance
            + w_disp * disp_normed
            + w_lag * features.lag_signal
        ) * confidence_mult

        features.raw_score = raw_score

        # Sigmoid → P(Up)
        fair_value_up = 1.0 / (1.0 + math.exp(-self.sigmoid_k * raw_score))
        fair_value_up = max(0.01, min(0.99, fair_value_up))

        edge = fair_value_up - market_mid_up

        return fair_value_up, edge, features
