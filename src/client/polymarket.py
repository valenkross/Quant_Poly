"""
Polymarket CLOB 客户端封装
封装 py-clob-client，提供统一的认证初始化和常用方法。
"""

import os
import json
import logging
from dataclasses import dataclass
from typing import Optional

import aiohttp
from dotenv import load_dotenv
from py_clob_client.client import ClobClient
from py_clob_client.clob_types import (
    AssetType,
    BalanceAllowanceParams,
    OrderArgs,
    MarketOrderArgs,
    OpenOrderParams,
    OrderType,
)
from py_clob_client.order_builder.constants import BUY, SELL

# Polymarket proxy wallet 使用 USDC.e (Polygon bridged USDC)
USDC_E_ADDRESS = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
GAMMA_HOST = "https://gamma-api.polymarket.com"

load_dotenv()
logger = logging.getLogger(__name__)


@dataclass
class OrderResult:
    order_id: str
    status: str
    price: float
    size: float          # 请求份额
    side: str
    token_id: str
    size_matched: float = 0.0  # 实际成交份额（FAK 部分成交时 < size）


class PolymarketClient:
    """
    py-clob-client 封装。
    认证流程：私钥 → 派生 API 凭证 → 设置 headers。
    """

    def __init__(self, config: dict):
        self.config = config
        self.host = config["network"]["clob_host"]
        self.chain_id = config["network"]["chain_id"]
        self.proxy = config["network"].get("proxy")
        self._client: Optional[ClobClient] = None
        self.dry_run: bool = config["execution"].get("dry_run", True)

    def connect(self) -> None:
        """初始化客户端并派生 API 凭证（含重试）。"""
        import time
        private_key = os.getenv("PRIVATE_KEY")
        if not private_key:
            raise ValueError("PRIVATE_KEY 未设置，请检查 .env 文件")

        # 注入代理到 py-clob-client 的 httpx 全局客户端
        if self.proxy:
            self._inject_proxy(self.proxy)

        # 先用 L1 客户端获取 proxy wallet 信息
        temp_client = ClobClient(
            host=self.host,
            key=private_key,
            chain_id=self.chain_id,
        )

        # derive_api_key 可能因网络/代理抖动失败，最多重试 3 次
        creds = None
        for attempt in range(1, 4):
            try:
                creds = temp_client.derive_api_key()
                break
            except Exception as e:
                logger.warning(f"derive_api_key 第 {attempt} 次失败: {e}")
                if attempt < 3:
                    time.sleep(2 * attempt)
                else:
                    raise RuntimeError(f"API 凭证派生失败（重试 3 次）: {e}") from e

        # 查询 proxy wallet 以确定 funder 和 signature_type
        eoa = temp_client.get_address()
        proxy_wallet = self._fetch_proxy_wallet(eoa)

        if proxy_wallet:
            sig_type = 1  # POLY_PROXY（Polymarket 标准 proxy wallet）
            funder = proxy_wallet
            logger.info(f"使用 proxy wallet: {proxy_wallet} (sig_type={sig_type})")
        else:
            sig_type = 0  # EOA
            funder = eoa
            logger.info(f"使用 EOA 钱包: {eoa}")

        # 用正确的 funder 和 signature_type 初始化正式客户端
        self._client = ClobClient(
            host=self.host,
            key=private_key,
            chain_id=self.chain_id,
            signature_type=sig_type,
            funder=funder,
        )
        self._client.set_api_creds(creds)
        logger.info("API 凭证派生成功")

    @staticmethod
    def _inject_proxy(proxy_url: str) -> None:
        """替换 py-clob-client 内部的 httpx 全局客户端，注入代理。"""
        import httpx
        from py_clob_client.http_helpers import helpers

        helpers._http_client = httpx.Client(http2=True, proxy=proxy_url)
        logger.info(f"CLOB 代理已设置: {proxy_url}")

    def get_ok(self) -> bool:
        """检查连通性。"""
        try:
            resp = self._client.get_ok()
            return resp == "OK"
        except Exception as e:
            logger.error(f"连通性检查失败: {e}")
            return False

    def _fetch_proxy_wallet(self, eoa: str) -> Optional[str]:
        """通过 Gamma API 获取 proxy wallet 地址并缓存。"""
        if hasattr(self, "_proxy_wallet"):
            return self._proxy_wallet
        try:
            import urllib.request
            url = f"{GAMMA_HOST}/public-profile?address={eoa}"
            # 如果配置了代理，通过代理请求 Gamma API
            if self.proxy:
                proxy_handler = urllib.request.ProxyHandler({
                    "http": self.proxy,
                    "https": self.proxy,
                })
                opener = urllib.request.build_opener(proxy_handler)
            else:
                opener = urllib.request.build_opener()
            req = urllib.request.Request(url, headers={"User-Agent": "PolyBot/1.0"})
            resp = opener.open(req, timeout=10)
            data = json.loads(resp.read())
            self._proxy_wallet = data.get("proxyWallet")
            return self._proxy_wallet
        except Exception as e:
            logger.warning(f"获取 proxy wallet 失败: {e}")
            return None

    def get_proxy_wallet(self) -> Optional[str]:
        """返回已缓存的 proxy wallet 地址。"""
        if hasattr(self, "_proxy_wallet"):
            return self._proxy_wallet
        eoa = self._client.get_address()
        return self._fetch_proxy_wallet(eoa)

    def get_balance(self) -> float:
        """返回 USDC.e 余额（proxy wallet 链上余额）。"""
        proxy = self.get_proxy_wallet()
        if not proxy:
            logger.warning("无法获取 proxy wallet，尝试 CLOB 余额")
            params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
            resp = self._client.get_balance_allowance(params)
            return float(resp.get("balance", 0))

        # 查询 proxy wallet 的 USDC.e 链上余额
        call_data = "0x70a08231" + proxy.lower().replace("0x", "").zfill(64)
        payload = json.dumps({
            "jsonrpc": "2.0",
            "method": "eth_call",
            "params": [{"to": USDC_E_ADDRESS, "data": call_data}, "latest"],
            "id": 1,
        })
        rpcs = [
            "https://polygon.gateway.tenderly.co",
            "https://rpc-mainnet.matic.quiknode.pro",
        ]
        for rpc in rpcs:
            try:
                import urllib.request
                req = urllib.request.Request(
                    rpc, data=payload.encode(),
                    headers={"Content-Type": "application/json"},
                )
                resp = urllib.request.urlopen(req, timeout=10)
                result = json.loads(resp.read())
                hex_val = result.get("result", "0x")
                if hex_val and hex_val != "0x":
                    return int(hex_val, 16) / 1e6
            except Exception:
                continue
        logger.warning("链上余额查询失败")
        return 0.0

    def get_order_book(self, token_id: str) -> dict:
        """获取订单簿快照。"""
        return self._client.get_order_book(token_id)

    def get_midpoint(self, token_id: str) -> float:
        """获取中间价。"""
        result = self._client.get_midpoint(token_id)
        return float(result.get("mid", 0.5))

    def get_positions(self) -> list:
        """获取所有持仓。"""
        return self._client.get_positions() or []

    def get_open_orders(self, market_id: Optional[str] = None) -> list:
        """获取挂单列表。"""
        params = OpenOrderParams(market=market_id) if market_id else OpenOrderParams()
        return self._client.get_orders(params) or []

    def place_limit_order(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float,
        order_type: OrderType = OrderType.FAK,
    ) -> Optional[OrderResult]:
        """
        下限价单。
        实盘默认使用 FAK（Fill-And-Kill）：立即尽量多成交，剩余取消。
        适合薄流动性市场 — 部分成交也有价值，不像 FOK 全量不到就全弃。
        成交后查询 get_order 获取实际成交量 size_matched。
        dry_run 模式下只打印不实际下单。
        """
        side_const = BUY if side.upper() == "BUY" else SELL
        order_args = OrderArgs(
            price=round(price, 2),
            size=round(size, 2),
            side=side_const,
            token_id=token_id,
        )

        if self.dry_run:
            logger.info(
                f"[DRY RUN] 限价单: {side} {size:.2f} @ {price:.2f} token={token_id[:16]}..."
            )
            return OrderResult(
                order_id="dry_run",
                status="dry_run",
                price=price,
                size=size,
                side=side,
                token_id=token_id,
                size_matched=size,  # dry_run 假定全量成交
            )

        try:
            signed = self._client.create_order(order_args)
            resp = self._client.post_order(signed, order_type)
            order_id = resp.get("orderID") or resp.get("id", "unknown")
            status = str(resp.get("status", "UNKNOWN")).upper()

            logger.info(
                f"下单响应: {side} {size:.2f} @ {price:.2f} "
                f"id={order_id} status={status} type={order_type} resp={resp}"
            )

            # FAK/FOK: 非 MATCHED 状态 = 未成交
            if order_type in (OrderType.FAK, OrderType.FOK):
                if status not in ("MATCHED", "FILLED"):
                    logger.warning(
                        f"FAK 未成交: {side} {size:.2f} @ {price:.2f} status={status}"
                    )
                    return None

            # 查询实际成交量
            size_matched = self._query_size_matched(order_id, size)

            if size_matched <= 0:
                logger.warning(f"成交量为 0，视为未成交: {order_id}")
                return None

            logger.info(
                f"成交确认: {side} {size_matched:.2f}/{size:.2f}份 @ {price:.2f} "
                f"id={order_id}"
            )
            return OrderResult(
                order_id=order_id,
                status=status,
                price=price,
                size=size,
                side=side,
                token_id=token_id,
                size_matched=size_matched,
            )
        except Exception as e:
            logger.error(f"下单失败: {e}")
            return None

    def _query_size_matched(self, order_id: str, fallback_size: float) -> float:
        """查询订单实际成交量。失败时用请求量作为 fallback（matched 状态大概率全量成交）。"""
        import time
        for attempt in range(3):
            try:
                order_data = self._client.get_order(order_id)
                sm = order_data.get("size_matched") or order_data.get("sizeMatched", "0")
                matched = float(sm)
                if matched > 0:
                    return matched
                # CLOB 可能有短暂延迟，等一下再查
                if attempt < 2:
                    time.sleep(0.5)
            except Exception as e:
                logger.warning(f"查询成交量失败 (attempt {attempt+1}): {e}")
                if attempt < 2:
                    time.sleep(0.5)
        # 3 次查询都没拿到 → matched 状态下用请求量兜底
        logger.warning(f"无法查询成交量，使用请求量 {fallback_size:.2f} 作为 fallback")
        return fallback_size

    def cancel_order(self, order_id: str) -> bool:
        """撤销单个订单。"""
        if self.dry_run:
            logger.info(f"[DRY RUN] 撤单: {order_id}")
            return True
        try:
            self._client.cancel(order_id)
            return True
        except Exception as e:
            logger.error(f"撤单失败 {order_id}: {e}")
            return False

    def cancel_all(self) -> bool:
        """撤销所有挂单。"""
        if self.dry_run:
            logger.info("[DRY RUN] 撤销所有挂单")
            return True
        try:
            self._client.cancel_all()
            return True
        except Exception as e:
            logger.error(f"撤销所有挂单失败: {e}")
            return False
