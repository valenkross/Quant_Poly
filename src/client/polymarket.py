"""
Polymarket CLOB 客户端封装
封装 py-clob-client，提供统一的认证初始化和常用方法。
"""

import asyncio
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
    OpenOrderParams,
    OrderType,
    RequestArgs,
    TradeParams,
)
from py_clob_client.headers.headers import create_level_2_headers
from py_clob_client.order_builder.constants import BUY, SELL
from py_clob_client.exceptions import PolyApiException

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
    avg_fill_price: float = 0.0  # 实际平均成交价 (takingAmount/makingAmount)；0 表示未知，调用方用 price 兜底
    # gengar 模式：USDC 余额 snapshot 验证（事中拦截，与 Phase 4 链上验证互补）
    # balance_delta: BUY 为正（花费），SELL 为负（收入），None 表示未验证
    balance_delta: Optional[float] = None
    verified_by: str = ""  # "clob"（默认）/ "balance"（ghost-fill 兜底）/ "chain"（Phase 4 仲裁）
    # Phase 4 长期方案：CLOB 返回的 transactionsHashes，用于 receipt 精确验证
    # 比按 orderHash 60-block 扫描更可靠（不依赖 RPC 索引延迟和 ABI 一致性）
    tx_hashes: list = None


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
        self._ob_manager = None  # 注入后 dry-run 可检查订单簿深度
        self.last_error_msg: str = ""  # 最近一次下单错误信息（供调用方解析）
        self._session: Optional[aiohttp.ClientSession] = None  # aiohttp 连接池
        # gengar balance snapshot 串行化锁：防 ghost-fill 3s 窗口被其他订单污染
        self._order_lock = asyncio.Lock()

    def set_ob_manager(self, ob_manager) -> None:
        """注入订单簿管理器（dry-run 模拟用）。"""
        self._ob_manager = ob_manager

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
            # proxy wallet 查询失败 → 不允许静默降级到 EOA
            # EOA 上没有 USDC/allowance，降级会导致所有下单 400 "balance: 0"
            # 解决方法：在 .env 中设置 PROXY_WALLET=<地址>
            raise RuntimeError(
                f"无法获取 proxy wallet（EOA={eoa}）。"
                "请在 .env 中添加 PROXY_WALLET=<proxy_wallet_地址> 作为兜底。"
            )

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

    def _sign_v2_order(self, token_id: str, side_str: str, price: float, size: float) -> dict:
        """CTF Exchange V2 EIP-712 签单（绕过 py-clob-client V1 签名库）。"""
        import time as _t, random
        from eth_account import Account
        from eth_account.messages import encode_typed_data

        _EXCHANGE_V2  = "0xE111180000d2663C0091e4f400237545B87B996B"
        _NEG_RISK_V2  = "0xe2222d279d744050d28e00520010520000310F59"

        neg_risk = self._client.get_neg_risk(token_id)
        tick_size = self._client.get_tick_size(token_id)
        exchange  = _NEG_RISK_V2 if neg_risk else _EXCHANGE_V2

        price_dec = max(0, len(tick_size.rstrip("0").split(".")[-1])) if "." in tick_size else 0
        p = round(price, price_dec)

        # 6-20 修: int(float*1e6) 浮点截断会把 2.05 算成 2049999(6位小数)违反"taker≤4位/maker≤2位"
        # → 用 int(round(.)) 浮点安全取整(实测 788/29000组合从 int() 出错降到 round() 0 错, 根治偶发400)
        if side_str.upper() == "BUY":
            raw_taker = round(size, 2)
            raw_maker = round(raw_taker * p, 4)
            side_int, maker_amt, taker_amt = 0, int(round(raw_maker * 1_000_000)), int(round(raw_taker * 1_000_000))
        else:
            raw_maker = round(size, 2)
            raw_taker = round(raw_maker * p, 4)
            side_int, maker_amt, taker_amt = 1, int(round(raw_maker * 1_000_000)), int(round(raw_taker * 1_000_000))

        salt = random.randint(1, 2**32)  # JSON安全整数范围，防服务端float64精度丢失
        ts = int(_t.time())  # 秒级 Unix 时间戳（合约 block.timestamp 单位）
        proxy = self._client.builder.funder
        eoa   = self._client.signer.address()
        logger.info(f"[V2签名] proxy={proxy} eoa={eoa} exchange={exchange} neg_risk={neg_risk} side={side_str} p={p} maker={maker_amt} taker={taker_amt} salt={salt}")

        signable = encode_typed_data(
            domain_data={
                "name": "Polymarket CTF Exchange",
                "version": "2",
                "chainId": self.chain_id,
                "verifyingContract": exchange,
            },
            message_types={
                "Order": [
                    {"name": "salt",          "type": "uint256"},
                    {"name": "maker",         "type": "address"},
                    {"name": "signer",        "type": "address"},
                    {"name": "tokenId",       "type": "uint256"},
                    {"name": "makerAmount",   "type": "uint256"},
                    {"name": "takerAmount",   "type": "uint256"},
                    {"name": "side",          "type": "uint8"},
                    {"name": "signatureType", "type": "uint8"},
                    {"name": "timestamp",     "type": "uint256"},
                    {"name": "metadata",      "type": "bytes32"},
                    {"name": "builder",       "type": "bytes32"},
                ]
            },
            message_data={
                "salt":          salt,
                "maker":         proxy,
                "signer":        eoa,
                "tokenId":       int(token_id),
                "makerAmount":   maker_amt,
                "takerAmount":   taker_amt,
                "side":          side_int,
                "signatureType": 1,  # POLY_PROXY
                "timestamp":     ts,
                "metadata":      bytes(32),
                "builder":       bytes(32),
            },
        )
        signed = Account.sign_message(signable, private_key=self._client.signer.private_key)
        sig = signed.signature.hex()
        if not sig.startswith("0x"):
            sig = "0x" + sig

        return {
            "salt":          salt,
            "maker":         proxy,
            "signer":        eoa,
            "tokenId":       str(int(token_id)),
            "makerAmount":   str(maker_amt),
            "takerAmount":   str(taker_amt),
            "side":          "BUY" if side_int == 0 else "SELL",
            "signatureType": 1,
            "timestamp":     str(ts),
            "metadata":      "0x" + "00" * 32,
            "builder":       "0x" + "00" * 32,
            "signature":     sig,
        }

    @staticmethod
    def _inject_proxy(proxy_url: str) -> None:
        """替换 py-clob-client 内部的 httpx 全局客户端，注入代理（仅用于 connect/派生凭证）。"""
        import httpx
        from py_clob_client.http_helpers import helpers

        helpers._http_client = httpx.Client(http2=True, proxy=proxy_url, timeout=5.0)
        logger.info(f"CLOB 代理已设置: {proxy_url}")

    # ------------------------------------------------------------------
    # aiohttp 异步 HTTP 层（替代 py-clob-client 内部的同步 httpx）
    # ------------------------------------------------------------------

    async def _get_session(self) -> aiohttp.ClientSession:
        """懒加载 aiohttp 连接池（8s 总超时，6s 连接超时，含代理 CONNECT+SSL 握手余量）。"""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=8.0, connect=6.0)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close_session(self) -> None:
        """关闭 aiohttp 连接池。"""
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    def _build_headers(self, method: str, path: str, body: str = "") -> dict:
        """构建 Level-2 认证头 + 标准 HTTP 头。"""
        request_args = RequestArgs(
            method=method,
            request_path=path,
            body=body if body else None,
            serialized_body=body if body else None,
        )
        l2 = create_level_2_headers(self._client.signer, self._client.creds, request_args)
        base = {
            "User-Agent": "py_clob_client",
            "Accept": "*/*",
            "Connection": "keep-alive",
            "Content-Type": "application/json",
        }
        if method == "GET":
            base["Accept-Encoding"] = "gzip"
        return {**base, **l2}

    async def _async_post(self, path: str, body: str) -> dict:
        session = await self._get_session()
        headers = self._build_headers("POST", path, body)
        url = f"{self.host}{path}"
        async with session.post(url, data=body, headers=headers,
                                proxy=self.proxy or None) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise aiohttp.ClientResponseError(
                    resp.request_info, resp.history,
                    status=resp.status, message=text[:200],
                )
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}

    async def _async_delete(self, path: str, body: str = "") -> dict:
        session = await self._get_session()
        headers = self._build_headers("DELETE", path, body)
        url = f"{self.host}{path}"
        kwargs: dict = {"headers": headers}
        if body:
            kwargs["data"] = body
        if self.proxy:
            kwargs["proxy"] = self.proxy
        async with session.delete(url, **kwargs) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise aiohttp.ClientResponseError(
                    resp.request_info, resp.history,
                    status=resp.status, message=text[:200],
                )
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}

    async def _async_get(self, path: str) -> dict:
        session = await self._get_session()
        headers = self._build_headers("GET", path)
        url = f"{self.host}{path}"
        async with session.get(url, headers=headers,
                               proxy=self.proxy or None) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise aiohttp.ClientResponseError(
                    resp.request_info, resp.history,
                    status=resp.status, message=text[:200],
                )
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"raw": text}

    def get_ok(self) -> bool:
        """检查连通性。"""
        try:
            resp = self._client.get_ok()
            return resp == "OK"
        except Exception as e:
            logger.error(f"连通性检查失败: {e}")
            return False

    def _fetch_proxy_wallet(self, eoa: str) -> Optional[str]:
        """通过 Gamma API 获取 proxy wallet 地址并缓存。优先读 env PROXY_WALLET。"""
        if hasattr(self, "_proxy_wallet"):
            return self._proxy_wallet
        # 优先从 .env 读取，避免依赖 Gamma API
        env_pw = os.getenv("PROXY_WALLET")
        if env_pw:
            self._proxy_wallet = env_pw
            logger.info(f"proxy wallet 来自 env: {env_pw}")
            return self._proxy_wallet
        import urllib.request
        import time as _t
        url = f"{GAMMA_HOST}/public-profile?address={eoa}"
        last_err = None
        for attempt in range(1, 4):
            try:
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
                last_err = e
                logger.warning(f"获取 proxy wallet 第 {attempt} 次失败: {e}")
                if attempt < 3:
                    _t.sleep(2 * attempt)
        logger.error(f"获取 proxy wallet 全部失败: {last_err}")
        return None

    def get_proxy_wallet(self) -> Optional[str]:
        """返回已缓存的 proxy wallet 地址。"""
        if hasattr(self, "_proxy_wallet"):
            return self._proxy_wallet
        eoa = self._client.get_address()
        return self._fetch_proxy_wallet(eoa)

    def get_token_balance(self, token_id: str) -> float:
        """返回指定 conditional token 的可用余额（份额数）。

        用于 SELL UP 路径下检查 UP token 持仓，避免空仓发 SELL 被 Polymarket 拒
        （400 "balance: 0"）。CLOB 返回 6 位精度，除以 1e6 得份额数。
        查询失败返回 -1.0（调用方应保守跳过下单）。
        """
        try:
            params = BalanceAllowanceParams(
                asset_type=AssetType.CONDITIONAL,
                token_id=token_id,
            )
            resp = self._client.get_balance_allowance(params)
            bal_raw = resp.get("balance", 0)
            bal = float(bal_raw) / 1e6 if isinstance(bal_raw, str) else float(bal_raw)
            return bal
        except Exception as e:
            logger.warning(f"token 余额查询失败 token={token_id[:16]}... err={e}")
            return -1.0

    def get_balance(self) -> float:
        """返回 CLOB 可用担保余额（即实际可下单金额）。

        原先查询链上 proxy wallet USDC.e 余额，但该值与 CLOB 内部余额经常不一致：
        - 链上余额反映 proxy wallet 持有的 USDC.e（含未结算头寸）
        - CLOB 内部余额才是真正可用于下单的担保金
        两者不同步时会出现"链上有钱但 CLOB 下单报 balance:0"的问题。

        改为直接查询 CLOB 的 get_balance_allowance，确保显示值 = 可下单值。
        CLOB 返回的 balance 单位为 6 位精度整数（微 USDC），除以 1e6 得 USDC。
        """
        try:
            params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
            resp = self._client.get_balance_allowance(params)
            bal_raw = resp.get("balance", 0)
            # CLOB 返回 6 位精度 string（如 "48504027"）或 int
            clob_bal = float(bal_raw) / 1e6 if isinstance(bal_raw, str) else float(bal_raw)
            return clob_bal
        except Exception as e:
            # pUSD 迁移后链上 USDC.e 余额为 0，链上 fallback 已失效
            # CLOB 查询失败时返回 -1.0，调用方保留上次有效余额，避免误判为零
            logger.warning(f"CLOB 余额查询失败，保留上次余额: {e}")
            return -1.0

    async def get_trades_vwap(self, order_id: str) -> float:
        """
        查询指定订单的所有成交，计算 VWAP（成交金额加权平均价）。
        失败返回 0.0（调用方用 limit price 兜底）。

        Bug 修复（2026-05-03 复盘 task #11）：
        原 `_async_get('/data/trades?id=...')` 返回 401 Unauthorized（自定义
        L2 header 签名对 query-string 路径不兼容）。改用 SDK `get_trades`
        （内部 SDK 自己处理签名 + POLY_ADDRESS header）。
        实测：SDK 调用对真实订单 200 OK，自定义路径全部 401。
        副作用：SDK 是 sync API，包到 asyncio.to_thread。
        """
        if not order_id or order_id.startswith(("dry_", "ghost-")):
            return 0.0
        try:
            params = TradeParams(id=order_id)
            trades = await asyncio.to_thread(self._client.get_trades, params)
            if not trades:
                return 0.0
            total_usdc = 0.0
            total_shares = 0.0
            for t in trades:
                tx_price = float(t.get("price", 0) or 0)
                tx_size = float(t.get("size", 0) or 0)
                if tx_price > 0 and tx_size > 0:
                    total_usdc += tx_price * tx_size
                    total_shares += tx_size
            if total_shares > 0:
                return total_usdc / total_shares
        except Exception as e:
            logger.warning(f"查询 trades VWAP 失败 (SDK): {e}")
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

    async def place_limit_order(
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
        # BUY: shares 取整确保 int × price ≤ 2 位小数
        # SELL: 保留 2 位小数（用实际持仓量，不能截断）
        if side.upper() == "BUY":
            rounded_size = max(1, int(size))
        else:
            rounded_size = round(size, 2)

        if self.dry_run:
            # GTC dry-run: 不假定立即成交，返回 LIVE 状态
            # 成交模拟由 OrderManager.manage_gtc_lifecycle() 基于订单簿判定
            if order_type == OrderType.GTC:
                import time as _dr_time
                logger.info(
                    f"[DRY RUN] GTC 挂单: {side} {size:.2f} @ {price:.2f} "
                    f"token={token_id[:16]}..."
                )
                return OrderResult(
                    order_id=f"dry_gtc_{int(_dr_time.time()*1000)}",
                    status="LIVE",
                    price=price,
                    size=size,
                    side=side,
                    token_id=token_id,
                    size_matched=0.0,
                )

            # FAK dry-run: 模拟真实成交率（检查订单簿深度）
            matched = size  # 默认全量（无 ob_manager 时保持旧行为）
            if hasattr(self, '_ob_manager') and self._ob_manager is not None:
                book = self._ob_manager.get_book(token_id)
                if book is None:
                    logger.info(f"[DRY RUN] FAK 失败（无订单簿）: {side} {size:.2f} @ {price:.2f}")
                    return None
                if side_const == BUY:
                    available = sum(
                        lvl.size for lvl in book.asks
                        if lvl.price <= price + 0.01
                    ) if book.asks else 0
                else:
                    available = sum(
                        lvl.size for lvl in book.bids
                        if lvl.price >= price - 0.01
                    ) if book.bids else 0
                if available < 1:
                    logger.info(
                        f"[DRY RUN] FAK 失败（深度不足）: {side} {size:.2f} @ {price:.2f} "
                        f"available={available:.1f}"
                    )
                    return None
                matched = min(size, available)

            logger.info(
                f"[DRY RUN] 限价单: {side} {matched:.2f}/{size:.2f} @ {price:.2f} token={token_id[:16]}..."
            )
            return OrderResult(
                order_id="dry_run",
                status="dry_run",
                price=price,
                size=size,
                side=side,
                token_id=token_id,
                size_matched=matched,
            )

        # gengar 模式：实盘下单前 snapshot USDC 余额（事中拦截 fake fill 的第二道防线）
        # 与 Phase 4 链上验证互补：链上 RPC 失败时 balance 兜底；并发多笔时 chain 精确
        # 用 _order_lock 串行化下单 + balance 验证窗口，防多市场并发污染 snapshot
        async with self._order_lock:
            balance_before: Optional[float] = None
            try:
                _bb = await asyncio.to_thread(self.get_balance)
                if _bb >= 0:
                    balance_before = _bb
            except Exception as _e_bb:
                logger.debug(f"[BAL_SNAP] before snapshot 失败: {_e_bb}")
            return await self._place_limit_order_locked(
                token_id, side, price, size, order_type,
                rounded_size, balance_before,
            )

    async def _place_limit_order_locked(
        self,
        token_id: str,
        side: str,
        price: float,
        size: float,
        order_type: OrderType,
        rounded_size: float,
        balance_before: Optional[float],
    ) -> Optional[OrderResult]:
        """实际下单逻辑（持有 _order_lock 期间执行）。"""
        try:
            # CTF Exchange V2：绕过旧签名库，直接用 EIP-712 V2 格式签单
            order_dict = self._sign_v2_order(token_id, side, round(price, 2), rounded_size)
            body_dict = {
                "order": order_dict,
                "owner": self._client.creds.api_key,
                "orderType": order_type,
                "postOnly": False,
            }
            body = json.dumps(body_dict, separators=(",", ":"), ensure_ascii=False)
            logger.info(f"[V2下单] body={body[:500]}")

            # 网络级错误重试（最多 2 次）：
            #   - 连接失败 / SSL 握手 → 重建连接池再试
            #   - PolyApiException(status_code=None) → 请求未到达服务器，可安全重试
            #   - PolyApiException(status_code=4xx/5xx) → 业务拒绝，不重试
            _MAX_RETRIES = 2
            resp = None
            for _attempt in range(_MAX_RETRIES):
                try:
                    resp = await self._async_post("/order", body)
                    break  # 成功，退出重试循环
                except (aiohttp.ClientConnectorError, asyncio.TimeoutError) as _conn_err:
                    if _attempt < _MAX_RETRIES - 1:
                        logger.warning(f"下单连接失败，1s后重试({_attempt+1}): {_conn_err}")
                        await asyncio.sleep(1)
                        await self.close_session()
                    else:
                        raise
                except PolyApiException as _api_err:
                    # status_code=None 表示请求未送达，可重试；有状态码为业务拒绝，不重试
                    if _api_err.status_code is None and _attempt < _MAX_RETRIES - 1:
                        logger.warning(f"下单网络异常，1s后重试({_attempt+1}): {_api_err}")
                        await asyncio.sleep(1)
                        await self.close_session()
                    else:
                        raise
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
                # FAK: 查询实际成交量
                size_matched = await self._query_size_matched(order_id, size)
                if size_matched <= 0:
                    logger.warning(f"成交量为 0，视为未成交: {order_id}")
                    return None
                avg_fill = self._parse_avg_fill_price(resp, size_matched, price, side)
                logger.info(
                    f"成交确认: {side} {size_matched:.2f}/{size:.2f}份 "
                    f"limit={price:.3f} 实际成交价={avg_fill:.3f} id={order_id}"
                )
                # 从 CLOB 响应捕获 on-chain tx hashes（Phase 4 长期方案使用）
                tx_hashes_resp = resp.get("transactionsHashes") or []
                if not isinstance(tx_hashes_resp, list):
                    tx_hashes_resp = []
                _result = OrderResult(
                    order_id=order_id, status=status, price=price,
                    size=size, side=side, token_id=token_id,
                    size_matched=size_matched, avg_fill_price=avg_fill,
                    verified_by="clob",
                    tx_hashes=tx_hashes_resp,
                )
                return await self._attach_balance_delta(_result, balance_before)

            # GTC: 下单成功即返回（status=LIVE），成交由调用方轮询
            size_matched = 0.0
            avg_fill = 0.0
            if status in ("MATCHED", "FILLED"):
                size_matched = await self._query_size_matched(order_id, size)
                avg_fill = self._parse_avg_fill_price(resp, size_matched, price, side)
            tx_hashes_resp = resp.get("transactionsHashes") or []
            if not isinstance(tx_hashes_resp, list):
                tx_hashes_resp = []
            logger.info(
                f"GTC 下单成功: {side} {size:.2f} @ {price:.2f} "
                f"id={order_id} status={status} matched={size_matched:.0f} avg_fill={avg_fill:.3f}"
            )
            _result = OrderResult(
                order_id=order_id, status=status, price=price,
                size=size, side=side, token_id=token_id,
                size_matched=size_matched, avg_fill_price=avg_fill,
                verified_by="clob",
                tx_hashes=tx_hashes_resp,
            )
            # GTC LIVE 状态尚未成交，无需 balance verification（避免误读尚未到账）
            if size_matched > 0:
                return await self._attach_balance_delta(_result, balance_before)
            return _result
        except Exception as e:
            self.last_error_msg = str(e)
            logger.error(f"下单失败: {e}")
            # gengar ghost-fill 检测：API 异常但实际可能成交
            ghost = await self._check_ghost_fill(balance_before, side, price, size, token_id)
            if ghost is not None:
                return ghost
            return None

    def _parse_avg_fill_price(
        self, resp: dict, size_matched: float, limit_price: float, side: str = "BUY"
    ) -> float:
        """
        从 Polymarket 下单响应中计算实际平均成交价（VWAP）。
        Polymarket CLOB 字段语义（文档确认）：
          BUY:  makingAmount=USDC花费, takingAmount=份额收到 → VWAP = making / taking
          SELL: makingAmount=份额给出, takingAmount=USDC收到 → VWAP = taking / making
        兜底返回 limit_price。
        """
        try:
            taking = float(resp.get("takingAmount", 0) or 0)
            making = float(resp.get("makingAmount", 0) or 0)
            if size_matched <= 0 or taking <= 0 or making <= 0:
                return limit_price
            if side.upper() == "BUY":
                # making=USDC, taking=shares
                usdc_amount = making
                share_amount = taking
            else:
                # making=shares, taking=USDC
                usdc_amount = taking
                share_amount = making
            if share_amount <= 0:
                return limit_price
            vwap = usdc_amount / share_amount
            # 合理性检查：VWAP 应在 [0.01, 0.99] 之间
            if 0.01 <= vwap <= 0.99:
                return vwap
            return limit_price
        except Exception:
            return limit_price

    async def _query_size_matched(self, order_id: str, fallback_size: float) -> float:
        """查询订单实际成交量。失败时用请求量作为 fallback（matched 状态大概率全量成交）。"""
        path = f"/data/order/{order_id}"
        for attempt in range(3):
            try:
                order_data = await self._async_get(path)
                sm = order_data.get("size_matched") or order_data.get("sizeMatched", "0")
                matched = float(sm)
                if matched > 0:
                    # 修复：CLOB 对低价 token（tick=0.001）返回 ×10 精度单位
                    # 若 matched 约为请求量的 10 倍，修正回真实份额
                    if fallback_size > 0 and matched > fallback_size * 5:
                        adjusted = matched / 10.0
                        if abs(adjusted - fallback_size) / fallback_size < 0.15:
                            logger.warning(
                                f"size_matched={matched} 疑似×10精度单位，修正为 {adjusted:.2f} "
                                f"(请求={fallback_size:.2f}) order={order_id[:16]}"
                            )
                            return adjusted
                    return matched
                if attempt < 2:
                    await asyncio.sleep(0.5)
            except Exception as e:
                logger.warning(f"查询成交量失败 (attempt {attempt+1}): {e}")
                if attempt < 2:
                    await asyncio.sleep(0.5)
        logger.warning(f"无法查询成交量，使用请求量 {fallback_size:.2f} 作为 fallback")
        return fallback_size

    async def _balance_snapshot(self, label: str = "") -> Optional[float]:
        """异步包装 sync get_balance；查询失败返回 None（不阻塞主流程）。"""
        try:
            bal = await asyncio.to_thread(self.get_balance)
            if bal >= 0:
                return bal
        except Exception as e:
            logger.debug(f"[BAL_SNAP {label}] 查询失败: {e}")
        return None

    async def _attach_balance_delta(
        self,
        result: OrderResult,
        balance_before: Optional[float],
    ) -> OrderResult:
        """成交后写入 balance_delta（事后核对，不覆盖 size_matched/avg_fill）。

        注意（2026-05-03 实测）：CLOB get_balance_allowance 返回的 collateral 在
        SELL/BUY 后数秒内仍是旧值（CLOB 内部撮合引擎延迟），即使 sleep 5s 也常见
        actual=+0.000。因此本字段仅作为长期对账参考，不再作为实时 fake-fill 信号。
        Fake-fill 检测以 Phase 4 chain receipt 为准（_chain_resolve_fill）。
        """
        if balance_before is None:
            return result
        await asyncio.sleep(0.5)
        balance_after = await self._balance_snapshot("after")
        if balance_after is None:
            return result
        spent = round(balance_before - balance_after, 4)
        result.balance_delta = spent
        try:
            sign = 1.0 if result.side.upper() == "BUY" else -1.0
            expected = sign * result.size_matched * (result.avg_fill_price or result.price)
            logger.info(
                f"[BAL_SNAP] {result.side} order={result.order_id[:16]} "
                f"expected={expected:+.3f} actual={spent:+.3f}（CLOB 内部撮合延迟，仅记录）"
            )
        except Exception:
            pass
        return result

    async def _check_ghost_fill(
        self,
        balance_before: Optional[float],
        side: str,
        price: float,
        size: float,
        token_id: str,
    ) -> Optional[OrderResult]:
        """gengar 模式：异常路径下检测"看似失败实际成交"。

        逻辑：sleep 3s 等 settlement → 再读余额 → 差额 > $1 → 视为已成交。
        返回 ghost OrderResult（status=MATCHED 兼容下游 FAK 完成路径）或 None。

        注意：3s 期间若有其他订单并发执行会污染 snapshot。本模式假设单订单串行。
        OrderManager 不应对 status=GHOST_MATCHED 走 GTC 轮询/撤单路径。
        """
        if balance_before is None:
            return None
        await asyncio.sleep(3.0)
        balance_after = await self._balance_snapshot("ghost")
        if balance_after is None:
            return None
        spent = round(balance_before - balance_after, 4)
        # BUY 期望 spent > 0；SELL 期望 spent < 0
        is_buy = side.upper() == "BUY"
        meaningful = (is_buy and spent > 1.0) or (not is_buy and spent < -1.0)
        if not meaningful:
            return None
        # 反推 size_matched（用 balance_delta / price，作为粗估）
        # BUY 用整数（CTF token 整份），SELL 保留 2 位（与 sell-back 残余一致）
        amount_usdc = abs(spent)
        if is_buy:
            est_size = max(1, int(amount_usdc / max(price, 0.01)))
        else:
            est_size = round(amount_usdc / max(1 - price, 0.01), 2)
        loop = asyncio.get_running_loop()
        ghost_id = f"ghost-{int(loop.time() * 1000)}"
        logger.warning(
            f"👻 GHOST_FILL: {side} 报错但 USDC 余额变化 {spent:+.3f}（{balance_before:.2f}→{balance_after:.2f}）"
            f" → 估算成交 {est_size}份 @ {price:.3f} token={token_id[:16]} "
            f"（status=MATCHED 强制走 FAK 完成路径，避免 GTC 轮询无效 order_id）"
        )
        return OrderResult(
            order_id=ghost_id,
            status="MATCHED",  # 兼容 FAK 已成交路径，OrderManager 不会去 poll/cancel
            price=price,
            size=size,
            side=side,
            token_id=token_id,
            size_matched=float(est_size),
            avg_fill_price=price,  # 粗估用 limit price，Phase 3/4 验证时会修正
            balance_delta=spent,
            verified_by="balance",
        )

    async def get_order_status(self, order_id: str) -> Optional[dict]:
        """查询 GTC 订单当前状态（实盘用，dry-run 由 OrderManager 模拟）。"""
        if self.dry_run:
            return None
        try:
            return await self._async_get(f"/data/order/{order_id}")
        except Exception as e:
            logger.warning(f"查询订单状态失败 {order_id}: {e}")
            return None

    async def cancel_order(self, order_id: str) -> bool:
        """撤销单个订单。"""
        if self.dry_run:
            logger.info(f"[DRY RUN] 撤单: {order_id}")
            return True
        try:
            body = json.dumps({"orderID": order_id}, separators=(",", ":"))
            await self._async_delete("/order", body)
            return True
        except Exception as e:
            logger.error(f"撤单失败 {order_id}: {e}")
            return False

    async def cancel_all(self) -> bool:
        """撤销所有挂单。"""
        if self.dry_run:
            logger.info("[DRY RUN] 撤销所有挂单")
            return True
        try:
            await self._async_delete("/cancel-all")
            return True
        except Exception as e:
            logger.error(f"撤销所有挂单失败: {e}")
            return False
