"""
入场否决门系统（Homerun-inspired，2026-05-04 P0+P1）

设计哲学：
  入场信号是必要不充分条件。在信号产生后，11 个独立"否决门"做最后过滤。
  每个门解决一个具体的实战亏损模式。任一门拒绝即不入场。

11 个门（按检查顺序）：
  P0（5 个，对应今天 4 大痛点）：
    1. circuit_breaker          连续 N 笔 LOSS 后整体暂停
    2. reentry_cooldown         同市场冷却期防反复重入
    3. direction_guardrail      高价位 + model_prob 一致性
    4. obi_imbalance            OBI 极端单边失衡禁入
    5. edge_persistence         edge 必须持续 ≥ 250ms（防瞬时 spike 误入）

  P1（6 个，提升信号质量）：
    6. spread_widening          spread 5s 扩张趋势检测
    7. cancel_cluster           top-of-book size 锐减（流动性蒸发）
    8. market_data_age          OB 数据 ≤ 900ms 才允许入场
    9. recent_move_zscore       BTC 多窗 z-score 异常拒入
    10. orderflow_alignment     S5 量能方向必须与下单方向一致
    11. entry_exitability       压力测试：当前 size 能否卖回 38%

Option B 设计：所有拒绝写入 logs/gate_rejections.sqlite 供离线分析。

clean-room 实现，灵感来自 Homerun 但无 AGPL 代码依赖。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path("logs/gate_rejections.sqlite")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_rejections (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp_ms INTEGER NOT NULL,
    market_id    TEXT    NOT NULL,
    direction    TEXT    NOT NULL,
    gate_name    TEXT    NOT NULL,
    threshold    REAL,
    actual       REAL,
    reason       TEXT,
    edge         REAL,
    confidence   REAL,
    extra_json   TEXT
);
CREATE INDEX IF NOT EXISTS idx_grej_time   ON gate_rejections (timestamp_ms);
CREATE INDEX IF NOT EXISTS idx_grej_market ON gate_rejections (market_id, timestamp_ms);
CREATE INDEX IF NOT EXISTS idx_grej_gate   ON gate_rejections (gate_name);
"""


# ----------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------

@dataclass
class GateConfig:
    enabled: bool = True

    # P0
    consecutive_loss_threshold: int = 3
    circuit_breaker_pause_min: float = 15.0
    reentry_cooldown_5m_s: float = 60.0
    reentry_cooldown_15m_s: float = 120.0
    direction_guard_price_floor: float = 0.80
    direction_guard_prob_min: float = 0.55
    obi_imbalance_max: float = 0.88
    edge_persistence_ms: int = 250
    # 方向确认窗自适应（May04 信号质量优化 P3）
    # edge < edge_persistence_low_edge_threshold → edge_persistence_low_edge_ms（更长等待）
    # edge ≥ edge_persistence_high_edge_threshold → edge_persistence_ms（基础值）
    # 中间区段线性插值
    edge_persistence_adaptive: bool = True
    edge_persistence_low_edge_ms: int = 1500
    edge_persistence_low_edge_threshold: float = 0.10
    edge_persistence_high_edge_threshold: float = 0.15

    # P1
    spread_widening_window_s: float = 5.0
    spread_widening_max_bps: float = 20.0     # 20bps = 0.002 价差扩张
    cancel_window_s: float = 30.0
    cancel_size_drop_pct_max: float = 0.50    # top-of-book size 跌 > 50% 视为撤单簇
    market_data_max_age_ms: float = 900.0
    zscore_max: float = 2.0
    zscore_short_s: float = 300.0             # 5min
    zscore_med_s: float = 1800.0              # 30min
    zscore_long_s: float = 7200.0             # 2h
    orderflow_min_align: float = 0.05         # S5 p_up 与方向至少 0.05 偏差
    exit_ratio_floor: float = 0.38            # 当前 bid depth 至少能吃 38% 仓位

    # ── Volatility Regime Gate（May04 移植 Homerun，gate #12）──
    # 来源：garfield-poly-quant VOLATILITY_REGIME_GATE.md
    # 单位：BTC 年化已实现波动率（btc_feed.get_volatility 输出）
    # 数据：BTC 历史正常 50-80% 年化；横盘极静期可降至 < 30%
    # 横盘市统计上方向预测期望值 ≈ 0，应直接暂停入场
    vol_regime_enabled: bool = True
    vol_regime_window_min: int = 30           # 计算 RV 的窗口（分钟）
    vol_regime_low: float = 0.30              # RV ≤ 30% 年化 → LOW（暂停）
    vol_regime_high: float = 1.20             # RV ≥ 120% → HIGH（May14 启用拦截）
    vol_regime_extreme: float = 2.00          # RV ≥ 200% → EXTREME（May14 启用拦截）
    vol_regime_pause_on_low: bool = True      # LOW 档是否暂停（建议 true）
    vol_regime_pause_on_high: bool = False    # May14 新增：HIGH/EXTREME 暂停（4 笔 spike 屠杀 -$5.45 触发）

    # ── Per-gate enabled flags（May29 加: gate 价值分析后选择性关闭）──
    # 7 天分析显示这 4 个 gate 拒绝信号 88-98% WR (远超 base rate 50%) → 是 alpha 杀手
    # 默认 True (保留历史行为), config.yaml 显式设 False 关闭
    obi_imbalance_enabled: bool = True
    spread_widening_enabled: bool = True
    cancel_cluster_enabled: bool = True
    orderflow_alignment_enabled: bool = True
    # 边际差但仍保留观察
    market_data_age_enabled: bool = True
    edge_persistence_enabled: bool = True

    @classmethod
    def from_dict(cls, cfg: dict) -> "GateConfig":
        if not cfg:
            return cls()
        return cls(**{k: v for k, v in cfg.items() if k in cls.__annotations__})


# ----------------------------------------------------------------------
# 拒绝日志
# ----------------------------------------------------------------------

class GateRejectionLogger:
    """SQLite 拒绝日志（Option B：所有 gate 拒绝持久化用于离线分析）。"""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self._conn: Optional[sqlite3.Connection] = None

    def _ensure(self) -> None:
        if self._conn is not None:
            return
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.executescript(_SCHEMA)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.commit()
        except Exception as e:
            logger.warning(f"[GateRejLog] init failed: {e}")
            self._conn = None

    def log(
        self,
        market_id: str,
        direction: str,
        gate_name: str,
        threshold: float = 0.0,
        actual: float = 0.0,
        reason: str = "",
        edge: float = 0.0,
        confidence: float = 0.0,
        extra: Optional[dict] = None,
    ) -> None:
        self._ensure()
        if self._conn is None:
            return
        try:
            import json
            self._conn.execute(
                "INSERT INTO gate_rejections "
                "(timestamp_ms, market_id, direction, gate_name, threshold, actual, reason, edge, confidence, extra_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    int(time.time() * 1000),
                    market_id, direction, gate_name,
                    float(threshold), float(actual), reason,
                    float(edge), float(confidence),
                    json.dumps(extra) if extra else None,
                ),
            )
            self._conn.commit()
        except Exception as e:
            logger.debug(f"[GateRejLog] write failed: {e}")

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


# ----------------------------------------------------------------------
# 状态容器
# ----------------------------------------------------------------------

@dataclass
class EntryGateContext:
    """Gate 状态容器（跨调用持久）。"""
    config: GateConfig = field(default_factory=GateConfig)
    rej_logger: GateRejectionLogger = field(default_factory=GateRejectionLogger)

    # === 全局状态 ===
    consecutive_losses: int = 0
    circuit_breaker_until_ts: float = 0.0

    # === 每市场状态 ===
    last_exit_ts: dict[str, float] = field(default_factory=dict)
    last_exit_direction: dict[str, str] = field(default_factory=dict)
    # edge_first_seen: market_id+direction → ts (edge 首次跨过阈值的时间)
    edge_first_seen: dict[str, float] = field(default_factory=dict)
    # 历史时序（每 entry check 时被 update）
    spread_history: dict[str, deque] = field(default_factory=dict)
    top_size_history: dict[str, deque] = field(default_factory=dict)  # (ts, top_bid_size)

    # === Hooks（main loop 调用） ===
    def record_outcome(self, won: bool) -> None:
        """SELL 完成后调用，更新连亏计数。"""
        if won:
            if self.consecutive_losses > 0:
                logger.info(f"[gate] WIN 重置连亏计数 {self.consecutive_losses} → 0")
            self.consecutive_losses = 0
        else:
            self.consecutive_losses += 1
            if self.consecutive_losses >= self.config.consecutive_loss_threshold:
                pause_s = self.config.circuit_breaker_pause_min * 60
                self.circuit_breaker_until_ts = time.time() + pause_s
                logger.warning(
                    f"🛑 CIRCUIT_BREAKER: {self.consecutive_losses} 连亏，"
                    f"暂停 {self.config.circuit_breaker_pause_min:.0f} min "
                    f"(until ts={int(self.circuit_breaker_until_ts)})"
                )

    def record_exit(self, market_id: str, direction: str) -> None:
        """SELL 完成后调用，更新冷却时间戳。"""
        self.last_exit_ts[market_id] = time.time()
        self.last_exit_direction[market_id] = direction


# ----------------------------------------------------------------------
# 单个 Gate 函数（返回 None=放行，str=拒绝原因）
# ----------------------------------------------------------------------

def _check_circuit_breaker(ctx: EntryGateContext, *_) -> Optional[tuple]:
    """全局连亏熔断：返回 (gate_name, threshold, actual, reason)。"""
    now = time.time()
    if now < ctx.circuit_breaker_until_ts:
        remaining = ctx.circuit_breaker_until_ts - now
        return (
            "circuit_breaker",
            ctx.config.consecutive_loss_threshold,
            ctx.consecutive_losses,
            f"暂停剩余 {remaining:.0f}s",
        )
    return None


def _check_reentry_cooldown(ctx: EntryGateContext, market, signal, *_) -> Optional[tuple]:
    """同市场冷却：刚卖出后不允许立即再买。"""
    last = ctx.last_exit_ts.get(market.market_id)
    if last is None:
        return None
    interval = getattr(market, "interval_minutes", 5)
    cooldown = ctx.config.reentry_cooldown_15m_s if interval == 15 else ctx.config.reentry_cooldown_5m_s
    elapsed = time.time() - last
    if elapsed < cooldown:
        return (
            "reentry_cooldown",
            cooldown,
            elapsed,
            f"{interval}min 市场，剩余冷却 {cooldown - elapsed:.0f}s",
        )
    return None


def _check_direction_guardrail(ctx: EntryGateContext, market, signal, ob_manager, _btc) -> Optional[tuple]:
    """高价位 (>=0.80) 入场需 model_prob 显著偏离 0.5。"""
    entry_price = getattr(signal, "target_price", 0.0) or 0.0
    if entry_price < ctx.config.direction_guard_price_floor:
        return None
    p_up = getattr(signal, "fair_value_up", 0.5) or 0.5
    direction = getattr(signal, "direction", "")
    if direction == "UP":
        prob = p_up
    else:
        prob = 1.0 - p_up
    if prob < ctx.config.direction_guard_prob_min:
        return (
            "direction_guardrail",
            ctx.config.direction_guard_prob_min,
            prob,
            f"高价位 entry={entry_price:.3f} 但 prob={prob:.2f} 不足",
        )
    return None


def _check_obi_imbalance(ctx: EntryGateContext, market, signal, ob_manager, _btc) -> Optional[tuple]:
    """OBI 极端失衡（>0.88 或 <0.12）禁入 — 通常意味着对面已撤档。"""
    direction = getattr(signal, "direction", "")
    book = None
    if direction == "UP" and ob_manager:
        book = ob_manager.get_book(market.token_id_up)
    elif direction == "DOWN" and ob_manager:
        book = ob_manager.get_book(market.token_id_down)
    if book is None:
        return None
    try:
        imbalance = book.imbalance(depth=5)
    except Exception:
        return None
    # imbalance ∈ [0, 1]; 0.5 = 平衡
    # 极端单边（> 0.88 或 < 0.12）通常意味着流动性枯竭
    if imbalance > ctx.config.obi_imbalance_max or imbalance < (1.0 - ctx.config.obi_imbalance_max):
        return (
            "obi_imbalance",
            ctx.config.obi_imbalance_max,
            imbalance,
            f"OBI={imbalance:.3f} 极端失衡（流动性枯竭）",
        )
    return None


def _required_persistence_ms(cfg: GateConfig, edge: float) -> int:
    """
    自适应 edge_persistence 阈值（May04 信号质量优化 P3）。

    规则：
      edge < low_edge_threshold (默认 0.10) → low_edge_ms（默认 1500ms，长确认）
      edge ≥ high_edge_threshold (默认 0.15) → edge_persistence_ms（默认 250ms，快速跟）
      中间区段：线性插值
    """
    if not cfg.edge_persistence_adaptive:
        return cfg.edge_persistence_ms
    base_ms = cfg.edge_persistence_ms
    long_ms = cfg.edge_persistence_low_edge_ms
    lo = cfg.edge_persistence_low_edge_threshold
    hi = cfg.edge_persistence_high_edge_threshold
    if hi <= lo:
        return base_ms
    e = abs(edge or 0.0)
    if e <= lo:
        return long_ms
    if e >= hi:
        return base_ms
    # 线性插值（lo→long_ms, hi→base_ms）
    t = (e - lo) / (hi - lo)
    return int(round(long_ms + t * (base_ms - long_ms)))


def _check_edge_persistence(ctx: EntryGateContext, market, signal, *_) -> Optional[tuple]:
    """edge 必须持续 ≥ N ms 高于 min_edge — 防瞬时 spike 误入。N 随 edge 大小自适应。"""
    direction = getattr(signal, "direction", "")
    if direction not in ("UP", "DOWN"):
        return None
    key = f"{market.market_id}:{direction}"
    now_ms = int(time.time() * 1000)
    edge_val = float(getattr(signal, "edge", 0.0) or 0.0)
    required_ms = _required_persistence_ms(ctx.config, edge_val)
    first_seen_ms = ctx.edge_first_seen.get(key)
    if first_seen_ms is None:
        # 第一次看到这个方向的 edge — 记录开始时间，不放行
        ctx.edge_first_seen[key] = now_ms
        return (
            "edge_persistence",
            required_ms,
            0,
            f"edge={edge_val:.3f} 首次出现，需持续 {required_ms}ms",
        )
    persisted_ms = now_ms - first_seen_ms
    if persisted_ms < required_ms:
        return (
            "edge_persistence",
            required_ms,
            persisted_ms,
            f"edge={edge_val:.3f} 已持续 {persisted_ms}ms 不足 {required_ms}ms",
        )
    return None


def reset_edge_persistence(ctx: EntryGateContext, market_id: str, direction_lost: str) -> None:
    """方向不一致或 edge 消失时调用，清除 first_seen 计时。"""
    key = f"{market_id}:{direction_lost}"
    ctx.edge_first_seen.pop(key, None)


def _check_spread_widening(ctx: EntryGateContext, market, signal, ob_manager, _btc) -> Optional[tuple]:
    """5s 内 spread 扩张 ≥ 20bps（0.002）拒入 — bid 跳水前的早期信号。"""
    direction = getattr(signal, "direction", "")
    book = None
    if direction == "UP" and ob_manager:
        book = ob_manager.get_book(market.token_id_up)
    elif direction == "DOWN" and ob_manager:
        book = ob_manager.get_book(market.token_id_down)
    if book is None or book.spread is None:
        return None
    cur_spread = book.spread
    now = time.time()
    hist = ctx.spread_history.setdefault(market.market_id, deque(maxlen=20))
    hist.append((now, cur_spread))
    # 清理超过 spread_widening_window_s 的旧记录
    cutoff = now - ctx.config.spread_widening_window_s
    while hist and hist[0][0] < cutoff:
        hist.popleft()
    if len(hist) < 2:
        return None
    min_spread = min(s for _, s in hist)
    widening = cur_spread - min_spread
    # 转换为 bps（基点 = 0.0001）
    widening_bps = widening * 10000
    if widening_bps > ctx.config.spread_widening_max_bps:
        return (
            "spread_widening",
            ctx.config.spread_widening_max_bps,
            widening_bps,
            f"spread {ctx.config.spread_widening_window_s}s 扩张 {widening_bps:.0f}bps",
        )
    return None


def _check_cancel_cluster(ctx: EntryGateContext, market, signal, ob_manager, _btc) -> Optional[tuple]:
    """top-of-book size 锐减（撤单簇代理指标）。"""
    direction = getattr(signal, "direction", "")
    book = None
    if direction == "UP" and ob_manager:
        book = ob_manager.get_book(market.token_id_up)
    elif direction == "DOWN" and ob_manager:
        book = ob_manager.get_book(market.token_id_down)
    if book is None or not book.bids:
        return None
    top_bid_size = float(book.bids[0].size)
    now = time.time()
    hist = ctx.top_size_history.setdefault(market.market_id, deque(maxlen=60))
    hist.append((now, top_bid_size))
    # 清理超过 cancel_window_s 的旧记录
    cutoff = now - ctx.config.cancel_window_s
    while hist and hist[0][0] < cutoff:
        hist.popleft()
    if len(hist) < 5:
        return None
    max_size = max(s for _, s in hist)
    if max_size <= 0:
        return None
    drop_pct = (max_size - top_bid_size) / max_size
    if drop_pct > ctx.config.cancel_size_drop_pct_max:
        return (
            "cancel_cluster",
            ctx.config.cancel_size_drop_pct_max,
            drop_pct,
            f"top-bid size {ctx.config.cancel_window_s}s 内 {max_size:.0f}→{top_bid_size:.0f} 跌 {drop_pct:.0%}",
        )
    return None


def _check_market_data_age(ctx: EntryGateContext, market, signal, ob_manager, _btc) -> Optional[tuple]:
    """OB 数据陈旧度 ≤ 900ms（最新数据才能入场）。"""
    direction = getattr(signal, "direction", "")
    book = None
    if direction == "UP" and ob_manager:
        book = ob_manager.get_book(market.token_id_up)
    elif direction == "DOWN" and ob_manager:
        book = ob_manager.get_book(market.token_id_down)
    if book is None:
        return None
    last_update = getattr(book, "last_update", 0)
    if last_update <= 0:
        return None
    age_ms = (time.time() - last_update) * 1000
    if age_ms > ctx.config.market_data_max_age_ms:
        return (
            "market_data_age",
            ctx.config.market_data_max_age_ms,
            age_ms,
            f"OB 数据陈旧 {age_ms:.0f}ms",
        )
    return None


def _check_recent_move_zscore(ctx: EntryGateContext, _market, _signal, _ob, btc_feed) -> Optional[tuple]:
    """BTC 多窗 z-score 异常 — 不追刚 spike 的市场。"""
    if btc_feed is None:
        return None
    try:
        # 短窗 5min 移动 vs 中窗 30min 移动 / 长窗 2h 移动
        short_prices = btc_feed.get_prices_window(ctx.config.zscore_short_s)
        med_prices = btc_feed.get_prices_window(ctx.config.zscore_med_s)
        long_prices = btc_feed.get_prices_window(ctx.config.zscore_long_s)
        if len(short_prices) < 10 or len(med_prices) < 30 or len(long_prices) < 60:
            return None
        # 各窗口的最近移动幅度（max - min / mean）
        def _move_pct(prices):
            ps = [p for _, p in prices]
            mn, mx, mean = min(ps), max(ps), sum(ps) / len(ps)
            return abs(mx - mn) / mean if mean > 0 else 0
        short_move = _move_pct(short_prices)
        med_move = _move_pct(med_prices)
        long_move = _move_pct(long_prices)
        # 如果短窗移动 >> 中长窗，市场刚 spike — 拒入
        baseline = max(med_move / 2, long_move / 3, 0.001)
        zscore = short_move / baseline
        if zscore > ctx.config.zscore_max:
            return (
                "recent_move_zscore",
                ctx.config.zscore_max,
                zscore,
                f"5min 移动 {short_move:.4f} vs baseline {baseline:.4f} → z={zscore:.1f}",
            )
    except Exception as e:
        logger.debug(f"[gate] zscore 计算异常: {e}")
    return None


def _check_orderflow_alignment(ctx: EntryGateContext, _market, signal, _ob, btc_feed) -> Optional[tuple]:
    """主动单方向必须与下单方向一致（与 BTC 量能 buy_vol_ratio 对齐）。"""
    direction = getattr(signal, "direction", "")
    if direction not in ("UP", "DOWN") or btc_feed is None:
        return None
    try:
        bvr_30s = btc_feed.buy_vol_ratio(30)
    except Exception:
        return None
    if bvr_30s is None:
        return None
    # bvr_30s ∈ [0, 1]，> 0.5 表示买方更强
    if direction == "UP":
        align = bvr_30s - 0.5  # 期望买盘强 → align > 0
    else:
        align = 0.5 - bvr_30s  # 期望卖盘强 → align > 0
    if align < ctx.config.orderflow_min_align:
        return (
            "orderflow_alignment",
            ctx.config.orderflow_min_align,
            align,
            f"BTC bvr_30s={bvr_30s:.3f} 与 {direction} 方向不一致 align={align:+.3f}",
        )
    return None


def _check_entry_exitability(ctx: EntryGateContext, market, signal, ob_manager, _btc) -> Optional[tuple]:
    """压力测试：估计当前 size 能否压力卖回 38% — 检测真实流动性深度。"""
    direction = getattr(signal, "direction", "")
    size_usdc = getattr(signal, "size_usdc", 0.0) or 5.0
    book = None
    if direction == "UP" and ob_manager:
        book = ob_manager.get_book(market.token_id_up)
    elif direction == "DOWN" and ob_manager:
        book = ob_manager.get_book(market.token_id_down)
    if book is None or not book.bids:
        return None
    target_price = getattr(signal, "target_price", 0.5) or 0.5
    if target_price <= 0:
        return None
    est_shares = size_usdc / target_price
    target_exit_shares = est_shares * ctx.config.exit_ratio_floor
    # 累加 bid depth 至下方 0.05 价位（可接受滑点 5c）
    floor_price = max(0.01, target_price - 0.05)
    cumulative = 0.0
    for lvl in book.bids:
        if lvl.price < floor_price:
            break
        cumulative += float(lvl.size)
        if cumulative >= target_exit_shares:
            return None
    # 不够 38% 卖回深度
    return (
        "entry_exitability",
        target_exit_shares,
        cumulative,
        f"depth 不足：need {target_exit_shares:.1f}份 floor>{floor_price:.2f}，have {cumulative:.1f}份",
    )


def _check_volatility_regime(
    ctx: EntryGateContext, market, signal, ob_manager, btc_feed,
) -> Optional[tuple]:
    """
    波动率分层门控（Homerun 移植，May04 gate #12）。

    BTC 横盘窄震荡时方向预测期望值 ≈ 0（实测 7 连亏 0% WR），应直接暂停入场。
    用 btc_feed 的 N 分钟年化已实现波动率分档：
      - LOW (RV ≤ vol_regime_low)：低波动 → 拦截（仅在 pause_on_low=true 时生效）
      - NORMAL：放行
      - HIGH/EXTREME：当前仅记录，不拦截（size 调整逻辑待后续 PR 加入）
    """
    if not ctx.config.vol_regime_enabled:
        return None
    if btc_feed is None:
        return None
    # 用 get_volatility_short：数据不足时返回 None（fail-open，不拦截冷启动）
    # vs get_volatility 数据不足返回 fallback 0.20 会导致重启后误屏蔽
    try:
        rv = btc_feed.get_volatility_short(ctx.config.vol_regime_window_min * 60)
    except Exception:
        return None
    if rv is None or rv <= 0:
        return None  # 数据不足，fail-open

    # 分档判定
    if rv <= ctx.config.vol_regime_low:
        regime = "LOW"
    elif rv >= ctx.config.vol_regime_extreme:
        regime = "EXTREME"
    elif rv >= ctx.config.vol_regime_high:
        regime = "HIGH"
    else:
        regime = "NORMAL"

    # 仅 LOW + pause_on_low=true 时拦截
    if regime == "LOW" and ctx.config.vol_regime_pause_on_low:
        return (
            "volatility_regime",
            ctx.config.vol_regime_low,
            rv,
            f"VolRegime=LOW rv={rv:.3f} ≤ {ctx.config.vol_regime_low:.2f} → 横盘暂停入场",
        )
    # May14: HIGH/EXTREME + pause_on_high=true 时拦截（4 笔 spike 屠杀 -$5.45 后启用）
    # informed-flow 日 BTC 波动剧烈，5min 二元市场 spike 频繁，规则信号无法预测
    if regime in ("HIGH", "EXTREME") and ctx.config.vol_regime_pause_on_high:
        return (
            "volatility_regime",
            ctx.config.vol_regime_high,
            rv,
            f"VolRegime={regime} rv={rv:.3f} ≥ {ctx.config.vol_regime_high:.2f} → 高波动暂停（防 spike 屠杀）",
        )
    return None


# 顺序：先 0 成本（global state）→ 中等成本 → 高成本（depth 分析）
_GATES = [
    ("circuit_breaker", _check_circuit_breaker),
    ("volatility_regime", _check_volatility_regime),
    ("reentry_cooldown", _check_reentry_cooldown),
    ("direction_guardrail", _check_direction_guardrail),
    ("obi_imbalance", _check_obi_imbalance),
    ("edge_persistence", _check_edge_persistence),
    ("spread_widening", _check_spread_widening),
    ("cancel_cluster", _check_cancel_cluster),
    ("market_data_age", _check_market_data_age),
    ("recent_move_zscore", _check_recent_move_zscore),
    ("orderflow_alignment", _check_orderflow_alignment),
    ("entry_exitability", _check_entry_exitability),
]


def check_all_gates(
    ctx: EntryGateContext,
    market,
    signal,
    ob_manager,
    btc_feed,
) -> Optional[str]:
    """运行所有 gates，返回 None=放行，str=被拒绝的 gate 名称。

    每次拒绝都会：
      1. 写入 logs/gate_rejections.sqlite（option B）
      2. 打 INFO 日志
      3. 立即返回（短路，不再执行后续 gates 节省成本）
    """
    if not ctx.config.enabled:
        return None

    direction = getattr(signal, "direction", "")
    edge = getattr(signal, "edge", 0.0)
    confidence = getattr(signal, "confidence", 0.0)

    # HTS 实验信号（May16 方案 A / F1 修复）：一次性绕过所有 11 entry gates
    # 理由：HTS 持仓到结算 → 无早退依赖 → OB 质量 / 趋势 / cancel_cluster 等
    # 保护对其无意义。Polymarket 协议层（spread 上限/max_entry_price/REST 校验）保留。
    if getattr(signal, "hold_to_settlement", False):
        logger.warning(
            f"[HTS_GATES_BYPASS] {direction} 市场={market.market_id[:20]} "
            f"跳过 11 entry_gates（LSTM 高 conf + 持仓到结算）"
        )
        return None

    # May29: Per-gate enabled flag 短路 (gate 价值分析后选择性关闭)
    _gate_disabled = {
        "obi_imbalance": not ctx.config.obi_imbalance_enabled,
        "spread_widening": not ctx.config.spread_widening_enabled,
        "cancel_cluster": not ctx.config.cancel_cluster_enabled,
        "orderflow_alignment": not ctx.config.orderflow_alignment_enabled,
        "market_data_age": not ctx.config.market_data_age_enabled,
        "edge_persistence": not ctx.config.edge_persistence_enabled,
    }

    for gate_name, gate_fn in _GATES:
        if _gate_disabled.get(gate_name, False):
            continue  # 整个 gate 跳过, 不评估也不记录拒绝
        try:
            result = gate_fn(ctx, market, signal, ob_manager, btc_feed)
        except Exception as e:
            logger.debug(f"[gate] {gate_name} 异常: {e}")
            continue
        if result is None:
            continue
        # result = (gate_name, threshold, actual, reason)
        _gname, threshold, actual, reason = result
        ctx.rej_logger.log(
            market_id=market.market_id,
            direction=direction,
            gate_name=gate_name,
            threshold=float(threshold),
            actual=float(actual),
            reason=reason,
            edge=float(edge),
            confidence=float(confidence),
        )
        logger.info(
            f"⛔ GATE_BLOCK[{gate_name}]: 市场={market.market_id[:20]} {direction} "
            f"edge={edge:.3f} conf={confidence:.2f} → {reason}"
        )
        return gate_name
    return None


def gate_pass_log(
    ctx: EntryGateContext,
    market,
    signal,
) -> None:
    """放行时写一条 INFO（可选，用于离线分析放行率）。"""
    direction = getattr(signal, "direction", "")
    edge = getattr(signal, "edge", 0.0)
    confidence = getattr(signal, "confidence", 0.0)
    logger.debug(
        f"✅ GATE_PASS: 市场={market.market_id[:20]} {direction} "
        f"edge={edge:.3f} conf={confidence:.2f} → 11 gates 全部通过"
    )
