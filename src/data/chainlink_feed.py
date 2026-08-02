"""
Chainlink BTC/USD 价格 via Polymarket RTDS WebSocket (Data Streams)

替换原链上聚合器轮询实现。直接订阅 Polymarket 的 crypto_prices_chainlink 推送，
获取与结算完全一致的 Chainlink Data Streams 价格（无延迟，无链上偏差）。

原链上聚合器问题：
  - 链上聚合器 ~27s 更新一次，Polymarket 结算用 Data Streams（毫秒级）
  - 两者开盘价偏差 $3-5，结算价偏差 $15-20

Endpoint: wss://ws-live-data.polymarket.com
Topic:    crypto_prices_chainlink / btc/usd
PING:     每 5s 发送一次保持连接
"""

import asyncio
import json
import logging
import time
from collections import deque
from typing import Optional

import websockets

logger = logging.getLogger(__name__)

RTDS_WS_URL = "wss://ws-live-data.polymarket.com"
PING_INTERVAL_S = 5.0

_SUBSCRIBE_MSG = json.dumps({
    "action": "subscribe",
    "subscriptions": [
        {
            "topic": "crypto_prices_chainlink",
            "type": "*",
            "filters": '{"symbol":"btc/usd"}'
        }
    ]
})


class ChainlinkFeed:
    """
    Chainlink BTC/USD 价格通过 Polymarket RTDS WebSocket 获取。

    与 Polymarket 结算 oracle 完全同源（Chainlink Data Streams），
    消除链上聚合器延迟导致的开盘价 / 结算价偏差。

    公共接口与原链上版本完全兼容，无需修改调用方代码。
    """

    def __init__(self, config: dict, poll_interval_s: float = 10.0):
        # poll_interval_s 保留参数签名兼容，实际不再使用
        self._current_price: Optional[float] = None
        self._last_updated: float = 0.0   # Data Streams 推送时间戳（秒）
        self._last_fetched: float = 0.0   # 本地收到消息的时间
        # 存储 (local_time: float, price: float) 对，用于历史价格查询
        self._price_history: deque = deque(maxlen=2000)  # ~33min 历史（支持 streak 回算）
        self._running = False
        self._task: Optional[asyncio.Task] = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._ws_loop(), name="chainlink_feed")
        logger.info("Chainlink RTDS WebSocket 启动 (Polymarket Data Streams / btc/usd)")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Chainlink RTDS WebSocket 已停止")

    # ------------------------------------------------------------------
    # WebSocket 主循环
    # ------------------------------------------------------------------

    async def _ws_loop(self) -> None:
        retry_delay = 2.0
        while self._running:
            try:
                async with websockets.connect(
                    RTDS_WS_URL,
                    ping_interval=None,   # 手动控制 PING（协议要求文本 PING）
                    open_timeout=10,
                ) as ws:
                    await ws.send(_SUBSCRIBE_MSG)
                    logger.info("Chainlink RTDS 已订阅 btc/usd（与结算 oracle 同源）")
                    retry_delay = 2.0

                    ping_task = asyncio.create_task(self._ping_loop(ws))
                    try:
                        async for raw in ws:
                            if not self._running:
                                break
                            self._handle_message(raw)
                    finally:
                        ping_task.cancel()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(
                    f"Chainlink RTDS WS 断线: {type(e).__name__}: {e}，"
                    f"{retry_delay:.0f}s 后重连"
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 1.5, 30.0)

    async def _ping_loop(self, ws) -> None:
        """每 5s 发送文本 PING 保持连接（Polymarket RTDS 要求）。"""
        try:
            while True:
                await asyncio.sleep(PING_INTERVAL_S)
                await ws.send("PING")
        except (asyncio.CancelledError, Exception):
            pass

    def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
            if (msg.get("topic") == "crypto_prices_chainlink"
                    and msg.get("type") == "update"):
                payload = msg.get("payload", {})
                value = payload.get("value")
                ts_ms = payload.get("timestamp")
                if value and float(value) > 0:
                    self._current_price = float(value)
                    self._last_updated = (
                        float(ts_ms) / 1000.0 if ts_ms else time.time()
                    )
                    self._last_fetched = time.time()
                    self._price_history.append((self._last_fetched, self._current_price))
                    logger.debug(
                        f"Chainlink RTDS BTC/USD: ${self._current_price:,.2f} "
                        f"(延迟={(time.time() - self._last_updated) * 1000:.0f}ms)"
                    )
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 公共接口（与原链上版本完全兼容）
    # ------------------------------------------------------------------

    def get_price(self) -> Optional[float]:
        """返回最新 Chainlink Data Streams BTC/USD 价格。None = 尚未收到。"""
        return self._current_price

    def get_last_updated(self) -> float:
        """返回 Data Streams 推送时间戳（秒）。供 ChainlinkModel 计算 cl_age。"""
        return self._last_updated

    def is_stale(self, max_age_s: float = 120.0) -> bool:
        """价格是否过期（按本地收到时间判断，比链上时间戳更可靠）。"""
        if self._current_price is None:
            return True
        return (time.time() - self._last_fetched) > max_age_s

    def price_divergence(self, exchange_price: float) -> Optional[float]:
        """计算交易所价格 vs Chainlink Data Streams 的偏差（绝对值美元）。"""
        if self._current_price is None or exchange_price <= 0:
            return None
        return abs(exchange_price - self._current_price)

    def direction_matches(
        self, exchange_price: float, start_price: float
    ) -> Optional[bool]:
        """
        检查交易所价格方向 vs Chainlink Data Streams 方向是否一致。
        用于结算前校验信号置信度。
        """
        if self._current_price is None or start_price <= 0:
            return None
        exchange_up = exchange_price >= start_price
        chainlink_up = self._current_price >= start_price
        return exchange_up == chainlink_up

    def get_settlement_price(self) -> Optional[float]:
        """
        返回结算判定价格。
        Data Streams 版本：直接返回最新价格（与 Polymarket 结算同源）。
        """
        if self._current_price is not None and not self.is_stale(120):
            return self._current_price
        return None

    def get_price_at(self, target_ts: float, max_delta_s: float = 60.0) -> Optional[float]:
        """
        返回最接近 target_ts（UNIX 秒）的历史 Chainlink 价格。
        max_delta_s: 允许的最大时间偏差（秒），超出则返回 None。
        用途：获取市场开盘价（window_start 时刻）和结算价（resolution_time 时刻）。
        """
        if not self._price_history:
            return None
        best_ts, best_price = min(self._price_history, key=lambda x: abs(x[0] - target_ts))
        if abs(best_ts - target_ts) <= max_delta_s:
            return best_price
        return None

    def get_price_at_offset(self, offset_s: float, max_delta_s: float = 60.0) -> Optional[float]:
        """返回 offset_s 秒前的 CL 价格。offset_s=300 表示 5min 前。"""
        target = time.time() - offset_s
        return self.get_price_at(target, max_delta_s)
