"""
Polymarket 订单簿管理器（WebSocket 实时订阅）
维护每个 token_id 的最新订单簿状态，计算订单簿失衡指标。
"""

import asyncio
import json
import logging
import time as _t
from dataclasses import dataclass, field
from typing import Optional

import websockets

logger = logging.getLogger(__name__)

POLY_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"


@dataclass
class Level:
    price: float
    size: float


@dataclass
class OrderBook:
    token_id: str
    bids: list[Level] = field(default_factory=list)  # 排序后降序: [best_bid, ..., 0.01]
    asks: list[Level] = field(default_factory=list)  # 排序后升序: [best_ask, ..., 0.99]
    last_update: float = 0.0  # 最近一次收到数据的时间戳
    from_rest: bool = False   # True=仅来自REST补偿快照，False=已收到WS活跃数据

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0].price if self.asks else None

    @property
    def mid_price(self) -> Optional[float]:
        if self.best_bid and self.best_ask:
            return (self.best_bid + self.best_ask) / 2
        return None

    @property
    def spread(self) -> Optional[float]:
        if self.best_bid and self.best_ask:
            return self.best_ask - self.best_bid
        return None

    def imbalance(self, depth: int = 5) -> float:
        """
        订单簿失衡指标（OBI）= bid_vol / (bid_vol + ask_vol)
        范围 [0, 1]，> 0.5 表示买方力量更强（偏向 Up）。
        """
        bid_vol = sum(l.size for l in self.bids[:depth])
        ask_vol = sum(l.size for l in self.asks[:depth])
        total = bid_vol + ask_vol
        if total == 0:
            return 0.5
        return bid_vol / total


class _InvalidTokenError(Exception):
    """WS 返回 INVALID OPERATION，需要重连。8-08: 已废弃(INVALID不拆连接)，保留类避免外部引用报错。"""
    pass


class OrderbookManager:
    """
    订阅 Polymarket WebSocket，维护多个 token_id 的实时订单簿。

    设计原则（v3 — 简化版）：
    - 不再使用 _sub_loop + pending queue（容易导致 INVALID 毒化连接后无法恢复）
    - 所有订阅通过 _safe_subscribe_all 在连接建立时完成
    - 新 token 加入时，触发 WS 重连以重新订阅
    - 每 30s 检查一次是否有未订阅的 token，自动重连
    """

    def __init__(self):
        self._books: dict[str, OrderBook] = {}
        self._subscribed: set[str] = set()          # 期望订阅的 token 集合
        self._ws_subscribed: set[str] = set()        # WS 上实际已订阅的 token
        self._invalid_tokens: dict[str, float] = {}       # WS 拒绝的 token → 标记时间戳
        self._invalid_retry_counts: dict[str, int] = {}   # 每个 token 的重试次数（分级退避）
        self._invalid_retry_s = 30.0                      # 首次重试间隔（秒）— 分级退避：30/60/90/120s
        # 注：新开窗 5min 市场 token 通常在开盘后 60-90s 激活，首次 30s 重试可节省 60s 等待
        self._running = False
        self._ws_task: Optional[asyncio.Task] = None
        self._rest_task: Optional[asyncio.Task] = None
        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._needs_reconnect = asyncio.Event()      # 信号: 需要重连以更新订阅
        self._rest_wakeup: Optional[asyncio.Event] = None  # 信号: 立即触发REST补偿
        # REST 预筛开关（May04 短期方案）：订阅 WS 前先 REST probe 过滤 confirmed bad token
        # 关闭：单条订阅成功率仅 36%（38% 是 confirmed bad）；开启预期 INVALID 比例砍到 < 10%
        self.rest_prefilter_enabled: bool = True
        # [WS失速看门狗] 连续 N 秒收不到任何订单簿数据但仍有订阅 → 判定静默失速，强制换新连接。
        # 根因(6-11)：Polymarket 保持 TCP/ping 活着但停推已订阅 token 更新，旧 recv 循环无数据看门狗，
        # 一直卡到进程重启 → OB_HEALTH 滚雪球。详见 memory project_ws_silent_stall_jun11。
        self._ws_stale_reconnect_s: float = 75.0

    async def start(self) -> None:
        self._running = True
        self._rest_wakeup = asyncio.Event()
        self._ws_task = asyncio.create_task(self._run(), name="orderbook_ws")
        self._rest_task = asyncio.create_task(self._rest_poll_loop(), name="orderbook_rest_poll")
        logger.info("订单簿 WebSocket 管理器启动")

    async def stop(self) -> None:
        self._running = False
        self._needs_reconnect.set()  # 唤醒等待中的 recv_loop
        if self._rest_wakeup:
            self._rest_wakeup.set()  # 唤醒 rest_poll_loop，让它检测 _running=False 后退出
        for task in [self._ws_task, self._rest_task]:
            if task:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        logger.info("订单簿 WebSocket 管理器已停止")

    async def _rest_prefilter(self, token_ids: list[str]) -> tuple[list[str], list[str]]:
        """
        REST 预筛（May04 短期方案）：订阅 WS 前对每个 token 跑一次 REST `/book?token_id=X`。

        分类：
          - 200 + 非空 bids/asks → 返回 valid（预填 book，省下后续 _rest_poll_loop 一次 fetch）
          - 404 → confirmed bad（市场已下架/不存在），立刻标 INVALID 跳过 WS
          - 200 + 空书 → confirmed bad（市场无流动性），同上
          - 网络错误/超时 → transient，仍走 WS 试一次（避免误杀）

        返回: (valid_for_ws, confirmed_bad)
        """
        import aiohttp
        import time as _t

        if not token_ids:
            return [], []

        REST_URL = "https://clob.polymarket.com/book"
        valid: list[str] = []
        bad: list[str] = []

        async def probe(session: aiohttp.ClientSession, tid: str):
            try:
                async with session.get(
                    REST_URL,
                    params={"token_id": tid},
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as resp:
                    if resp.status == 404:
                        return tid, "bad", "404"
                    if resp.status != 200:
                        return tid, "transient", f"http_{resp.status}"
                    data = await resp.json()
                    bids_raw = data.get("bids", [])
                    asks_raw = data.get("asks", [])
                    if not bids_raw and not asks_raw:
                        return tid, "bad", "empty_book"
                    return tid, "ok", (bids_raw, asks_raw)
            except asyncio.TimeoutError:
                return tid, "transient", "timeout"
            except Exception as e:
                return tid, "transient", f"{type(e).__name__}"

        async with aiohttp.ClientSession() as session:
            results = await asyncio.gather(
                *[probe(session, tid) for tid in token_ids],
                return_exceptions=False,
            )

        n_ok = 0
        n_transient = 0
        for tid, status, payload in results:
            if status == "ok":
                # 预填 book，节省后续一次 REST 调用
                if tid not in self._books:
                    self._books[tid] = OrderBook(token_id=tid)
                book = self._books[tid]
                bids_raw, asks_raw = payload
                book.bids = self._parse_levels(bids_raw)
                book.asks = self._parse_levels(asks_raw)
                book.bids.sort(key=lambda l: -l.price)
                book.asks.sort(key=lambda l: l.price)
                book.last_update = _t.time()
                book.from_rest = True
                valid.append(tid)
                n_ok += 1
            elif status == "bad":
                bad.append(tid)
                # 标 INVALID 用最长退避（confirmed bad 不应频繁重试）
                self._invalid_tokens[tid] = _t.time()
                # 设置最大重试索引 → 下次 retry 间隔取 _RETRY_SCHEDULE 最末值（120s）
                self._invalid_retry_counts[tid] = 3
                logger.info(f"[REST预筛拒绝] {tid[:30]}... 原因={payload}")
            else:
                # transient: 不知道好坏，让 WS 去试
                valid.append(tid)
                n_transient += 1
                logger.debug(f"[REST预筛] {tid[:30]}... transient={payload}, 转 WS 重试")

        # 始终打印统计（包括全 valid 情况），方便诊断 REST/WS 状态不同步
        logger.info(
            f"[REST预筛] 总={len(token_ids)} ok={n_ok} bad={len(bad)} transient={n_transient}"
        )
        return valid, bad

    async def subscribe(self, token_ids: list[str]) -> None:
        """订阅一批 token_id 的订单簿更新。订阅前先 REST 预筛过滤掉 confirmed bad token。"""
        import time as _t
        now_ts = _t.time()

        # 清除过期的 INVALID 标记（分级退避：30/60/90/120s）
        _RETRY_SCHEDULE = [30.0, 60.0, 90.0, 120.0]
        expired = [
            tid for tid, ts in self._invalid_tokens.items()
            if now_ts - ts >= _RETRY_SCHEDULE[min(
                self._invalid_retry_counts.get(tid, 0), len(_RETRY_SCHEDULE) - 1
            )]
        ]
        for tid in expired:
            del self._invalid_tokens[tid]
            self._ws_subscribed.discard(tid)
            retry_n = self._invalid_retry_counts.get(tid, 0)
            logger.info(f"INVALID 标记过期，允许重试: {tid[:30]}... (第{retry_n+1}次)")

        # REST 预筛：仅对真正"新"且未 INVALID 的 token 跑（已订阅或已标记的不重复 probe）
        if self.rest_prefilter_enabled:
            new_only = [
                tid for tid in token_ids
                if tid not in self._subscribed
                and tid not in self._invalid_tokens
                and tid not in self._ws_subscribed
            ]
            if new_only:
                _, bad_tokens = await self._rest_prefilter(new_only)
                if bad_tokens:
                    # 把 bad token 从入参剔除，下面逻辑当它们不存在
                    bad_set = set(bad_tokens)
                    token_ids = [tid for tid in token_ids if tid not in bad_set]

        new_tokens = False
        for tid in token_ids:
            if tid not in self._subscribed:
                self._subscribed.add(tid)
                if tid not in self._books:  # 保留 pre_register_for_rest 已填入的 REST 数据
                    self._books[tid] = OrderBook(token_id=tid)
                new_tokens = True
            elif tid in self._books and not self._books[tid].bids and not self._books[tid].asks:
                # 已订阅但无数据 — 可能需要重新订阅
                if tid not in self._ws_subscribed and tid not in self._invalid_tokens:
                    new_tokens = True

        # 检查是否有 token 需要新订阅（不在 WS 上且非无效）
        need_sub = self._subscribed - self._ws_subscribed - set(self._invalid_tokens.keys())
        # 8-08 修复: 去掉 new_tokens 门。旧缺陷: token 热订阅 INVALID 后 REST 先填入簿数据,
        # 标记过期后 new_tokens 恒 False → 永不重新热订阅 → 该窗口整段 REST-only(WS活跃=0/4)。
        # recv_loop 侧已按 _hot_queue/_cur_hot 去重, 重复触发无害。
        if need_sub:
            logger.info(f"需要热订阅 {len(need_sub)} 个 token（通知 recv_loop，含 INVALID 退避到期重试）")
            self._needs_reconnect.set()
        # 新增空book时立即唤醒REST补偿，不等20s轮询周期
        if new_tokens and self._rest_wakeup:
            self._rest_wakeup.set()

    def get_book(self, token_id: str) -> Optional[OrderBook]:
        book = self._books.get(token_id)
        if book and not book.bids and not book.asks:
            return None
        return book

    def pre_register_for_rest(self, token_ids: list[str]) -> None:
        """预注册 token 到 _books，让 REST 补偿轮询提前抓取快照。
        不触发 WS 订阅（避免开窗早期的 INVALID OPERATION）。
        """
        added = False
        for tid in token_ids:
            if tid not in self._books:
                self._books[tid] = OrderBook(token_id=tid)
                added = True
        if added and self._rest_wakeup:
            self._rest_wakeup.set()  # 立即触发REST补偿，无需等待轮询周期

    def cleanup_stale(self, active_token_ids: set[str]) -> None:
        """清理过期 token 的订阅和订单簿数据，防止累积。"""
        stale = self._subscribed - active_token_ids
        if stale:
            for tid in stale:
                self._subscribed.discard(tid)
                self._ws_subscribed.discard(tid)
                self._books.pop(tid, None)
                self._invalid_tokens.pop(tid, None)
                self._invalid_retry_counts.pop(tid, None)
            logger.debug(f"清理 {len(stale)} 个过期 token 订阅")
        # 同时清理 REST 预注册但已过期的 token（未进入 _subscribed）
        rest_only_stale = set(self._books.keys()) - active_token_ids - self._subscribed
        for tid in rest_only_stale:
            self._books.pop(tid, None)

    def get_imbalance(self, token_id: str, depth: int = 5) -> float:
        book = self._books.get(token_id)
        if book is None:
            return 0.5
        return book.imbalance(depth)

    async def _rest_poll_loop(self) -> None:
        """
        REST 补偿轮询：当 WS 无推送（INVALID / 热订阅延迟）时，
        通过 REST API 获取快照填充订单簿，避免错过有效市场。

        触发条件：
          - token 已跟踪但 bids/asks 均为空
          - _rest_wakeup 被 set（INVALID / 新token注册时立即唤醒）
        轮询：事件驱动，最多等 5s（不再固定 20s 周期）。
        """
        import aiohttp

        REST_BOOK_URL = "https://clob.polymarket.com/book"
        await asyncio.sleep(2)  # 冷启动：稍等 WS 先建连

        while self._running:
            # 等待唤醒信号或超时（最多5s）
            if self._rest_wakeup:
                try:
                    await asyncio.wait_for(self._rest_wakeup.wait(), timeout=5)
                    self._rest_wakeup.clear()
                except asyncio.TimeoutError:
                    pass

            tokens_no_data = [
                tid for tid, book in self._books.items()
                if not book.bids and not book.asks
            ]
            # from_rest=True 的token随市场移动会变陈旧：WS虽订阅成功但未推送增量数据
            # INVALID token（WS被拒）用5s快速刷新；普通from_rest token用15s刷新
            # 8-08 移植 momentum-rider(8f2f2a6): WS停推的token(from_rest=False但数据很旧)也需REST接管
            _STALE_TTL_NORMAL = 15.0
            _STALE_TTL_INVALID = 5.0   # INVALID期间开窗初期价格变动快，缩短刷新间隔
            _STALE_TTL_WS_STALL = 12.0  # WS停推超过12s→REST接管(必须 < 健康检查stale阈值15s, 否则15-20s间隙持续BLOCK)
            _now = _t.time()
            tokens_stale_rest = [
                tid for tid, book in self._books.items()
                if tid not in tokens_no_data  # 已有数据
                and (
                    # 情况1: from_rest=True 且超过刷新间隔
                    (book.from_rest and (_now - book.last_update) > (
                        _STALE_TTL_INVALID if tid in self._invalid_tokens else _STALE_TTL_NORMAL
                    ))
                    or
                    # 情况2: from_rest=False 但 WS 停推超过12s（防止WS断流后无人接管）
                    (not book.from_rest and (_now - book.last_update) > _STALE_TTL_WS_STALL)
                )
            ]
            tokens_to_fetch = tokens_no_data + tokens_stale_rest

            if tokens_to_fetch:
                try:
                    async with aiohttp.ClientSession() as session:
                        for tid in tokens_to_fetch:
                            if not self._running:
                                break
                            try:
                                async with session.get(
                                    REST_BOOK_URL,
                                    params={"token_id": tid},
                                    timeout=aiohttp.ClientTimeout(total=5),
                                ) as resp:
                                    if resp.status != 200:
                                        continue
                                    data = await resp.json()
                                    bids_raw = data.get("bids", [])
                                    asks_raw = data.get("asks", [])
                                    if not bids_raw and not asks_raw:
                                        continue
                                    book = self._books.get(tid)
                                    if book is None:
                                        continue
                                    book.bids = self._parse_levels(bids_raw)
                                    book.asks = self._parse_levels(asks_raw)
                                    book.bids.sort(key=lambda l: -l.price)
                                    book.asks.sort(key=lambda l: l.price)
                                    book.last_update = _t.time()
                                    book.from_rest = True   # 标记为REST快照，非WS活跃数据
                                    _tag = "[REST刷新]" if tid in tokens_stale_rest else "[REST补偿]"
                                    logger.info(
                                        f"{_tag} {tid[:20]}... "
                                        f"bids={len(book.bids)} asks={len(book.asks)} "
                                        f"bid={book.best_bid:.3f} ask={book.best_ask:.3f}"
                                    )
                            except Exception:
                                continue
                except Exception as e:
                    logger.debug(f"REST 轮询会话异常: {e}")

    async def _run(self) -> None:
        retry_delay = 2.0
        while self._running:
            self._needs_reconnect.clear()
            try:
                async with websockets.connect(
                    POLY_WS_URL,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    self._ws = ws
                    self._ws_subscribed.clear()
                    retry_delay = 2.0
                    logger.info("Polymarket 订单簿 WS 连接成功")

                    # 8-08 移植(8f2f2a6): 重连时过滤已标记 INVALID 的 token，避免反复订阅过期 token 触发 INVALID 循环
                    _to_sub = [t for t in self._subscribed if t not in self._invalid_tokens]
                    if _to_sub:
                        await self._safe_subscribe_all(ws, _to_sub)

                    # 接收消息（同时监听重连信号）
                    await self._recv_loop(ws)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"订单簿 WS 断线: {e}，{retry_delay:.0f}s 后重连")
                self._ws = None
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 60.0)

    async def _recv_loop(self, ws) -> None:
        """
        接收循环，支持热订阅：新 token 直接在当前连接上订阅，不断线。
        8-08: INVALID 只标记不拆连接（移植 momentum-rider 8-03 结论），仅真实断线才重连。
        """
        msg_count = 0
        import time as _time
        last_report = _time.time()
        last_msg_ts = _time.time()      # [WS失速看门狗] 最近一次收到任何 WS 数据的时刻

        _hot_queue: list[str] = []      # 待热订阅的 token 队列
        _cur_hot: str | None = None     # 当前正在 INVALID 检测期的 token
        _hot_expire_wall = 0.0          # 检测期截止时间（墙钟，超时则确认成功）
        _hot_sub_sent_at = 0.0          # 热订阅发送时刻(墙钟)，用于过滤 REST 预缓存数据的误确认

        while self._running:
            # 检查是否有新 token 需要热订阅（不断线，直接发订阅消息）
            if self._needs_reconnect.is_set():
                self._needs_reconnect.clear()
                need_sub = (
                    self._subscribed
                    - self._ws_subscribed
                    - set(self._invalid_tokens.keys())
                )
                new_tokens = [t for t in need_sub if t not in _hot_queue and t != _cur_hot]
                if new_tokens:
                    _hot_queue.extend(new_tokens)
                    logger.info(f"[热订阅] 新增 {len(new_tokens)} 个 token 到队列（保持连接）")

            # 发射下一个待订阅 token（当前无检测中的 token 时）
            if _cur_hot is None and _hot_queue:
                _cur_hot = _hot_queue.pop(0)
                msg = {"type": "subscribe", "channel": "order_book", "assets_ids": [_cur_hot]}
                await ws.send(json.dumps(msg))
                # 8-08 修复: 统一用墙钟(_t.time())。旧缺陷: 此处用 loop.time() 而 book.last_update
                # 用 time.time(), 两时间基准不可比, L533 比较恒真 → REST 预缓存数据立即误确认
                # → _cur_hot 被清空 → 真 INVALID 误判为运行时 → 全量重连风暴
                _hot_sub_sent_at = _time.time()
                _hot_expire_wall = _hot_sub_sent_at + 1.5
                logger.info(f"[热订阅] 发送订阅: {_cur_hot[:30]}...")

            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                last_msg_ts = _time.time()   # [WS失速看门狗] 收到数据 → 刷新存活时刻
            except asyncio.TimeoutError:
                # [WS失速看门狗] 仍有订阅却连续 N 秒收不到任何数据 → 静默失速，直接 return
                # 触发 _run 的 async with 干净关闭旧连接 + while 立即换新连接（已证明新连接健康）
                if self._subscribed and (_time.time() - last_msg_ts) > self._ws_stale_reconnect_s:
                    logger.warning(
                        f"[WS失速] {self._ws_stale_reconnect_s:.0f}s 无任何订单簿数据 "
                        f"(订阅={len(self._subscribed)}) → 强制重连刷新 WS"
                    )
                    return
                # 超过检测期仍无 INVALID → 热订阅成功
                if _cur_hot and _time.time() >= _hot_expire_wall:
                    logger.info(f"[热订阅] 超时确认成功: {_cur_hot[:30]}...")
                    self._ws_subscribed.add(_cur_hot)
                    self._invalid_retry_counts.pop(_cur_hot, None)
                    _cur_hot = None
                continue
            except websockets.ConnectionClosed:
                logger.warning("WS 连接已关闭")
                return

            # INVALID OPERATION: 标记 token，不拆连接
            # 8-08 移植 momentum-rider(8f2f2a6): 8-03复盘证实 INVALID 不毒化 WS（拆连接后仍收到
            # 22000 msg/min），拆连接反而导致重连风暴（旧token反复过期→INVALID→重连→循环）。
            if isinstance(raw, str) and "INVALID" in raw:
                if _cur_hot:
                    import time as _t2
                    _RETRY_SCHEDULE = [30.0, 60.0, 90.0, 120.0]
                    self._invalid_tokens[_cur_hot] = _t2.time()
                    retry_n = self._invalid_retry_counts.get(_cur_hot, 0)
                    self._invalid_retry_counts[_cur_hot] = retry_n + 1
                    wait_s = _RETRY_SCHEDULE[min(retry_n, len(_RETRY_SCHEDULE) - 1)]
                    logger.warning(
                        f"WS INVALID(跳过不拆): {_cur_hot[:30]}... "
                        f"(已标记 {len(self._invalid_tokens)} 个, {wait_s:.0f}s后重试, 第{retry_n+1}次)"
                    )
                    _cur_hot = None
                    if self._rest_wakeup:
                        self._rest_wakeup.set()  # INVALID后立即拉取REST数据，不等轮询周期
                    # 排水：消费热订阅 INVALID 后可能紧随的延迟 INVALID，
                    # 避免误判为"运行时 INVALID"触发额外重连
                    _drain_end = asyncio.get_event_loop().time() + 1.0
                    while asyncio.get_event_loop().time() < _drain_end:
                        try:
                            _drain_raw = await asyncio.wait_for(ws.recv(), timeout=0.3)
                            if isinstance(_drain_raw, str) and "INVALID" in _drain_raw:
                                logger.debug("热订阅排水：忽略延迟 INVALID")
                                continue
                            self._handle_message(_drain_raw)
                        except asyncio.TimeoutError:
                            break
                        except websockets.ConnectionClosed:
                            return
                else:
                    # 运行时 INVALID（非热订阅期）— 无法识别具体 token
                    # 8-08 移植: 降级为警告，不拆连接，继续运行
                    logger.warning(
                        f"WS INVALID(运行时, 无法识别token)。"
                        f"当前订阅={len(self._subscribed)} WS已订={len(self._ws_subscribed)} "
                        f"→ 继续运行"
                    )
                # 8-08: 不再 raise _InvalidTokenError — 连接继续工作
                continue

            self._handle_message(raw)
            msg_count += 1

            # 热订阅期间收到该 token 的 OB 数据 → 提前确认成功
            # 必须检查 last_update > 发送时刻，避免 REST 预缓存数据触发误确认：
            # 误确认会将 token 提前加入 _ws_subscribed，导致后续 INVALID 被误判为
            # "运行时非热订阅 INVALID"，触发不必要的全量重连风暴。
            if _cur_hot:
                book = self._books.get(_cur_hot)
                # 8-08: 三重过滤防误确认: 非REST来源 + 墙钟严格大于发送时刻 + 有数据
                if (
                    book
                    and (book.bids or book.asks)
                    and not book.from_rest
                    and book.last_update > _hot_sub_sent_at
                ):
                    logger.info(f"[热订阅] 收到WS数据确认成功: {_cur_hot[:30]}...")
                    self._ws_subscribed.add(_cur_hot)
                    self._invalid_retry_counts.pop(_cur_hot, None)
                    _cur_hot = None
                    _hot_sub_sent_at = 0.0

            now = _time.time()
            if now - last_report >= 60:
                books_with_data = sum(
                    1 for b in self._books.values()
                    if b.bids or b.asks
                )
                logger.info(
                    f"订单簿 WS: {msg_count}条消息/min "
                    f"有数据={books_with_data}/{len(self._books)}本 "
                    f"WS订阅={len(self._ws_subscribed)} "
                    f"无效={len(self._invalid_tokens)}个"
                )
                msg_count = 0
                last_report = now

    async def _safe_subscribe_all(self, ws, token_ids: list[str]) -> None:
        """
        逐个订阅并检测 INVALID OPERATION（仅在 recv_loop 启动前调用）。
        8-08 移植 momentum-rider(8f2f2a6): 遇到 INVALID 标记 token 并跳过（不再拆连接 —
        INVALID 不毒化 WS，拆连接反而导致重连风暴，旧 token 反复过期触发 INVALID 循环）。
        """
        valid_count = 0
        invalid_count = 0
        for tid in token_ids:
            if tid in self._invalid_tokens:
                continue
            msg = {
                "type": "subscribe",
                "channel": "order_book",
                "assets_ids": [tid],
            }
            await ws.send(json.dumps(msg))

            # 读取多条消息（最多 5 条或 2 秒），检测 INVALID
            got_invalid = False
            read_deadline = asyncio.get_event_loop().time() + 2.0
            for _ in range(5):
                remaining = read_deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=min(remaining, 0.5))
                    if isinstance(raw, str) and "INVALID" in raw:
                        import time as _t
                        _RETRY_SCHEDULE = [30.0, 60.0, 90.0, 120.0]
                        self._invalid_tokens[tid] = _t.time()
                        retry_n = self._invalid_retry_counts.get(tid, 0)
                        self._invalid_retry_counts[tid] = retry_n + 1
                        wait_s = _RETRY_SCHEDULE[min(retry_n, len(_RETRY_SCHEDULE) - 1)]
                        logger.warning(
                            f"WS INVALID(跳过不拆): {tid[:30]}... "
                            f"(已标记 {len(self._invalid_tokens)} 个, {wait_s:.0f}s后重试, 第{retry_n+1}次)"
                        )
                        invalid_count += 1
                        got_invalid = True
                        if self._rest_wakeup:
                            self._rest_wakeup.set()
                        break  # 8-08: 不再 raise，标记后跳过该 token
                    self._handle_message(raw)
                except asyncio.TimeoutError:
                    break
            if got_invalid:
                continue  # 跳过该 token，不加入 _ws_subscribed
            self._ws_subscribed.add(tid)
            self._invalid_retry_counts.pop(tid, None)  # 激活成功，清除退避计数
            valid_count += 1

        # 排水检查：读取残余消息，忽略延迟 INVALID
        # 注意：排水阶段的 INVALID 通常来自上一个连接的残留数据，
        # 不代表当前订阅有问题，不需要触发重连（这是重连风暴的根源）
        drain_end = asyncio.get_event_loop().time() + 1.5
        while asyncio.get_event_loop().time() < drain_end:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                if isinstance(raw, str) and "INVALID" in raw:
                    logger.debug(f"排水阶段延迟 INVALID（已忽略，来自上一连接残留）")
                    # 不再 raise，recv_loop 会处理真正的 INVALID
                    continue
                self._handle_message(raw)
            except asyncio.TimeoutError:
                break

        logger.info(f"订阅完成: {valid_count} 有效, {len(self._invalid_tokens)} 无效")

    def _handle_message(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except Exception:
            return

        # Polymarket WS 可能发送批量消息（JSON array）
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    self._process_message(item)
            return
        if isinstance(data, dict):
            self._process_message(data)

    def _process_message(self, msg: dict) -> None:
        msg_type = msg.get("type") or msg.get("event_type", "")
        asset_id = msg.get("asset_id") or msg.get("market", "")

        if not asset_id or asset_id not in self._books:
            if "price_changes" in msg:
                self._process_price_changes(msg["price_changes"])
            return

        book = self._books[asset_id]

        if msg_type in ("book", "snapshot") or (
            not msg_type and ("bids" in msg or "asks" in msg)
        ):
            # 全量快照（Polymarket WS 快照可能不带 type 字段）
            book.bids = self._parse_levels(msg.get("bids", []))
            book.asks = self._parse_levels(msg.get("asks", []))
            book.bids.sort(key=lambda l: -l.price)
            book.asks.sort(key=lambda l: l.price)
            book.last_update = _t.time()
            book.from_rest = False  # WS快照 → 活跃数据
            logger.debug(
                f"订单簿快照: asset={asset_id[:20]}... "
                f"bids={len(book.bids)} asks={len(book.asks)} "
                f"best_bid={book.best_bid} best_ask={book.best_ask}"
            )

        elif msg_type in ("price_change", "update"):
            changes = msg.get("changes") or msg.get("price_changes", [])
            for update in changes:
                side = update.get("side", "").upper()
                price = float(update.get("price", 0))
                size = float(update.get("size", 0))
                self._apply_update(book, side, price, size)
            book.last_update = _t.time()
            book.from_rest = False  # WS增量 → 活跃数据

    def _process_price_changes(self, changes: list) -> None:
        """处理无顶层 asset_id 的 price_change 消息。"""
        for change in changes:
            aid = change.get("asset_id", "")
            if aid not in self._books:
                continue
            book = self._books[aid]
            side = change.get("side", "").upper()
            price = float(change.get("price", 0))
            size = float(change.get("size", 0))
            self._apply_update(book, side, price, size)
            book.from_rest = False  # WS批量更新 → 活跃数据，清除REST标记

    def _parse_levels(self, raw_levels: list) -> list[Level]:
        levels = []
        for item in raw_levels:
            try:
                if isinstance(item, dict):
                    price = float(item.get("price", item.get("p", 0)))
                    size = float(item.get("size", item.get("s", 0)))
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    price, size = float(item[0]), float(item[1])
                else:
                    continue
                if size > 0:
                    levels.append(Level(price=price, size=size))
            except Exception:
                continue
        return levels

    def _apply_update(self, book: OrderBook, side: str, price: float, size: float) -> None:
        levels = book.bids if side == "BUY" else book.asks

        for i, lvl in enumerate(levels):
            if abs(lvl.price - price) < 1e-6:
                if size == 0:
                    levels.pop(i)
                else:
                    lvl.size = size
                break
        else:
            if size > 0:
                levels.append(Level(price=price, size=size))

        if side == "BUY":
            book.bids.sort(key=lambda l: -l.price)
        else:
            book.asks.sort(key=lambda l: l.price)
