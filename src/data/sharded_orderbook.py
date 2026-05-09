"""
分片订单簿管理器（May04 中期方案）。

问题背景
--------
单条 WebSocket 连接订阅所有 token，Polymarket 服务端在订阅后 1-3 秒可能发 "INVALID"
导致整条连接被毒化重连，期间所有 token 数据丢失。统计：订阅成功率仅 36%。

设计
----
将 token 通过 hash 分配到 N 个独立的 OrderbookManager 实例（每个一条 WS 连接），
单个 INVALID 仅影响 1/N 的 token。其余 N-1 条连接继续正常推数据。

兼容性
------
本类对外接口与 OrderbookManager 完全一致（所有公开方法委托）。
只读属性 `_books / _ws / _ws_subscribed / _invalid_tokens` 提供合并视图，
供 network_monitor / main.py 等只读消费者使用。

回滚
----
若分片版出问题，main.py 改回 `OrderbookManager()` 即恢复旧版（旧代码未动）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Optional

from src.data.orderbook import OrderBook, OrderbookManager

logger = logging.getLogger(__name__)


class ShardedOrderbookManager:
    """
    分片订单簿管理器：N 个独立 WS 连接，按 hash(token_id) % N 路由。

    Polymarket 官方建议每条连接 ≤25 个 token；当前系统通常活跃 token ≤10 个，
    N=4 意味着每条连接平均 ≤3 个 token，远低于上限。
    """

    def __init__(self, num_shards: int = 4, rest_prefilter: bool = True) -> None:
        if num_shards < 1:
            raise ValueError(f"num_shards 必须 ≥ 1，got {num_shards}")
        self.num_shards = num_shards
        self.shards: list[OrderbookManager] = [
            OrderbookManager() for _ in range(num_shards)
        ]
        # 把 rest_prefilter 开关传递到每个 shard
        for s in self.shards:
            s.rest_prefilter_enabled = rest_prefilter
        # May09 OB stale 修复：主动清理已结算市场 token，防 WS 被无效 token 周期性毒化
        # token_id → unix expiry timestamp（市场 resolution time）
        self._token_expiry: dict[str, float] = {}
        self._cleanup_task: Optional[asyncio.Task] = None
        self._cleanup_interval_s = 2.0
        self._cleanup_grace_s = 5.0  # 过期后等 5s 再移除（防边界市场误清）
        self._cleanup_total = 0      # 累计主动清理 token 数（监控用）
        logger.info(
            f"ShardedOrderbookManager 初始化: {num_shards} 个分片, "
            f"rest_prefilter={'on' if rest_prefilter else 'off'}"
        )

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------
    def _shard_idx_for(self, token_id: str) -> int:
        """按 token_id 的 md5 hash 决定分片（确定性，避免重启后变化）。"""
        h = hashlib.md5(token_id.encode("utf-8")).hexdigest()
        return int(h, 16) % self.num_shards

    def _shard_for(self, token_id: str) -> OrderbookManager:
        return self.shards[self._shard_idx_for(token_id)]

    def _group_by_shard(self, token_ids: list[str]) -> list[list[str]]:
        groups: list[list[str]] = [[] for _ in range(self.num_shards)]
        for tid in token_ids:
            groups[self._shard_idx_for(tid)].append(tid)
        return groups

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        await asyncio.gather(*[s.start() for s in self.shards])
        # May09: 启动 expiry cleanup 后台任务
        self._cleanup_task = asyncio.create_task(self._expiry_cleanup_loop())
        logger.info(f"分片订单簿启动完成: {self.num_shards} 条独立 WS 连接 + expiry cleanup")

    async def stop(self) -> None:
        if self._cleanup_task and not self._cleanup_task.done():
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except (asyncio.CancelledError, Exception):
                pass
        await asyncio.gather(
            *[s.stop() for s in self.shards],
            return_exceptions=True,
        )
        logger.info("分片订单簿已停止")

    # ------------------------------------------------------------------
    # May09 主动 expiry 清理（防 WS 被无效 token 毒化）
    # ------------------------------------------------------------------
    def register_token_expiry(self, token_id: str, expiry_ts: float) -> None:
        """登记 token 的市场 resolution timestamp。
        过期后 cleanup loop 会主动移除该 token 出 _subscribed，
        防下次 WS 重连再带上它（导致 INVALID OPERATION 反复重连）。"""
        # 仅更新到更晚的 expiry（防止覆盖：同 token 可能被多个 market 引用，理论上不应发生）
        prev = self._token_expiry.get(token_id)
        if prev is None or expiry_ts > prev:
            self._token_expiry[token_id] = expiry_ts

    def _all_subscribed_tokens(self) -> set[str]:
        """返回所有分片已订阅 token 的并集（含 _subscribed 与 _ws_subscribed）。"""
        s: set[str] = set()
        for shard in self.shards:
            s |= shard._subscribed
            s |= shard._ws_subscribed
        return s

    async def _expiry_cleanup_loop(self) -> None:
        """每 2s 检查 _subscribed 中是否有已过期市场的 token，主动移除。

        逻辑：
          - 已知 expiry 且 expiry + grace < now → 移除
          - 未登记 expiry 的 token 不动（让原 cleanup_stale 在 scan_loop 里处理）
        """
        import time as _t
        while True:
            try:
                now = _t.time()
                cutoff = now - self._cleanup_grace_s
                # 找出已过期 token（仅看已登记 expiry 的）
                expired = {
                    tid for tid, ts in self._token_expiry.items()
                    if ts < cutoff
                }
                if expired:
                    # 与当前订阅集合取交集（只清还在订阅的）
                    subscribed = self._all_subscribed_tokens()
                    to_remove = expired & subscribed
                    if to_remove:
                        # cleanup_stale: 保留所有"非过期"的订阅 token
                        active = subscribed - to_remove
                        self.cleanup_stale(active)
                        self._cleanup_total += len(to_remove)
                        logger.info(
                            f"[OB_EXPIRY] 主动清理 {len(to_remove)} 个过期 token "
                            f"(累计 {self._cleanup_total}, 当前订阅 {len(subscribed) - len(to_remove)})"
                        )
                # GC：超过 10min 的 expiry 记录删掉（节省内存）
                gc_cutoff = now - 600
                if len(self._token_expiry) > 200:
                    self._token_expiry = {
                        tid: ts for tid, ts in self._token_expiry.items()
                        if ts > gc_cutoff
                    }
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[OB_EXPIRY] cleanup loop 异常: {e}")
            try:
                await asyncio.sleep(self._cleanup_interval_s)
            except asyncio.CancelledError:
                raise

    # ------------------------------------------------------------------
    # 公开 API（与 OrderbookManager 一致）
    # ------------------------------------------------------------------
    async def subscribe(self, token_ids: list[str]) -> None:
        """订阅一批 token：按分片分组后并行订阅。"""
        groups = self._group_by_shard(token_ids)
        coros = [
            self.shards[i].subscribe(groups[i])
            for i in range(self.num_shards)
            if groups[i]
        ]
        if coros:
            await asyncio.gather(*coros)

    def get_book(self, token_id: str) -> Optional[OrderBook]:
        return self._shard_for(token_id).get_book(token_id)

    def pre_register_for_rest(self, token_ids: list[str]) -> None:
        groups = self._group_by_shard(token_ids)
        for i in range(self.num_shards):
            if groups[i]:
                self.shards[i].pre_register_for_rest(groups[i])

    def cleanup_stale(self, active_token_ids: set[str]) -> None:
        """每个 shard 只清理自己管辖范围内已过期的 token。"""
        # 按 shard 分组 active_token_ids
        per_shard_active: list[set[str]] = [set() for _ in range(self.num_shards)]
        for tid in active_token_ids:
            per_shard_active[self._shard_idx_for(tid)].add(tid)
        for i, shard in enumerate(self.shards):
            shard.cleanup_stale(per_shard_active[i])

    def get_imbalance(self, token_id: str, depth: int = 5) -> float:
        return self._shard_for(token_id).get_imbalance(token_id, depth)

    # ------------------------------------------------------------------
    # 合并视图（供 network_monitor / main.py 读监控用）
    # ------------------------------------------------------------------
    @property
    def _books(self) -> dict[str, OrderBook]:
        """合并所有 shard 的 _books 视图（只读）。"""
        merged: dict[str, OrderBook] = {}
        for s in self.shards:
            merged.update(s._books)
        return merged

    @property
    def _ws(self):
        """全部连接均健康才返回非 None（用于网络监控判断）。"""
        if all(getattr(s, "_ws", None) is not None for s in self.shards):
            return self.shards[0]._ws
        return None

    @property
    def _ws_subscribed(self) -> set[str]:
        merged: set[str] = set()
        for s in self.shards:
            merged |= s._ws_subscribed
        return merged

    @property
    def _invalid_tokens(self) -> dict[str, float]:
        merged: dict[str, float] = {}
        for s in self.shards:
            merged.update(s._invalid_tokens)
        return merged

    # ------------------------------------------------------------------
    # 诊断
    # ------------------------------------------------------------------
    def shard_health_summary(self) -> str:
        """返回每个 shard 的健康概要，供日志/监控使用。"""
        parts = []
        for i, s in enumerate(self.shards):
            ws_ok = "✅" if getattr(s, "_ws", None) is not None else "❌"
            parts.append(
                f"S{i}{ws_ok}sub={len(s._ws_subscribed)}/inv={len(s._invalid_tokens)}/books={len(s._books)}"
            )
        return " | ".join(parts)
