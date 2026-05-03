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

# OrderFilled event 签名（实际链上观察值，2026-05-03 通过真实 SELL tx 0x3f4daf6c... 验证）
# 注意：原 8-field ABI 与链上实际不一致，导致 process_receipt MismatchedABI；
# 改用 topic-only 过滤（不依赖 data 字段顺序，对未来 ABI 微调免疫）
ORDER_FILLED_TOPIC = "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"

# 旧 ABI 保留供 verify_order_filled 兼容性使用（即使 process_receipt 失败，topic 过滤仍可工作）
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

    async def verify_by_tx_hashes(
        self,
        tx_hashes: list,
        proxy_wallet: str,
    ) -> Optional[dict]:
        """通过 CLOB 返回的 transactionsHashes 直接读 receipt 确认我方参与的成交。

        相比 verify_order_filled（按 orderHash 在 60 块范围扫描）：
        - 不依赖 RPC 索引延迟（receipt 是 tx 落块时立即可读）
        - 不依赖 CLOB orderID == on-chain orderHash 假设（实测 ABI 不匹配）
        - 用 topic-only 过滤，对 OrderFilled 字段顺序变化免疫
        - 单次 receipt 查询，省 RPC quota

        判定逻辑：
        - 遍历 tx receipt 的所有 logs
        - 过滤：address ∈ {V2, NegRisk} AND topic[0] == OrderFilled sig
        - 我方参与：topic[2] (maker) 或 topic[3] (taker) == proxy_wallet（左 padding 到 32 字节）
        - 至少一个匹配 → 返回成交确认；零匹配 → 返回 None（CLOB 撒谎或 tx 失败）

        Args:
            tx_hashes: CLOB 响应中 transactionsHashes 数组（hex 字符串列表）
            proxy_wallet: 我方 proxy wallet 地址

        Returns:
            None: receipt 中无我方相关 OrderFilled（视为虚假成交）
            dict: {filled_count, tx_processed, tx_failed, source}
        """
        if not self.enabled or not tx_hashes:
            return None
        if not proxy_wallet:
            logger.warning("[ChainVerifier] verify_by_tx_hashes: proxy_wallet 缺失")
            return None

        proxy_topic = "0x" + "0" * 24 + proxy_wallet.lower().lstrip("0x")
        order_filled_topic = ORDER_FILLED_TOPIC.lower()
        v2_addr = CTF_EXCHANGE_V2.lower()
        neg_addr = NEG_RISK_EXCHANGE.lower()

        def _scan_receipts() -> dict:
            tx_processed = 0
            tx_failed = 0
            our_logs = []
            for tx_hash in tx_hashes:
                try:
                    tx_norm = tx_hash if str(tx_hash).startswith("0x") else f"0x{tx_hash}"
                    receipt = self.w3.eth.get_transaction_receipt(tx_norm)
                except Exception as e:
                    logger.warning(
                        f"[ChainVerifier] receipt 查询失败 tx={str(tx_hash)[:18]}: {e}"
                    )
                    tx_failed += 1
                    continue
                if int(receipt.get("status", 0)) != 1:
                    logger.warning(
                        f"[ChainVerifier] tx 失败 tx={str(tx_hash)[:18]} "
                        f"status={receipt.get('status')}"
                    )
                    continue
                tx_processed += 1
                for log in receipt.logs:
                    addr = log.address.lower()
                    if addr != v2_addr and addr != neg_addr:
                        continue
                    if not log.topics:
                        continue
                    topic0 = log.topics[0].hex()
                    if not topic0.startswith("0x"):
                        topic0 = "0x" + topic0
                    if topic0.lower() != order_filled_topic:
                        continue
                    if len(log.topics) < 4:
                        continue
                    # topic[2]=maker, topic[3]=taker
                    maker_topic = log.topics[2].hex()
                    taker_topic = log.topics[3].hex()
                    if not maker_topic.startswith("0x"):
                        maker_topic = "0x" + maker_topic
                    if not taker_topic.startswith("0x"):
                        taker_topic = "0x" + taker_topic
                    if maker_topic.lower() == proxy_topic or taker_topic.lower() == proxy_topic:
                        our_logs.append({
                            "tx": tx_norm,
                            "block": receipt.blockNumber,
                            "role": "maker" if maker_topic.lower() == proxy_topic else "taker",
                            "exchange": "v2" if addr == v2_addr else "neg_risk",
                        })
            return {"tx_processed": tx_processed, "tx_failed": tx_failed, "our_logs": our_logs}

        # Race condition 修复（2026-05-03 复盘 #2138443）：
        # CLOB 返回 transactionsHashes 时 receipt 可能尚未完整索引（Alchemy/RPC 缓存 ~1-3s）
        # 实测：08:20:45 production 调用返回 0 logs，30 分钟后再查返回 2 logs。
        # 解决：retry 最多 3 次，每次间隔 1.5s（覆盖 RPC 索引追赶窗口）
        scan = None
        max_retries = 3
        for attempt in range(max_retries):
            try:
                scan = await asyncio.to_thread(_scan_receipts)
            except Exception as e:
                logger.error(f"[ChainVerifier] verify_by_tx_hashes 异常 (attempt {attempt+1}): {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(1.5)
                    continue
                return None
            if scan["our_logs"]:
                if attempt > 0:
                    logger.info(
                        f"[ChainVerifier] receipt retry 成功 attempt={attempt+1} "
                        f"找到 {len(scan['our_logs'])} 个我方 OrderFilled"
                    )
                break
            # 空查：可能 receipt 索引延迟，重试
            if attempt < max_retries - 1:
                logger.debug(
                    f"[ChainVerifier] receipt 空查 attempt={attempt+1}/{max_retries} "
                    f"tx={tx_hashes[0][:16] if tx_hashes else '?'}，1.5s 后重试"
                )
                await asyncio.sleep(1.5)

        if scan is None:
            return None
        our_logs = scan["our_logs"]
        if not our_logs:
            logger.warning(
                f"[ChainVerifier] tx receipt 无我方 OrderFilled (已 retry {max_retries} 次): "
                f"tx_count={len(tx_hashes)} processed={scan['tx_processed']} "
                f"failed={scan['tx_failed']} proxy={proxy_wallet[:10]}.. "
                f"→ 视为 CLOB 撒谎（虚假成交）"
            )
            return None

        return {
            "filled_count": len(our_logs),
            "tx_processed": scan["tx_processed"],
            "tx_failed": scan["tx_failed"],
            "logs": our_logs,
            "source": "polygon_chain_tx_receipt",
        }
