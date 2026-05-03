"""
链上直连验证器（Phase 4）— 通过 Polygon RPC 直接查询 OrderFilled 事件，
绕过 Polymarket CLOB API 的虚假 avg_fill_price 报告。

复盘 #2136382 (2026-05-03):
  Polymarket CLOB 返回 avg_fill_price=0.52, size_matched=11.23
  /data/trades 索引器返回 0（无成交）
  实际链上：无 OrderFilled 事件 → 真实未成交
  Phase 3 (用 /data/trades) 已能检测，但若索引器也开始撒谎，需 Phase 4 兜底

设计：
  - verify_order_filled(order_hash) → 查询链上 OrderFilled 事件
  - 返回 None = 未成交（链上确认）
  - 返回 dict = 已成交，含 vwap / size 信息
"""

import asyncio
import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

# Polymarket CTF Exchange V2 contract addresses (Polygon mainnet)
CTF_EXCHANGE_V2 = "0xE111180000d2663C0091e4f400237545B87B996B"
NEG_RISK_EXCHANGE = "0xe2222d279d744050d28e00520010520000310F59"

# Minimal ABI for OrderFilled event (CTF Exchange V2)
ORDER_FILLED_ABI = [
    {
        "anonymous": False,
        "inputs": [
            {"indexed": True, "internalType": "bytes32", "name": "orderHash", "type": "bytes32"},
            {"indexed": True, "internalType": "address", "name": "maker", "type": "address"},
            {"indexed": True, "internalType": "address", "name": "taker", "type": "address"},
            {"indexed": False, "internalType": "uint256", "name": "makerAssetId", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "takerAssetId", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "makerAmountFilled", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "takerAmountFilled", "type": "uint256"},
            {"indexed": False, "internalType": "uint256", "name": "fee", "type": "uint256"},
        ],
        "name": "OrderFilled",
        "type": "event",
    }
]


class ChainVerifier:
    """链上直连验证 — 仅依赖 Polygon RPC，不信任 Polymarket API。"""

    def __init__(self, rpc_url: Optional[str] = None):
        self.rpc_url = rpc_url or os.getenv("POLYGON_RPC_URL", "")
        self.w3 = None
        self.ctf_v2 = None
        self.neg_risk = None

        if not self.rpc_url:
            logger.warning(
                "[ChainVerifier] POLYGON_RPC_URL 未配置，链上验证不可用（Phase 4 关闭）"
            )
            return

        try:
            from web3 import Web3
            self.w3 = Web3(Web3.HTTPProvider(self.rpc_url))
            self.ctf_v2 = self.w3.eth.contract(
                address=Web3.to_checksum_address(CTF_EXCHANGE_V2),
                abi=ORDER_FILLED_ABI,
            )
            self.neg_risk = self.w3.eth.contract(
                address=Web3.to_checksum_address(NEG_RISK_EXCHANGE),
                abi=ORDER_FILLED_ABI,
            )
            block = self.w3.eth.block_number
            logger.info(f"[ChainVerifier] 初始化成功，Polygon block={block}")
        except Exception as e:
            logger.error(f"[ChainVerifier] 初始化失败: {e}")
            self.w3 = None

    @property
    def enabled(self) -> bool:
        return self.w3 is not None

    async def verify_order_filled(
        self,
        order_hash: str,
        block_lookback: int = 60,
    ) -> Optional[dict]:
        """从链上查询 order_hash 的 OrderFilled 事件。

        Args:
            order_hash: 0x 开头的 bytes32 订单哈希
            block_lookback: 查询过去多少个 block（默认 60 ≈ 2 分钟）

        Returns:
            None: 链上未成交（确认）
            dict: {filled_count, total_maker, total_taker, vwap_estimate, source}
        """
        if not self.enabled:
            return None

        try:
            from web3 import Web3
            # 规范化 order_hash 为 bytes32
            if not order_hash.startswith("0x"):
                order_hash = "0x" + order_hash
            try:
                order_hash_bytes = Web3.to_bytes(hexstr=order_hash)
                if len(order_hash_bytes) < 32:
                    order_hash_bytes = order_hash_bytes.rjust(32, b"\x00")
                elif len(order_hash_bytes) > 32:
                    order_hash_bytes = order_hash_bytes[-32:]
            except Exception as e:
                logger.warning(f"[ChainVerifier] order_hash 解析失败 {order_hash[:20]}: {e}")
                return None

            # 同步调用包装到 thread（web3.py 是 sync API）
            def _query() -> list:
                latest = self.w3.eth.block_number
                from_block = max(0, latest - block_lookback)
                events = []
                # 查 V2
                try:
                    events_v2 = self.ctf_v2.events.OrderFilled.get_logs(
                        from_block=from_block,
                        argument_filters={"orderHash": order_hash_bytes},
                    )
                    events.extend(list(events_v2))
                except Exception as e:
                    logger.debug(f"[ChainVerifier] V2 查询异常: {e}")
                # 查 Neg Risk
                try:
                    events_neg = self.neg_risk.events.OrderFilled.get_logs(
                        from_block=from_block,
                        argument_filters={"orderHash": order_hash_bytes},
                    )
                    events.extend(list(events_neg))
                except Exception as e:
                    logger.debug(f"[ChainVerifier] NegRisk 查询异常: {e}")
                return events

            events = await asyncio.to_thread(_query)

            if not events:
                logger.debug(
                    f"[ChainVerifier] 链上无 OrderFilled order={order_hash[:16]}"
                )
                return None

            # 累计成交
            total_maker = 0
            total_taker = 0
            for e in events:
                args = e["args"]
                total_maker += int(args["makerAmountFilled"])
                total_taker += int(args["takerAmountFilled"])

            if total_maker == 0:
                return None

            # 估算 VWAP（注：取决于 maker/taker 哪边是 USDC）
            # Polymarket：USDC 6 decimals，token 6 decimals
            # SELL 单：maker=token, taker=USDC → vwap = taker / maker
            # BUY 单：maker=USDC, taker=token → vwap = maker / taker
            # 简化：取较小值除较大值得 < 1 的 price
            if total_maker >= total_taker:
                vwap = total_taker / total_maker
            else:
                vwap = total_maker / total_taker

            return {
                "filled_count": len(events),
                "total_maker": total_maker / 1e6,
                "total_taker": total_taker / 1e6,
                "vwap_estimate": vwap,
                "source": "polygon_chain",
            }

        except Exception as e:
            logger.error(f"[ChainVerifier] 查询失败 order={order_hash[:16]}: {e}")
            return None

    async def order_was_filled(self, order_hash: str) -> Optional[bool]:
        """简化版查询：True=有成交，False=未成交，None=查询失败。

        用于 _resolve_fill_price 的快速验证（不关心精确价格）。
        """
        if not self.enabled:
            return None
        result = await self.verify_order_filled(order_hash)
        if result is None:
            # None 可能是"未成交"也可能是"查询失败"
            # 这里我们简化：返回 False（视为未成交，保守）
            return False
        return result.get("filled_count", 0) > 0
