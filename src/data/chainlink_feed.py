"""
Chainlink BTC/USD 价格预言机接口（Polygon 网络）

用途：
  1. 读取 Chainlink 喂价作为 Polymarket 结算基准（消除交易所价格偏差）
  2. 对比 BTC Feed 价格 vs Chainlink 喂价，计算实时偏差
  3. 在结算前校验方向一致性

Polymarket 使用 Chainlink BTC/USD 喂价进行结算，
而我们的 BtcFeed 来自 OKX/Bybit/Binance —— 两者可能有 $5-$20 的偏差，
导致 ~27% 的方向不一致（wuli238 防御手册）。

依赖: web3 (pip install web3)
"""

import asyncio
import logging
import time
from collections import deque
from typing import Optional

logger = logging.getLogger(__name__)

# Chainlink BTC/USD on Polygon Mainnet
CHAINLINK_BTC_USD_POLYGON = "0xc907E116054Ad103354f2D350FD2514433D57F6f"

# latestRoundData() ABI（最小化）
AGGREGATOR_ABI = [
    {
        "inputs": [],
        "name": "latestRoundData",
        "outputs": [
            {"name": "roundId", "type": "uint80"},
            {"name": "answer", "type": "int256"},
            {"name": "startedAt", "type": "uint256"},
            {"name": "updatedAt", "type": "uint256"},
            {"name": "answeredInRound", "type": "uint80"},
        ],
        "stateMutability": "view",
        "type": "function",
    }
]

# Polygon RPC 端点（按优先级排列，私有节点优先）
DEFAULT_RPC_ENDPOINTS = [
    "https://polygon-mainnet.g.alchemy.com/v2/HZruYY5y5lgFDNPg0VGK8",  # 私有 Alchemy 节点（最低延迟）
    "https://polygon-rpc.com",
    "https://rpc-mainnet.matic.quiknode.pro",
    "https://polygon-mainnet.public.blastapi.io",
]


class ChainlinkFeed:
    """
    Chainlink BTC/USD 链上喂价读取器。

    特性：
      - 定期轮询（默认 10s），缓存最新价格
      - 多 RPC 端点自动切换
      - 无需私钥（只读调用）
      - 提供价格偏差监控接口
    """

    def __init__(self, config: dict, poll_interval_s: float = 10.0):
        """
        Args:
            config: 全局配置
            poll_interval_s: 轮询间隔（秒），默认 10s
        """
        self._poll_interval = poll_interval_s
        self._current_price: Optional[float] = None
        self._last_updated: float = 0.0     # 链上更新时间戳
        self._last_fetched: float = 0.0     # 本地拉取时间
        self._price_history: deque = deque(maxlen=20)  # 最近 20 次价格（供 BayesianModel 使用）
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._w3 = None
        self._contract = None

        # 从 config 读取 RPC 端点（可选）
        network_cfg = config.get("network", {})
        self._rpc_endpoints = network_cfg.get(
            "polygon_rpc_endpoints", DEFAULT_RPC_ENDPOINTS
        )
        self._current_rpc_idx = 0

    def _init_web3(self) -> bool:
        """初始化 web3 连接。返回是否成功。"""
        try:
            from web3 import Web3

            for i in range(len(self._rpc_endpoints)):
                idx = (self._current_rpc_idx + i) % len(self._rpc_endpoints)
                rpc_url = self._rpc_endpoints[idx]
                try:
                    w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 8}))
                    if w3.is_connected():
                        self._w3 = w3
                        self._contract = w3.eth.contract(
                            address=Web3.to_checksum_address(CHAINLINK_BTC_USD_POLYGON),
                            abi=AGGREGATOR_ABI,
                        )
                        self._current_rpc_idx = idx
                        logger.info(f"Chainlink Feed: 连接 RPC {rpc_url} 成功")
                        return True
                except Exception as e:
                    logger.debug(f"RPC {rpc_url} 连接失败: {e}")
                    continue

            logger.warning("Chainlink Feed: 所有 RPC 端点连接失败")
            return False

        except ImportError:
            logger.warning(
                "Chainlink Feed: web3 未安装，跳过链上喂价集成。"
                "安装: pip install web3"
            )
            return False

    async def start(self) -> None:
        """启动后台轮询任务。"""
        self._running = True
        self._task = asyncio.create_task(self._poll_loop(), name="chainlink_feed")
        logger.info("Chainlink BTC/USD 喂价轮询启动")

    async def stop(self) -> None:
        """停止轮询。"""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Chainlink BTC/USD 喂价已停止")

    async def _poll_loop(self) -> None:
        """后台循环：定期读取链上价格。"""
        # 首次初始化
        loop = asyncio.get_event_loop()
        connected = await loop.run_in_executor(None, self._init_web3)
        if not connected:
            logger.warning("Chainlink Feed: 初始化失败，将继续重试...")

        while self._running:
            try:
                if self._contract is None:
                    # 重试初始化
                    connected = await loop.run_in_executor(None, self._init_web3)
                    if not connected:
                        await asyncio.sleep(30)  # 初始化失败，等较长时间
                        continue

                # 在线程池中执行同步 web3 调用
                price, updated_at = await loop.run_in_executor(
                    None, self._fetch_price
                )
                if price is not None:
                    self._current_price = price
                    self._last_updated = updated_at
                    self._last_fetched = time.time()
                    self._price_history.append(price)
                    logger.debug(
                        f"Chainlink BTC/USD: ${price:,.2f} "
                        f"(链上更新: {int(time.time() - updated_at)}s 前)"
                    )

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Chainlink 轮询异常: {e}")
                # RPC 故障时切换端点
                self._current_rpc_idx = (
                    (self._current_rpc_idx + 1) % len(self._rpc_endpoints)
                )
                self._contract = None  # 重新初始化

            await asyncio.sleep(self._poll_interval)

    def _fetch_price(self) -> tuple[Optional[float], float]:
        """同步读取链上 latestRoundData()。"""
        if self._contract is None:
            return None, 0.0
        try:
            data = self._contract.functions.latestRoundData().call()
            # data = (roundId, answer, startedAt, updatedAt, answeredInRound)
            answer = data[1]
            updated_at = float(data[3])
            price = answer / 1e8  # 8 位小数
            if price <= 0:
                return None, 0.0
            return price, updated_at
        except Exception as e:
            logger.debug(f"latestRoundData() 调用失败: {e}")
            return None, 0.0

    # ------------------------------------------------------------------
    # 公共接口
    # ------------------------------------------------------------------
    def get_price(self) -> Optional[float]:
        """返回最新 Chainlink BTC/USD 价格。None = 尚未获取。"""
        return self._current_price

    def get_last_updated(self) -> float:
        """返回链上最后更新的 UNIX 时间戳。"""
        return self._last_updated

    def is_stale(self, max_age_s: float = 120.0) -> bool:
        """价格是否过期（链上更新超过 max_age_s 秒前）。"""
        if self._current_price is None:
            return True
        return (time.time() - self._last_updated) > max_age_s

    def price_divergence(self, exchange_price: float) -> Optional[float]:
        """
        计算交易所价格 vs Chainlink 喂价的偏差（绝对值美元）。

        Args:
            exchange_price: 来自 OKX/Bybit/Binance 的 BTC 价格

        Returns:
            |exchange - chainlink|，None = Chainlink 不可用
        """
        if self._current_price is None or exchange_price <= 0:
            return None
        return abs(exchange_price - self._current_price)

    def direction_matches(
        self, exchange_price: float, start_price: float
    ) -> Optional[bool]:
        """
        检查交易所价格方向 vs Chainlink 价格方向是否一致。

        用于结算前校验：如果两者方向不一致，信号置信度应大幅降低。

        Args:
            exchange_price: BTC Feed 当前价格
            start_price: 市场开盘价

        Returns:
            True = 方向一致, False = 方向不一致, None = Chainlink 不可用
        """
        if self._current_price is None or start_price <= 0:
            return None
        exchange_up = exchange_price >= start_price
        chainlink_up = self._current_price >= start_price
        return exchange_up == chainlink_up

    def get_settlement_price(self) -> Optional[float]:
        """
        返回用于模拟结算判定的价格。

        如果 Chainlink 价格可用且不过期，优先使用 Chainlink；
        否则返回 None（调用方应 fallback 到交易所价格）。
        """
        if self._current_price is not None and not self.is_stale(120):
            return self._current_price
        return None
