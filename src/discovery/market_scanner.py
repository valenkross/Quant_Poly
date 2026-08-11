"""
市场扫描器：通过 Gamma API 发现活跃的 BTC 5min / 15min 市场。
每个市场记录：market_id, condition_id, token_id_up, token_id_down,
             start_price, resolution_time, interval_minutes
"""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import aiohttp

logger = logging.getLogger(__name__)


@dataclass
class Market:
    market_id: str
    condition_id: str
    token_id_up: str
    token_id_down: str
    question: str
    start_price: float          # 开盘时 BTC 价格（从 description/question 解析）
    resolution_time: datetime   # 预计结算时间
    interval_minutes: int       # 5 or 15
    active: bool = True
    slug: str = ""              # Gamma API slug，如 "btc-updown-5m-1775826300"
    asset: str = "btc"          # 7-12: 标的资产("btc"/"eth")。非btc市场仅录OB不交易(main.py三处守卫)
    _price_from_chainlink: bool = False  # 开盘价是否来自 Chainlink（仅允许升级一次）
    # 8-12 基准卫生：开盘价锁定无法验证（窗口起点容差内无CL tick）时置 True，禁止入场
    start_price_dirty: bool = False

    @property
    def display_name(self) -> str:
        """TUI 显示用的短名称，如 btc-updown-5m-1775826300"""
        if self.slug:
            return self.slug
        # fallback：从 interval + resolution_time 构造
        ts = int(self.resolution_time.timestamp())
        return f"btc-updown-{self.interval_minutes}m-{ts}"

    @property
    def seconds_remaining(self) -> float:
        now = datetime.now(timezone.utc)
        delta = self.resolution_time - now
        return max(0.0, delta.total_seconds())

    @property
    def is_near_resolution(self) -> bool:
        """最后 60s（5min）/ 180s（15min）/ 300s（1h）认为临近结算。"""
        if self.interval_minutes == 5:
            threshold = 60
        elif self.interval_minutes == 15:
            threshold = 180
        else:  # 60min 1h（May06：仅 OB 录制，不交易，但保守阈值避免逻辑误判）
            threshold = 300
        return 0 < self.seconds_remaining <= threshold


class MarketScanner:
    """
    通过 Gamma API 发现活跃的 BTC 5min/15min 市场。

    市场 slug 格式（来自 Polymarket 实际页面）：
      BTC 5min:  btc-updown-5m-{unix_timestamp}
      BTC 15min: btc-updown-15m-{unix_timestamp}

    发现策略：
      1. 用 slug 前缀 + 当前/近期时间戳构造候选 slug，直接查询
      2. 用 end_date 范围过滤近期结算的市场，从中匹配 BTC 模式
    """

    GAMMA_HOST = "https://gamma-api.polymarket.com"
    SLUG_PREFIX_5M = "btc-updown-5m-"
    SLUG_PREFIX_15M = "btc-updown-15m-"
    SLUG_PREFIX_1H = "btc-updown-1h-"
    SLUG_PREFIX_ETH_5M = "eth-updown-5m-"  # 7-12: ETH 5min 仅OB录制(滞后扫描数据采集)

    def __init__(self, config: dict):
        self.config = config
        self.gamma_host = config["network"].get("gamma_host", self.GAMMA_HOST)
        self.enable_5min = config["markets"].get("btc_5min", True)
        self.enable_15min = config["markets"].get("btc_15min", False)
        self.enable_1h = config["markets"].get("btc_1h", False)  # May06: OB 录制用
        self.enable_eth_5m = config["markets"].get("eth_5min_record_only", False)  # 7-12: 仅OB录制
        self._session: Optional[aiohttp.ClientSession] = None
        self._markets: dict[str, Market] = {}  # market_id → Market

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def scan_active_markets(self) -> list[Market]:
        """
        查询 Gamma API，返回当前活跃（未结算）的 BTC 短周期市场。
        同时更新内部缓存 self._markets。
        """
        session = await self._get_session()
        markets: list[Market] = []

        # 策略1：构造当前和近期时间戳的候选 slug，直接用 slug 参数查询
        candidate_items = await self._fetch_by_slug_candidates(session)

        # 策略2：用 end_date 范围过滤近期结算市场，从中匹配
        range_items = await self._fetch_by_end_date_range(session)

        # 合并去重
        seen_slugs: set[str] = set()
        all_items = []
        for item in candidate_items + range_items:
            slug = item.get("slug", "")
            if slug not in seen_slugs:
                seen_slugs.add(slug)
                all_items.append(item)

        for item in all_items:
            market = self._parse_market(item)
            if market is None:
                continue
            if market.interval_minutes == 5 and not self.enable_5min:
                continue
            if market.interval_minutes == 15 and not self.enable_15min:
                continue
            if market.interval_minutes == 60 and not self.enable_1h:
                continue
            # 保留已注入的 start_price 和 Chainlink 锁定标志
            cached = self._markets.get(market.market_id)
            if cached:
                if cached.start_price > 0 and market.start_price == 0.0:
                    market.start_price = cached.start_price
                # 继承 Chainlink 锁定标志（防止新对象覆盖）
                if cached._price_from_chainlink:
                    market._price_from_chainlink = True
                    market.start_price = cached.start_price
                # 8-12: 继承基准污染标记（扫描重建对象不得洗掉）
                if cached.start_price_dirty:
                    market.start_price_dirty = True
            self._markets[market.market_id] = market
            markets.append(market)

        # 标记已结算的市场为非活跃
        active_ids = {m.market_id for m in markets}
        for mid, m in self._markets.items():
            if mid not in active_ids:
                m.active = False

        logger.info(f"扫描到 {len(markets)} 个活跃 BTC 短周期市场")
        return markets

    async def _fetch_by_slug_candidates(self, session: aiohttp.ClientSession) -> list[dict]:
        """
        构造当前时间附近的时间戳候选 slug，批量查询 Gamma API。
        BTC 5min 市场每隔 300s 开一个，以 UNIX 时间戳命名（取整到5分钟）。
        """
        now_ts = int(datetime.now(timezone.utc).timestamp())
        candidate_slugs = []

        if self.enable_5min:
            # 当前和未来 2 个周期的 5min 市场
            base_5m = (now_ts // 300) * 300
            for offset in range(-1, 4):  # -1 到 +3 个周期
                ts = base_5m + offset * 300
                candidate_slugs.append(f"{self.SLUG_PREFIX_5M}{ts}")

        if self.enable_15min:
            base_15m = (now_ts // 900) * 900
            for offset in range(-1, 3):
                ts = base_15m + offset * 900
                candidate_slugs.append(f"{self.SLUG_PREFIX_15M}{ts}")

        if self.enable_1h:
            # May06: 当前和未来 2 个周期的 1h 市场（每 3600s 一个）— 仅 OB 录制
            base_1h = (now_ts // 3600) * 3600
            for offset in range(-1, 3):  # -1 到 +2 个周期
                ts = base_1h + offset * 3600
                candidate_slugs.append(f"{self.SLUG_PREFIX_1H}{ts}")

        if self.enable_eth_5m:
            # 7-12: ETH 5min 仅录制 — 与BTC 5min同节奏的窗口时间戳
            base_5m = (now_ts // 300) * 300
            for offset in range(-1, 4):
                ts = base_5m + offset * 300
                candidate_slugs.append(f"{self.SLUG_PREFIX_ETH_5M}{ts}")

        if not candidate_slugs:
            return []

        try:
            # Gamma API 支持 slug 数组参数
            params = [("slug", s) for s in candidate_slugs]
            url = f"{self.gamma_host}/markets"
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
                return data if isinstance(data, list) else []
        except Exception as e:
            logger.debug(f"slug 候选查询失败: {e}")
            return []

    async def _fetch_by_end_date_range(self, session: aiohttp.ClientSession) -> list[dict]:
        """
        用 end_date 范围过滤近期（20分钟内）结算的市场，找出 BTC 短周期市场。
        """
        from datetime import timedelta
        now = datetime.now(timezone.utc)
        params = {
            "closed": "false",
            "end_date_min": now.isoformat(),
            "end_date_max": (now + timedelta(minutes=20)).isoformat(),
            "limit": 100,
        }
        try:
            url = f"{self.gamma_host}/markets"
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
                items = data if isinstance(data, list) else []
                # 过滤出 slug 匹配 BTC 短周期模式的市场
                return [
                    item for item in items
                    if self._is_btc_short_market(item.get("slug", ""))
                ]
        except Exception as e:
            logger.debug(f"end_date 范围查询失败: {e}")
            return []

    def _is_btc_short_market(self, slug: str) -> bool:
        sl = slug.lower()
        return (
            sl.startswith(self.SLUG_PREFIX_5M)
            or sl.startswith(self.SLUG_PREFIX_15M)
            or sl.startswith(self.SLUG_PREFIX_1H)
            or (self.enable_eth_5m and sl.startswith(self.SLUG_PREFIX_ETH_5M))
        )

    def _detect_interval(self, slug: str) -> Optional[int]:
        sl = slug.lower()
        if sl.startswith(self.SLUG_PREFIX_5M):
            return 5
        if sl.startswith(self.SLUG_PREFIX_15M):
            return 15
        if sl.startswith(self.SLUG_PREFIX_1H):
            return 60
        if sl.startswith(self.SLUG_PREFIX_ETH_5M):
            return 5
        # 兼容其他可能的 slug 格式
        if "5m" in sl and "btc" in sl:
            return 5
        if "15m" in sl and "btc" in sl:
            return 15
        if "1h" in sl and "btc" in sl:
            return 60
        return None

    def _parse_market(self, item: dict) -> Optional[Market]:
        """从 Gamma API 返回的 dict 解析为 Market 对象。"""
        slug: str = item.get("slug", "")
        question: str = item.get("question", "")
        tokens: list = item.get("tokens", []) or item.get("clobTokenIds", [])

        interval = self._detect_interval(slug)
        if interval is None:
            return None

        token_up, token_down = self._extract_tokens(item, tokens)
        if not token_up or not token_down:
            return None

        resolution_time = self._parse_resolution_time(item)
        if resolution_time is None:
            return None

        start_price = self._parse_start_price(item)

        return Market(
            market_id=item.get("id", item.get("conditionId", "")),
            condition_id=item.get("conditionId", ""),
            token_id_up=token_up,
            token_id_down=token_down,
            question=question,
            start_price=start_price,
            resolution_time=resolution_time,
            interval_minutes=interval,
            active=True,
            slug=slug,
            asset="eth" if slug.lower().startswith(self.SLUG_PREFIX_ETH_5M) else "btc",
        )

    def _extract_tokens(self, item: dict, tokens: list) -> tuple[str, str]:
        """
        返回 (token_id_up, token_id_down)。
        Gamma API 中 clobTokenIds 和 outcomes 字段是 JSON 字符串，需要先解析。
        顺序：outcomes[0]="Up", outcomes[1]="Down" → token[0]=Up, token[1]=Down
        """
        import json

        # 解析 clobTokenIds（JSON 字符串或列表）
        raw_tokens = item.get("clobTokenIds") or tokens
        if isinstance(raw_tokens, str):
            try:
                raw_tokens = json.loads(raw_tokens)
            except Exception:
                raw_tokens = []

        # 解析 outcomes（JSON 字符串或列表）
        raw_outcomes = item.get("outcomes", [])
        if isinstance(raw_outcomes, str):
            try:
                raw_outcomes = json.loads(raw_outcomes)
            except Exception:
                raw_outcomes = []

        if not raw_tokens or len(raw_tokens) < 2:
            return "", ""

        # 根据 outcomes 确定 Up/Down 索引
        up_idx, down_idx = 0, 1
        for i, o in enumerate(raw_outcomes):
            if isinstance(o, str) and o.lower() in ("up", "yes", "higher"):
                up_idx = i
            elif isinstance(o, str) and o.lower() in ("down", "no", "lower"):
                down_idx = i

        return str(raw_tokens[up_idx]), str(raw_tokens[down_idx])

    def _parse_resolution_time(self, item: dict) -> Optional[datetime]:
        for key in ("endDate", "endDateIso", "resolutionDate", "endTime"):
            val = item.get(key)
            if val:
                try:
                    if isinstance(val, (int, float)):
                        return datetime.fromtimestamp(val, tz=timezone.utc)
                    dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
                    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
                except Exception:
                    continue
        return None

    def _parse_start_price(self, item: dict) -> float:
        """尝试从市场数据中解析 BTC 开盘价。"""
        for key in ("startPrice", "initialPrice", "referencePrice"):
            val = item.get(key)
            if val is not None:
                try:
                    return float(val)
                except (TypeError, ValueError):
                    pass
        # 若无法解析则返回 0.0（主循环会用 BTC 当前价作为 fallback）
        return 0.0

    def set_start_price(
        self, market_id: str, price: float, source: str = "exchange"
    ) -> None:
        """
        注入市场开盘价 (Price To Beat)。

        规则：
          - Chainlink 可以写入一次（首次注入 或 从交易所升级一次）
          - 交易所只在 start_price == 0 时 fallback
          - _price_from_chainlink == True 后，任何来源都不再覆盖
        """
        if market_id not in self._markets or price <= 0:
            return
        m = self._markets[market_id]

        # 已经用 Chainlink 锁定 → 不再改变
        if m._price_from_chainlink:
            return

        if source == "chainlink":
            old = m.start_price
            m.start_price = price
            m._price_from_chainlink = True  # 锁定，后续不再覆盖
            if old > 0 and abs(old - price) > 1:
                logger.info(
                    f"开盘价锁定(CL): {market_id[:20]} ${price:,.2f} (原EX=${old:,.2f})"
                )
            else:
                logger.info(
                    f"开盘价锁定(CL): {market_id[:20]} ${price:,.2f}"
                )
        else:
            # 交易所 fallback：仅在无开盘价时写入
            if m.start_price == 0.0:
                m.start_price = price

    def get_market(self, market_id: str) -> Optional[Market]:
        return self._markets.get(market_id)

    async def fetch_resolved_outcome(self, market_id: str) -> Optional[str]:
        """
        查询 Gamma API 获取市场的实际结算结果（真实可信，无 round 时间窗口误差）。
        返回 "UP" / "DOWN" / None（未结算 or 查询失败）。

        Polymarket 市场结算后 outcomePrices=["1","0"] (UP wins) 或 ["0","1"] (DOWN wins)。
        outcomes[0]="Up" 对应第一个 outcomePrices。
        """
        import json

        try:
            session = await self._get_session()
            url = f"{self.gamma_host}/markets/{market_id}"
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status != 200:
                    return None
                item = await resp.json()
            # 必须已结算
            if not item.get("closed", False):
                return None
            raw_prices = item.get("outcomePrices")
            if isinstance(raw_prices, str):
                try:
                    raw_prices = json.loads(raw_prices)
                except Exception:
                    return None
            if not raw_prices or len(raw_prices) < 2:
                return None
            # outcomes[0] = "Up"，outcomePrices[0] = 1 表示 UP 赢
            p_up = float(raw_prices[0])
            p_down = float(raw_prices[1])
            if p_up > 0.5 and p_down < 0.5:
                return "UP"
            if p_down > 0.5 and p_up < 0.5:
                return "DOWN"
            return None
        except Exception:
            return None

    def all_active_markets(self) -> list[Market]:
        return [m for m in self._markets.values() if m.active]
