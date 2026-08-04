"""
BTC 实时价格数据源
支持多个交易所 WebSocket，按优先级自动切换：
  1. OKX (全球可用，在中国也可访问)
  2. Bybit
  3. Binance（部分地区受限）
"""

import asyncio
import json
import logging
import math
from collections import deque
from datetime import datetime, timezone
from typing import Optional

import websockets

logger = logging.getLogger(__name__)

# 各交易所 WS 配置：(url, 订阅消息函数, 价格解析函数)
# 顺序 = 优先级（May24 P0 测量：Binance tick 密度 13/s vs OKX 1.6/s，延迟相同 ~105ms）
# → Binance 主源；OKX/Bybit 仅在 Binance 不可用时 fail-over（历史上 Binance 偶发封禁）
WS_SOURCES = [
    {
        "name": "Binance",
        "url": "wss://stream.binance.com:9443/ws/btcusdt@trade",
        "subscribe": None,
        # m=True: 买方是做市商(被动) → taker是卖方 → side="sell"
        # m=False: 卖方是做市商(被动) → taker是买方 → side="buy"
        "parse": lambda msg: (
            float(msg["p"]),
            float(msg["T"]) / 1000.0,
            float(msg["q"]),
            "sell" if msg.get("m", False) else "buy",
        ) if "p" in msg and "T" in msg else None,
    },
    {
        "name": "Bybit",
        "url": "wss://stream.bybit.com/v5/public/spot",
        "subscribe": lambda: json.dumps({
            "op": "subscribe",
            "args": ["publicTrade.BTCUSDT"]
        }),
        "parse": lambda msg: (
            float(msg["data"][0]["p"]),
            float(msg["data"][0]["T"]) / 1000.0,
            float(msg["data"][0]["v"]),
            msg["data"][0].get("S", "Buy").lower(),  # "Buy"->"buy","Sell"->"sell"
        ) if msg.get("data") and msg.get("topic", "").startswith("publicTrade") else None,
    },
    {
        "name": "OKX",
        "url": "wss://ws.okx.com:8443/ws/v5/public",
        "subscribe": lambda: json.dumps({
            "op": "subscribe",
            "args": [{"channel": "trades", "instId": "BTC-USDT"}]
        }),
        # 返回 (price, ts, volume, side)；side="buy"|"sell"（taker方向）
        "parse": lambda msg: (
            float(msg["data"][0]["px"]),
            float(msg["data"][0]["ts"]) / 1000.0,
            float(msg["data"][0]["sz"]),
            msg["data"][0].get("side", "buy"),
        ) if msg.get("data") and msg.get("arg", {}).get("channel") == "trades" else None,
    },
]


class BtcFeed:
    """
    BTC/USDT 实时价格数据源，自动选择可用的交易所 WebSocket。
    维护实时价格和滚动波动率。
    """

    def __init__(self, config: dict):
        vol_window = config["strategy"].get("vol_window_min", 60)
        self.vol_fallback = config["strategy"].get("vol_fallback", 0.80)
        maxlen = vol_window * 60 + 60
        # 每条: (timestamp, price, volume, side)  side="buy"|"sell"
        self._prices: deque[tuple[float, float, float, str]] = deque(maxlen=maxlen)
        self._vol_window_s = vol_window * 60
        self._current_price: Optional[float] = None
        self._running = False
        self._ws_task: Optional[asyncio.Task] = None
        self._active_source: str = "none"

        # 量能触发器
        _vt = config.get("execution", {}).get("vol_trigger", {})
        self._vol_trigger_enabled: bool = _vt.get("enabled", True)
        self._vol_spike_multiplier: float = _vt.get("vol_spike_multiplier", 3.0)
        self._bvr_flip_threshold: float = _vt.get("bvr_flip_threshold", 0.20)
        self._trigger_cooldown_s: float = _vt.get("cooldown_s", 0.5)
        # 近期 tick 成交量滑窗（60条），用于 spike 均值基线
        self._vol_short_buf: deque[float] = deque(maxlen=60)
        # 触发事件（asyncio.Event）：由 _handle_message 设置，交易循环等待
        self.trigger_event: asyncio.Event = asyncio.Event()
        self._last_trigger_ts: float = 0.0

        # tick sink（WhalePrint Phase 1, 8-05）：外部录制器订阅每笔 tick。
        # 回调签名 (ts, price, volume, side)；只做 append 级操作，禁止阻塞。
        self._tick_sinks: list = []

    async def start(self) -> None:
        self._running = True
        self._ws_task = asyncio.create_task(self._run(), name="btc_feed")
        logger.info("BTC 价格数据源启动")

    async def stop(self) -> None:
        self._running = False
        if self._ws_task:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
        logger.info("BTC 价格数据源已停止")

    async def _run(self) -> None:
        source_idx = 0
        retry_delay = 2.0
        while self._running:
            source = WS_SOURCES[source_idx % len(WS_SOURCES)]
            try:
                async with websockets.connect(
                    source["url"],
                    ping_interval=20,
                    ping_timeout=10,
                    open_timeout=8,
                ) as ws:
                    # 发送订阅消息（如有）
                    if source["subscribe"]:
                        await ws.send(source["subscribe"]())

                    self._active_source = source["name"]
                    retry_delay = 2.0
                    logger.info(f"{source['name']} WebSocket 连接成功")

                    async for raw in ws:
                        if not self._running:
                            break
                        self._handle_message(raw, source["parse"])

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(
                    f"{source['name']} WS 失败: {type(e).__name__}: {e}，"
                    f"尝试下一个数据源..."
                )
                source_idx += 1
                await asyncio.sleep(min(retry_delay, 3.0))
                retry_delay = min(retry_delay * 1.5, 30.0)

    def _handle_message(self, raw: str, parse_fn) -> None:
        try:
            msg = json.loads(raw)
            result = parse_fn(msg)
            if result:
                price, ts, volume, side = result
                self._current_price = price
                self._prices.append((ts, price, volume, side))
                self._vol_short_buf.append(volume)
                if len(self._prices) <= 3:
                    logger.debug(f"BTC tick #{len(self._prices)}: ${price:,.2f}")
                for sink in self._tick_sinks:
                    try:
                        sink(ts, price, volume, side)
                    except Exception:
                        pass  # sink 异常不得影响主数据流
                if self._vol_trigger_enabled:
                    self._check_volume_trigger(volume)
        except Exception:
            pass

    def register_tick_sink(self, fn) -> None:
        """注册 tick 订阅回调 fn(ts, price, volume, side)。供 tick 录制器使用。"""
        self._tick_sinks.append(fn)

    def _check_volume_trigger(self, current_vol: float) -> None:
        """
        检测量能异常，满足任一条件即触发交易循环。

        条件 1 — 量能 spike：单笔成交量 > vol_spike_multiplier × 近期均量
        条件 2 — BVR 翻转：5s 买量占比 与 30s 买量占比 偏差 > bvr_flip_threshold
                 含义：买卖方向在极短时间内发生结构性切换
        """
        import time as _t
        now = _t.time()
        if now - self._last_trigger_ts < self._trigger_cooldown_s:
            return

        # 条件1：量能 spike
        buf = self._vol_short_buf
        if len(buf) >= 10:
            avg_vol = sum(list(buf)[:-1]) / (len(buf) - 1)
            if avg_vol > 0 and current_vol > avg_vol * self._vol_spike_multiplier:
                self._last_trigger_ts = now
                self.trigger_event.set()
                logger.info(
                    f"[量能触发] spike: {current_vol:.4f} > "
                    f"{self._vol_spike_multiplier}× avg={avg_vol:.4f}"
                )
                return

        # 条件2：BVR 方向翻转
        bvr_5s = self.buy_vol_ratio(5)
        bvr_30s = self.buy_vol_ratio(30)
        if bvr_5s is not None and bvr_30s is not None:
            flip = abs(bvr_5s - bvr_30s)
            if flip > self._bvr_flip_threshold:
                self._last_trigger_ts = now
                self.trigger_event.set()
                logger.info(
                    f"[量能触发] BVR翻转: 5s={bvr_5s:.2f} 30s={bvr_30s:.2f} "
                    f"Δ={flip:.2f} > {self._bvr_flip_threshold}"
                )

    def get_price(self) -> Optional[float]:
        """返回最新 BTC/USDT 价格。"""
        return self._current_price

    def get_volatility(self, window_min: Optional[int] = None) -> float:
        """
        计算滚动窗口内的年化已实现波动率。
        使用对数收益率标准差 × sqrt(年化因子)。
        """
        now = datetime.now(timezone.utc).timestamp()
        window_s = (window_min * 60) if window_min else self._vol_window_s
        cutoff = now - window_s

        # 提取窗口内的价格序列
        window_prices = [p for ts, p, vol, side in self._prices if ts >= cutoff]

        if len(window_prices) < 30:
            return self.vol_fallback

        # 计算对数收益率
        log_returns = [
            math.log(window_prices[i] / window_prices[i - 1])
            for i in range(1, len(window_prices))
            if window_prices[i - 1] > 0
        ]

        if len(log_returns) < 10:
            return self.vol_fallback

        n = len(log_returns)
        mean = sum(log_returns) / n
        variance = sum((r - mean) ** 2 for r in log_returns) / (n - 1)
        std = math.sqrt(variance)

        # 每秒采样频率约 1 笔 → 年化因子 = sqrt(365 * 24 * 3600)
        # 实际用每分钟采样（降采样后更稳定）
        samples_per_year = 365 * 24 * 60  # 分钟级
        annualized_vol = std * math.sqrt(samples_per_year)

        # 合理范围保护
        return max(0.20, min(5.0, annualized_vol))

    # ------------------------------------------------------------------
    # 微结构特征提取（供 MicrostructureModel 使用）
    # ------------------------------------------------------------------
    def get_prices_window(self, seconds: float) -> list[tuple[float, float]]:
        """返回最近 seconds 秒内的 (timestamp, price) 列表。"""
        if not self._prices:
            return []
        now = datetime.now(timezone.utc).timestamp()
        cutoff = now - seconds
        return [(ts, px) for ts, px, vol, side in self._prices if ts >= cutoff]

    def get_tick_imbalance(self, seconds: float = 30) -> float:
        """
        计算最近 seconds 秒内的 tick 方向失衡。
        uptick: price[i] > price[i-1]
        downtick: price[i] < price[i-1]
        返回 (upticks - downticks) / (upticks + downticks) ∈ [-1, 1]
        0 表示数据不足。
        """
        ticks = self.get_prices_window(seconds)
        if len(ticks) < 2:
            return 0.0
        upticks = 0
        downticks = 0
        for i in range(1, len(ticks)):
            diff = ticks[i][1] - ticks[i - 1][1]
            if diff > 0:
                upticks += 1
            elif diff < 0:
                downticks += 1
        total = upticks + downticks
        if total == 0:
            return 0.0
        return (upticks - downticks) / total

    def get_volatility_short(self, seconds: float) -> Optional[float]:
        """
        计算最近 seconds 秒内的年化已实现波动率。
        数据不足返回 None（不使用 fallback）。
        """
        ticks = self.get_prices_window(seconds)
        if len(ticks) < 10:
            return None
        prices = [px for _, px in ticks]
        log_returns = [
            math.log(prices[i] / prices[i - 1])
            for i in range(1, len(prices))
            if prices[i - 1] > 0
        ]
        if len(log_returns) < 5:
            return None
        n = len(log_returns)
        mean = sum(log_returns) / n
        variance = sum((r - mean) ** 2 for r in log_returns) / (n - 1)
        std = math.sqrt(variance)
        # 估算每秒采样率，年化
        duration = ticks[-1][0] - ticks[0][0]
        if duration <= 0:
            return None
        samples_per_sec = n / duration
        annualized = std * math.sqrt(samples_per_sec * 365 * 24 * 3600)
        return max(0.05, min(10.0, annualized))

    def is_ready(self) -> bool:
        """是否已收到足够数据（至少 3 个 tick 即可启动，波动率用 fallback）。"""
        return self._current_price is not None and len(self._prices) >= 3

    def price_change_pct(self, seconds: float) -> Optional[float]:
        """
        返回过去 seconds 秒内的价格变化百分比（首尾两点比较）。
        用于动量信号。
        """
        if not self._prices:
            return None
        now = datetime.now(timezone.utc).timestamp()
        cutoff = now - seconds
        old_prices = [p for ts, p, vol, side in self._prices if ts <= cutoff]
        if not old_prices or self._current_price is None:
            return None
        ref_price = old_prices[-1]
        if ref_price == 0:
            return None
        return (self._current_price - ref_price) / ref_price * 100

    def trend_slope_pct(self, seconds: float) -> Optional[float]:
        """
        量能加权 OLS 趋势强度，返回与 price_change_pct 同单位的"预估总变化%"。

        与 price_change_pct 的本质区别：
          - price_change_pct：仅比较首尾两点，中间路径信息完全丢失。
          - trend_slope_pct：对窗口内所有 tick 做量能加权 WLS 线性拟合，
            大成交量 tick 影响更大，小成交量噪声被压制。

        返回值 = slope(price/s) × seconds / mean_price × 100
        与 price_change_pct 量纲相同，可直接替换阈值比较。
        """
        if not self._prices:
            return None
        now = datetime.now(timezone.utc).timestamp()
        cutoff = now - seconds
        pts = [(ts, p, vol) for ts, p, vol, side in self._prices if ts >= cutoff]
        if len(pts) < 10:
            return None

        ts_arr = [ts for ts, p, vol in pts]
        p_arr = [p for ts, p, vol in pts]
        w_arr = [max(vol, 1e-9) for ts, p, vol in pts]  # 量能权重，避免零权重

        sw = sum(w_arr)
        mean_t = sum(w * t for w, t in zip(w_arr, ts_arr)) / sw
        mean_p = sum(w * p for w, p in zip(w_arr, p_arr)) / sw
        if mean_p == 0:
            return None

        # WLS: slope = Σw(t-t̄)(p-p̄) / Σw(t-t̄)²
        num = sum(w * (t - mean_t) * (p - mean_p) for w, t, p in zip(w_arr, ts_arr, p_arr))
        den = sum(w * (t - mean_t) ** 2 for w, t in zip(w_arr, ts_arr))
        if den == 0:
            return None

        slope = num / den  # 单位：price/second
        return slope * seconds / mean_p * 100

    # ------------------------------------------------------------------
    # WhalePrint 大单统计（Phase 1, 8-05）
    # ------------------------------------------------------------------
    def large_trade_stats(
        self, seconds: float, size_multiplier: float = 5.0, percentile: float = 0.99
    ) -> Optional[dict]:
        """
        统计最近 seconds 秒内的大单特征（WhalePrint 影子记录用）。

        大单定义：单笔成交量 ≥ 近期量分布的 percentile 分位数。
        8-05 实盘标定：Binance BTC tick 量分布极端右偏（中位数≈0.0001 BTC），
        倍数阈值（5×中位数≈0.0005）会把 14% tick 都判成大单、占量 97%，
        特征失去区分度 → 改用分位数定义（p99 = 最重的 1% tick 才算大单）。
        size_multiplier 参数保留但不再使用（兼容旧配置）。

        Returns（基线样本 < 50 tick 或窗口内 < 20 tick 时返回 None）:
          {
            "threshold":   大单判定阈值（volume）,
            "count":       窗口内大单笔数,
            "net_ratio":   大单净失衡 (买量-卖量)/(买量+卖量) ∈ [-1,1],
            "share":       大单量占窗口总量比例 ∈ [0,1],
          }
        """
        if not self._prices:
            return None
        now = datetime.now(timezone.utc).timestamp()
        cutoff = now - seconds

        # 基线：近期 tick 量分位数（最近 2000 笔，含窗口外样本，基线更稳）
        base_vols = sorted(v for _, _, v, _ in list(self._prices)[-2000:])
        if len(base_vols) < 50:
            return None
        idx = min(len(base_vols) - 1, int(len(base_vols) * percentile))
        threshold = base_vols[idx]
        if threshold <= 0:
            return None

        buy_vol = 0.0
        sell_vol = 0.0
        total_vol = 0.0
        count = 0
        n_ticks = 0
        for ts, _p, vol, side in self._prices:
            if ts < cutoff:
                continue
            n_ticks += 1
            total_vol += vol
            if vol >= threshold:
                count += 1
                if side == "buy":
                    buy_vol += vol
                else:
                    sell_vol += vol
        if n_ticks < 20:
            return None
        big_total = buy_vol + sell_vol
        net_ratio = (buy_vol - sell_vol) / big_total if big_total > 0 else 0.0
        share = big_total / total_vol if total_vol > 0 else 0.0
        return {
            "threshold": threshold,
            "count": count,
            "net_ratio": net_ratio,
            "share": share,
        }

    def buy_vol_ratio(self, seconds: float) -> Optional[float]:
        """
        返回最近 seconds 秒内买方成交量占比 ∈ [0, 1]。
        > 0.5 表示买压主导（看涨）；< 0.5 表示卖压主导（看跌）。
        数据不足（< 5 条）返回 None。
        """
        if not self._prices:
            return None
        now = datetime.now(timezone.utc).timestamp()
        cutoff = now - seconds
        buy_vol = 0.0
        total_vol = 0.0
        count = 0
        for ts, p, vol, side in self._prices:
            if ts < cutoff:
                continue
            total_vol += vol
            if side == "buy":
                buy_vol += vol
            count += 1
        if count < 5 or total_vol == 0:
            return None
        return buy_vol / total_vol
