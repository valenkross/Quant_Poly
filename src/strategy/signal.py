"""
信号聚合器 v4 — 多策略融合架构

策略来源：
  S1 (保留): Lognormal FV — 对数正态模型 P(Up)
  S2 (保留): 结构性剥削 — 检测 Polymarket 错价
  S3 (新增): Markov-MC — 非参数化蒙特卡洛路径模拟
  S4 (新增): 多弱信号组合 — IR = IC × √N (Roan 框架)

融合方式：
  final_p_up = w1 × Lognormal_FV
             + w2 × Markov_MC_P(Up)
             + w3 × SignalCombiner_P(Up)
  edge = final_p_up - market_ask_price
  （自动降权数据不足的策略）

退出信号：
  - 目标利润达成
  - 方向逆转止损
  - 时间到期锁利

仓位管理：修正 Kelly 准则，仓位随 edge × confidence 缩放
"""

import logging
import math
import time as _t_mod
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from scipy.stats import norm

from src.data.btc_feed import BtcFeed
from src.data.chainlink_feed import ChainlinkFeed
from src.data.orderbook import OrderbookManager
from src.discovery.market_scanner import Market
from src.execution.position_manager import Position
from src.strategy.obi import OBISignal
from src.strategy.volume_signal import VolumeSignal
# S3 MarkovMCEstimator + S4 SignalCombiner 已删除（May05 信号瘦身）

logger = logging.getLogger(__name__)

SECONDS_PER_YEAR = 365 * 24 * 3600


@dataclass
class Signal:
    market_id: str
    action: str              # "BUY", "SELL", "HOLD", "NONE"
    direction: str           # "UP", "DOWN", "NONE"
    edge: float              # 绝对 edge 强度 ∈ [0, 1]
    fair_value_up: float     # 模型估算的 P(Up)
    market_mid_up: float     # 市场 Up token 中间价
    obi_signal: float        # OBI 信号 ∈ [-1, 1]
    combined_score: float    # 综合得分（正 → UP，负 → DOWN）
    time_remaining_s: float
    vol: float
    kelly_size_usdc: float = 0.0    # Kelly 推荐仓位 (USDC)
    target_price: float = 0.0       # 建议入场/退出价格
    exit_reason: str = ""            # SELL: "target_hit", "stop_loss", "edge_gone", "time_exit"
    exit_ratio: float = 1.0          # SELL 比例（Homerun 阶梯 TP：0.5 = 平 50%，1.0 = 全平）
    strategy: str = ""               # "lag", "mean_reversion", "fallback"
    time_phase: str = ""
    confidence: float = 1.0          # 信心系数 [0, 1]
    ask_up: float = 0.0              # UP token 实时 ask 价（用于 GTC 定价）
    ask_dn: float = 0.0              # DOWN token 实时 ask 价（用于 GTC 定价）
    # Hold-to-Settle 实验标记（May16 方案 A）
    hold_to_settlement: bool = False
    # 信号源（May26 LSTM fallback entry）: "microstructure" / "lstm_fallback" / "ensemble"
    signal_source: str = "microstructure"
    # 模型版本 + T (May26 C: trades.csv 标签, 便于跨模型 EV 分析)
    model_version: str = ""
    model_temperature: float = 1.0


def kl_divergence_binary(p_mine: float, p_market: float) -> float:
    """KL divergence (bits) for binary outcome.
    May08 移植自 Dipper_pol Information Theory 文章。
    p_mine: 我方概率估计（fv_up 或 fv_dn）
    p_market: 市场价格（mid_up 或 mid_dn）
    Returns: bits of edge（信息量），跨价格区间一致的 edge 度量
    阈值参考：< 0.05 弱 edge / 0.10-0.20 真 edge / > 0.30 数学错"""
    p_mine = max(0.01, min(0.99, p_mine))
    p_market = max(0.01, min(0.99, p_market))
    q_mine = 1.0 - p_mine
    q_market = 1.0 - p_market
    return (p_mine * math.log2(p_mine / p_market)
            + q_mine * math.log2(q_mine / q_market))


def entropy_binary(p: float) -> float:
    """Shannon entropy (bits) for binary outcome.
    May08 P1.1 — Dipper_pol entropy collapse insider detector。
    p ≈ 0.5 → H ≈ 1 bit（最大不确定性）
    p ≈ 0/1 → H ≈ 0 bits（确定结果）
    dH/dt > 3σ 急降 = 信息量瞬间塌缩 = 知情交易者建仓"""
    p = max(0.01, min(0.99, p))
    q = 1.0 - p
    return -(p * math.log2(p) + q * math.log2(q))


class SignalAggregator:
    """
    结构性剥削信号引擎 v3。

    入场: fair_value vs market_price → 检测错价 → Kelly 仓位
    退出: 利润目标 / 止损 / edge 消失 / 时间到期
    """

    def __init__(self, config: dict):
        self.config = config
        strat = config["strategy"]
        self.base_min_edge = strat["min_edge"]

        # D_KL edge 配置（May08 — Dipper_pol Information Theory 移植）
        # 用 KL-divergence (bits) 替代百分比 edge 作为主过滤
        # 跨价格区间一致：mid≈0.5 时严格，mid≈0/1 时合理放宽
        # 文章推荐 0.10 bits（pro zone），先 0.05 保守起步
        _kl = strat.get("kl_edge", {})
        self.kl_edge_enabled = bool(_kl.get("enabled", False))
        self.kl_edge_min_bits = float(_kl.get("min_bits", 0.05))

        # Entropy Collapse Insider Alert 配置（May08 P1.1 — Dipper_pol）
        # 监控持仓 market H(p) 时间序列；dH/dt > k·σ 触发 insider 报警
        # 方向不利 → 强退（防 #2153676 类 informed flow 损失）
        _ec = strat.get("entropy_collapse", {})
        self.ec_enabled = bool(_ec.get("enabled", False))
        self.ec_sample_interval_s = float(_ec.get("sample_interval_s", 5.0))
        self.ec_baseline_window = int(_ec.get("baseline_window", 24))   # 24 × 5s = 2min
        self.ec_k_sigma = float(_ec.get("k_sigma", 3.0))
        self.ec_min_dH_abs = float(_ec.get("min_dH_abs", 0.02))         # 噪声门槛
        self.ec_unfavorable_exit = bool(_ec.get("unfavorable_exit", True))
        # 状态：{market_id: deque[(ts, H), ...]}
        self._entropy_hist: dict = {}
        self._entropy_last_alert_ts: dict = {}  # 防同 market 多次告警
        self._entropy_last_alert_dir: dict = {}  # May10 修复：存最近告警方向，供入场过滤
        # 入场过滤开关（May 12 验证: 4/4 反指 → 默认关闭，保留 compute_exit 持仓过滤）
        self._entropy_block_entry_enabled: bool = bool(_ec.get("entry_block_enabled", False))
        self._entropy_block_window_s: float = float(_ec.get("entry_block_window_s", 30.0))

        # Double Discount 配置（May07 — ridark_eth 77% 胜率策略移植）
        # 入场：mid ≤ fv × entry_pct 才 BUY；退出：mid ≥ fv × exit_target_pct 即卖
        _dd = strat.get("double_discount", {})
        self.dd_enabled = bool(_dd.get("enabled", False))
        self.dd_entry_pct = float(_dd.get("entry_pct", 0.5))
        self.dd_exit_target_pct = float(_dd.get("exit_target_pct", 0.9))

        # 波动率
        self.vol_fallback = strat.get("vol_fallback", 0.80)

        # OBI 辅助
        self.obi_signal = OBISignal(depth=5)
        self.obi_weight = strat.get("microstructure", {}).get("obi_weight", 0.20)

        # Spread 上限
        self.max_spread = strat.get("microstructure", {}).get("max_spread", 0.06)

        # S7: 时间窗口
        self.active_window_end_s = strat.get("active_window_end_s", 30)
        self.golden_start_s = strat.get("golden_zone_start_s", 240)
        self.golden_end_s = strat.get("golden_zone_end_s", 60)
        self.golden_edge_mult = strat.get("golden_zone_edge_mult", 0.7)
        self.early_edge_mult = strat.get("early_phase_edge_mult", 1.5)

        # S9: 时段调整
        self.session_adjustments = strat.get("session_adjustments", {})

        # 退出参数
        exec_cfg = config["execution"]
        self.exit_target_pct = exec_cfg.get("exit_target_pct", 0.15)
        self.exit_stop_pct = exec_cfg.get("exit_stop_loss_pct", 0.12)
        self.exit_min_edge = exec_cfg.get("exit_min_edge", 0.005)
        self.exit_time_s = exec_cfg.get("exit_time_s", 30)
        # 贝叶斯翻转止损：对手方向 edge 超过此值 → 后验已翻转 → 退出
        self.exit_bayesian_threshold = exec_cfg.get("exit_bayesian_flip_threshold", 0.05)
        # 入场后最小持仓时长（秒）— 避免 5-10 秒级闪退，给信号验证窗口
        self.bayesian_flip_min_hold_s = exec_cfg.get("bayesian_flip_min_hold_s", 30)
        # Bellman 超价退出：bid 超过公允价值此幅度时市场溢价收购 → 止盈
        self.bellman_overpriced_margin = exec_cfg.get("bellman_overpriced_margin", 0.06)
        # 临近结算亏损止损：T<90s 且 BTC 方向确认 且亏损超过此值 → 强制FAK（忽略spread）
        self.closing_loss_pct = exec_cfg.get("closing_loss_pct", 0.25)

        # Kelly 参数
        risk_cfg = config["risk"]
        self.kelly_fraction = risk_cfg.get("kelly_fraction", 0.25)
        self.min_order_usdc = exec_cfg.get("min_order_usdc", 5.0)
        self.max_order_usdc = risk_cfg.get("max_position_usdc", 50.0)

        # P0 风控加固（2026-05-03，借鉴 Homerun 但用 bid 不是 mid）
        # Hard SL: bid 跌穿 entry × (1 - threshold) 立即 IOC SELL
        # 6-21: hold-to-resolution 主开关。普通UP/DOWN仓全程hold到结算(跳过所有早退)。
        # 依据: 信号方向~60%真实准确率(Gamma), scalp早退把方向力毁成40-50%实现胜率(见project_live_launch_jun20)
        self.hold_to_resolution = exec_cfg.get("hold_to_resolution", False)
        hard_sl_cfg = risk_cfg.get("hard_bid_stop", {})
        self.hard_sl_enabled = hard_sl_cfg.get("enabled", True)
        self.hard_sl_threshold = hard_sl_cfg.get("threshold_pct", 0.04)
        self.hard_sl_activation_s = hard_sl_cfg.get("activation_seconds", 90)
        # Spike protection: 5s 滚动窗口内 bid 跌 > 8% 立即退（不受 activation 限制）
        # 防 informed flow / news / big seller 砸盘的 90s 自由下跌期
        self.spike_window_s = hard_sl_cfg.get("spike_window_seconds", 5)
        self.spike_drop_pct = hard_sl_cfg.get("spike_drop_pct", 0.08)
        # Medium-window SL（v4 NEW）: 30s 内跌 15% 立即退，救 5-30s 盲区
        self.medium_window_s = hard_sl_cfg.get("medium_window_seconds", 30)
        self.medium_drop_pct = hard_sl_cfg.get("medium_drop_pct", 0.15)
        # bid 历史缓存：market_id → [(timestamp, bid), ...]，按最长窗口自动清理
        self._bid_history: dict[str, list] = {}
        self._bid_history_max_age_s = max(self.spike_window_s, self.medium_window_s)
        # Force flatten: 临近结算强退（防 #2140420 SETTLE @0 类灾难）
        ff_cfg = risk_cfg.get("force_flatten", {})
        self.force_flatten_enabled = ff_cfg.get("enabled", True)
        self.force_flatten_5m_s = ff_cfg.get("min_5m_seconds", 30)
        self.force_flatten_15m_s = ff_cfg.get("min_15m_seconds", 75)
        self.force_flatten_max_profit_pct = ff_cfg.get("max_profit_pct", 0.01)
        # Underwater timeout: 持仓水下 > N 分钟 + 亏损 > X% → 强退
        uw_cfg = risk_cfg.get("underwater_timeout", {})
        self.uw_timeout_enabled = uw_cfg.get("enabled", True)
        self.uw_timeout_hold_s = uw_cfg.get("hold_seconds", 600)  # 10 min
        self.uw_timeout_loss_pct = uw_cfg.get("loss_pct", 0.08)   # -8%

        # 微结构过滤器参数
        micro_cfg = strat.get("microstructure", {})
        self.min_btc_move_pct = micro_cfg.get("min_btc_move_pct", 0.01)
        self.momentum_confirm_weight = micro_cfg.get("momentum_confirm_weight", 0.3)

        # 模型校准参数
        self.vol_floor = strat.get("vol_floor", 0.60)     # 年化 vol 下限（60%，略高于 BTC 典型实现 vol）
        self.fv_min = strat.get("fv_min", 0.05)           # FV 下限
        self.fv_max = strat.get("fv_max", 0.95)           # FV 上限
        # 市场一致性门槛：mid > 此值视为市场强方向信号
        self.market_consensus_threshold = strat.get("market_consensus_threshold", 0.65)
        # 最低置信度（v11: 0.70→0.60 — S5量能信号加入后confidence仅衡量价格质量，门槛适度放宽）
        self.min_confidence = strat.get("min_confidence", 0.60)
        # 低价入场严格过滤（入场价 < low_price_threshold 时需更强证据）
        self.low_price_threshold = strat.get("low_price_threshold", 0.50)
        self.low_price_min_confidence = strat.get("low_price_min_confidence", 0.85)
        self.low_price_min_disp = strat.get("low_price_min_disp", 0.10)

        # v9: 窗口内 mid 漂移封锁
        self.mid_drift_threshold = strat.get("mid_drift_threshold", 0.12)
        self._window_mid_anchor: dict[str, float] = {}  # market_id → 首次信号时的 mid_up

        # v8: 趋势感知过滤（防止逆势入场）
        trend_cfg = strat.get("trend_filter", {})
        self.trend_filter_enabled = trend_cfg.get("enabled", True)
        self.trend_lookback_s: list[float] = trend_cfg.get("lookback_s", [300, 600])
        self.trend_min_pct = trend_cfg.get("min_trend_pct", 0.05)
        self.counter_trend_edge_mult = trend_cfg.get("counter_trend_edge_mult", 1.8)
        # v8.1: 中期趋势硬阻断（15-30min）— 短期信号逆中期趋势时无条件拒绝入场
        # 动机：2012527复盘 — 短期做DOWN但BTC 15min整体上涨，崩盘-$4.72
        self.long_lookback_s: list[float] = trend_cfg.get("long_lookback_s", [900, 1800])
        self.long_trend_min_pct: float = trend_cfg.get("long_trend_min_pct", 0.10)
        # Chainlink 跳空预警阈值：BTC 3min 移动超过此比例 → 预防性退出
        self.cl_warn_pct: float = trend_cfg.get("cl_warning_pct", 0.35)

        # ====== 信号瘦身（May05）：S3 Markov + S4 SignalCombiner 已删除 ======
        # 数据驱动：横盘 7 连亏 0% WR 后复盘，多模型融合无收益且模糊根因
        # 保留 2 个核心：S1 Lognormal（无参 baseline）+ S5 VolumeSignal（量能方向）
        self.volume_signal = VolumeSignal(config)
        # 策略融合权重（瘦身后仅 S1+S5）
        fusion_cfg = strat.get("fusion", {})
        self.w_lognormal = fusion_cfg.get("w_lognormal", 0.30)  # S1 30%
        self.w_volume = fusion_cfg.get("w_volume", 0.70)        # S5 70%（核心）
        # 提前退出 spread 门槛：spread > 此值时禁止卖出（持仓到结算）
        self.exit_max_spread = strat.get("exit_max_spread", 0.12)

        # ====== Homerun 4-tier 止盈系统（May04 移植，替代 Bellman 退出）======
        homerun_cfg = exec_cfg.get("homerun_exit", {})
        self.homerun_enabled = homerun_cfg.get("enabled", True)
        self.homerun_tp_pct = float(homerun_cfg.get("tp_pct", 0.12))
        self.homerun_tp_step_ratio = float(homerun_cfg.get("tp_step_ratio", 0.50))
        self.homerun_trailing_arm_pct = float(homerun_cfg.get("trailing_arm_pct", 0.05))
        self.homerun_trailing_drawdown_pct = float(homerun_cfg.get("trailing_drawdown_pct", 0.02))
        self.homerun_floor_profit_pct = float(homerun_cfg.get("hedge_lock_min_profit_pct", 0.02))
        self.homerun_ev_reverse = float(homerun_cfg.get("bayes_ev_reverse", -0.05))
        self.homerun_ev_enhance = float(homerun_cfg.get("bayes_ev_enhance", 0.15))
        self.homerun_enhanced_sl_pct = float(homerun_cfg.get("enhanced_sl_pct", 0.03))
        self.homerun_enhanced_tp_pct = float(homerun_cfg.get("enhanced_tp_pct", 0.99))
        self.homerun_tp_cooldown_s = float(homerun_cfg.get("tp_cooldown_s", 3.0))
        # Diamond Hands 守门（May04 修复）
        self.homerun_dh_min_hold_s = float(homerun_cfg.get("dh_min_hold_s", 60.0))     # 入场后 N 秒内不触发
        self.homerun_dh_min_pnl_pct = float(homerun_cfg.get("dh_min_pnl_pct", 0.02))   # 浮盈 ≥ N% 才触发

        # ====== 狙击防御 (wuli238 防御手册) ======
        defense_cfg = strat.get("sniper_defense", {})
        # P0-a: 信号确认周期 — 连续 N 次方向一致才出信号
        self.signal_confirm_cycles = defense_cfg.get("signal_confirm_cycles", 2)
        self._confirm_direction: str = "NONE"   # 当前确认中的方向
        self._confirm_count: int = 0            # 连续确认计数
        self._confirm_market_id: str = ""       # 确认中的市场 ID

        # P0-b/c: Chainlink 偏差检测
        self.chainlink_divergence_warn = defense_cfg.get("chainlink_divergence_warn", 15.0)
        self.chainlink_divergence_kill = defense_cfg.get("chainlink_divergence_kill", 30.0)
        self.chainlink_direction_check = defense_cfg.get("chainlink_direction_check", True)
        self._chainlink_feed: Optional[ChainlinkFeed] = None  # 外部注入

        # ====== Token 级 OB 健康分（May04 信号质量优化 P1）======
        # 30s 内出现过 OB 不健康事件（staleness>5s 或 imbalance 极端 ≤0.02/≥0.98）的市场，
        # 信号置信度衰减；连续 ≥3 次直接信号置零。
        # 动机：#2146561 1min 内 13 次 OBI=1.000（一侧空），系统照常出信号。
        ob_health_cfg = strat.get("ob_health", {})
        self.ob_health_enabled = ob_health_cfg.get("enabled", True)
        self.ob_health_window_s = float(ob_health_cfg.get("window_s", 30.0))
        self.ob_health_stale_s = float(ob_health_cfg.get("stale_threshold_s", 5.0))
        self.ob_health_extreme_imb = float(ob_health_cfg.get("extreme_imbalance", 0.02))  # 0.02/0.98
        self.ob_health_degrade_mult = float(ob_health_cfg.get("degrade_multiplier", 0.5))
        self.ob_health_block_count = int(ob_health_cfg.get("block_event_count", 3))
        # market_id → deque[timestamp]（不健康事件）
        self._ob_health_events: dict[str, deque] = {}

        # LSTM v4 Fusion 占位（set_lstm_filter 注入后才真启用）
        self.lstm_filter = None
        self.feature_buffer = None
        self.lstm_shadow_mode: bool = True
        self.lstm_min_conf: float = 0.70
        self.lstm_enabled_flag: bool = False

        # LSTM Ensemble consensus (May 22 D1)：top-N secondary 模型方向投票
        self.lstm_ensemble = None
        self.lstm_consensus_min: int = 999  # 不可达，等价于关闭（set_lstm_ensemble 注入后启用）

        # Hold-to-Settle 实验配置（May16 方案 A）
        _hts = config.get("hold_to_settlement_experiment", {})
        self.hts_enabled: bool = bool(_hts.get("enabled", False))
        _hts_filters = _hts.get("filters", {})
        self.hts_require_dir: str = str(_hts_filters.get("require_direction", "DOWN")).upper()
        self.hts_min_conf: float = float(_hts_filters.get("min_lstm_conf", 0.75))
        self.hts_min_ask: float = float(_hts_filters.get("min_entry_ask", 0.55))

        # LSTM Fallback Entry (May26 A+C 方案)
        # 当微结构 action=NONE 时, 用 LSTM 高 conf 信号兜底入场, 标记 hold_to_settlement
        _lfe = config.get("lstm_fallback_entry", {})
        self.lfe_enabled: bool = bool(_lfe.get("enabled", False))
        self.lfe_min_conf: float = float(_lfe.get("min_conf", 0.70))
        self.lfe_max_ask: float = float(_lfe.get("max_ask", 0.75))
        self.lfe_min_ask: float = float(_lfe.get("min_ask", 0.10))
        # Edge filter: conf - ask - fee 必须 > min_edge (BE 平衡之上有正期望)
        self.lfe_min_edge: float = float(_lfe.get("min_edge", 0.05))

    def set_chainlink_feed(self, feed: ChainlinkFeed) -> None:
        """注入 Chainlink 喂价源（由 TradingEngine 在启动时调用）。"""
        self._chainlink_feed = feed

    def set_lstm_filter(self, lstm_filter, feature_buffer) -> None:
        """注入 LSTM v4 fusion 依赖（May12 Phase 0 影子模式，docs/lstm_fusion_design.md）。"""
        self.lstm_filter = lstm_filter
        self.feature_buffer = feature_buffer
        _cfg = self.config["strategy"].get("lstm_filter", {})
        self.lstm_shadow_mode = bool(_cfg.get("shadow_mode", True))
        self.lstm_min_conf = float(_cfg.get("min_conf", 0.70))
        # 8-09: chop gate 阈值配置化。原0.05%硬编码在磨底市拦截831次/15h导致零交易
        self.lstm_gate_chop_pct = float(_cfg.get("gate_chop_pct", 0.05))
        self.lstm_enabled_flag = bool(_cfg.get("enabled", False))
        if self.lstm_enabled_flag and lstm_filter is not None:
            logger.info(
                f"[LSTM] filter 已激活: shadow_mode={self.lstm_shadow_mode} "
                f"min_conf={self.lstm_min_conf} gate_chop_pct={self.lstm_gate_chop_pct}"
            )

    def set_lstm_ensemble(self, lstm_ensemble, consensus_min: int) -> None:
        """注入 ensemble secondary 模型 + consensus 最低同意数（May 22 D1）。"""
        self.lstm_ensemble = lstm_ensemble
        self.lstm_consensus_min = int(consensus_min)
        if lstm_ensemble is not None:
            logger.info(
                f"[Ensemble] consensus gate 已激活: N={lstm_ensemble.n_models} "
                f"min_agree={self.lstm_consensus_min} (含 primary)"
            )

    # ------------------------------------------------------------------
    # Token 级 OB 健康分（May04 信号质量优化 P1）
    # ------------------------------------------------------------------
    def _ob_health_multiplier(
        self,
        market: "Market",
        ob_manager: OrderbookManager,
    ) -> float:
        """
        基于市场两侧 token 的 OB 健康度返回 confidence 乘数。

        不健康判定（任一即可）：
          - book 不存在或 last_update 为 0
          - book 数据陈旧（now - last_update > stale_threshold_s）
          - book.imbalance(5) 极端（≤ extreme_imb 或 ≥ 1 - extreme_imb）— 一侧深度枯竭

        统计 30s 滚动窗口内的不健康事件数：
          - 0 次 → 1.0（正常）
          - 1-2 次 → degrade_multiplier（默认 0.5，衰减置信度）
          - ≥ block_count 次 → 0.0（直接置零，触发 min_confidence 拦截）
        """
        if not self.ob_health_enabled:
            return 1.0

        now = _t_mod.time()
        market_id = market.market_id
        events = self._ob_health_events.setdefault(market_id, deque())

        # 清理过期事件
        cutoff = now - self.ob_health_window_s
        while events and events[0] < cutoff:
            events.popleft()

        # 当前是否不健康
        is_unhealthy = False
        unhealthy_reason = ""
        for token_id, label in (
            (market.token_id_up, "UP"),
            (market.token_id_down, "DOWN"),
        ):
            book = ob_manager.get_book(token_id)
            if book is None:
                is_unhealthy = True
                unhealthy_reason = f"{label}_no_book"
                break
            if book.last_update <= 0:
                is_unhealthy = True
                unhealthy_reason = f"{label}_never_updated"
                break
            age = now - book.last_update
            if age > self.ob_health_stale_s:
                is_unhealthy = True
                unhealthy_reason = f"{label}_stale_{age:.1f}s"
                break
            try:
                imb = book.imbalance(depth=5)
            except Exception:
                imb = None
            if imb is not None and (
                imb <= self.ob_health_extreme_imb
                or imb >= (1.0 - self.ob_health_extreme_imb)
            ):
                is_unhealthy = True
                unhealthy_reason = f"{label}_imb_{imb:.3f}"
                break

        if is_unhealthy:
            events.append(now)

        n = len(events)
        if n >= self.ob_health_block_count:
            logger.info(
                f"⚠️ OB_HEALTH_BLOCK 市场={market_id[:16]} "
                f"30s内不健康事件={n} 最近原因={unhealthy_reason or 'n/a'} → conf×0"
            )
            return 0.0
        if n >= 1:
            logger.debug(
                f"OB_HEALTH_DEGRADED 市场={market_id[:16]} "
                f"30s内不健康事件={n} 最近原因={unhealthy_reason or 'n/a'} → conf×{self.ob_health_degrade_mult}"
            )
            return self.ob_health_degrade_mult
        return 1.0

    # ------------------------------------------------------------------
    # 信号确认周期（wuli238 P0-a）
    # ------------------------------------------------------------------
    def _check_signal_confirmation(
        self, market_id: str, direction: str, cycles_override: int = 0
    ) -> bool:
        """
        信号确认机制：连续 N 次同方向信号才确认入场。

        防御场景：
          - 结算延迟引发的虚假波动（价格一闪即逝）
          - 单次信号噪音（BTC 微小移动 → 模型过度反应）

        Args:
            cycles_override: >0 时覆盖全局 signal_confirm_cycles（如 golden phase 用 1）

        Returns:
            True = 信号已确认, False = 需继续观察
        """
        cycles = cycles_override if cycles_override > 0 else self.signal_confirm_cycles
        if cycles <= 1:
            return True  # 禁用确认机制

        # 市场切换 → 重置
        if market_id != self._confirm_market_id:
            self._confirm_market_id = market_id
            self._confirm_direction = direction
            self._confirm_count = 1
            logger.debug(
                f"信号确认: 新市场 {market_id[:20]} 方向={direction} "
                f"计数=1/{cycles}"
            )
            return False

        # 方向一致 → 累加
        if direction == self._confirm_direction:
            self._confirm_count += 1
            if self._confirm_count >= cycles:
                logger.debug(
                    f"信号确认通过: {direction} 连续={self._confirm_count} "
                    f"市场={market_id[:20]}"
                )
                return True
            else:
                logger.debug(
                    f"信号确认中: {direction} 计数={self._confirm_count}/"
                    f"{cycles} 市场={market_id[:20]}"
                )
                return False

        # 方向翻转 → 重置计数器
        logger.debug(
            f"信号方向翻转: {self._confirm_direction}→{direction} "
            f"重置计数 市场={market_id[:20]}"
        )
        self._confirm_direction = direction
        self._confirm_count = 1
        return False

    # ------------------------------------------------------------------
    # Chainlink 偏差检测（wuli238 P0-b/c）
    # ------------------------------------------------------------------
    def _check_chainlink_divergence(
        self, exchange_price: float, start_price: float, direction: str
    ) -> tuple[float, bool]:
        """
        检查交易所价格 vs Chainlink 喂价的偏差。

        Returns:
            (confidence_mult, should_block)
            - confidence_mult: 信心乘数 [0.3, 1.0]
            - should_block: True = 偏差过大/方向不一致，禁止入场
        """
        if self._chainlink_feed is None:
            return 1.0, False  # Chainlink 未集成，不影响

        cl_price = self._chainlink_feed.get_price()
        if cl_price is None:
            return 1.0, False  # Chainlink 不可用

        # 1. 价格偏差检查
        divergence = abs(exchange_price - cl_price)
        if divergence > self.chainlink_divergence_kill:
            logger.warning(
                f"Chainlink 偏差过大: ${divergence:.1f} > ${self.chainlink_divergence_kill} "
                f"(交易所=${exchange_price:,.2f} Chainlink=${cl_price:,.2f}) → 禁止入场"
            )
            return 0.0, True

        conf_mult = 1.0
        if divergence > self.chainlink_divergence_warn:
            # 偏差警告区：线性降低信心
            penalty = 1.0 - (divergence - self.chainlink_divergence_warn) / (
                self.chainlink_divergence_kill - self.chainlink_divergence_warn
            )
            conf_mult = max(0.3, penalty)
            logger.debug(
                f"Chainlink 偏差警告: ${divergence:.1f} "
                f"conf_mult={conf_mult:.2f}"
            )

        # 2. 方向一致性检查已移除
        # 链上聚合器（每 ~27s 或 0.5% 才更新）与 Data Streams（亚秒）可差 $100+，
        # 用聚合器方向拦截入场会误杀有效入场。chainlink_direction_check 配置已废弃。
        # 保留偏差检查（层 1）作为 RPC 故障 / 极端行情的保护。
        _ = self.chainlink_direction_check  # 保留字段读取以避免 AttributeError

        return conf_mult, False

    # ------------------------------------------------------------------
    # 公允价值计算
    # ------------------------------------------------------------------
    def _calc_fair_value_up(
        self,
        current_price: float,
        start_price: float,
        time_remaining_s: float,
        vol_annual: float,
    ) -> float:
        """
        对数正态模型: P(BTC >= start_price at resolution)

        关键修正：波动率地板 + FV 区间限制
          - 5min BTC 市场价格本质是随机游走，微小的 BTC 移动 (<0.2%)
            不应该产生 >90% 的方向确信度
          - vol_floor 确保模型在低波动环境下不会过度自信
          - fv clamp 防止极端 edge（>0.40）导致过大仓位
        """
        if start_price <= 0 or current_price <= 0 or time_remaining_s <= 0:
            return 0.5
        vol = vol_annual if vol_annual > 0 else self.vol_fallback
        # 波动率地板：5min 二元期权需要更高的隐含 vol 来反映不确定性
        # BTC 5min 实现 vol 可能很低，但价格可能突然跳动
        # 使用 vol_floor 防止模型在安静市场中过度自信
        vol = max(vol, self.vol_floor)
        T = max(time_remaining_s, 5.0) / SECONDS_PER_YEAR
        try:
            d = math.log(current_price / start_price) / (vol * math.sqrt(T))
            fv = float(norm.cdf(d))
            # FV 区间限制：防止极端概率（edge > 0.40 几乎肯定是模型错误）
            return max(self.fv_min, min(self.fv_max, fv))
        except Exception:
            return 0.5

    # ------------------------------------------------------------------
    # 多策略融合
    # ------------------------------------------------------------------
    def _fuse_estimates(
        self,
        fv_lognormal: float,
        fv_volume: float | None = None,
        volume_conf: float = 0.0,
    ) -> float:
        """
        加权融合 S1 Lognormal + S5 VolumeSignal（May05 瘦身后）。

        S5 数据不足时自动降权，全权重分给 S1。
        """
        weights = {}
        values = {}

        # S1: Lognormal 始终参与
        weights["lognormal"] = self.w_lognormal
        values["lognormal"] = fv_lognormal

        # S5: 量能方向（核心信号，按置信度缩放权重）
        if fv_volume is not None and volume_conf > 0.2:
            weights["volume"] = self.w_volume * volume_conf
            values["volume"] = fv_volume

        # 归一化权重
        total_w = sum(weights.values())
        if total_w <= 0:
            return fv_lognormal

        fused = sum(values[k] * weights[k] for k in values) / total_w

        # 日志（仅当多策略参与时）
        if len(values) > 1:
            parts = " | ".join(
                f"{k}={values[k]:.3f}(w={weights[k]/total_w:.2f})"
                for k in values
            )
            logger.debug(f"FV 融合: {parts} → fused={fused:.3f}")

        return max(self.fv_min, min(self.fv_max, fused))

    # ------------------------------------------------------------------
    # Entropy Collapse Insider Detector（May08 P1.1）
    # ------------------------------------------------------------------
    def _check_entropy_collapse(self, market_id: str, mid: float, now_ts: float) -> tuple:
        """记录 mid 的 entropy 时间序列，检测 dH 是否超过 k·σ。

        Returns: (alert: bool, dH: float, sigma: float, collapse_dir: str)
          collapse_dir: "UP"（mid 朝 1 → entropy ↓）/ "DOWN"（mid 朝 0 → entropy ↓）/ ""

        逻辑：
          - 仅当距上次采样 ≥ sample_interval_s 才记录新点
          - 历史样本满 baseline_window 后才能 alert（避免冷启动）
          - dH = H_now - H_prev（一阶差分）
          - σ = 历史 dH 滚动 std
          - alert if |dH| > k·σ AND |dH| > min_dH_abs
        """
        if not self.ec_enabled:
            return (False, 0.0, 0.0, "")
        H = entropy_binary(mid)
        hist = self._entropy_hist.get(market_id)
        if hist is None:
            hist = deque(maxlen=self.ec_baseline_window + 5)
            self._entropy_hist[market_id] = hist
        # 节流：只在间隔 ≥ sample_interval_s 才采样
        if hist and (now_ts - hist[-1][0]) < self.ec_sample_interval_s:
            return (False, 0.0, 0.0, "")
        prev_H = hist[-1][1] if hist else None
        hist.append((now_ts, H))
        if prev_H is None or len(hist) < self.ec_baseline_window:
            return (False, 0.0, 0.0, "")
        # 计算 dH 和 sigma
        dH = H - prev_H
        diffs = [hist[i][1] - hist[i - 1][1] for i in range(1, len(hist))]
        n = len(diffs)
        mean_d = sum(diffs) / n
        var = sum((d - mean_d) ** 2 for d in diffs) / max(n - 1, 1)
        sigma = var ** 0.5
        if sigma < 1e-6:
            return (False, dH, sigma, "")
        # 触发阈值：|dH| > k·σ 且 |dH| > min_dH_abs（防 0.5±ε 的微噪音）
        is_alert = (abs(dH) > self.ec_k_sigma * sigma) and (abs(dH) > self.ec_min_dH_abs)
        if not is_alert:
            return (False, dH, sigma, "")
        # entropy 正在下降 (dH < 0) 时方向 = mid - 0.5 的符号
        # entropy 上升 (dH > 0) 罕见但也记录（市场重新进入 0.5 附近 = 不确定性增加）
        if dH < 0:  # 塌缩
            collapse_dir = "UP" if mid > 0.5 else "DOWN"
        else:       # 反向（不确定增加）— 不算 insider 信号
            return (False, dH, sigma, "")
        # May10 修复：记录最近告警方向（供入场过滤使用，否则节流期间会丢）
        self._entropy_last_alert_ts[market_id] = now_ts
        self._entropy_last_alert_dir[market_id] = collapse_dir
        return (is_alert, dH, sigma, collapse_dir)

    # ------------------------------------------------------------------
    # Kelly 仓位计算
    # ------------------------------------------------------------------
    def _kelly_size(
        self, edge: float, entry_price: float, balance: float, confidence: float = 1.0
    ) -> float:
        """
        二元市场 Kelly: f* = edge / (1 - entry_price) × kelly_fraction × confidence

        推导：付 ask=entry_price 买入，赢得 $1（净赚 1-ask），输则全亏 ask
          - 赔率 b = (1-ask)/ask
          - p×b - q = (fv - ask) / ask = edge/ask  → 不直接是 Kelly 比例
          - 完整 Kelly: f* = (p×b - q)/b = (p - ask)/(1 - ask) = edge/(1-ask)

        Bug 修复（2026-05-02）：原公式 edge/entry_price 数学错误，
        导致低价入场（ask<0.5）超仓 2.3×、高价入场（ask>0.5）欠仓 2.3×。
        被 max_position_usdc=\$5 上限部分掩盖，但仓位放宽后会真亏钱。

        - edge 大 → 仓位大
        - entry_price 高（接近 1）→ (1-ask) 小 → 单位 edge 杠杆大 → 仓位放大
        - confidence 低 → 仓位小
        """
        if edge <= 0 or entry_price <= 0 or entry_price >= 1.0:
            return 0.0
        kelly_pct = (edge / (1.0 - entry_price)) * self.kelly_fraction * confidence
        size = balance * kelly_pct
        return max(0.0, min(size, self.max_order_usdc))

    # ------------------------------------------------------------------
    # 时间/时段过滤（保留）
    # ------------------------------------------------------------------
    def _get_time_phase(self, remaining_s: float, interval_min: int) -> str:
        if remaining_s <= self.active_window_end_s:
            return "blocked"
        total_s = interval_min * 60
        elapsed_s = total_s - remaining_s
        early_threshold_s = max(15, total_s * 0.05)  # 5min市场: 15s
        if elapsed_s < early_threshold_s:
            return "early"
        if self.golden_end_s < remaining_s <= self.golden_start_s:
            return "golden"
        return "late"

    def _get_time_edge_multiplier(self, phase: str) -> float:
        if phase == "early":
            return self.early_edge_mult
        if phase == "golden":
            return self.golden_edge_mult
        if phase == "late":
            return 1.0
        return 999.0  # blocked

    def _get_session_adjustment(self) -> float:
        if not self.session_adjustments:
            return 1.0
        hour_utc = datetime.now(timezone.utc).hour
        for _name, adj in self.session_adjustments.items():
            hours = adj.get("hours_utc", [0, 24])
            if hours[0] <= hour_utc < hours[1]:
                return adj.get("min_edge_mult", 1.0)
        return 1.0

    # ------------------------------------------------------------------
    # 信心系数（微结构过滤器）
    # ------------------------------------------------------------------
    def _compute_confidence(
        self,
        edge_direction: int,
        btc_feed: BtcFeed,
        obi_raw: float,
    ) -> float:
        """
        用微结构指标调整信心（不再作为信号主体，仅作过滤器）。
        edge_direction: +1 (UP) or -1 (DOWN)
        返回 confidence ∈ [0.3, 1.5]

        关键改进：
          - 多时间窗口趋势检查（5s/15s/60s），防止逆趋势入场
          - 急跌/急涨后微弱反弹时大幅降低信心
        """
        conf = 1.0

        # 1. BTC 最近是否有显著移动？无移动时 edge 可能是噪音
        btc_chg_5s = btc_feed.price_change_pct(5)
        btc_chg_15s = btc_feed.price_change_pct(15)
        btc_chg_30s = btc_feed.price_change_pct(30)
        btc_chg_60s = btc_feed.price_change_pct(60)

        has_recent_move = False
        if btc_chg_30s is not None and abs(btc_chg_30s) > self.min_btc_move_pct:
            has_recent_move = True
        if btc_chg_15s is not None and abs(btc_chg_15s) > self.min_btc_move_pct:
            has_recent_move = True

        if not has_recent_move:
            # S5 volume 信号可能在价格移动前触发（吸筹/出货先于价格），
            # 从 ×0.60 放宽到 ×0.75，避免 volume spike 在价格静止期被完全压制。
            conf *= 0.75

        # 2. 多窗口趋势一致性检查
        # 统计 5s/15s/30s/60s 中有多少个和 edge_direction 一致/矛盾
        trend_confirm = 0
        trend_oppose = 0
        for chg in [btc_chg_5s, btc_chg_15s, btc_chg_30s, btc_chg_60s]:
            if chg is not None and abs(chg) > 0.005:
                chg_sign = 1 if chg > 0 else -1
                if chg_sign == edge_direction:
                    trend_confirm += 1
                else:
                    trend_oppose += 1

        if trend_confirm >= 3:
            conf *= 1.3   # 多窗口一致确认 → 强趋势
        elif trend_confirm >= 2 and trend_oppose == 0:
            conf *= 1.15  # 趋势确认
        elif trend_oppose >= 3:
            # S5 前：0.30（几乎否决）。S5 后：confidence 仅衡量价格信号质量，
            # 方向判断已有 30% 来自 volume。用 0.45 保留明显压力但不硬性封锁。
            conf *= 0.45
        elif trend_oppose >= 2:
            conf *= 0.65  # 趋势矛盾（原 0.50），同理适度放宽

        # 3. 急跌/急涨后微弱反弹检测
        # 60s 跌了很多，但 5s 微微反弹 → 这种"假反弹"不可靠
        if btc_chg_60s is not None and btc_chg_5s is not None:
            chg_60_sign = 1 if btc_chg_60s > 0 else -1
            chg_5_sign = 1 if btc_chg_5s > 0 else -1
            if (abs(btc_chg_60s) > 0.05 and  # 60s 内大幅变动
                chg_60_sign != edge_direction and  # 大趋势与入场方向相反
                chg_5_sign == edge_direction and  # 5s 微弱反弹与入场方向相同
                abs(btc_chg_5s) < abs(btc_chg_60s) * 0.3):  # 反弹力度 < 30%
                conf *= 0.4  # 假反弹警告
                logger.debug(
                    f"假反弹检测: 60s变动={btc_chg_60s:.3f}% 5s反弹={btc_chg_5s:.3f}% "
                    f"方向={edge_direction} → conf×0.4"
                )

        # 4. OBI 是否确认方向？
        obi_direction = 1 if obi_raw > 0.1 else (-1 if obi_raw < -0.1 else 0)
        if obi_direction == edge_direction:
            conf *= 1.1  # OBI 确认

        # 5. Tick 失衡确认
        tick_imb = btc_feed.get_tick_imbalance(15)
        tick_dir = 1 if tick_imb > 0.1 else (-1 if tick_imb < -0.1 else 0)
        if tick_dir == edge_direction:
            conf *= 1.1

        # 注：量能(buy_vol_ratio)已作为 S5 VolumeSignal 直接参与 P(Up) 融合（权重30%），
        # 此处不再重复使用，避免与 S5 产生自相矛盾的双重计数。

        return max(0.3, min(1.5, conf))

    # ------------------------------------------------------------------
    # 入场信号（核心）
    # ------------------------------------------------------------------
    def compute(
        self,
        market: Market,
        btc_feed: BtcFeed,
        ob_manager: OrderbookManager,
        balance: float = 100.0,
    ) -> Optional[Signal]:
        """
        计算入场信号。

        核心逻辑（Roan 模式3 — 结构性剥削）：
          1. 用对数正态模型算 fair_value
          2. 比较 fair_value vs market_price → 检测错价
          3. 微结构指标作为信心过滤器（非信号源）
          4. Kelly 仓位随 edge 缩放
        """
        exchange_price = btc_feed.get_price()
        if exchange_price is None:
            return None

        # ====== 关键修正：用 Chainlink 价格做方向判断 ======
        # Polymarket 结算源是 Chainlink，不是交易所。交易所和 CL 可能偏差 $15-30。
        # 如果用交易所价格判断方向，结算时 CL 可能给出相反结果。
        # 策略：CL 可用时优先用 CL（对齐结算），不可用时 fallback 交易所。
        current_price = exchange_price
        if self._chainlink_feed is not None:
            cl_price = self._chainlink_feed.get_price()
            if cl_price is not None:
                current_price = cl_price  # 用 Chainlink 做方向判断

        vol = btc_feed.get_volatility()
        time_remaining = market.seconds_remaining
        if time_remaining <= 0:
            return None

        # 时间阶段
        phase = self._get_time_phase(time_remaining, market.interval_minutes)
        time_edge_mult = self._get_time_edge_multiplier(phase)
        session_edge_mult = self._get_session_adjustment()
        effective_min_edge = self.base_min_edge * time_edge_mult * session_edge_mult

        # 市场价格（使用 ask 计算入场 edge — 必须扣除 spread 成本）
        book_up = ob_manager.get_book(market.token_id_up)
        book_down = ob_manager.get_book(market.token_id_down)

        if book_up is None:
            logger.debug(f"订单簿为空，跳过信号: 市场={market.market_id[:20]}")
            return None

        # mid_price 可能为 None（单边订单簿：只有 asks 没有 bids，或反之）
        # 此时用可用的一侧价格作为 fallback
        if book_up.mid_price is not None:
            market_mid_up = book_up.mid_price
        elif book_up.best_ask is not None:
            market_mid_up = book_up.best_ask
        elif book_up.best_bid is not None:
            market_mid_up = book_up.best_bid
        else:
            logger.debug(f"订单簿完全为空，跳过信号: 市场={market.market_id[:20]}")
            return None

        # May10 修复：市场层面采样 entropy（不只是持仓时），让入场前已有 baseline
        # 修复 May10 -$4.92 屠杀：7/9 笔 5-30s 内被 informed flow spike 击穿，
        # 因 entropy 仅在 compute_exit 采样，入场时 0 历史无法预警
        if self.ec_enabled:
            self._check_entropy_collapse(market.market_id, market_mid_up, _t_mod.time())

        # ask 价格 = 实际买入成本（mid 只是参考，不是执行价）
        # DOWN token 订阅失败时 last_update=0 或数据超过 20s 未更新 → 使用补集 fallback
        _now = __import__("time").time()
        _DOWN_STALE_S = 20.0
        ask_up = book_up.best_ask if (book_up and book_up.best_ask) else market_mid_up
        # UP token ask 偏离 mid 过大 → ask 陈旧（大涨后卖单被撤，WS 没推送删除事件）
        # 阈值 8c：正常 bid-ask spread 远小于此，超过则认为 ask 不可信
        _UP_ASK_MAX_DISCOUNT = 0.08
        if ask_up < market_mid_up - _UP_ASK_MAX_DISCOUNT:
            _stale_ask_up = ask_up
            ask_up = round((market_mid_up + 0.01) / 0.01) * 0.01
            logger.debug(
                f"ask_up 陈旧(偏离mid过大): ask={_stale_ask_up:.3f} mid={market_mid_up:.3f} "
                f"→ 修正为 {ask_up:.3f}"
            )
        _down_fresh = (
            book_down is not None
            and book_down.best_ask is not None
            and book_down.last_update > 0
            and (_now - book_down.last_update) < _DOWN_STALE_S
        )
        ask_down = book_down.best_ask if _down_fresh else (1.0 - market_mid_up)
        if not _down_fresh and book_down is not None and book_down.best_ask is not None:
            logger.debug(
                f"ask_down 数据陈旧 ({_now - book_down.last_update:.0f}s)，"
                f"使用补集 {1.0 - market_mid_up:.3f} 替代 {book_down.best_ask:.3f}"
            )

        # ====== 公允价值（多策略融合）======
        start_price = market.start_price if market.start_price > 0 else current_price
        btc_displacement_pct = abs(current_price - start_price) / start_price * 100 if start_price > 0 else 0

        # --- S1: Lognormal FV（原有策略）---
        fv_lognormal = self._calc_fair_value_up(current_price, start_price, time_remaining, vol)

        # 平盘区过滤移至融合后（见下方 post-fusion flat zone）

        # --- S3 Markov + S4 SignalCombiner 已删除（May05 信号瘦身）---

        # --- S5: 量能方向（核心信号 70%）---
        fv_volume = None
        volume_conf = 0.0
        try:
            vol_est = self.volume_signal.estimate(btc_feed)
            if vol_est is not None:
                fv_volume = vol_est.p_up
                volume_conf = vol_est.confidence
        except Exception as e:
            logger.debug(f"VolumeSignal 异常: {e}")

        # --- 融合：S1 Lognormal + S5 VolumeSignal ---
        fv_up = self._fuse_estimates(fv_lognormal, fv_volume, volume_conf)

        # v7: Pre-entry momentum prior（Garfield-inspired）
        # 用最近 60 秒 BTC 价格 velocity 做"方向先验修正"，max ±15% shift。
        # 复盘（2026-05-02）：S5 量能多窗口 BVR 在小窗口里被单笔大单主导，
        # 5s/30s 翻转幅度高达 0.96-1.00，导致 fv_up 秒级摆动 + bayesian_flip 闪退。
        # 价格 velocity 比 BVR 平滑（连续而非离散），作为 prior 更稳定。
        # Garfield 公式：shift = atan(velocity × 50) / (π/2) × 0.15
        #   velocity=0.001 (0.1%) → shift≈+0.07
        #   velocity=0.005 (0.5%) → shift≈+0.13
        #   velocity=-0.005 → shift≈-0.13
        _velocity_60s_pct = btc_feed.price_change_pct(60)
        if _velocity_60s_pct is not None:
            _vel_frac = _velocity_60s_pct / 100.0  # pct → fraction
            _momentum_shift = math.atan(_vel_frac * 50.0) / (math.pi / 2.0) * 0.15
            fv_up = max(0.05, min(0.95, fv_up + _momentum_shift))

        # Post-fusion 平盘区过滤（v6 — 阈值放宽，让 S5 量能信号在低波动期也能驱动）
        # 原 0.02/0.05 是 v5 为 S1 Lognormal 设计（位移小→价格方向不可信）。
        # 但 S5（量能 60% 权重）不依赖位移而依赖 taker 流方向，原阈值锁死了 S5。
        # 复盘（2026-05-02 07:11）：BTC 在 0.013% 区间窄震荡时 S5_p_up=0.94 被压成 fv=0.50。
        if btc_displacement_pct < 0.005:
            fv_up = 0.50  # 极度静止才强制中性（约 $4 位移）
        elif btc_displacement_pct < 0.02:
            blend = (btc_displacement_pct - 0.005) / (0.02 - 0.005)
            fv_up = 0.50 + blend * (fv_up - 0.50)

        fv_down = 1.0 - fv_up

        # ====== 错价检测（核心改进：edge 用 ask 而非 mid）======
        # edge = fair_value - ask_price
        # 正 edge = 我们认为 token 值 fv，但市场卖价只有 ask（便宜了）
        # 这自然扣除了 spread 成本
        edge_up = fv_up - ask_up      # 买 UP 的 edge
        edge_down = fv_down - ask_down  # 买 DOWN 的 edge

        # SELL UP 备选 edge（崩盘场景修复）：
        # DN asks 被扫空时 ask_down 飙升 → edge_down < 0，信号失火
        # SELL UP @ bid_up ≡ BUY DN @ (1-bid_up)，P&L 完全相同
        # SELL UP edge = fv_dn - (1 - bid_up) — 取 BUY DN / SELL UP 两者中较好的
        if book_up is not None and book_up.best_bid is not None and book_up.best_bid > 0:
            _bid_up = book_up.best_bid
            _sell_up_edge = fv_down - (1.0 - _bid_up)
            if _sell_up_edge > edge_down:
                logger.debug(
                    f"SELL UP edge={_sell_up_edge:.4f} > BUY DN edge={edge_down:.4f} "
                    f"(bid_up={_bid_up:.3f} fv_dn={fv_down:.3f} ask_dn={ask_down:.3f})"
                    f"，使用 SELL UP 路径"
                )
                edge_down = _sell_up_edge

        # Flat zone 时 edge 强制归零（v6 — 阈值随 fv_up 平盘区一致放宽到 0.005）
        # fv=0.50 是被平盘区过滤器强制设定的中性态，不是交易信号
        # 此时 edge = 0.50 - ask 是虚假 edge（来自市场 ask 偏低，不是我们有方向判断）
        if btc_displacement_pct < 0.005:
            edge_up = 0.0
            edge_down = 0.0

        # OBI 辅助修正
        obi_raw = self.obi_signal.compute(
            market.token_id_up, market.token_id_down, ob_manager
        )
        obi_contribution = obi_raw * 0.02  # 最多 ±0.02

        # ====== 市场一致性检查（v3.1：不做逆市场交易）======
        # Roan 模式3 = 检测市场 LAG（滞后），而非认为市场 WRONG（错误）
        # mid_up > 0.65 → 市场强看涨 → 禁止买 DOWN（别和市场唱反调）
        # mid_up < 0.35 → 市场强看跌 → 禁止买 UP
        # 0.35-0.65 → 市场无共识 → 两方向都允许
        mkt_threshold = self.market_consensus_threshold
        if market_mid_up > mkt_threshold:
            edge_down = -1.0  # 市场看涨，禁止逆向买 DOWN
        if market_mid_up < (1.0 - mkt_threshold):
            edge_up = -1.0    # 市场看跌，禁止逆向买 UP

        # 选择 edge 更大的方向
        if edge_up >= edge_down:
            combined_edge = edge_up + self.obi_weight * obi_contribution
        else:
            combined_edge = -(edge_down - self.obi_weight * obi_contribution)

        abs_edge = max(edge_up, edge_down)
        edge_direction = 1 if edge_up >= edge_down else -1

        # ====== 信心系数 ======
        confidence = self._compute_confidence(edge_direction, btc_feed, obi_raw)

        # P1-1 (8-06): DOWN 信号 confidence 加成
        # 实盘471笔: DOWN WR=64.4%+$68 vs UP WR=57.5%-$28, DOWN信号质量显著更高
        # 可能原因: BTC下跌时Polymarket反应更慢(滞后机会更多), UP追涨更易被市场定价
        if edge_direction == -1:
            confidence *= 1.10

        # ====== Token 级 OB 健康分（May04 信号质量优化 P1）======
        # 衰减或置零来自 OB 数据不稳定市场的信号置信度
        _ob_health_mult = self._ob_health_multiplier(market, ob_manager)
        # Fix B (8-13): 暴露封锁标志给交易循环——复盘 3515444：OB_HEALTH_BLOCK 把主信号
        # conf×0 后，displacement 补充入场用自己的 conf 改写 sig 照样进场(-$10.78)。
        # 补充入场分支见此标志一律跳过
        self._ob_health_blocked_now = _ob_health_mult <= 0.0
        if _ob_health_mult < 1.0:
            confidence *= _ob_health_mult

        # ====== 偏移幅度对信心的调节（v6 — 阈值放宽到 0.005）======
        # 偏移 < 0.005% 是"极度静止"，适度降低信心；
        # 偏移 ≥ 0.005% 即有方向性意义（约 $4 BTC 变动），不再硬性扣分。
        if btc_displacement_pct < 0.005:
            displacement_penalty = max(0.7, btc_displacement_pct / 0.005)
            confidence *= displacement_penalty

        # ====== Bellman 入场期权价值调节 ======
        # 原理（来自 Bellman 最优停止理论）：
        #   - ask ≈ 0.50 时外在期权价值最大（最多退出灵活性）→ 允许正常门槛入场
        #   - ask 趋极端（0.85+）时外在价值趋零（几乎赌结算）→ 必须更高 edge 才值得
        # 期权价值 = 4 × ask × (1-ask)（二元方差，ask=0.50 时=1.0）
        # blocked 阶段（T<~30s）不允许入场，跳过此调节避免乘数爆炸（1/option_value→∞）
        _entry_ask = ask_up if edge_direction == 1 else ask_down
        if phase != "blocked":
            _option_value = max(0.25, 4.0 * _entry_ask * (1.0 - _entry_ask))
            _bellman_entry_mult = 1.0 / _option_value  # 0.50:×1.0; 0.70:×1.19; 0.80:×1.56; 0.88:×2.37
            effective_min_edge *= _bellman_entry_mult
        else:
            _option_value = 1.0
            _bellman_entry_mult = 1.0

        # ====== 入场决策 ======
        # [DIAG] 每 30s 打印一次信号诊断（不管是否通过）
        import time as _diag_time
        _diag_now = int(_diag_time.time())
        if not hasattr(self, '_last_diag_ts') or _diag_now - self._last_diag_ts >= 10:
            self._last_diag_ts = _diag_now
            _s5_p_up_str = f"{fv_volume:.3f}" if fv_volume is not None else "N/A"
            logger.info(
                f"[DIAG] phase={phase} T={time_remaining:.0f}s "
                f"fv_up={fv_up:.3f} mid={market_mid_up:.3f} "
                f"s5_p_up={_s5_p_up_str} s5_conf={volume_conf:.2f} "
                f"ask_up={ask_up:.3f} ask_dn={ask_down:.3f} "
                f"edge_up={edge_up:.4f} edge_dn={edge_down:.4f} abs={abs_edge:.4f} "
                f"min_edge={effective_min_edge:.4f}(bellman×{_bellman_entry_mult:.2f}) "
                f"obi={obi_raw:.3f} "
                f"disp={btc_displacement_pct:.4f}% start=${start_price:,.2f} "
                f"BTC=${current_price:,.2f}({'CL' if current_price != exchange_price else 'EX'}) vol={vol}"
            )

        # D_KL bits 主过滤（May08 — Dipper_pol Information Theory）
        # 跨价格区间一致的 edge 度量；优先于百分比 abs_edge
        if self.kl_edge_enabled:
            _kl_bits = kl_divergence_binary(fv_up, market_mid_up)
            if _kl_bits < self.kl_edge_min_bits:
                logger.info(
                    f"[D_KL] Edge 不足: {_kl_bits:.4f} bits < {self.kl_edge_min_bits} "
                    f"(fv_up={fv_up:.3f} mid={market_mid_up:.3f}) 市场={market.market_id[:16]}"
                )
                direction = "NONE"
                action = "NONE"

        if abs_edge < effective_min_edge:
            direction = "NONE"
            action = "NONE"
            logger.debug(
                f"Edge不足: {abs_edge:.4f} < {effective_min_edge:.4f} "
                f"(fv_up={fv_up:.3f} ask_up={ask_up:.3f} ask_dn={ask_down:.3f} "
                f"disp={btc_displacement_pct:.4f}%) 市场={market.market_id[:16]}"
            )
        elif phase == "blocked":
            direction = "NONE"
            action = "NONE"
            logger.debug(f"Blocked phase: 市场={market.market_id[:16]}")
        elif phase == "early" and btc_displacement_pct < 0.005:
            # early phase + BTC 偏移极小 → 方向不确定，不入场（$3.5 门槛）
            direction = "NONE"
            action = "NONE"
            logger.debug(
                f"Early phase 偏移不足: disp={btc_displacement_pct:.4f}% < 0.005%"
            )
        else:
            direction = "UP" if combined_edge > 0 else "DOWN"
            action = "BUY"

        # ====== Entropy Collapse 入场过滤（默认关闭 — May12 4/4 反指验证）======
        # May 10: 部署用以预防 informed flow，但 ml/verify_entropy_blocks.py 验证发现
        # collapse 方向与最终结果反向（4/4 反指）。短窗口 dH < 0 不代表 informed flow，
        # 实测是市场对错误信号的过度反应。保留 compute_exit 持仓过滤（P1.1 原用法）。
        if (action == "BUY" and self.ec_enabled
                and self._entropy_block_entry_enabled):
            _last_alert_at = self._entropy_last_alert_ts.get(market.market_id, 0.0)
            _last_alert_dir = self._entropy_last_alert_dir.get(market.market_id, "")
            _now_ts = _t_mod.time()
            if (_now_ts - _last_alert_at < self._entropy_block_window_s) and _last_alert_dir:
                _unfavorable = (
                    (direction == "UP" and _last_alert_dir == "DOWN")
                    or (direction == "DOWN" and _last_alert_dir == "UP")
                )
                if _unfavorable:
                    _age_s = _now_ts - _last_alert_at
                    logger.warning(
                        f"[ENTROPY_BLOCK_ENTRY] {direction} 入场被 entropy collapse 拦截: "
                        f"collapse→{_last_alert_dir} (alert {_age_s:.0f}s 前) 与入场方向反 "
                        f"市场={market.market_id[:16]}"
                    )
                    direction = "NONE"
                    action = "NONE"

        # ====== LSTM v4 Fusion (May 12 Phase 0 影子模式) ======
        # 最后一道入场过滤：LSTM 看不准 → 拦截（仅 shadow_mode=false 时真拦）
        # shadow_mode=true 时仅日志 [LSTM_SHADOW]，用于校准期对比
        # 同时为 Hold-to-Settle 实验（May16 方案 A）评估 3 道严格门，标记 _hts_tagged
        _hts_tagged = False

        # ====== 前置 Gate (May 21 5-20 归因, May 24 multi-day 复核) ======
        # 5-15→5-20 6 天 multi-day 归因 (2231 笔):
        #   Gate A: UTC 00-06 段 conf>=0.75 WR=51% (vs 欧盘 78%) → 凌晨结构性失效
        #     - 5-24 复核: UTC 06-08 WR 不再显著差 (06:00 n=7 WR 86%), 仅 00-05 真崩
        #     - 故 Gate A 从 0-8 收窄到 0-6, 释放 06-08 两小时
        #   Gate B: chop 行情 (|5min BTC chg| < 0.05%) WR=64% (vs trending 78%)
        # ★ May29 决策: Gate A 暂关 (全时段收数据 + 后续分时段统计)
        #   - 之前 Gate A 阻断 UTC 0-6 让 SHADOW 数据缺失这段
        #   - 现在 dry_run 模式无金钱风险, 全时段跑能拿到完整 hour-of-day EV 分布
        #   - Gate B (chop) 仍保留 (与时段无关, 与市场状态有关)
        GATE_A_ENABLED = False
        if action == "BUY" and self.lstm_enabled_flag and self.lstm_filter is not None:
            _utc_hour = datetime.now(timezone.utc).hour
            _gate_reason = None
            if GATE_A_ENABLED and 0 <= _utc_hour < 6:
                _gate_reason = f"hour={_utc_hour}<6 (low-liquidity)"
            else:
                _btc_5m_pct = btc_feed.price_change_pct(300)
                # 8-09: 阈值配置化, 0.05→0.03。磨底市下0.05%拦831次/15h零交易,
                # 0.03%仍拒绝真死水(|5m|<$20)但放行微趋势信号
                if _btc_5m_pct is not None and abs(_btc_5m_pct) < self.lstm_gate_chop_pct:
                    _gate_reason = f"chop |5m_chg|={abs(_btc_5m_pct):.3f}%<{self.lstm_gate_chop_pct}%"
            if _gate_reason:
                logger.warning(
                    f"[LSTM_GATE_BLOCK] {direction} 入场被前置 gate 拦截: "
                    f"{_gate_reason} 市场={market.market_id[:16]}"
                )
                direction = "NONE"
                action = "NONE"

        if (action == "BUY" and self.lstm_enabled_flag
                and self.lstm_filter is not None and self.feature_buffer is not None):
            try:
                _feat = self.feature_buffer.get_feature_window(market.market_id)
                if _feat is not None:
                    _p_up = self.lstm_filter.predict(_feat)
                    if _p_up is not None:
                        _lstm_conf = _p_up if direction == "UP" else (1.0 - _p_up)
                        _would_block = _lstm_conf < self.lstm_min_conf

                        # Ensemble consensus check (May 22 D1)：含 primary 在内的同向票数
                        _consensus_str = ""
                        _consensus_block = False
                        if self.lstm_ensemble is not None:
                            _dirs = self.lstm_ensemble.predict_directions(_feat)
                            if _dirs is not None:
                                _primary_dir = 1 if _p_up > 0.5 else 0
                                _agree = sum(1 for d in _dirs if d == _primary_dir) + 1  # +1 含 primary
                                _total = self.lstm_ensemble.n_models + 1
                                _consensus_str = f" consensus={_agree}/{_total}"
                                _consensus_block = _agree < self.lstm_consensus_min

                        if self.lstm_shadow_mode:
                            logger.info(
                                f"[LSTM_SHADOW] {direction} 市场={market.market_id[:16]} "
                                f"p_up={_p_up:.3f} lstm_conf={_lstm_conf:.3f}"
                                f"{_consensus_str} "
                                f"would_block={_would_block} (min_conf={self.lstm_min_conf})"
                            )
                        elif _would_block:
                            logger.warning(
                                f"[LSTM_BLOCK_ENTRY] {direction} 入场被 LSTM 拦截: "
                                f"p_up={_p_up:.3f} → conf={_lstm_conf:.3f} < {self.lstm_min_conf} "
                                f"市场={market.market_id[:16]}"
                            )
                            direction = "NONE"
                            action = "NONE"
                        elif _consensus_block:
                            logger.warning(
                                f"[LSTM_CONSENSUS_BLOCK] {direction} 入场被 ensemble 拦截:"
                                f"{_consensus_str} < {self.lstm_consensus_min} "
                                f"市场={market.market_id[:16]}"
                            )
                            direction = "NONE"
                            action = "NONE"
                        # Hold-to-Settle 候选评估（即使 LSTM 主门拦截也无所谓 — direction 会被清空 → 最终不标）
                        if self.hts_enabled and action == "BUY":
                            _entry_ask_hts = ask_down if direction == "DOWN" else ask_up
                            # May28: require_direction="ANY" 时不限方向 (原 == 比较永远 False)
                            _dir_ok = (self.hts_require_dir == "ANY"
                                       or direction == self.hts_require_dir)
                            if (_dir_ok
                                    and _lstm_conf >= self.hts_min_conf
                                    and _entry_ask_hts >= self.hts_min_ask):
                                _hts_tagged = True
                                logger.warning(
                                    f"[HOLD_TO_SETTLE_CANDIDATE] {direction} 市场={market.market_id[:16]} "
                                    f"conf={_lstm_conf:.3f}≥{self.hts_min_conf} "
                                    f"ask={_entry_ask_hts:.3f}≥{self.hts_min_ask} → 标记 hold_to_settlement"
                                )
                # _feat is None 或 _p_up is None → fallback 不拦
            except Exception as _lstm_err:
                logger.debug(f"[LSTM] compute() 异常 fallback: {_lstm_err}")

        # ====== Spread 检查 ======
        if action == "BUY" and book_up is not None:
            spread = book_up.spread
            if spread is not None and spread > self.max_spread:
                logger.debug(f"Spread 过大 {spread:.3f} > {self.max_spread}，跳过")
                direction = "NONE"
                action = "NONE"

        # ====== 狙击防御 P0-a: 信号确认周期 ======
        if action == "BUY":
            logger.info(
                f"信号 {direction} edge={abs_edge:.4f} conf={confidence:.2f} "
                f"fv_up={fv_up:.3f} mid={market_mid_up:.3f} "
                f"disp={btc_displacement_pct:.3f}% 市场={market.market_id[:16]}"
            )
            # golden phase 时间紧，跳过确认延迟直接入场
            _confirm_cycles = 1 if phase == "golden" else 0
            if not self._check_signal_confirmation(market.market_id, direction, cycles_override=_confirm_cycles):
                # 信号未确认 — 需更多连续同方向信号
                action = "NONE"
                # 注意：不清除 direction，下次循环继续累加
                logger.info(
                    f"信号未确认: {direction} "
                    f"计数={self._confirm_count}/{self.signal_confirm_cycles}"
                )

        # ====== 狙击防御 P0-b/c: Chainlink 偏差 + 方向校验 ======
        if action == "BUY":
            cl_conf_mult, cl_blocked = self._check_chainlink_divergence(
                current_price, start_price, direction
            )
            if cl_blocked:
                action = "NONE"
                direction = "NONE"
            else:
                confidence *= cl_conf_mult

        # ====== 最低置信度过滤 ======
        # v9: 0.35→0.70（conf<0.40段实测准确率60%，conf>0.70段69-78%）
        # HTS 信号（May16 方案 A）跳过此 gate：LSTM 自带 conf 判断，且 OB_HEALTH
        # 在 stale 时会把 confidence×0，HTS 由 LSTM 高 conf 入场不受影响
        min_confidence = self.min_confidence
        if action == "BUY" and confidence < min_confidence and not _hts_tagged:
            logger.info(
                f"置信度不足: {direction} conf={confidence:.2f} < {min_confidence} "
                f"edge={abs_edge:.4f} disp={btc_displacement_pct:.3f}% 市场={market.market_id[:16]}"
            )
            action = "NONE"
            direction = "NONE"
        elif action == "BUY" and confidence < min_confidence and _hts_tagged:
            logger.warning(
                f"[HTS_CONF_FLOOR_BYPASS] {direction} 市场={market.market_id[:16]} "
                f"conf={confidence:.2f} < {min_confidence} 但 HTS 放行（LSTM 自带高 conf）"
            )

        # ====== 低价入场严格过滤 ======
        # 低价 = 逆市场共识，需要强BTC方向信号才能入场
        # 逻辑：conf 高 OR disp 大，有其一即可（二者都是"强方向信号"的证据）
        # 旧逻辑（AND）导致两者很少同时满足峰值，实质封锁了所有低价入场
        if action == "BUY":
            entry_ask = ask_up if direction == "UP" else ask_down
            if entry_ask < self.low_price_threshold:
                has_conf = confidence >= self.low_price_min_confidence
                has_disp = btc_displacement_pct >= self.low_price_min_disp
                if not has_conf and not has_disp:
                    reason = (
                        f"conf={confidence:.2f} < {self.low_price_min_confidence} "
                        f"且 disp={btc_displacement_pct:.3f}% < {self.low_price_min_disp}%"
                    )
                    logger.info(
                        f"低价入场拦截: {direction} ask={entry_ask:.2f} < {self.low_price_threshold} "
                        f"但 {reason} 市场={market.market_id[:16]}"
                    )
                    action = "NONE"
                    direction = "NONE"

        # ====== v9: 窗口内 mid 漂移封锁 ======
        # 根因：BTC短暂位移触发信号后，市场 mid 已向反方向纠偏，
        # 说明市场正在修正，但模型仍持续出同方向错误信号（全错窗口场景）。
        if action == "BUY":
            anchor = self._window_mid_anchor.get(market.market_id)
            if anchor is None:
                # 本窗口首次信号 → 记录 mid 锚点，放行
                self._window_mid_anchor[market.market_id] = market_mid_up
            else:
                drift = market_mid_up - anchor
                against_up   = direction == "UP"   and drift < -self.mid_drift_threshold
                against_down = direction == "DOWN"  and drift >  self.mid_drift_threshold
                if against_up or against_down:
                    drift_desc = "下行纠偏" if against_up else "上行纠偏"
                    logger.info(
                        f"mid漂移封锁({drift_desc}): {direction} "
                        f"锚点={anchor:.3f} 当前={market_mid_up:.3f} 漂移={drift:+.3f} "
                        f"阈值=±{self.mid_drift_threshold} 市场={market.market_id[:16]}"
                    )
                    action = "NONE"
                    direction = "NONE"

        # ====== 市场共识过滤 ======
        # 实盘统计（13笔）：信号方向与 Polymarket mid 相反时：
        #   lag 反向: 0胜/3负 (0%) → 直接拦截
        #   mean_reversion 反向低edge: 0胜/1负 → 拦截
        #   mean_reversion 反向高edge(>2.5×): 1胜/0负 → 放行（市场定价错误时高确信反向有效）
        if action == "BUY":
            _btc_chg_30s = btc_feed.price_change_pct(30) or 0.0
            _is_lag_signal = abs(_btc_chg_30s) > 0.02
            _mid_opposes = (
                (direction == "UP" and market_mid_up < 0.50) or
                (direction == "DOWN" and market_mid_up > 0.50)
            )
            if _mid_opposes:
                _consensus_edge_threshold = float("inf") if _is_lag_signal else effective_min_edge * 2.5
                if abs_edge < _consensus_edge_threshold:
                    logger.info(
                        f"共识过滤({'lag反向拦截' if _is_lag_signal else 'mr反向低edge'}): "
                        f"{direction} mid={market_mid_up:.3f} edge={abs_edge:.4f} "
                        f"阈值={_consensus_edge_threshold:.4f} 市场={market.market_id[:16]}"
                    )
                    action = "NONE"
                    direction = "NONE"

        # ====== v8: 趋势感知过滤（防逆势入场）======
        # 若 BTC 在过去多个时间窗口持续单向运动，逆势信号需要更高 edge 才放行。
        # 动机：持续下跌时的短期反弹会触发 UP 信号，但大概率是假弹。
        # v8.3: 改用 trend_slope_pct（OLS线性回归），替代 price_change_pct（首尾两点）。
        #   首尾两点在大跌后反弹、zigzag 等场景下严重低估趋势强度，导致过滤失效。
        if action == "BUY" and self.trend_filter_enabled:
            chg_list = [btc_feed.trend_slope_pct(s) for s in self.trend_lookback_s]
            chg_valid = [c for c in chg_list if c is not None]
            if len(chg_valid) >= 2:
                trending_down = all(c < -self.trend_min_pct for c in chg_valid)
                trending_up = all(c > self.trend_min_pct for c in chg_valid)
                counter_trend = (direction == "UP" and trending_down) or (direction == "DOWN" and trending_up)
                if counter_trend:
                    # 趋势拦截门槛固定 counter_trend_edge_mult（价格信号）。
                    # 量能已通过 S5 VolumeSignal 直接影响 edge，不在此重复使用，
                    # 避免同一量能数据同时支持 S5 的反转信号又加强价格趋势的拦截。
                    required_edge = effective_min_edge * self.counter_trend_edge_mult
                    trend_dir = "DOWN" if trending_down else "UP"
                    chg_str = " ".join(f"{s:.0f}s:{c:+.3f}%" for s, c in zip(self.trend_lookback_s, chg_valid))
                    if abs_edge < required_edge:
                        logger.info(
                            f"趋势感知拦截(逆{trend_dir}势): {direction} {chg_str} "
                            f"edge={abs_edge:.4f} < 需要={required_edge:.4f}(×{self.counter_trend_edge_mult:.1f}) 市场={market.market_id[:16]}"
                        )
                        action = "NONE"
                        direction = "NONE"
                    else:
                        logger.info(
                            f"趋势感知(逆{trend_dir}势高edge放行): {direction} {chg_str} "
                            f"edge={abs_edge:.4f} >= 门槛={required_edge:.4f}(×{self.counter_trend_edge_mult:.1f}) 市场={market.market_id[:16]}"
                        )

        # ====== v8.2: 中期趋势软阻断（15-30min 窗口）======
        # 逆中期趋势需要 edge × 2.5 才放行（原为无条件硬阻断）
        # 修改动机：硬阻断会屏蔽真实高EV反向信号（如趋势末段回调入场）
        # 保留保护：低edge逆势仍拒绝；高edge逆势（真实结构性错价）允许穿越
        # 来源：2012527 复盘 — BTC 15min 整体上涨，系统做 DOWN，流动性崩盘 -$4.72
        # v8.3: 同步改用 trend_slope_pct（OLS），覆盖中间路径信息
        # F1（May17）: HTS 信号跳过 — LSTM 已综合趋势 + 持仓到结算无流动性风险
        if action == "BUY" and self.trend_filter_enabled and not _hts_tagged:
            long_chg = [btc_feed.trend_slope_pct(s) for s in self.long_lookback_s]
            long_valid = [c for c in long_chg if c is not None]
            if len(long_valid) >= 1:
                long_up = all(c > self.long_trend_min_pct for c in long_valid)
                long_dn = all(c < -self.long_trend_min_pct for c in long_valid)
                long_counter = (direction == "DOWN" and long_up) or (direction == "UP" and long_dn)
                if long_counter:
                    trend_dir = "UP" if long_up else "DOWN"
                    chg_str = " ".join(f"{s:.0f}s:{c:+.3f}%" for s, c in zip(self.long_lookback_s, long_valid))
                    required_edge = effective_min_edge * 2.5
                    if abs_edge < required_edge:
                        logger.info(
                            f"[中期趋势软阻断] 逆{trend_dir}趋势低edge: {direction} {chg_str} "
                            f"edge={abs_edge:.4f} < 需要={required_edge:.4f} 市场={market.market_id[:16]}"
                        )
                        action = "NONE"
                        direction = "NONE"
                    else:
                        logger.info(
                            f"[中期趋势软阻断] 逆{trend_dir}趋势高edge穿越: {direction} {chg_str} "
                            f"edge={abs_edge:.4f} >= 门槛={required_edge:.4f} 市场={market.market_id[:16]}"
                        )

        # ====== Kelly 仓位 ======
        kelly_size = 0.0
        target_price = 0.0
        strategy = "lag"
        if action == "BUY":
            if direction == "UP":
                entry_price = ask_up  # 实际买入价 = ask
                target_price = entry_price
                _p_model = fv_up
            else:
                entry_price = ask_down  # 实际买入价 = ask
                target_price = entry_price
                _p_model = 1.0 - fv_up

            # ====== GL Ratio 质量过滤（Snippet 8） ======
            # GL = (期望收益 - 期望损失) / (期望收益 + 期望损失)
            # > 0 = 正期望不对称，< 0 = 负期望（理论上不可能通过 edge 检查，但 fv 精度误差可导致）
            _gl_gain = (1.0 - entry_price) * _p_model
            _gl_loss = entry_price * (1.0 - _p_model)
            _gl_denom = _gl_gain + _gl_loss
            _gl_ratio = (_gl_gain - _gl_loss) / _gl_denom if _gl_denom > 0 else 0.0
            _min_gl = self.config["strategy"].get("min_gl_ratio", 0.0)
            if _gl_ratio < _min_gl:
                logger.info(
                    f"GL Ratio过滤: {_gl_ratio:.3f} < {_min_gl:.3f} "
                    f"方向={direction} entry={entry_price:.3f} p_model={_p_model:.3f} "
                    f"市场={market.market_id[:16]}"
                )
                action = "NONE"
                direction = "NONE"

            kelly_size = self._kelly_size(abs_edge, entry_price, balance, confidence) if action == "BUY" else 0.0
            if kelly_size < self.min_order_usdc:
                # Kelly 建议金额过小 → 使用最低下单金额（信号已通过所有过滤）
                kelly_size = self.min_order_usdc

            # 判断策略类型（复用已计算的 btc_chg）
            btc_chg = _btc_chg_30s if action == "BUY" else (btc_feed.price_change_pct(30) or 0.0)
            if abs(btc_chg) > 0.02:
                strategy = "lag"  # BTC 大幅波动 → 延迟套利
            else:
                strategy = "mean_reversion"  # 无大幅波动 → 均值回归

            # T<120s 禁止 mean_reversion 入场：流动性枯竭风险
            # HTS 实验（May16 方案 A）跳过：HTS 持仓到结算，不需要退出流动性；
            # 短 T 反而降低反转窗口，对 HTS 有利
            if action == "BUY" and strategy == "mean_reversion" and time_remaining < 120 and not _hts_tagged:
                logger.info(
                    f"[mean_reversion拦截] T={time_remaining:.0f}s < 120s，禁止均值回归入场 "
                    f"市场={market.market_id[:20]}"
                )
                action = "NONE"
                direction = "NONE"
                kelly_size = 0.0
            elif action == "BUY" and strategy == "mean_reversion" and time_remaining < 120 and _hts_tagged:
                logger.warning(
                    f"[HTS_MR_BYPASS] {direction} 市场={market.market_id[:20]} "
                    f"T={time_remaining:.0f}s < 120s 但 HTS 放行（持仓到结算无退出风险）"
                )

        # ====== Double Discount 入场过滤（May07 — ridark_eth 77% 策略移植）======
        # 仅在 effective_mid ≤ effective_fv × entry_pct 才入场（50% 安全边际）
        # 适配双向：UP 用 mid_up/fv_up，DOWN 用 (1-mid_up)/(1-fv_up)
        # 通过统一 return 路径返回 NONE，避免破坏 Signal 必填字段
        # HTS 实验信号（May16 方案 A）跳过 DD：DD 找"超低估"，HTS 找"共识+赌结算"，
        # 二者哲学相反；HTS 已放弃所有止损保护，gate 对其无意义
        if action == "BUY" and self.dd_enabled and direction in ("UP", "DOWN") and not _hts_tagged:
            if direction == "UP":
                _dd_eff_mid = market_mid_up
                _dd_eff_fv = fv_up
            else:  # DOWN
                _dd_eff_mid = 1.0 - market_mid_up
                _dd_eff_fv = 1.0 - fv_up
            _dd_threshold = _dd_eff_fv * self.dd_entry_pct
            if _dd_eff_mid > _dd_threshold:
                logger.info(
                    f"⛔ Double Discount 拒入场: {direction} eff_mid={_dd_eff_mid:.3f} > "
                    f"eff_fv({_dd_eff_fv:.3f}) × {self.dd_entry_pct} = {_dd_threshold:.3f} "
                    f"(需要更大 50% 折扣，市场未足够低估) 市场={market.market_id[:20]}"
                )
                action = "NONE"
                direction = "NONE"
                kelly_size = 0.0
                strategy = "dd_block"
        elif action == "BUY" and self.dd_enabled and _hts_tagged:
            logger.warning(
                f"[HTS_DD_BYPASS] {direction} 市场={market.market_id[:20]} 跳过 DD gate"
            )

        # ====== LSTM Fallback Entry (May26 A+C 方案) ======
        # 当微结构 action=NONE (所有 gates 也都没救), 用 LSTM 高 conf 兜底入场。
        # 这些笔强制 hold_to_settlement=True, 避免与微结构早退混淆。
        # 目的: 测试"如果 LSTM 直接触发 + hold 到结算"的真实 EV (vs counterfactual SHADOW)。
        _signal_source = "microstructure"
        if (action == "NONE" and self.lfe_enabled and self.lstm_enabled_flag
                and self.lstm_filter is not None and self.feature_buffer is not None):
            try:
                _feat_lfe = self.feature_buffer.get_feature_window(market.market_id)
                if _feat_lfe is not None:
                    _p_up_lfe = self.lstm_filter.predict(_feat_lfe)
                    if _p_up_lfe is not None:
                        # 推 direction: p_up >= min_conf → UP, p_up <= 1-min_conf → DOWN
                        _lfe_dir = None
                        if _p_up_lfe >= self.lfe_min_conf:
                            _lfe_dir = "UP"
                            _lfe_conf = _p_up_lfe
                        elif _p_up_lfe <= (1.0 - self.lfe_min_conf):
                            _lfe_dir = "DOWN"
                            _lfe_conf = 1.0 - _p_up_lfe
                        if _lfe_dir is not None:
                            _lfe_ask = ask_up if _lfe_dir == "UP" else ask_down
                            # 双重 filter:
                            #   1. ask 价格范围 [min_ask, max_ask]
                            #   2. min_edge: conf - ask > min_edge (排除 ask 接近/高于 conf 的 -EV 入场)
                            _lfe_edge_raw = _lfe_conf - _lfe_ask
                            if (self.lfe_min_ask <= _lfe_ask <= self.lfe_max_ask
                                    and _lfe_edge_raw >= self.lfe_min_edge):
                                # 通过！覆盖 action / direction / target / strategy
                                action = "BUY"
                                direction = _lfe_dir
                                target_price = _lfe_ask
                                strategy = "lstm_fallback"
                                confidence = _lfe_conf
                                _hts_tagged = True  # 强制 hold-to-settle
                                _signal_source = "lstm_fallback"
                                # Kelly 仿照微结构：用 edge ≈ (conf - ask) 作为预期 alpha
                                _lfe_edge = max(0.01, _lfe_conf - _lfe_ask)
                                kelly_size = self._kelly_size(_lfe_edge, _lfe_ask, balance, _lfe_conf)
                                if 0 < kelly_size < self.min_order_usdc:
                                    kelly_size = self.min_order_usdc
                                logger.info(
                                    f"[LSTM_FALLBACK_ENTRY] {direction} 市场={market.market_id[:16]} "
                                    f"p_up={_p_up_lfe:.3f} conf={_lfe_conf:.3f} ask={_lfe_ask:.3f} "
                                    f"kelly=${kelly_size:.1f} → 强制 hold_to_settlement"
                                )
            except Exception as _lfe_err:
                logger.debug(f"[LSTM_FALLBACK_ENTRY] 异常 {_lfe_err}")

        # 日志
        if action == "BUY":
            logger.info(
                f"入场信号 {direction} edge={abs_edge:.4f} "
                f"fv={fv_up:.3f} ask_up={ask_up:.3f} ask_dn={ask_down:.3f} mid={market_mid_up:.3f} "
                f"conf={confidence:.2f} kelly=${kelly_size:.1f} "
                f"strategy={strategy} phase={phase} T={time_remaining:.0f}s src={_signal_source}"
            )
        elif abs_edge > self.base_min_edge and action == "NONE" and phase not in ("blocked", "early"):
            # 有 edge 但被过滤 — 诊断用
            blocked_dir = "UP" if edge_up >= edge_down else "DOWN"
            logger.debug(
                f"信号被过滤 {blocked_dir} edge={abs_edge:.4f} conf={confidence:.2f} "
                f"mid={market_mid_up:.3f} phase={phase} T={time_remaining:.0f}s"
            )

        return Signal(
            market_id=market.market_id,
            action=action,
            direction=direction,
            edge=abs_edge,
            fair_value_up=fv_up,
            market_mid_up=market_mid_up,
            obi_signal=obi_raw,
            combined_score=combined_edge,
            time_remaining_s=time_remaining,
            vol=vol or self.vol_fallback,
            kelly_size_usdc=kelly_size,
            target_price=target_price,
            strategy=strategy,
            time_phase=phase,
            confidence=confidence,
            ask_up=ask_up,
            ask_dn=ask_down,
            # 若任何下游门把 action 清成 NONE，HTS 标记自动作废
            hold_to_settlement=(_hts_tagged and action == "BUY"),
            signal_source=_signal_source,
            # May26 C: 模型版本/温度 tag (供 trades.csv 跨模型 EV 分析)
            model_version=(getattr(self.lstm_filter, "version", "") if self.lstm_filter else ""),
            model_temperature=(getattr(self.lstm_filter, "temperature", 1.0) if self.lstm_filter else 1.0),
        )

    # ------------------------------------------------------------------
    # 退出信号
    # ------------------------------------------------------------------
    def compute_exit(
        self,
        market: Market,
        position: Position,
        btc_feed: BtcFeed,
        ob_manager: OrderbookManager,
    ) -> Signal:
        """
        计算退出信号。每个循环对所有有持仓的市场调用。

        退出条件（按优先级）：
          0. Spread 检查：spread > exit_max_spread → 禁止卖出，持仓到结算
             （Polymarket 5min 二元期权 spread 常达 10-40 cents，
              卖出 = 白送做市商利润。不如持仓赌结算）
          1. 目标利润: P&L >= exit_target_pct（且 spread 合理）
          2. 时间到期: 距结算 < exit_time_s 且有利润（且 spread 合理）

        重要决策变更（v3.1）：
          - 移除基于 bid 的止损 — spread 过大时 bid 不反映真实价值
          - 持仓到结算是 5min 二元期权的最优策略（结算支付 $1 或 $0）
          - 只在 spread 窄且有利润时才提前卖出
        """
        exchange_btc = btc_feed.get_price()
        vol = btc_feed.get_volatility() or self.vol_fallback
        time_remaining = market.seconds_remaining

        # ====== Hold-to-Settle 实验持仓：完全跳过所有早退（May16 方案 A）======
        # 这类仓位由 HTS 实验创建，刻意承受 -100% 风险换取自然结算 EV
        # 不走 entropy / SPIKE / MEDIUM / HARD_SL / borderline_exit / dynamic_stop
        # 唯一退出路径：market.is_settled = True（自然到期，由 main.py 结算逻辑接管）
        if getattr(position, 'hold_to_settlement', False):
            return self._hold_signal(market, position, vol, time_remaining)

        # ====== 6-21: hold-to-resolution 主开关 ======
        # 普通方向仓(UP/DOWN)全程 hold 到结算, 跳过所有早退(HARD_SL/SPIKE/MEDIUM/TP/ev_reversed)。
        # 数据依据: 信号方向~60%真实准确率(Gamma 363笔), scalp早退在杀赢家(把62%毁成40-50%实现)。
        # ARB 仓不受影响(走下面专门逻辑)。dry-run 验证中。
        if self.hold_to_resolution and str(position.direction or "") in ("UP", "DOWN"):
            return self._hold_signal(market, position, vol, time_remaining)

        # ====== ARB 持仓特殊处理（May05 修复）======
        # ARB 双腿对冲：数学保证 P(YES)+P(NO)=$1，必有一边赢 → 直接 hold（不能 SELL 否则丢锁定利润）
        # ARB_*_LEG 单腿裸位：本质是方向赌博，需要 SL 保护（BTC 反向移动时及时止损）
        # ARB_V2 / ARB_V2_LEG_FAILED：由 AsyncArbExecutor 管理生命周期，compute_exit 不插手
        _dir_str = str(position.direction or "")
        if _dir_str in ("ARB", "ARB_V2"):
            # 完整对冲必赢，直接 hold
            return self._hold_signal(market, position, vol, time_remaining)
        if _dir_str == "ARB_V2_LEG_FAILED":
            # ARB_V2 expensive leg 单腿等待补腿/T-150s 强退
            # 由 AsyncArbExecutor.tick_arb_v2_lifecycle 全权管理
            # compute_exit 必须 hold，避免方向交易的 HR_TP / HARD_SL 误触发
            # （首笔 #2158553 实战教训：ARB_V2_LEG_FAILED 被 HR_FULL_TP 错误卖出 -$1.75）
            return self._hold_signal(market, position, vol, time_remaining)
        if _dir_str in ("ARB_UP_LEG", "ARB_DOWN_LEG"):
            # 单腿裸位：BTC 反向超阈值时 SL 保护
            # 不走 hard_sl / spike / medium（因为 buy 价不是市场 mid，drawdown 计算不准）
            # 用 BTC 价格直接判断方向反转
            _arb_leg_sl_pct = 0.20  # BTC 反向移动 0.20% 即止损（5min/15min 市场 BTC 典型波动 0.36%）
            current_btc_arb = exchange_btc
            if self._chainlink_feed is not None:
                _cl = self._chainlink_feed.get_price()
                if _cl is not None:
                    current_btc_arb = _cl
            if current_btc_arb and market.start_price > 0:
                disp_pct = (current_btc_arb - market.start_price) / market.start_price * 100
                # ARB_UP_LEG: 我方赌 UP，BTC 跌 → SL
                # ARB_DOWN_LEG: 我方赌 DOWN，BTC 涨 → SL
                bad_dir = (
                    (_dir_str == "ARB_UP_LEG" and disp_pct < -_arb_leg_sl_pct)
                    or (_dir_str == "ARB_DOWN_LEG" and disp_pct > _arb_leg_sl_pct)
                )
                if bad_dir:
                    # 取出 sell_price (best bid for our token)
                    _arb_book = ob_manager.get_book(position.token_id)
                    _arb_sell_price = (
                        _arb_book.best_bid if (_arb_book and _arb_book.best_bid)
                        else position.avg_price * 0.5  # fallback
                    )
                    logger.warning(
                        f"💀 ARB_LEG_SL: {_dir_str} 市场={market.market_id[:20]} "
                        f"BTC disp={disp_pct:+.3f}% 反向 ≥ {_arb_leg_sl_pct}% "
                        f"sell@{_arb_sell_price:.3f} → 止损 vs 赌结算"
                    )
                    return self._sell_signal(
                        market, position, _arb_sell_price, vol, time_remaining,
                        exit_reason="arb_leg_sl", edge=0.0,
                    )
            return self._hold_signal(market, position, vol, time_remaining)

        # 退出判断也用 Chainlink 价格（对齐结算源）
        current_btc = exchange_btc
        if self._chainlink_feed is not None:
            cl_px = self._chainlink_feed.get_price()
            if cl_px is not None:
                current_btc = cl_px

        # 获取持仓 token 的订单簿
        if position.direction == "UP":
            book = ob_manager.get_book(market.token_id_up)
        else:
            book = ob_manager.get_book(market.token_id_down)

        sell_price = 0.0
        spread = 1.0  # 默认假设 spread 极大
        if book:
            if book.best_bid:
                sell_price = book.best_bid
            elif book.mid_price:
                sell_price = book.mid_price * 0.99
            if book.spread is not None:
                spread = book.spread

        # Fix C (2026-05-02 复盘 #2132230)：持仓 DIAG（每 30s 打印一次）
        # 之前 DIAG 只对'当前窗口市场'打印，导致持仓中段（中长持仓）状态完全黑盒
        # 复盘 -$3.22 单时无法看到 DOWN 价格在 9 分钟里的演变路径
        try:
            import time as _diag_time
            _diag_now_pos = int(_diag_time.time())
            if not hasattr(self, '_pos_diag_ts'):
                self._pos_diag_ts = {}
            _last_pos_diag = self._pos_diag_ts.get(market.market_id, 0)
            if _diag_now_pos - _last_pos_diag >= 30:  # 30 秒一次
                self._pos_diag_ts[market.market_id] = _diag_now_pos
                _pnl_diag = (
                    (sell_price - position.avg_price) / position.avg_price * 100
                    if (sell_price > 0 and position.avg_price > 0) else 0.0
                )
                _disp_diag = (
                    (current_btc - market.start_price) / market.start_price * 100
                    if (current_btc and market.start_price > 0) else 0.0
                )
                logger.info(
                    f"[POS-DIAG] {position.direction} {market.market_id[:16]} "
                    f"avg={position.avg_price:.3f} bid={sell_price:.3f} "
                    f"P&L={_pnl_diag:+.1f}% spread={spread:.3f} "
                    f"T={time_remaining:.0f}s BTC_disp={_disp_diag:+.4f}%"
                )
        except Exception as _e_diag:
            logger.debug(f"POS-DIAG 异常: {_e_diag}")

        # ====== 0.0z: Entropy Collapse Insider Alert（May08 P1.1）======
        # 监控本市场 H(mid) 时间序列；dH/dt > k·σ 且方向与持仓不利 → 强退
        # 防 #2153676 类 informed flow（GTC mid_drift 截到的反向损失）
        if self.ec_enabled and book is not None and book.mid_price:
            try:
                _ec_now = _t_mod.time()
                _ec_alert, _dH, _sigma, _coll_dir = self._check_entropy_collapse(
                    market.market_id, book.mid_price, _ec_now
                )
                if _ec_alert:
                    _last_alert = self._entropy_last_alert_ts.get(market.market_id, 0.0)
                    # 同 market 30s 内不重复 alert
                    if _ec_now - _last_alert >= 30:
                        self._entropy_last_alert_ts[market.market_id] = _ec_now
                        _unfavorable = (
                            (position.direction == "UP" and _coll_dir == "DOWN")
                            or (position.direction == "DOWN" and _coll_dir == "UP")
                        )
                        logger.warning(
                            f"[ENTROPY_COLLAPSE] {position.direction} 市场={market.market_id[:20]} "
                            f"mid={book.mid_price:.3f} dH={_dH:+.4f} σ={_sigma:.4f} "
                            f"k={abs(_dH) / max(_sigma, 1e-6):.1f}σ collapse→{_coll_dir} "
                            f"{'UNFAVORABLE 强退' if _unfavorable else 'FAVORABLE 继续持仓'}"
                        )
                        if _unfavorable and self.ec_unfavorable_exit and sell_price > 0:
                            return self._sell_signal(
                                market, position, sell_price, vol, time_remaining,
                                exit_reason="entropy_collapse", edge=0.0,
                            )
            except Exception as _ec_err:
                logger.debug(f"Entropy collapse check 异常: {_ec_err}")

        # ====== 0.0a: SPIKE + MEDIUM protection (3 层 SL 覆盖盲区) ======
        # 2026-05-04 v4 增加 medium-window SL（30s/15%），覆盖 5-30s 慢崩盲区
        # 实战教训：4 笔 LOSS 全部 hold < 90s，spike 5s 太短抓不到累计崩跌
        # 三层覆盖：5s/8%（跳水）→ 30s/15%（中速崩）→ 90s+/4%（慢性下跌）
        if (self.hard_sl_enabled and sell_price > 0 and position.entry_ts > 0):
            import time as _t_spike
            _now_spike = _t_spike.time()
            _hist = self._bid_history.setdefault(market.market_id, [])
            _hist.append((_now_spike, sell_price))
            # 按最长窗口（默认 30s）清理（防 dict 无限增长）
            _cutoff_long = _now_spike - self._bid_history_max_age_s
            while _hist and _hist[0][0] < _cutoff_long:
                _hist.pop(0)

            if len(_hist) >= 2:
                # 第 1 层：SPIKE（5s 窗 / 8% 阈值，informed flow）
                _spike_cutoff = _now_spike - self.spike_window_s
                _spike_records = [(t, b) for t, b in _hist if t >= _spike_cutoff]
                if _spike_records:
                    _max_bid_5s = max(b for _, b in _spike_records)
                    if _max_bid_5s > 0:
                        _spike_drop = (_max_bid_5s - sell_price) / _max_bid_5s
                        if _spike_drop >= self.spike_drop_pct:
                            logger.warning(
                                f"⚡ HARD_SL_SPIKE: {position.direction} 市场={market.market_id[:20]} "
                                f"max_bid_5s={_max_bid_5s:.3f} cur_bid={sell_price:.3f} "
                                f"drop={_spike_drop:.1%} in {self.spike_window_s}s ≥ {self.spike_drop_pct:.0%} "
                                f"→ informed flow / news 跳水，立即 FAK 强退"
                            )
                            return self._sell_signal(
                                market, position, sell_price, vol, time_remaining,
                                exit_reason="hard_sl", edge=0.0
                            )
                # 第 2 层：MEDIUM（30s 窗 / 15% 阈值，BTC 反转 / 中速崩）
                _max_bid_30s = max(b for _, b in _hist)
                if _max_bid_30s > 0:
                    _medium_drop = (_max_bid_30s - sell_price) / _max_bid_30s
                    if _medium_drop >= self.medium_drop_pct:
                        logger.warning(
                            f"📉 HARD_SL_MEDIUM: {position.direction} 市场={market.market_id[:20]} "
                            f"max_bid_{self.medium_window_s}s={_max_bid_30s:.3f} cur_bid={sell_price:.3f} "
                            f"drop={_medium_drop:.1%} in {self.medium_window_s}s ≥ {self.medium_drop_pct:.0%} "
                            f"→ BTC 反转 / 中速崩，立即 FAK 强退"
                        )
                        return self._sell_signal(
                            market, position, sell_price, vol, time_remaining,
                            exit_reason="hard_sl", edge=0.0
                        )

        # ====== 0.0: P0 硬性 P&L 止损（最高优先级，先于所有其他逻辑）======
        # 2026-05-03 加固：复盘平均 LOSS=-41.8%、最大 LOSS=-97.1%（数学期望负）
        # 借鉴 Homerun stop_loss_pct=4%（v3 调优后采纳 4% — 二元市场方向错就退，不赌反弹）
        # （Homerun 用 mid 是 bug 我们不抄）
        # ★ 三道独立硬底，任一触发即 FAK 立即出场，防 -50%~-97% 灾难性单笔
        if (self.hard_sl_enabled and sell_price > 0 and position.avg_price > 0
                and position.entry_ts > 0):
            import time as _t_hard
            _hold_hard = _t_hard.time() - position.entry_ts
            # 90s 激活窗内不武装（防入场即被 spread 噪音砸出）
            if _hold_hard >= self.hard_sl_activation_s:
                drawdown = (position.avg_price - sell_price) / position.avg_price
                # May04 修复：Diamond Hands 触发后 dynamic_sl_pct（更紧）覆盖默认 hard_sl
                # 语义：模型 EV 高度看好时任何回撤都视为反转，更保守 SL 保护利润
                effective_sl = self.hard_sl_threshold
                if position.dynamic_sl_pct > 0:
                    effective_sl = min(effective_sl, position.dynamic_sl_pct)
                if drawdown >= effective_sl:
                    _sl_tag = "HARD_SL_DH" if effective_sl < self.hard_sl_threshold else "HARD_SL"
                    logger.warning(
                        f"💀 {_sl_tag}: {position.direction} 市场={market.market_id[:20]} "
                        f"entry={position.avg_price:.3f} bid={sell_price:.3f} "
                        f"drawdown={drawdown:.1%} ≥ {effective_sl:.0%} 硬底 "
                        f"hold={_hold_hard:.0f}s T={time_remaining:.0f}s → FAK 强退"
                    )
                    return self._sell_signal(
                        market, position, sell_price, vol, time_remaining,
                        exit_reason="hard_sl", edge=0.0
                    )

        # ====== 0.05: Force flatten by timeframe（临近结算强退）======
        # 复盘 #2140420（2026-05-03 15:02 SETTLE @0 -$4.95）：UP 持仓未及时止损
        # 直接归零结算。借鉴 Homerun force_flatten_5m=30s / 15m=75s。
        # 微利（profit < max_profit_pct）也强退 — 不赌结算。
        if (self.force_flatten_enabled and sell_price > 0 and position.avg_price > 0):
            interval_min_ff = getattr(market, "interval_minutes", 5)
            ff_threshold = (
                self.force_flatten_15m_s if interval_min_ff == 15
                else self.force_flatten_5m_s
            )
            if 0 < time_remaining <= ff_threshold:
                pnl_ff = (sell_price - position.avg_price) / position.avg_price
                if pnl_ff < self.force_flatten_max_profit_pct:
                    logger.warning(
                        f"⏱️ FORCE_FLATTEN: {position.direction} 市场={market.market_id[:20]} "
                        f"T={time_remaining:.0f}s ≤ {ff_threshold}s ({interval_min_ff}min窗口) "
                        f"P&L={pnl_ff:+.1%} < {self.force_flatten_max_profit_pct:.0%} "
                        f"sell@{sell_price:.3f} → 强退不赌结算"
                    )
                    return self._sell_signal(
                        market, position, sell_price, vol, time_remaining,
                        exit_reason="force_flatten", edge=0.0
                    )

        # ====== 0.1: Underwater timeout（持仓水下太久强退）======
        # 修"等 BTC 反转 bid 已跌 70%"根因：仓位持仓 > 10 min 且亏损 > 8% → 不等反转
        if (self.uw_timeout_enabled and sell_price > 0 and position.avg_price > 0
                and position.entry_ts > 0):
            import time as _t_uw
            _hold_uw = _t_uw.time() - position.entry_ts
            if _hold_uw >= self.uw_timeout_hold_s:
                pnl_uw = (sell_price - position.avg_price) / position.avg_price
                if pnl_uw <= -self.uw_timeout_loss_pct:
                    logger.warning(
                        f"⌛ UW_TIMEOUT: {position.direction} 市场={market.market_id[:20]} "
                        f"hold={_hold_uw:.0f}s ≥ {self.uw_timeout_hold_s}s "
                        f"P&L={pnl_uw:.1%} ≤ -{self.uw_timeout_loss_pct:.0%} "
                        f"bid={sell_price:.3f} → 不等反转，强退"
                    )
                    return self._sell_signal(
                        market, position, sell_price, vol, time_remaining,
                        exit_reason="underwater_timeout", edge=0.0
                    )

        # ====== 0. 交易所价格止损（最高优先级，不受 spread 限制）======
        # Polymarket 结算源是 Chainlink Data Streams（亚秒更新），而非链上聚合器（每 ~27s 才更新）。
        # 两者最大可差 $100+（聚合器在 0.5% 阈值内不更新）。
        # 改用交易所现货价（OKX/Bybit 亚秒级），与 Data Streams 同源、同步性更好。
        if (current_btc and market.start_price > 0 and sell_price > 0):
            pos_wants_up = (position.direction == "UP")
            ex_says_up = (current_btc >= market.start_price)
            ex_disp_pct = abs(current_btc - market.start_price) / market.start_price * 100

            # ★ 区间自适应止损阈值：15min 市场剩余时间长，需更高阈值
            interval = getattr(market, "interval_minutes", 5)
            recovery_ratio = -1.0  # 仅5min市场使用，15min用-1标记
            if interval == 15:
                if time_remaining > 180:
                    cl_stop_threshold = 0.15
                elif time_remaining > 90:
                    cl_stop_threshold = 0.10
                elif time_remaining > 30:
                    cl_stop_threshold = 0.05
                else:
                    cl_stop_threshold = 0.03
            else:
                # 5min 市场：综合剩余时间 + 当前位移，动态估算反转概率
                # BTC 典型短期波动速度约 0.0012%/s（5min 总波动约 0.36%@77k≈$277）
                # 恢复比率 = 期望波动/当前位移：比值越大 → 反转越容易 → 阈值越宽
                expected_move_pct = 0.0012 * max(time_remaining, 1)
                recovery_ratio = (expected_move_pct / ex_disp_pct) if ex_disp_pct > 0 else 10.0
                if recovery_ratio > 2.5:
                    # 期望波动 >> 当前位移：很可能只是短暂越过start → 宽容，不急着止损
                    cl_stop_threshold = 0.10
                elif recovery_ratio > 1.0:
                    # 期望波动 ≈ 当前位移：有一定反转可能 → 中等阈值
                    cl_stop_threshold = 0.05
                else:
                    # 期望波动 << 当前位移：反转概率低 → 收紧，确认后尽早离场
                    cl_stop_threshold = 0.03

            # 交易所价格在对面方向偏移超过阈值 → Data Streams 大概率同向 → 结算大概率反方向
            if ex_says_up != pos_wants_up and ex_disp_pct > cl_stop_threshold:
                logger.info(
                    f"交易所止损(替代CL): {position.direction} 但 EX={'UP' if ex_says_up else 'DOWN'} "
                    f"EX偏移={ex_disp_pct:.3f}% 阈值={cl_stop_threshold:.3f}% "
                    f"恢复比率={recovery_ratio:.1f} "
                    f"EX=${current_btc:,.2f} 开盘=${market.start_price:,.2f} "
                    f"sell@{sell_price:.3f} spread={spread:.3f} "
                    f"T={time_remaining:.0f}s {interval}min市场={market.market_id[:20]}"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="chainlink_stop", edge=0.0
                )

        # ====== 0.4: BTC 反转 + 持仓亏损 联合止损（chainlink_stop 兜底）======
        # 复盘（2026-05-02 14:35 #2132857, -$3.40）：
        # 持仓 9 分钟，BTC 从 +0.04% → -0.05%（完全反转），但 chainlink_stop 阈值 0.05%-0.15%
        # 全程没触发。UP token 从 0.70 跌到 0.02 时才被动出场。
        # 修复: BTC 已进入对手方向 + 持仓亏 5%+ + 持仓 60s+ → 立即止损
        if (current_btc and market.start_price > 0 and sell_price > 0
                and position.entry_ts > 0):
            import time as _t_brl
            _hold_s_brl = _t_brl.time() - position.entry_ts
            pos_wants_up_brl = (position.direction == "UP")
            ex_says_up_brl = (current_btc >= market.start_price)
            ex_disp_pct_brl = abs(current_btc - market.start_price) / market.start_price * 100
            pnl_brl = (sell_price - position.avg_price) / position.avg_price if position.avg_price > 0 else 0.0

            # 复盘（2026-05-03 00:37）：60s 最低持仓让 position 在 60s 内暴跌
            # 实际触发样本：所有 -12% 至 -53% 的大亏（hold=60-216s）
            # 改为 30s 早期检测：P&L 跨过 -5% 时立即止损，避免 -30% 大亏
            if (ex_says_up_brl != pos_wants_up_brl
                    and ex_disp_pct_brl > 0.02
                    and pnl_brl < -0.05
                    and _hold_s_brl > 30):
                logger.info(
                    f"BTC反转亏损止损: {position.direction} "
                    f"BTC偏移={ex_disp_pct_brl:.4f}%(对手方向) "
                    f"P&L={pnl_brl:.1%} hold={_hold_s_brl:.0f}s "
                    f"sell@{sell_price:.3f} T={time_remaining:.0f}s "
                    f"市场={market.market_id[:20]}"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="btc_reversal_loss_stop", edge=0.0
                )

        # ====== 0.45: 模型严重反转主动退出 ======
        # 复盘（2026-05-02 14:42 #2132857）：模型 fv_up 从 0.78 跌到 0.18，
        # 但持有 UP 头寸的我们没有"模型反转 → 主动退出"机制，错失止损时机。
        # 修复: 持仓 60s+ 且模型严重反转（fv 反向偏离 > 0.20）→ 立即退出
        # 与原 bayesian_flip 不同：这里看 fv_up 绝对值（不是对手 edge），更直接
        if (current_btc and market.start_price > 0 and time_remaining > 60
                and position.entry_ts > 0):
            import time as _t_mr
            _hold_s_mr = _t_mr.time() - position.entry_ts
            if _hold_s_mr > 60:
                fv_up_now_mr = self._calc_fair_value_up(
                    current_btc, market.start_price, time_remaining, vol
                )
                # 持 UP 但模型 fv_up < 0.30（极度看跌）→ 退出
                # 持 DOWN 但模型 fv_up > 0.70（极度看涨）→ 退出
                model_reversed = (
                    (position.direction == "UP" and fv_up_now_mr < 0.30) or
                    (position.direction == "DOWN" and fv_up_now_mr > 0.70)
                )
                if model_reversed and sell_price > 0:
                    logger.info(
                        f"模型反转止损: {position.direction} "
                        f"fv_up_now={fv_up_now_mr:.3f}(应该利我但已反转) "
                        f"hold={_hold_s_mr:.0f}s sell@{sell_price:.3f} "
                        f"T={time_remaining:.0f}s 市场={market.market_id[:20]}"
                    )
                    return self._sell_signal(
                        market, position, sell_price, vol, time_remaining,
                        exit_reason="model_reversal_stop", edge=0.0
                    )

        # ====== 0.5: BTC 快速移动预警退出（Chainlink 跳空预防）======
        # Chainlink 偏差触发阈值 0.5%，更新延迟 1-3min。
        # 若 BTC 现货 3min 内已移动 > cl_warn_pct（默认0.35%，逼近触发线），
        # 且方向对持仓不利 → Chainlink 大概率即将更新 → 流动性可能枯竭 → 主动退出。
        # 2012527 复盘：BTC上涨后Chainlink更新，DOWN token bid 1秒内从0.50崩至0.23，FAK 8次失败
        btc_3m = btc_feed.price_change_pct(180)
        if btc_3m is not None and sell_price > 0:
            against_pos = (
                (position.direction == "DOWN" and btc_3m > self.cl_warn_pct) or
                (position.direction == "UP"   and btc_3m < -self.cl_warn_pct)
            )
            if against_pos:
                logger.warning(
                    f"[CL预警] BTC 3min={btc_3m:+.3f}% 逼近Chainlink更新阈值 "
                    f"持{position.direction}方向不利 sell@{sell_price:.3f} "
                    f"T={time_remaining:.0f}s 市场={market.market_id[:20]}"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="cl_warning_exit", edge=0.0
                )

        # ====== 0.6: 临近结算亏损强制止损（穿越 spread 门）======
        # 问题根因：BTC 急跌时做市商撤单，sell_price=0 / spread极大
        #           → 所有退出机制被 spread 门拦截 → 持仓到结算归零
        # 复盘：2022973/2024938/2026583 三笔合计 -$14.3，均属此路径
        # 修复：T<90s + BTC 方向确认（>0.05% 偏移）+ 亏损 >closing_loss_pct
        #       → 以 floor=0.05 触发 FAK；FAK 内部用 REST 查询真实 bid 再成交
        if (time_remaining < 90 and current_btc and market.start_price > 0
                and position.avg_price > 0):
            _pos_up = (position.direction == "UP")
            _btc_up = (current_btc >= market.start_price)
            _btc_disp = abs(current_btc - market.start_price) / market.start_price * 100
            if (_pos_up != _btc_up) and _btc_disp > 0.05:
                _est_pnl = ((sell_price - position.avg_price) / position.avg_price
                            if sell_price > 0 else -1.0)
                if _est_pnl < -self.closing_loss_pct:
                    _floor_sell = sell_price if sell_price >= 0.05 else 0.05
                    logger.info(
                        f"临近结算止损: {position.direction} P&L≈{_est_pnl:.1%} "
                        f"BTC偏移={_btc_disp:.3f}% T={time_remaining:.0f}s "
                        f"sell@{_floor_sell:.3f} 市场={market.market_id[:20]}"
                    )
                    return self._sell_signal(
                        market, position, _floor_sell, vol, time_remaining,
                        exit_reason="closing_loss_stop", edge=0.0
                    )

        # 预先计算 P&L（用于动态 spread gate）
        _pnl_provisional = (
            (sell_price - position.avg_price) / position.avg_price
            if (sell_price > 0 and position.avg_price > 0)
            else 0.0
        )

        # 动态 spread gate（v6.1）：盈利时放宽 spread 容忍，避免错失锁利窗口
        # 复盘（2026-05-02 14min hold trade #2131260）：spread > 12c 阻断了所有
        # Bellman target_hit，只能靠 chainlink_stop 救场（运气）。
        # 盈利越多，让一点 spread 给做市商也划算。亏损时不放宽（避免低 bid 加大亏损）。
        # 例：P&L=0% → max=12c；P&L=10% → max=13.2c；P&L=20% → max=14.4c
        _spread_factor = max(1.0, 1.0 + _pnl_provisional)
        _dynamic_max_spread = self.exit_max_spread * _spread_factor

        # 无法获取卖价 或 spread 太大 → 持有到结算
        if sell_price <= 0 or spread > _dynamic_max_spread:
            # 但如果连 sell_price 都没有，Chainlink 止损也无法执行
            if spread > _dynamic_max_spread:
                logger.debug(
                    f"退出检查: spread={spread:.3f} > {_dynamic_max_spread:.3f}"
                    f"(基线{self.exit_max_spread:.2f}×{_spread_factor:.2f}) "
                    f"P&L={_pnl_provisional:+.1%} → 持仓到结算 市场={market.market_id[:20]}"
                )
            return self._hold_signal(market, position, vol, time_remaining)

        # P&L 计算（基于 bid，仅在 spread 合理时才有意义）
        pnl_pct = _pnl_provisional


        # ====== 0.7 贝叶斯翻转止损 ======（v7: 已禁用）
        # 移除原因（2026-05-02 复盘）：
        #   1) S5 量能信号 BVR 翻转幅度 0.96-1.00 频繁出现，导致 fv_up 秒级摆动
        #   2) bayesian_flip 用 fv_up 实时计算对手 edge，被 fv_up 噪音放大
        #   3) 实测：100% 入场后 5-23 秒触发 flip，闪退率 100%
        # Garfield 引擎根本不做 post-entry signal-flip 退出——只用价格止盈/止损/时间退出。
        # 我们改用：
        #   - pre-entry momentum prior 修正（line 690+）让入场决策更稳健
        #   - 保留 chainlink_stop / reversal_stop / closing_loss_stop / target_hit / time_exit
        # 通过环境变量 BAYESIAN_FLIP_ENABLED=true 可重新启用（用于 A/B 对比）
        import os as _os_bay
        _bayes_enabled = _os_bay.getenv("BAYESIAN_FLIP_ENABLED", "false").lower() == "true"
        if _bayes_enabled and current_btc and market.start_price > 0 and time_remaining > self.exit_time_s:
            fv_up_now = self._calc_fair_value_up(current_btc, market.start_price, time_remaining, vol)
            if position.direction == "UP":
                # 持 UP → 检查 DOWN 是否出现正 edge
                opp_book = ob_manager.get_book(market.token_id_down)
                opp_ask = opp_book.best_ask if (opp_book and opp_book.best_ask) else None
                if opp_ask is None:
                    opp_ask = 1.0 - market_mid_up if market_mid_up else None
                if opp_ask is not None:
                    edge_opp = (1.0 - fv_up_now) - opp_ask  # DOWN 方向 edge
                    # 入场后冷却：30s 内不允许 bayesian_flip，给信号验证时间
                    import time as _t_bay
                    _hold_s = _t_bay.time() - position.entry_ts if position.entry_ts > 0 else 999
                    if (edge_opp > self.exit_bayesian_threshold
                            and sell_price >= position.avg_price * 0.15
                            and _hold_s >= self.bayesian_flip_min_hold_s):
                        logger.info(
                            f"贝叶斯翻转止损: 持 UP 但 DOWN edge={edge_opp:.3f} > {self.exit_bayesian_threshold} "
                            f"fv_up={fv_up_now:.3f} opp_ask={opp_ask:.3f} "
                            f"P&L={pnl_pct:.1%} sell@{sell_price:.3f} T={time_remaining:.0f}s "
                            f"hold={_hold_s:.0f}s 市场={market.market_id[:20]}"
                        )
                        return self._sell_signal(
                            market, position, sell_price, vol, time_remaining,
                            exit_reason="bayesian_flip", edge=0.0
                        )
            else:  # DOWN
                # 持 DOWN → 检查 UP 是否出现正 edge
                opp_book = ob_manager.get_book(market.token_id_up)
                opp_ask = opp_book.best_ask if (opp_book and opp_book.best_ask) else None
                if opp_ask is None:
                    opp_ask = market_mid_up
                if opp_ask is not None:
                    edge_opp = fv_up_now - opp_ask  # UP 方向 edge
                    # 入场后冷却：30s 内不允许 bayesian_flip
                    import time as _t_bay
                    _hold_s = _t_bay.time() - position.entry_ts if position.entry_ts > 0 else 999
                    if (edge_opp > self.exit_bayesian_threshold
                            and sell_price >= position.avg_price * 0.15
                            and _hold_s >= self.bayesian_flip_min_hold_s):
                        logger.info(
                            f"贝叶斯翻转止损: 持 DOWN 但 UP edge={edge_opp:.3f} > {self.exit_bayesian_threshold} "
                            f"fv_up={fv_up_now:.3f} opp_ask={opp_ask:.3f} "
                            f"P&L={pnl_pct:.1%} sell@{sell_price:.3f} T={time_remaining:.0f}s "
                            f"hold={_hold_s:.0f}s 市场={market.market_id[:20]}"
                        )
                        return self._sell_signal(
                            market, position, sell_price, vol, time_remaining,
                            exit_reason="bayesian_flip", edge=0.0
                        )

        # ====== 1. Homerun 4-tier 止盈系统（May04 移植，替代 Bellman 退出）======
        # 来源：garfield-poly-quant，4 层组合：
        #   Tier 1 (阶梯)：pnl ≥ tp_pct×0.5 → 平 50%，让剩下 hold
        #   Tier 2 (全平)：pnl ≥ tp_pct → 全平
        #   Tier 3 (追踪)：peak_pnl ≥ trailing_arm + drawdown_from_peak ≥ trailing_drawdown → 全平
        #   Tier 4 (Bayesian EV gates)：
        #     - EV ≤ bayes_ev_reverse → escape pod，立即逃
        #     - EV ≥ bayes_ev_enhance → SL→breakeven, TP→99% (Diamond Hands)
        if self.homerun_enabled and sell_price > 0 and position.avg_price > 0:
            import time as _t_hr
            _hr_now = _t_hr.time()
            # 持仓时长（用于 Diamond Hands min_hold 保护）
            _hr_hold_s = (_hr_now - position.entry_ts) if position.entry_ts > 0 else 0.0

            # 更新 peak_price（trailing TP 基准）
            if sell_price > position.peak_price:
                position.peak_price = sell_price

            # peak_pnl_pct + drawdown_from_peak_pct
            peak_pnl_pct = (
                (position.peak_price - position.avg_price) / position.avg_price
                if position.peak_price > 0 else 0.0
            )
            drawdown_from_peak_pct = (
                (position.peak_price - sell_price) / position.peak_price
                if position.peak_price > 0 else 0.0
            )

            # 实时 EV：fv_mine - sell_price（正 = 持有还划算）
            realtime_ev = 0.0
            if current_btc and market.start_price > 0:
                fv_up_now = self._calc_fair_value_up(
                    current_btc, market.start_price, time_remaining, vol
                )
                fv_mine = fv_up_now if position.direction == "UP" else (1.0 - fv_up_now)
                realtime_ev = fv_mine - sell_price

            # 地板价：sell_price < entry × (1+floor_pct) 时不允许 TP（防回撤太深锁了亏损）
            floor_px = position.avg_price * (1.0 + self.homerun_floor_profit_pct)

            # ── Tier 4 (Bayesian EV gates) — 优先级最高 ──
            # 4a. Escape Pod：EV 翻负立即逃（不等 SL）
            if realtime_ev <= self.homerun_ev_reverse:
                logger.warning(
                    f"🚨 HR_ESCAPE_POD: {position.direction} ev={realtime_ev:+.3f} ≤ "
                    f"{self.homerun_ev_reverse:+.2f} P&L={pnl_pct:+.1%} sell@{sell_price:.3f} "
                    f"市场={market.market_id[:20]} → 立即逃"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="ev_reversed", edge=0.0
                )

            # 4b. Diamond Hands：EV 增强 → SL→breakeven, TP→99%
            # May04 修复 1: 入场后 60s 内不允许触发（防 fv 模型在新市场不稳定时误判）
            # May04 修复 2: 持仓必须有 ≥2% 浮盈才允许 Diamond Hands（不在亏损时升 SL）
            if (realtime_ev >= self.homerun_ev_enhance
                    and _hr_hold_s >= self.homerun_dh_min_hold_s
                    and pnl_pct >= self.homerun_dh_min_pnl_pct):
                if position.dynamic_sl_pct == 0.0 or position.dynamic_sl_pct > self.homerun_enhanced_sl_pct:
                    position.dynamic_sl_pct = self.homerun_enhanced_sl_pct
                if position.dynamic_tp_pct < 0.40:
                    position.dynamic_tp_pct = self.homerun_enhanced_tp_pct
                    logger.info(
                        f"💎 HR_DIAMOND_HANDS: {position.direction} ev={realtime_ev:+.3f} ≥ "
                        f"{self.homerun_ev_enhance:+.2f} P&L={pnl_pct:+.1%} hold={_hr_hold_s:.0f}s "
                        f"→ SL→{position.dynamic_sl_pct:.0%} TP→{position.dynamic_tp_pct:.0%} "
                        f"(hold to settlement) 市场={market.market_id[:20]}"
                    )

            # ── 取实际 TP 阈值（被 Diamond Hands 覆盖时用 dynamic_tp_pct）──
            effective_tp = (
                position.dynamic_tp_pct if position.dynamic_tp_pct > 0
                else self.homerun_tp_pct
            )

            # cooldown 检查：上次 TP 动作 N 秒内不再触发
            cooldown_ok = (_hr_now - position.tp_last_action_ts) >= self.homerun_tp_cooldown_s

            # 地板价检查：低于 floor 不触发 TP
            above_floor = sell_price >= floor_px

            # ── Tier 2.5 (Double Discount TP) — mid ≥ fv × exit_target_pct 即卖 ──
            # ridark_eth 77% 策略：抓 90% 抵达目标价（动态阈值，比 HR_FULL_TP 静态 +12% 智能）
            # 仅在 dd_enabled 时启用，优先于 HR_FULL_TP（因为 dd 更精准）
            # eff_mid = 持仓 token mid（book 即持仓 token book，不需要方向分支）
            # eff_fv = 持 UP 用 fv_up_now，持 DOWN 用 1 - fv_up_now（与 Tier 4 一致，仅 Lognormal）
            if (self.dd_enabled and book is not None and book.mid_price is not None
                    and current_btc and market.start_price > 0
                    and cooldown_ok and above_floor):
                _dd_eff_mid_exit = book.mid_price
                # fv_up_now 在 1781 行的 if 块已计算；此处复用（同条件保证已绑定）
                _dd_eff_fv_exit = (
                    fv_up_now if position.direction == "UP" else (1.0 - fv_up_now)
                )
                _dd_exit_threshold = _dd_eff_fv_exit * self.dd_exit_target_pct
                if _dd_eff_mid_exit >= _dd_exit_threshold:
                    position.tp_last_action_ts = _hr_now
                    logger.info(
                        f"🎯 DD_TP_90: {position.direction} eff_mid={_dd_eff_mid_exit:.3f} ≥ "
                        f"eff_fv({_dd_eff_fv_exit:.3f}) × {self.dd_exit_target_pct} = {_dd_exit_threshold:.3f} "
                        f"sell@{sell_price:.3f} 市场={market.market_id[:20]}"
                    )
                    return self._sell_signal(
                        market, position, sell_price, vol, time_remaining,
                        exit_reason="dd_target_hit", edge=0.0, exit_ratio=1.0,
                    )

            # ── Tier 3 (Trailing TP) — 利润达 arm 后从 peak 回撤即出 ──
            trailing_armed = peak_pnl_pct >= self.homerun_trailing_arm_pct
            trailing_triggered = (
                trailing_armed
                and drawdown_from_peak_pct >= self.homerun_trailing_drawdown_pct
            )

            if trailing_triggered and cooldown_ok and above_floor:
                position.tp_last_action_ts = _hr_now
                logger.info(
                    f"🪂 HR_TRAILING_TP: {position.direction} peak_pnl={peak_pnl_pct:+.1%} "
                    f"drawdown={drawdown_from_peak_pct:.1%} ≥ {self.homerun_trailing_drawdown_pct:.0%} "
                    f"peak={position.peak_price:.3f} cur_bid={sell_price:.3f} "
                    f"市场={market.market_id[:20]}"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="trailing_tp", edge=0.0, exit_ratio=1.0
                )

            # ── Tier 2 (Full TP) — pnl ≥ effective_tp 全平 ──
            if pnl_pct >= effective_tp and cooldown_ok and above_floor:
                position.tp_last_action_ts = _hr_now
                logger.info(
                    f"🎯 HR_FULL_TP: {position.direction} P&L={pnl_pct:+.1%} ≥ {effective_tp:.0%} "
                    f"sell@{sell_price:.3f} 市场={market.market_id[:20]}"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="target_hit", edge=0.0, exit_ratio=1.0
                )

            # ── Tier 1 (Step TP) — pnl ≥ tp×0.5 且未阶梯过 ──
            # 注：当前 exit_ratio=1.0（首版与 Tier 2 等价，partial close 待下一轮实现）
            # 保留 step_tp 标签便于未来改 0.5 时切换平仓比例
            step_threshold = effective_tp * 0.5
            if (not position.is_partially_closed
                    and pnl_pct >= step_threshold
                    and cooldown_ok and above_floor):
                position.tp_last_action_ts = _hr_now
                position.is_partially_closed = True
                logger.info(
                    f"🎯 HR_STEP_TP (full close, partial pending): {position.direction} "
                    f"P&L={pnl_pct:+.1%} ≥ {step_threshold:.0%} "
                    f"sell@{sell_price:.3f} 市场={market.market_id[:20]}"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="step_tp", edge=0.0,
                    exit_ratio=1.0,  # TODO: 0.5 partial close (need order_manager 支持)
                )

        # ====== 2. 时间到期退出 ======
        if time_remaining <= self.exit_time_s:
            # 2a. 有利润 → 锁利退出
            if pnl_pct > 0.02:  # 至少 2% 利润才值得提前卖（覆盖手续费）
                logger.info(
                    f"时间到期退出: {position.direction} P&L={pnl_pct:.1%} "
                    f"T={time_remaining:.0f}s spread={spread:.3f} "
                    f"市场={market.market_id[:20]}"
                )
                return self._sell_signal(
                    market, position, sell_price, vol, time_remaining,
                    exit_reason="time_exit", edge=0.0
                )

            # 2b. 边界不确定 → 避免赌结算（核心改进）
            # BTC 与开盘价差距极小时，结果几乎是抛硬币
            # 此时卖出损失 = (avg_price - sell_price)，远小于赌输的全亏风险
            if current_btc and market.start_price > 0:
                btc_disp_pct = abs(current_btc - market.start_price) / market.start_price * 100
                # 偏移 < 0.05%（~$35 for $71k BTC）→ CL 偏差可能翻转结果
                if btc_disp_pct < 0.05 and sell_price > 0:
                    # 卖出损失 vs 赌输损失：即使只有 45% 概率赌赢，提前走也更优
                    expected_loss_sell = max(0, position.avg_price - sell_price) * position.shares
                    expected_loss_hold = position.cost * 0.50  # 约 50% 概率全亏
                    if expected_loss_sell < expected_loss_hold * 0.80:  # 卖出损失 < 80% 的赌输期望损失
                        logger.info(
                            f"边界不确定退出: {position.direction} "
                            f"BTC偏移={btc_disp_pct:.4f}% sell@{sell_price:.3f} "
                            f"卖出损失=${expected_loss_sell:.2f} vs 赌输期望=${expected_loss_hold:.2f} "
                            f"T={time_remaining:.0f}s 市场={market.market_id[:20]}"
                        )
                        return self._sell_signal(
                            market, position, sell_price, vol, time_remaining,
                            exit_reason="borderline_exit", edge=0.0
                        )

        # ====== 2c. 方向逐渐回归（T<90s 且 displacement 收窄）→ 提前离场 ======
        # 即使不在最后 30s，如果剩余不到 90s 且 BTC 正在回归到开盘价附近，
        # 说明方向不再明确，应提前离场避免结算在边界
        #
        # v3.3 改进：bid 太低时不卖，持仓赌结算更优。
        # v7.1（2026-05-02 复盘 #2132230, -$3.22 单）新增 EV 检查：
        #   原逻辑触发条件 btc_disp_pct < 0.10% 包含了"BTC 完全没动" 的真 50/50 区域。
        #   该区域下持仓 EV ≈ 0.50（半赢 $1 半输 $0），卖出 EV = sell_price - slippage。
        #   如果 sell_price ≈ 0.49 < 0.50，强制卖出反而比持仓 EV 更差，应取消退出。
        if time_remaining <= 90 and current_btc and market.start_price > 0 and sell_price > 0:
            btc_disp_pct = abs(current_btc - market.start_price) / market.start_price * 100
            pos_direction = 1 if position.direction == "UP" else -1
            btc_direction = 1 if current_btc > market.start_price else -1
            # 方向反转（BTC 不再支持我们）+ displacement 小 → 考虑提前走
            # 阈值 0.10%（≈$74）：低于此视为 BTC 回归开盘价，方向信号无效
            if btc_direction != pos_direction and btc_disp_pct < 0.10:
                min_sell = position.avg_price * 0.40

                # Fix A v2 (2026-05-03 复盘 #2136382 -$4.80 全损):
                # 原 v1: BTC 没动 → 假设 50/50 → hold_ev = 0.50 → 不卖
                # 但 informed flow 场景下 bid 已跌到 0.05，market 知道我们 95% 输
                # 50/50 假设错得离谱，让系统死扛到结算 = 全损
                #
                # v2: 优先看 market 隐含概率（sell_price ≈ bid ≈ market 给我方赢的概率）
                # market_implied < 0.20 → market 几乎确定我方输 → 立即止损（不死扛）
                # market_implied >= 0.20 → 仍模糊，沿用 EV 检查

                market_implied = sell_price  # bid 作为 market 隐含概率
                MARKET_LOSS_THRESHOLD = 0.20

                # 决定是否取消退出（让 position 继续持有）
                cancel_exit = False
                ev_log_str = ""

                if market_implied < MARKET_LOSS_THRESHOLD:
                    # 极端低：market 已定价我方输 → 不取消，让 sell_price 检查决定是否退出
                    cancel_exit = False
                    ev_log_str = f"market_implied={market_implied:.3f}<{MARKET_LOSS_THRESHOLD} 强制止损"
                else:
                    # 仍模糊：用原 EV 检查
                    if btc_disp_pct < 0.05:
                        hold_ev = 0.50
                    else:
                        fv_up_now = self._calc_fair_value_up(
                            current_btc, market.start_price, time_remaining, vol
                        )
                        hold_ev = fv_up_now if position.direction == "UP" else (1.0 - fv_up_now)
                    sell_ev = sell_price * 0.95  # 5% 滑点
                    ev_required = 1.02

                    if sell_ev < hold_ev * ev_required:
                        cancel_exit = True
                        ev_log_str = (
                            f"sell_ev={sell_ev:.3f}<hold_ev={hold_ev:.3f}×{ev_required} "
                            f"market_implied={market_implied:.3f}"
                        )

                # 执行决策
                if cancel_exit:
                    logger.info(
                        f"方向回归 EV 取消退出: {position.direction} {ev_log_str} "
                        f"BTC偏移={btc_disp_pct:.4f}% T={time_remaining:.0f}s "
                        f"→ 持仓赌结算 市场={market.market_id[:20]}"
                    )
                elif sell_price >= min_sell:
                    logger.info(
                        f"方向回归退出: {position.direction} {ev_log_str} "
                        f"sell@{sell_price:.3f} BTC偏移={btc_disp_pct:.4f}% "
                        f"T={time_remaining:.0f}s 市场={market.market_id[:20]}"
                    )
                    return self._sell_signal(
                        market, position, sell_price, vol, time_remaining,
                        exit_reason="revert_exit", edge=0.0
                    )
                else:
                    logger.info(
                        f"方向回归但 bid 太低: {position.direction} "
                        f"sell@{sell_price:.3f} < 底线{min_sell:.3f} "
                        f"({ev_log_str}) → 持仓赌结算 T={time_remaining:.0f}s "
                        f"市场={market.market_id[:20]}"
                    )

        # ====== 3. 方向逆转止损（v3.2）======
        # 如果 BTC 走势已明确反转到对手方向，且 bid > 0 + spread 合理，提前止损
        # 比持有到结��被清零好（止损 vs 全亏）
        if current_btc and market.start_price > 0:
            btc_direction = 1 if current_btc > market.start_price else -1
            pos_direction = 1 if position.direction == "UP" else -1
            btc_disp_pct = abs(current_btc - market.start_price) / market.start_price * 100

            # BTC 明确逆向移动 0.05%+（~$36 for $73k BTC）→ 我方大概率要亏
            if btc_direction != pos_direction and btc_disp_pct > 0.05:
                # 用 FV 模型估算我方当前胜率
                fv_mine = self._calc_fair_value_up(current_btc, market.start_price, time_remaining, vol)
                if position.direction == "DOWN":
                    fv_mine = 1.0 - fv_mine
                # 高价入场（≥0.65）：上行空间有限，应更早止损
                # fv_mine < 0.40（不需到 35%）且 P&L < -15% 即止损
                # 低价入场：维持原门槛 fv_mine < 0.35 且 P&L < -10%
                if position.avg_price >= 0.65:
                    stop_fv, stop_pnl = 0.40, -0.15
                else:
                    stop_fv, stop_pnl = 0.35, -0.10
                if fv_mine < stop_fv and pnl_pct < stop_pnl:
                    logger.info(
                        f"方向逆转止损: {position.direction} avg={position.avg_price:.2f} "
                        f"fv_mine={fv_mine:.3f}<{stop_fv} P&L={pnl_pct:.1%}<{stop_pnl:.0%} "
                        f"BTC_disp={btc_disp_pct:.3f}% sell@{sell_price:.3f} "
                        f"T={time_remaining:.0f}s 市场={market.market_id[:20]}"
                    )
                    return self._sell_signal(
                        market, position, sell_price, vol, time_remaining,
                        exit_reason="reversal_stop", edge=0.0
                    )

        # 其他情况 → 持仓到结算
        # 5min 二元期权结算支付 $1(正确) 或 $0(错误)
        # 在 spread 大的市场中，持仓到结算的期望值 > 止损卖出
        return self._hold_signal(market, position, vol, time_remaining)

    def _sell_signal(
        self,
        market: Market,
        position: Position,
        sell_price: float,
        vol: float,
        time_remaining: float,
        exit_reason: str,
        edge: float,
        exit_ratio: float = 1.0,
    ) -> Signal:
        return Signal(
            market_id=market.market_id,
            action="SELL",
            direction=position.direction,
            edge=edge,
            fair_value_up=0.5,
            market_mid_up=0.5,
            obi_signal=0.0,
            combined_score=0.0,
            time_remaining_s=time_remaining,
            vol=vol,
            target_price=sell_price,
            exit_reason=exit_reason,
            exit_ratio=exit_ratio,
        )

    def _hold_signal(
        self, market: Market, position: Position, vol: float, time_remaining: float
    ) -> Signal:
        return Signal(
            market_id=market.market_id,
            action="HOLD",
            direction=position.direction,
            edge=0.0,
            fair_value_up=0.5,
            market_mid_up=0.5,
            obi_signal=0.0,
            combined_score=0.0,
            time_remaining_s=time_remaining,
            vol=vol,
        )
