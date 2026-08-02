"""OB Momentum Rider — 窗口内价格动量追踪策略

依据: 30天OB全量回测(7月):
  精炼参数(v∈[0.08,0.10), ask∈[0.50,0.60], streak≥2):
    23信号 WR78.3% 均ask0.552 EV+0.231/股 (+41.9% ROI)
  宽松参数(v∈[0.08,0.20), ask∈[0.50,0.62], streak≥2):
    138信号 WR60.1% EV+0.036/股 (+6.4% ROI)

机制: 窗口 t=150s 时, 若某 token 的 ask 价格相对开盘(t=30-50s)有显著正动量,
      且 ask 处于 [0.50, 0.60] 区间(已翻转为 favorite 但未完全定价),
      且前 N 个窗口 BTC 同方向移动(趋势确认), 则 FAK 买入持有到结算。

与 Lag Sniper 互补:
  - Lag Sniper: t=180-270s, 捕获 stale quote (报价滞后)
  - Momentum Rider: t=150s, 捕获 pricing lag (定价不足)
"""

import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class MomentumSignal:
    """Momentum Rider 信号"""
    market_id: str
    direction: str          # "UP" / "DOWN"
    token_id: str
    velocity: float         # 价格动量 (ask 变化量)
    ask_price: float        # 当前 ask
    depth: float            # ask 深度
    streak: int             # 连续同方向窗口数
    confidence: float       # 置信度 [0, 1]


class MomentumRider:
    """OB 动量追踪检测器

    每个 5min 窗口内持续追踪两个 token 的 ask 价格轨迹,
    在 t=entry_t 时计算 velocity 并判断是否触发信号。
    """

    def __init__(self, config: dict):
        mr_cfg = config.get("momentum_rider", {})
        self.enabled: bool = mr_cfg.get("enabled", False)
        self.entry_t: float = mr_cfg.get("entry_t_s", 150.0)
        self.vmin: float = mr_cfg.get("vmin", 0.08)
        self.vmax: float = mr_cfg.get("vmax", 0.10)
        self.min_ask: float = mr_cfg.get("min_ask", 0.50)
        self.max_ask: float = mr_cfg.get("max_ask", 0.60)
        self.min_depth: float = mr_cfg.get("min_depth", 10.0)
        self.min_streak: int = mr_cfg.get("min_streak", 2)
        self.order_usdc: float = mr_cfg.get("order_usdc", 5.0)
        self.cooldown_s: float = mr_cfg.get("cooldown_s", 300.0)  # 每窗口最多一次

        # 基准窗口: 开盘后 30-50s 的 ask 均价作为 baseline
        self.baseline_lo: float = mr_cfg.get("baseline_lo_s", 30.0)
        self.baseline_hi: float = mr_cfg.get("baseline_hi_s", 50.0)

        # 状态追踪
        # market_id → {"token_asks": {token_id: [(elapsed, ask, size)]}, "fired": bool}
        self._state: dict[str, dict] = {}
        # market_id → 上次触发时间
        self._last_fired: dict[str, float] = {}
        # 跨窗口 streak 追踪: deque of (epoch, direction_bool)
        self._window_history: deque = deque(maxlen=20)
        self._last_window_epoch: int = 0

    def update_window_history(self, epoch: int, btc_up: bool) -> None:
        """每个窗口结算后调用, 记录方向用于 streak 计算"""
        if epoch == self._last_window_epoch:
            return
        self._last_window_epoch = epoch
        self._window_history.append((epoch, btc_up))

    def get_streak(self, direction_up: bool) -> int:
        """计算从最近窗口往回数, 连续同方向的数量"""
        streak = 0
        for _, d in reversed(self._window_history):
            if d == direction_up:
                streak += 1
            else:
                break
        return streak

    def track_ask(self, market_id: str, token_id: str, elapsed_s: float,
                  ask_price: float, ask_size: float) -> None:
        """每次 OB 更新时调用, 记录 ask 轨迹"""
        if market_id not in self._state:
            self._state[market_id] = {"token_asks": {}, "fired": False}
        state = self._state[market_id]
        if token_id not in state["token_asks"]:
            state["token_asks"][token_id] = []
        state["token_asks"][token_id].append((elapsed_s, ask_price, ask_size))

    def check_signal(self, market_id: str, token_id_up: str, token_id_down: str,
                     elapsed_s: float, btc_direction_up: Optional[bool] = None) -> Optional[MomentumSignal]:
        """在 t=entry_t 时检查是否触发信号

        Args:
            market_id: 市场 ID
            token_id_up: UP token ID
            token_id_down: DOWN token ID
            elapsed_s: 窗口已经过时间(秒)
            btc_direction_up: 当前 BTC 方向(用于 streak 匹配), None=不检查 streak

        Returns:
            MomentumSignal 或 None
        """
        if not self.enabled:
            return None

        # 时间窗口检查
        if abs(elapsed_s - self.entry_t) > 5.0:
            return None

        # 冷却/去重
        now = time.time()
        if now - self._last_fired.get(market_id, 0.0) < self.cooldown_s:
            return None

        state = self._state.get(market_id)
        if not state or state["fired"]:
            return None

        # 对两个 token 分别计算 velocity
        best_signal = None
        for token_id, is_up in [(token_id_up, True), (token_id_down, False)]:
            asks = state["token_asks"].get(token_id, [])
            if len(asks) < 5:
                continue

            # Baseline: t=30-50s 的 ask 均价
            baseline_px = [px for t, px, sz in asks
                          if self.baseline_lo <= t <= self.baseline_hi]
            # Entry: t=entry_t±5s 的 ask
            entry_px = [px for t, px, sz in asks
                       if self.entry_t - 5 <= t <= self.entry_t + 5]
            entry_sz = [sz for t, px, sz in asks
                       if self.entry_t - 5 <= t <= self.entry_t + 5]

            if not baseline_px or not entry_px:
                continue

            velocity = np.mean(entry_px) - np.mean(baseline_px)
            ask_price = np.mean(entry_px)
            depth = np.mean(entry_sz)

            # 核心过滤
            if velocity < self.vmin or velocity >= self.vmax:
                continue
            if ask_price < self.min_ask or ask_price >= self.max_ask:
                continue
            if depth < self.min_depth:
                continue

            # Streak 过滤
            streak = 0
            if self.min_streak > 0:
                if btc_direction_up is None:
                    continue  # 无法判断 streak
                streak = self.get_streak(btc_direction_up == is_up)
                if streak < self.min_streak:
                    continue

            # 置信度: velocity 越接近甜蜜点中心越高
            v_center = (self.vmin + self.vmax) / 2
            v_score = 1.0 - abs(velocity - v_center) / (self.vmax - self.vmin) * 0.5
            ask_center = (self.min_ask + self.max_ask) / 2
            a_score = 1.0 - abs(ask_price - ask_center) / (self.max_ask - self.min_ask) * 0.3
            streak_bonus = min(streak * 0.05, 0.2) if streak > 0 else 0.0
            confidence = min(1.0, v_score * a_score + streak_bonus)

            direction = "UP" if is_up else "DOWN"
            sig = MomentumSignal(
                market_id=market_id,
                direction=direction,
                token_id=token_id,
                velocity=velocity,
                ask_price=ask_price,
                depth=depth,
                streak=streak,
                confidence=confidence,
            )

            # 选 velocity 更高的
            if best_signal is None or sig.velocity > best_signal.velocity:
                best_signal = sig

        if best_signal:
            state["fired"] = True
            self._last_fired[market_id] = now
            logger.info(
                f"[MOMENTUM] 信号触发: {best_signal.direction} "
                f"v={best_signal.velocity:.3f} ask={best_signal.ask_price:.3f} "
                f"depth={best_signal.depth:.0f} streak={best_signal.streak} "
                f"conf={best_signal.confidence:.2f} 市场={market_id[:16]}"
            )
        return best_signal

    def cleanup_market(self, market_id: str) -> None:
        """市场结算后清理状态"""
        self._state.pop(market_id, None)

    def cleanup_stale(self, max_age_s: float = 600.0) -> None:
        """清理过期状态(防内存泄漏)"""
        now = time.time()
        stale = [mid for mid, ts in self._last_fired.items() if now - ts > max_age_s]
        for mid in stale:
            self._last_fired.pop(mid, None)
            self._state.pop(mid, None)
