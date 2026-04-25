"""
网络层监控：周期性检测关键 HTTP/WS 端点健康状态。

监控目标：
  - CLOB HTTP  (clob.polymarket.com)
  - Gamma HTTP (gamma-api.polymarket.com)
  - BTC-WS     (从 BtcFeed._active_source 读取当前交易所)
  - OB-WS      (从 OrderbookManager 读取连接/无效 token 数)
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from src.data.btc_feed import BtcFeed
    from src.data.orderbook import OrderbookManager

logger = logging.getLogger(__name__)

ENDPOINTS = {
    "CLOB":  "https://clob.polymarket.com/",
    "Gamma": "https://gamma-api.polymarket.com/markets?limit=1",
}
CHECK_INTERVAL_S = 30
TIMEOUT_S = 5


@dataclass
class EndpointStatus:
    ok: bool = False
    latency_ms: float = 0.0
    fail_streak: int = 0      # 连续失败次数
    last_check: float = 0.0   # 上次检查时间戳


class NetworkMonitor:
    """周期性健康检查，结果供 TUI 读取。"""

    def __init__(self) -> None:
        self._http: dict[str, EndpointStatus] = {
            name: EndpointStatus() for name in ENDPOINTS
        }
        self._running = False
        self._task: Optional[asyncio.Task] = None

        # 外部对象引用（由 TradingEngine 注入）
        self.btc_feed: Optional["BtcFeed"] = None
        self.ob_manager: Optional["OrderbookManager"] = None

    async def start(self) -> None:
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="network_monitor")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        # 启动后先等5s，避免冷启动时网络尚未就绪
        await asyncio.sleep(5)
        while self._running:
            await self._check_http()
            await asyncio.sleep(CHECK_INTERVAL_S)

    async def _check_http(self) -> None:
        import aiohttp
        try:
            async with aiohttp.ClientSession() as session:
                for name, url in ENDPOINTS.items():
                    t0 = time.time()
                    try:
                        async with session.get(
                            url,
                            timeout=aiohttp.ClientTimeout(total=TIMEOUT_S),
                        ) as resp:
                            latency = (time.time() - t0) * 1000
                            ok = resp.status < 500
                            st = self._http[name]
                            st.ok = ok
                            st.latency_ms = latency
                            st.fail_streak = 0 if ok else st.fail_streak + 1
                            st.last_check = time.time()
                    except Exception as e:
                        st = self._http[name]
                        st.ok = False
                        st.latency_ms = 0.0
                        st.fail_streak += 1
                        st.last_check = time.time()
                        logger.debug(f"[网络监控] {name} 检测失败: {e}")
        except Exception as e:
            logger.debug(f"[网络监控] HTTP 检测异常: {e}")

    # ──────────────────────────────────────────
    # TUI 读取接口
    # ──────────────────────────────────────────

    def http_status(self, name: str) -> EndpointStatus:
        return self._http.get(name, EndpointStatus())

    def btc_ws_source(self) -> str:
        """当前 BTC 价格来源交易所名称，未连接返回 '—'。"""
        if self.btc_feed is None:
            return "—"
        return getattr(self.btc_feed, "_active_source", "—") or "—"

    def ob_ws_info(self) -> tuple[bool, int, int]:
        """返回 (connected, subscribed_count, invalid_count)。"""
        if self.ob_manager is None:
            return False, 0, 0
        connected = self.ob_manager._ws is not None
        subscribed = len(self.ob_manager._ws_subscribed)
        invalid = len(self.ob_manager._invalid_tokens)
        return connected, subscribed, invalid
