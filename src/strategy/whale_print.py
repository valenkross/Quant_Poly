"""
WhalePrint 大单印记 — Phase 1 影子记录器（8-05）

背景：Lag Sniper 已知亏损模式 = 震荡期小单扩散把价格磨过 ±min_move_pct 阈值。
假设：由大额 taker 单（impulse）造成的位移更可能持续；小单扩散（diffusion）
     位移均值回归概率高。本模块在 Phase 1 只记录不决策：

记录时机：Lag Sniper 窗口内 move 越过 min_move_pct 阈值时（无论最终是否成交）。
记录内容：近 30/60/90s 大单净失衡 / 大单笔数 / 大单量占比 + 当时位移状态。
后续用途：Phase 2 按结算结果分组，检验大单特征对胜负的区分度（KS 检验）；
         有区分度才在 Phase 3 升级为入场闸门。

零风险承诺：本模块不参与任何入场/退出决策，只做 CSV 追加写。
"""

from __future__ import annotations

import csv
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CSV_PATH = Path("logs/whale_print_shadow.csv")

# 大单统计的回看窗口（秒）：30s=近因(反转前兆检测), 60s=位移形成段, 90s=持续性门同窗
_STAT_WINDOWS = (30.0, 60.0, 90.0)

_CSV_HEADER = [
    "ts_utc", "market_id", "elapsed_s", "move_pct", "peak_move_pct", "ask_up",
    "gate_result",  # proceed | decay_reject | risk_reject
    "wp_net_30s", "wp_cnt_30s", "wp_share_30s",
    "wp_net_60s", "wp_cnt_60s", "wp_share_60s",
    "wp_net_90s", "wp_cnt_90s", "wp_share_90s",
    "wp_threshold",
]


class WhalePrintShadow:
    """Lag Sniper 触发点的大单特征影子记录器（只记录，不决策）。"""

    def __init__(self, config: dict, btc_feed) -> None:
        wp = config.get("whale_print", {}) or {}
        self.enabled: bool = bool(wp.get("shadow_enabled", True))
        self.size_multiplier: float = float(wp.get("size_multiplier", 5.0))
        # 8-05 实盘标定: 倍数阈值失效(Binance tick中位数≈0.0001BTC, 5×后14%tick都算大单)
        # → 改用分位数定义大单(默认 p99 = 最重的 1% tick)
        self.percentile: float = float(wp.get("percentile", 0.99))
        self.log_cooldown_s: float = float(wp.get("log_cooldown_s", 10.0))
        self._btc_feed = btc_feed
        self._last_log_at: dict[str, float] = {}
        self.rows_written = 0
        if self.enabled:
            self._ensure_csv()

    def _ensure_csv(self) -> None:
        try:
            CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
            if not CSV_PATH.exists():
                with CSV_PATH.open("w", newline="") as f:
                    csv.writer(f).writerow(_CSV_HEADER)
        except Exception as e:
            logger.warning(f"[WhalePrint] CSV 初始化失败: {e}")

    def _cooled_down(self, market_id: str) -> bool:
        """同市场 cooldown 内不重复记录（防交易循环高频刷行）。"""
        now = time.time()
        last = self._last_log_at.get(market_id, 0.0)
        if now - last < self.log_cooldown_s:
            return False
        self._last_log_at[market_id] = now
        return True

    def maybe_log(
        self,
        market_id: str,
        elapsed_s: float,
        move_pct: float,
        peak_move_pct: float,
        ask_up: Optional[float],
        gate_result: str,
    ) -> bool:
        """
        记录一条影子样本。返回是否实际写入（被 cooldown 拦截返回 False）。

        gate_result: proceed（持续性门通过）| decay_reject | risk_reject
        """
        if not self.enabled:
            return False
        if not self._cooled_down(market_id):
            return False

        # 采集三个窗口的大单特征（分位数阈值，8-05 标定）
        stats = {}
        for sec in _STAT_WINDOWS:
            try:
                stats[sec] = self._btc_feed.large_trade_stats(
                    sec, self.size_multiplier, percentile=self.percentile
                )
            except Exception:
                stats[sec] = None

        def _g(sec: float, key: str, default: float = 0.0) -> float:
            s = stats.get(sec)
            return float(s[key]) if s else default

        ts_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        row = [
            ts_utc,
            market_id,
            f"{elapsed_s:.1f}",
            f"{move_pct:.4f}",
            f"{peak_move_pct:.4f}",
            f"{ask_up:.3f}" if ask_up is not None else "",
            gate_result,
            f"{_g(30.0, 'net_ratio'):.3f}", int(_g(30.0, 'count')), f"{_g(30.0, 'share'):.3f}",
            f"{_g(60.0, 'net_ratio'):.3f}", int(_g(60.0, 'count')), f"{_g(60.0, 'share'):.3f}",
            f"{_g(90.0, 'net_ratio'):.3f}", int(_g(90.0, 'count')), f"{_g(90.0, 'share'):.3f}",
            f"{_g(60.0, 'threshold'):.5f}",
        ]
        try:
            with CSV_PATH.open("a", newline="") as f:
                csv.writer(f).writerow(row)
            self.rows_written += 1
        except Exception as e:
            logger.warning(f"[WhalePrint] CSV 写入失败: {e}")
            return False

        # 日志版（紧凑）：方向一致性一眼可见——move 与 net 同号=大单支撑
        logger.info(
            f"[WhalePrint] 影子样本 market={market_id[:16]} move={move_pct:+.4f}% "
            f"gate={gate_result} 大单净失衡 30s={_g(30.0, 'net_ratio'):+.2f} "
            f"60s={_g(60.0, 'net_ratio'):+.2f} 90s={_g(90.0, 'net_ratio'):+.2f} "
            f"大单笔数30s={int(_g(30.0, 'count'))} 60s={int(_g(60.0, 'count'))} "
            f"占比60s={_g(60.0, 'share'):.2f} 阈值={_g(60.0, 'threshold'):.4f}BTC"
        )
        return True
