"""
Polymarket BTC 5min 量化交易系统 — 主入口

运行方式：
  python -m src.main                  # 使用 config/config.yaml
  python -m src.main --config path    # 指定配置文件

操作方式（TUI 内）：
  S       → 启动实盘交易（需二次确认）
  Q / ESC → 紧急停止（撤销所有挂单，回到观察模式）
  Ctrl+C  → 退出程序
"""

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

import yaml
from dotenv import load_dotenv

from datetime import datetime, timedelta, timezone
from typing import Optional

from src.client.polymarket import PolymarketClient
from src.data.btc_feed import BtcFeed
from src.data.chainlink_feed import ChainlinkFeed
from src.data.orderbook import OrderbookManager
from src.discovery.market_scanner import Market, MarketScanner
from src.execution.order_manager import OrderManager
from src.execution.position_manager import PositionManager
from src.risk.risk_manager import RiskManager
from src.strategy.arbitrage import ArbitrageDetector
from src.strategy.signal import Signal, SignalAggregator
from src.ui.dashboard import Dashboard

load_dotenv()


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler("logs/system.log", encoding="utf-8"),
        ],
    )


def load_config(path: str = "config/config.yaml") -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ======================================================================
# 交易引擎状态机
# ======================================================================
#   OBSERVING  ──[S]──▸  CONFIRMING  ──[Y]──▸  TRADING
#      ▲                    │ [N/其他]            │
#      │                    ▼                     │ [Q/ESC]
#      └───────────────── OBSERVING ◂─────────────┘
# ======================================================================

STATE_OBSERVING = "OBSERVING"     # 观察模式：数据运行，不下单
STATE_CONFIRMING = "CONFIRMING"   # 等待二次确认
STATE_TRADING = "TRADING"         # 实盘交易中
STATE_STOPPED = "STOPPED"         # 紧急停止后（可恢复）

ACTIVE_WINDOW_CL = 90  # Chainlink 模型激活窗口（秒）


class TradingEngine:
    """
    主交易引擎：串联所有模块，运行异步事件循环。
    """

    def __init__(self, config: dict):
        self.config = config
        self.dry_run = config["execution"].get("dry_run", True)
        self.loop_interval = config["execution"].get("loop_interval_s", 5)
        self.scan_interval = config["markets"].get("scan_interval_s", 30)

        # 初始化各组件
        self.btc_feed = BtcFeed(config)
        self.ob_manager = OrderbookManager()
        self.scanner = MarketScanner(config)
        self.poly_client = PolymarketClient(config)
        self.poly_client.set_ob_manager(self.ob_manager)  # dry-run 订单簿深度检查
        self.pos_mgr = PositionManager(config)
        self.order_mgr = OrderManager(config, self.poly_client, self.pos_mgr, self.ob_manager)
        self.risk_mgr = RiskManager(
            config,
            self.pos_mgr,
            order_manager=self.order_mgr,
            balance_func=lambda: self._balance,
        )
        self.signal_agg = SignalAggregator(config)
        self.arb_detector = ArbitrageDetector(config)

        # Chainlink 链上喂价（狙击防御 + 信号模型）
        defense_cfg = config.get("strategy", {}).get("sniper_defense", {})
        cl_poll = defense_cfg.get("chainlink_poll_interval_s", 10)
        self.chainlink_feed = ChainlinkFeed(config, poll_interval_s=cl_poll)
        self.signal_agg.set_chainlink_feed(self.chainlink_feed)

        # 模型注册中心（多模型并行架构）
        from src.strategy.model_registry import ModelRegistry
        self.model_registry = ModelRegistry(config)
        self.model_registry.set_chainlink_feed(self.chainlink_feed)

        self.dashboard = Dashboard(
            self.btc_feed, self.pos_mgr, self.order_mgr, self.dry_run
        )

        self._active_markets: list[Market] = []
        self._signals: dict[str, Signal] = {}
        self._running = False          # 程序主循环是否运行
        self._balance: float = 0.0
        self._last_balance_refresh_ts: float = 0.0  # 上次余额刷新时间戳（限频用）

        # CrossMarket sibling mid 快照缓存：market_id → (mid_up, remaining_s, interval_min, timestamp)
        # 当 5min token INVALID 导致 OB 无数据时，用 60s 内的快照维持 CrossMarket 信号
        self._sibling_mid_cache: dict[str, tuple] = {}

        # FAK 冷却追踪：market_id → 上次 FAK 尝试时间戳
        # 防止交易循环每 4s 对同一市场重复触发 FAK（FAK 模式无挂单 guard）
        self._last_fak_attempt: dict[str, float] = {}

        # OB 降级追踪：market_id → 上次进入 OB降级 的时间戳
        # 复盘（2023023）：OB降级结束后 5s 立即入场，OB数据还不稳定，BTC反向雪崩
        self._last_ob_degraded: dict[str, float] = {}

        # Q2: 日内停机 TUI 通知标记（防止重复 set_state）
        self._daily_stopped_notified = False

        # 交易状态机
        if self.dry_run:
            self._state = STATE_TRADING  # 纸交易直接进入交易状态
        else:
            self._state = STATE_OBSERVING  # 实盘默认观察模式，需手动启动

    @property
    def is_trading(self) -> bool:
        """是否在实际下单（纸交易视为永远下单）。"""
        return self._state == STATE_TRADING

    async def start(self) -> None:
        """启动所有子系统。"""
        logging.getLogger(__name__).info("正在初始化交易引擎...")

        # 连接 Polymarket（认证）
        self.poly_client.connect()
        if not self.poly_client.get_ok():
            raise RuntimeError("Polymarket 连接失败，请检查网络和 API 凭证")

        self._balance = self.poly_client.get_balance()
        logging.getLogger(__name__).info(f"USDC 余额: ${self._balance:.2f}")

        # 启动时孤儿订单清理：positions 已重置，Polymarket 上残留的挂单全部撤销
        # 防止上次崩溃/重启留下的未知订单被意外成交成无记录持仓
        if not self.dry_run:
            try:
                open_orders = self.poly_client.get_open_orders()
                if open_orders:
                    logging.getLogger(__name__).warning(
                        f"发现 {len(open_orders)} 个孤儿挂单，启动清理..."
                    )
                    await self.poly_client.cancel_all()
                    logging.getLogger(__name__).info("孤儿挂单已全部撤销")
                else:
                    logging.getLogger(__name__).info("启动检查：无孤儿挂单")
            except Exception as e:
                logging.getLogger(__name__).warning(f"孤儿订单清理失败（不影响启动）: {e}")

        # 启动数据源
        await self.btc_feed.start()
        await self.ob_manager.start()
        await self.chainlink_feed.start()

        # 等待 BTC 价格就绪（60s 超时，需要至少 3 个 tick）
        for i in range(60):
            if self.btc_feed.is_ready():
                break
            if i > 0 and i % 10 == 0:
                n = len(self.btc_feed._prices)
                logging.getLogger(__name__).info(
                    f"等待 BTC 价格就绪... {i}s, ticks={n}"
                )
            await asyncio.sleep(1)
        else:
            raise RuntimeError("BTC 价格数据源未能在 60s 内就绪")

        logging.getLogger(__name__).info(
            f"BTC 实时价格: ${self.btc_feed.get_price():,.2f}"
        )

        # 启动 TUI（同步初始状态）
        self.dashboard.state = self._state
        if not self.dry_run:
            logging.getLogger(__name__).info(
                "实盘模式: 已进入观察模式，按 [S] 启动交易"
            )
        self.dashboard.start()

        self._running = True

    # ------------------------------------------------------------------
    # 交易状态切换
    # ------------------------------------------------------------------
    def _sync_state_to_dashboard(self) -> None:
        """同步状态到 TUI。"""
        self.dashboard.state = self._state
        self.dashboard.update(self._balance, self._active_markets, self._signals)

    def start_trading(self) -> None:
        """从观察/停止模式切换到实盘交易。"""
        logger = logging.getLogger(__name__)
        if self._state == STATE_TRADING:
            return
        self._state = STATE_TRADING
        self.dashboard.emergency_stopped = False
        logger.warning(">>> 实盘交易已启动 <<<")
        logger.info(f"余额: ${self._balance:.2f}  市场数: {len(self._active_markets)}")
        self._sync_state_to_dashboard()

    def request_start(self) -> None:
        """用户按 S，进入二次确认状态。"""
        if self._state in (STATE_OBSERVING, STATE_STOPPED):
            self._state = STATE_CONFIRMING
            self._sync_state_to_dashboard()

    def confirm_start(self, confirmed: bool) -> None:
        """二次确认结果。"""
        if self._state != STATE_CONFIRMING:
            return
        if confirmed:
            self.start_trading()
        else:
            self._state = STATE_OBSERVING
            self._sync_state_to_dashboard()

    async def emergency_stop(self) -> None:
        """
        紧急停止：立即撤销所有挂单，回到观察模式。
        按键触发：Q / ESC
        """
        if self._state == STATE_STOPPED:
            return

        logger = logging.getLogger(__name__)
        prev_state = self._state
        self._state = STATE_STOPPED

        logger.warning("!!! 紧急停止触发 — 撤销所有挂单 !!!")

        # 立即撤销所有挂单（最重要的操作）
        try:
            await self.order_mgr.cancel_all()
            logger.info("紧急停止: 所有挂单已撤销")
        except Exception as e:
            logger.error(f"紧急停止: 撤单失败 {e}，请手动检查!")

        # 更新 TUI 显示紧急停止状态
        self.dashboard.mark_emergency_stopped()

        # 刷新余额
        try:
            self._balance = self.poly_client.get_balance()
            logger.info(f"紧急停止后余额: ${self._balance:.2f}")
        except Exception:
            pass

    async def stop(self) -> None:
        """优雅退出：撤销所有挂单，关闭连接。"""
        self._running = False
        logging.getLogger(__name__).info("正在优雅退出...")

        # 撤销所有挂单
        await self.order_mgr.cancel_all()

        # 关闭数据源 + aiohttp session
        await self.btc_feed.stop()
        await self.ob_manager.stop()
        await self.chainlink_feed.stop()
        await self.scanner.close()
        await self.poly_client.close_session()

        # 关闭 TUI
        self.dashboard.stop()

        logging.getLogger(__name__).info(
            f"退出完成。累计 P&L: ${self.pos_mgr.total_pnl:+.2f} "
            f"胜率: {self.pos_mgr.win_rate:.0%} ({self.pos_mgr.trade_count}笔)"
        )

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------
    async def run_scan_loop(self) -> None:
        """市场扫描循环：定期发现新市场并订阅订单簿。"""
        logger = logging.getLogger(__name__)
        # 记录上一轮扫描到的市场 ID，用于检测结算
        prev_market_ids: set[str] = set()

        while self._running:
            try:
                markets = await self.scanner.scan_active_markets()
                # 仅在有结果时更新（避免 API 瞬断清空活跃市场列表）
                if markets:
                    self._active_markets = markets

                btc_now = self.btc_feed.get_price()
                if btc_now:
                    # 注入开盘价 (Price To Beat)
                    # 优先级: Chainlink历史价@window_start > Chainlink当前价 > 交易所
                    # Bug修复：必须用 window_start 时刻的 Chainlink 价格（Polymarket 结算源），
                    # 而不是扫描时的当前价格（可能已晚 10-30s，价格漂移导致方向判断错误）
                    now = datetime.now(timezone.utc)
                    for m in markets:
                        window_start = m.resolution_time - timedelta(
                            seconds=m.interval_minutes * 60
                        )
                        if window_start <= now:
                            # 优先：历史价格中最接近 window_start 的 Chainlink 价格
                            ws_ts = window_start.timestamp()
                            cl_at_open = self.chainlink_feed.get_price_at(ws_ts, max_delta_s=30.0)
                            if cl_at_open is not None:
                                self.scanner.set_start_price(
                                    m.market_id, cl_at_open, source="chainlink"
                                )
                            else:
                                # 历史记录不够远（系统刚启动或CL断线），fallback 到当前价
                                cl_price = self.chainlink_feed.get_price()
                                if cl_price is not None:
                                    self.scanner.set_start_price(
                                        m.market_id, cl_price, source="chainlink"
                                    )
                                else:
                                    self.scanner.set_start_price(
                                        m.market_id, btc_now, source="exchange"
                                    )

                # 只订阅已开窗市场的 token（防止 INVALID OPERATION 风暴）
                # 未开窗市场的 CLOB token 可能尚未激活，订阅会导致 WS 中毒
                now_dt = datetime.now(timezone.utc)
                eligible = []
                for m in sorted(markets, key=lambda m: m.resolution_time):
                    if m.seconds_remaining <= 0:
                        continue
                    window_start = m.resolution_time - timedelta(
                        seconds=m.interval_minutes * 60
                    )
                    if window_start <= now_dt:
                        # 开窗后至少等 60s 再订阅：Polymarket CLOB token 需要约 60s 才在 WS 上激活
                        # 过早订阅会收到 INVALID OPERATION，导致 WS 重连死循环
                        # 注意：未开窗市场不再预订阅——预订阅 100% 触发 INVALID（token 尚未在 CLOB 激活）
                        time_since_open = (now_dt - window_start).total_seconds()
                        if time_since_open >= 60:
                            eligible.append(m)
                all_token_ids = []
                for m in eligible:
                    all_token_ids.extend([m.token_id_up, m.token_id_down])
                if all_token_ids:
                    await self.ob_manager.subscribe(all_token_ids)
                    # 清理过期 token 订阅，防止 WS 重连时订阅列表过大
                    self.ob_manager.cleanup_stale(set(all_token_ids))

                # ====== 自动结算检测 ======
                # 方式1：上一轮存在、本轮消失的市场 → 已结算
                current_ids = {m.market_id for m in markets}
                expired_ids = prev_market_ids - current_ids
                for mid in expired_ids:
                    await self._settle_expired_market_async(mid, btc_now)
                prev_market_ids = current_ids

                # 方式2：时间已过但 Gamma 仍返回的市场 → 强制结算
                for m in markets:
                    if m.seconds_remaining <= 0 and not self.pos_mgr.is_settled(m.market_id):
                        pos = self.pos_mgr.get_position(m.market_id)
                        if pos is not None:
                            logger.info(f"强制结算(时间已过): {m.market_id[:20]}")
                            await self._settle_expired_market_async(m.market_id, btc_now)

            except Exception as e:
                logger.warning(f"市场扫描异常: {e}")

            await asyncio.sleep(self.scan_interval)

    async def _settle_expired_market_async(self, market_id: str, btc_now: Optional[float]) -> None:
        """异步封装：先尝试 Gamma API 权威结算，未就绪则后台重试，不阻塞扫描循环。"""
        logger = logging.getLogger(__name__)
        pos = self.pos_mgr.get_position(market_id)
        if pos is None:
            return
        # 优先查询 Gamma API 真实结算（可信来源，避免 Chainlink round 窗口误差）
        try:
            outcome = await self.scanner.fetch_resolved_outcome(market_id)
        except Exception as e:
            outcome = None
            logger.warning(f"Gamma 结算查询异常: {e}")
        if outcome in ("UP", "DOWN"):
            self._apply_gamma_settlement(market_id, outcome)
            return
        # Gamma 未就绪（closed=False，结算写入延迟约 20-60s）→ 后台重试，不阻塞扫描循环
        # 复盘根因：市场关闭后 ~26s 才检测到，此时 Gamma 未更新，fallback Chainlink 当前价
        # 与链上结算时刻（T=0）价格不同，导致 3 笔 UP 仓位被误判为 WIN（实为 LOSS）
        logger.info(f"Gamma 未就绪，启动后台重试: 市场={market_id[:20]}")
        asyncio.create_task(self._settle_with_gamma_retry(market_id, btc_now))

    def _apply_gamma_settlement(self, market_id: str, outcome: str) -> None:
        """应用 Gamma 权威结算结果（同步，可从多处调用）。"""
        logger = logging.getLogger(__name__)
        pos = self.pos_mgr.get_position(market_id)
        if pos is None or self.pos_mgr.is_settled(market_id):
            return
        won = True if pos.direction.startswith("ARB") else (pos.direction == outcome)
        self.pos_mgr.record_settlement(market_id, won)
        self.order_mgr.cancel_market_orders(market_id)
        if not won:
            self.risk_mgr.record_loss()
        self.model_registry.record_outcome(market_id, outcome)
        logger.info(
            f"自动结算(Gamma): 市场={market_id[:20]} 结果={outcome} | "
            f"我方={pos.direction} {'✓ WIN' if won else '✗ LOSS'} "
            f"P&L=${pos.market_value - pos.cost:+.2f}"
        )

    async def _settle_with_gamma_retry(self, market_id: str, btc_now: Optional[float]) -> None:
        """后台重试 Gamma 结算，最多 4 次（每次间隔 30s）；全部失败后 fallback Chainlink。"""
        logger = logging.getLogger(__name__)
        for attempt in range(4):
            await asyncio.sleep(30)
            if self.pos_mgr.is_settled(market_id):
                return  # 已被其他路径结算，跳出
            try:
                outcome = await self.scanner.fetch_resolved_outcome(market_id)
            except Exception:
                outcome = None
            if outcome in ("UP", "DOWN"):
                logger.info(f"Gamma 重试成功({attempt + 1}/4): 市场={market_id[:20]} 结果={outcome}")
                self._apply_gamma_settlement(market_id, outcome)
                return
            logger.info(f"Gamma 第{attempt + 1}/4次重试未就绪: 市场={market_id[:20]}")
        # 4 次重试（共等待 120s）用完 → fallback 旧 Chainlink 判定
        if not self.pos_mgr.is_settled(market_id):
            logger.warning(f"Gamma 重试耗尽(120s)，fallback Chainlink: 市场={market_id[:20]}")
            await self._settle_expired_market(market_id, btc_now)

    async def _settle_expired_market(self, market_id: str, btc_now: Optional[float]) -> None:
        """
        市场从扫描中消失 → 已结算。
        优先使用 Chainlink 喂价判定胜负（与 Polymarket 链上结算一致），
        Chainlink 不可用时 fallback 到交易所价格。
        """
        logger = logging.getLogger(__name__)
        pos = self.pos_mgr.get_position(market_id)
        if pos is None:
            return  # 该市场没有持仓，无需结算

        # 获取该市场的开盘价
        cached_market = self.scanner.get_market(market_id)
        if cached_market is None or cached_market.start_price <= 0:
            logger.warning(f"结算: 市场 {market_id[:20]} 无开盘价，跳过")
            return

        start_price = cached_market.start_price
        if btc_now is None or btc_now <= 0:
            logger.warning(f"结算: 市场 {market_id[:20]} 无当前 BTC 价格，跳过")
            return

        # 优先使用市场结算时刻的 Chainlink 历史价格（最接近 T=0 的记录）
        # Bug修复：不能用 get_settlement_price()（当前价），因为结算后BTC可能已大幅反弹
        settle_price = btc_now
        settle_source = "交易所"
        if cached_market is not None and cached_market.resolution_time is not None:
            res_ts = cached_market.resolution_time.timestamp()
            cl_at_res = self.chainlink_feed.get_price_at(res_ts, max_delta_s=60.0)
            if cl_at_res is not None:
                settle_price = cl_at_res
                settle_source = "Chainlink@T=0"
        if settle_source == "交易所":
            # 无历史记录，fallback 到当前 Chainlink 价格
            cl_price = self.chainlink_feed.get_settlement_price()
            if cl_price is not None:
                settle_price = cl_price
                settle_source = "Chainlink(当前)"
        divergence = abs(btc_now - settle_price)
        if divergence > 10:
            logger.info(
                f"结算价偏差: 交易所=${btc_now:,.2f} {settle_source}=${settle_price:,.2f} "
                f"差=${divergence:.1f}"
            )

        # 判定胜负：settle_price ≥ 开盘价 → UP wins, 否则 DOWN wins
        up_wins = settle_price >= start_price
        winning_direction = "UP" if up_wins else "DOWN"

        # 判定我们的持仓是否赢了
        # 方向性持仓: UP / DOWN
        # 套利持仓: ARB_UP / ARB_DOWN（双腿对冲，总是赢）
        if pos.direction.startswith("ARB"):
            won = True  # 套利双腿总有一腿赢
        else:
            won = (pos.direction == winning_direction)

        self.pos_mgr.record_settlement(market_id, won)
        # 结算后清理该市场的挂单，防止风控仍计数
        await self.order_mgr.cancel_market_orders(market_id)
        # 结算亏损也计入日内亏损限制
        if not won:
            self.risk_mgr.record_loss()
        logger.info(
            f"自动结算: 市场={market_id[:20]} "
            f"开盘价=${start_price:,.2f} 结算价=${settle_price:,.2f}({settle_source}) "
            f"结果={winning_direction} wins | "
            f"我方={pos.direction} {'✓ WIN' if won else '✗ LOSS'} "
            f"P&L=${pos.market_value - pos.cost:+.2f}"
        )

    async def run_trading_loop(self) -> None:
        """主交易循环：计算信号 → 风控 → 下单。"""
        logger = logging.getLogger(__name__)
        while self._running:
            try:
                await self._trading_step()
            except Exception as e:
                logger.error(f"交易循环异常: {e}", exc_info=True)

            await asyncio.sleep(self.loop_interval)

    def _select_current_market(self) -> Optional[Market]:
        """
        从所有活跃市场中选择**当前时间窗口**的唯一市场。

        规则：
          1. 当前 UTC 时间必须处于市场的时间窗口内
             （窗口 = [resolution_time - interval, resolution_time]）
          2. 跳过已结算/已卖出的市场（防止卖出后无法切换到下一个市场）
          3. 若有多个满足条件的市场，选最近要结算的那个
          4. 这确保任何时刻只交易一个 slug
        """
        now = datetime.now(timezone.utc)
        best: Optional[Market] = None

        for m in self._active_markets:
            # 跳过已结算的市场 — 卖出/结算后应选择下一个可用市场
            if self.pos_mgr.is_settled(m.market_id):
                continue

            window_seconds = m.interval_minutes * 60
            window_start = m.resolution_time - timedelta(seconds=window_seconds)
            # 当前时间在该市场的活跃窗口内
            if window_start <= now <= m.resolution_time:
                if best is None or m.resolution_time < best.resolution_time:
                    best = m
                elif (
                    abs((m.resolution_time - best.resolution_time).total_seconds()) < 60
                    and m.interval_minutes < best.interval_minutes
                ):
                    # 结算时间相近（<60s差）时，优先选短周期市场（5min>15min）
                    # 场景：15min尾盘与新5min窗口共存，应锁新5min而非尾盘15min
                    best = m

        return best

    async def _trading_step(self) -> None:
        """
        单次交易迭代（v3 — 结构性剥削架构）。

        流程：
          0. 套利扫描（无风险）
          1. 退出检查：所有有持仓的市场，检测是否应卖出
          2. 入场检查：仅当前时间窗口市场，检测错价 → 买入
        """
        if not self._active_markets:
            return

        logger = logging.getLogger(__name__)

        # 每 30s 异步刷新余额（避免同步阻塞事件循环）
        import time as _time_bal
        if not self.dry_run and (_time_bal.time() - self._last_balance_refresh_ts >= 30):
            try:
                self._balance = await asyncio.to_thread(self.poly_client.get_balance)
                self._last_balance_refresh_ts = _time_bal.time()
                # 更新最大回撤熔断控制器
                self.risk_manager.update_balance(self._balance)
            except Exception:
                pass

        self._signals = {}
        can_trade = self.is_trading

        # Q2: 日内停机首次触发时更新 TUI 状态，让用户看到停机原因
        if self.risk_mgr.is_daily_killed and not self._daily_stopped_notified:
            self._daily_stopped_notified = True
            logger.warning(
                f"[TUI] 日内亏损停机 — dashboard 切换至 DAILY_STOPPED 状态"
            )
            self.dashboard.set_state("DAILY_STOPPED")

        # ====== 选择当前时间窗口的唯一市场 ======
        current_market = self._select_current_market()
        # 每 30s 打印当前市场选择（避免太频繁）
        import time as _time
        _now_ts = int(_time.time())
        if not hasattr(self, '_last_market_log_ts') or _now_ts - self._last_market_log_ts >= 30:
            self._last_market_log_ts = _now_ts
            if current_market:
                book_up = self.ob_manager.get_book(current_market.token_id_up)
                book_dn = self.ob_manager.get_book(current_market.token_id_down)
                books_with_data = sum(
                    1 for b in self.ob_manager._books.values()
                    if (b.bids or b.asks) and not b.from_rest  # 只统计WS活跃书
                )
                def _ob_status(b) -> str:
                    if b is None: return "无"
                    if b.from_rest: return "REST"  # 有数据但来自快照
                    return "WS"
                logger.info(
                    f"当前窗口市场: {current_market.market_id[:16]} "
                    f"剩余{current_market.seconds_remaining:.0f}s "
                    f"开盘价=${current_market.start_price:,.2f} "
                    f"OB_UP={_ob_status(book_up)} OB_DN={_ob_status(book_dn)} "
                    f"WS活跃={books_with_data}/{len(self.ob_manager._books)} "
                    f"token_up={current_market.token_id_up[:16]}"
                )
            else:
                logger.info("当前无活跃窗口市场")

        # ====== OB 数据降级：当前市场无 OB 数据时，提升有数据的兄弟市场 ======
        # 场景：新 5min 市场 token 尚未激活（INVALID），OB 无数据
        # 同期 15min 市场有 OB 数据且信号强烈，但被"非当前窗口"规则拦截
        # 修复：若当前市场双边 OB 均为空，从活跃市场中找有数据的替代市场
        # ★ OB降级后 current_market 替换为15min市场，正常入场逻辑保持有效
        #    原5min市场由 line 857 的非当前窗口检查自动跳过，无需额外阻断
        # OB活跃数据检测：只认WS流数据（from_rest=False），REST补偿快照不算"有OB"
        # 原则：用N市场OB计算的信号只能用于N市场入场；5min REST补偿数据≠5min活跃OB
        def _has_live_ob(token_id: str) -> bool:
            book = self.ob_manager.get_book(token_id)
            return book is not None and not book.from_rest

        def _has_any_ob(token_id: str) -> bool:
            """任意OB数据（WS或REST）都算有效，用于决定是否需要OB降级"""
            book = self.ob_manager.get_book(token_id)
            return book is not None and book.best_ask is not None

        _ob_fallback_active = False
        if current_market is not None:
            # 只有当前市场完全无OB数据（WS和REST都没有）时才触发降级
            # 有REST OB时保留5min作为current_market，入场时由REST ask一致性校验把关
            _cur_has_any_ob = (
                _has_any_ob(current_market.token_id_up)
                or _has_any_ob(current_market.token_id_down)
            )
            if not _cur_has_any_ob:
                _fb_now = datetime.now(timezone.utc)
                _original_cm_id = current_market.market_id  # 记录原始市场ID用于冷却追踪
                for _fm in self._active_markets:
                    if _fm.market_id == current_market.market_id:
                        continue
                    if self.pos_mgr.is_settled(_fm.market_id):
                        continue
                    _fw_start = _fm.resolution_time - timedelta(seconds=_fm.interval_minutes * 60)
                    if not (_fw_start <= _fb_now <= _fm.resolution_time):
                        continue
                    if (_has_live_ob(_fm.token_id_up) or _has_live_ob(_fm.token_id_down)):
                        logger.info(
                            f"[OB降级] {current_market.market_id[:16]} 无WS活跃OB → "
                            f"切换至 {_fm.market_id[:16]}({_fm.interval_minutes}min) "
                            f"[允许在{_fm.interval_minutes}min市场开仓]"
                        )
                        current_market = _fm
                        _ob_fallback_active = True
                        # 记录降级时间：OB恢复后需等待冷却期再入场
                        import time as _t
                        self._last_ob_degraded[_original_cm_id] = _t.time()
                        break

        # ====== 阶段 0：套利扫描（已禁用）======
        # 套利模块在快到期市场买入便宜 token 但结算归零，导致亏损
        # 待修复：限制仅在 seconds_remaining > 120s 时执行
        # if can_trade and current_market:
        #     arb_opps = self.arb_detector.scan([current_market], self.ob_manager)
        #     for opp in arb_opps:
        #         order_size = opp.max_executable
        #         allowed, allowed_size, reason = self.risk_mgr.check_order(
        #             opp.market_id, order_size
        #         )
        #         if allowed:
        #             self.order_mgr.execute_arbitrage(opp, current_market, allowed_size)

        # VPIN 检查
        all_token_ids = []
        for m in self._active_markets:
            all_token_ids.extend([m.token_id_up, m.token_id_down])
        vpin_ok = self.risk_mgr.check_vpin(self.ob_manager, all_token_ids)

        for market in self._active_markets:
            # 更新持仓市价
            for tok in [market.token_id_up, market.token_id_down]:
                book = self.ob_manager.get_book(tok)
                if book and book.mid_price:
                    self.pos_mgr.update_prices(tok, book.mid_price)

            pos = self.pos_mgr.get_position(market.market_id)

            # ====== 阶段 1：退出检查（所有有持仓的市场）======
            if pos and can_trade and not self.pos_mgr.is_settled(market.market_id):
                exit_sig = self.signal_agg.compute_exit(
                    market, pos, self.btc_feed, self.ob_manager
                )
                self._signals[market.market_id] = exit_sig
                if exit_sig.action == "SELL":
                    sold = await self.order_mgr.place_exit_order(exit_sig, market, pos)
                    # 仅在 SELL 成功时记录风控（失败时持仓仍在，等结算计数）
                    if sold:
                        if exit_sig.exit_reason in ("stop_loss", "chainlink_stop", "reversal_stop", "market_price_stop", "cl_warning_exit", "bayesian_flip", "closing_loss_stop"):
                            self.risk_mgr.record_loss()
                            # 止损/翻转后永久阻止同市场重入，防止二次入场扩大亏损
                            # 2013294 复盘：UP bayesian_flip(-$0.10)后20s重入DOWN → Chainlink跳空-$4.77
                            self.pos_mgr._settled_ids.add(market.market_id)
                        else:
                            self.risk_mgr.record_win()
                    continue  # 本轮不再对该市场做入场

            # ====== 阶段 2：入场检查（仅当前时间窗口 + 无持仓）======
            # 计算入场信号（所有市场都计算，供 TUI 显示）
            sig = self.signal_agg.compute(
                market, self.btc_feed, self.ob_manager, balance=self._balance
            )
            if sig is None:
                continue
            self._signals[market.market_id] = sig

            # ====== 模型信号层（Chainlink 晚窗口 + OBI 早中窗口）======
            time_remaining = market.seconds_remaining
            book_up = self.ob_manager.get_book(market.token_id_up)
            mid_up = book_up.mid_price if (book_up and book_up.mid_price) else 0.5
            from types import SimpleNamespace
            market_view = SimpleNamespace(
                market_id=market.market_id,
                start_price=market.start_price,
                time_remaining_s=time_remaining,
                mid_up=mid_up,
                token_id_up=market.token_id_up,
                token_id_dn=market.token_id_down,
                seconds_remaining=time_remaining,
                interval_minutes=market.interval_minutes,
            )
            # 注入跨市场兄弟市场数据（M5 CrossMarketModel 需要）
            # 当 5min token INVALID 时，用 60s 内的快照维持 CrossMarket 信号
            _SIBLING_CACHE_TTL = 60.0
            import time as _time_mod
            sibling_mid_up = None
            sibling_remaining_s = None
            sibling_interval = None
            for m2 in self._active_markets:
                if m2.market_id == market.market_id:
                    continue
                # 兄弟市场：同类 BTC 市场但 interval 不同
                if m2.interval_minutes != market.interval_minutes:
                    book_s = self.ob_manager.get_book(m2.token_id_up)
                    if book_s and book_s.mid_price:
                        sibling_mid_up = book_s.mid_price
                        sibling_remaining_s = m2.seconds_remaining
                        sibling_interval = m2.interval_minutes
                        # 更新快照缓存
                        self._sibling_mid_cache[m2.market_id] = (
                            sibling_mid_up, sibling_remaining_s, sibling_interval, _time_mod.time()
                        )
                        break
                    else:
                        # OB 无数据（token INVALID），尝试用快照
                        cached = self._sibling_mid_cache.get(m2.market_id)
                        if cached:
                            _c_mid, _c_rem, _c_intv, _c_ts = cached
                            _age = _time_mod.time() - _c_ts
                            if _age < _SIBLING_CACHE_TTL and _c_rem > 60:
                                # 快照中的剩余时间需减去流逝时间
                                sibling_mid_up = _c_mid
                                sibling_remaining_s = max(0, _c_rem - _age)
                                sibling_interval = _c_intv
                                logger.debug(
                                    f"[CrossMarket] sibling {m2.market_id[:16]} OB无数据，"
                                    f"使用 {_age:.0f}s 前快照 mid={_c_mid:.3f}"
                                )
                                break
            market_view.sibling_mid_up = sibling_mid_up
            market_view.sibling_remaining_s = sibling_remaining_s
            market_view.sibling_interval = sibling_interval

            model_signals = self.model_registry.compute_all(market_view, self.btc_feed, self.ob_manager)

            # 所有活性模型信号统一记录（与是否采用为最终信号无关，用于事后胜率统计）
            for _name, _msig in model_signals.items():
                if _msig and _msig.is_active:
                    self.model_registry.record_signal(_msig, market.market_id)

            # OBI 模型（早/中窗口：T>90s）
            obi_sig = model_signals.get("obi")
            if obi_sig and obi_sig.is_active and time_remaining > ACTIVE_WINDOW_CL:
                if sig.action != "BUY":
                    sig.action = "BUY"
                    sig.direction = obi_sig.direction
                    sig.edge = obi_sig.edge
                    sig.fair_value_up = obi_sig.fair_value_up
                    sig.strategy = "obi"
                    self._signals[market.market_id] = sig

            # Displacement / CrossMarket / Bayesian（全时段补充，按优先级尝试）
            # ★ Fix: 补充入场必须通过 min_confidence 门（复盘：贝叶斯 conf=0.41 绕过 0.70 阈值触发 force_fak）
            _min_conf = self.config["strategy"].get("min_confidence", 0.70)
            _consensus_thresh = self.config["strategy"].get("market_consensus_threshold", 0.58)
            if sig.action != "BUY":
                for model_key, strategy_label in [
                    ("displacement", "displacement"),
                    ("cross_market", "cross_market"),
                    ("bayesian", "bayesian"),
                ]:
                    m_sig = model_signals.get(model_key)
                    if m_sig and m_sig.is_active:
                        if m_sig.confidence < _min_conf:
                            logger.info(
                                f"[{strategy_label}] 补充入场置信度不足: conf={m_sig.confidence:.2f} "
                                f"< {_min_conf:.2f}，跳过 市场={market.market_id[:16]}"
                            )
                            continue
                        # market_consensus 检查：市场 mid 强烈偏向对手方时拒绝逆势补充入场
                        # 复盘：mid=0.963(UP)时贝叶斯做DOWN，市场共识压倒模型预测
                        _mid = sig.market_mid_up if hasattr(sig, 'market_mid_up') else 0.5
                        _against_consensus = (
                            (m_sig.direction == "DOWN" and _mid > _consensus_thresh) or
                            (m_sig.direction == "UP"   and (1 - _mid) > _consensus_thresh)
                        )
                        if _against_consensus:
                            logger.info(
                                f"[{strategy_label}] 补充入场逆市场共识: "
                                f"方向={m_sig.direction} mid_up={_mid:.3f} 阈值={_consensus_thresh:.2f}，"
                                f"跳过 市场={market.market_id[:16]}"
                            )
                            continue
                        sig.action = "BUY"
                        sig.direction = m_sig.direction
                        sig.edge = m_sig.edge
                        sig.fair_value_up = m_sig.fair_value_up
                        sig.combined_score = m_sig.confidence  # ★ Fix: 同步 combined_score，防止 conf=0 入场
                        sig.strategy = strategy_label
                        self._signals[market.market_id] = sig
                        break  # 第一个有信号的模型获胜

            # Chainlink 模型（晚窗口：T<=90s，最高优先级）
            if time_remaining <= ACTIVE_WINDOW_CL:
                cl_sig = model_signals.get("chainlink")
                if cl_sig and cl_sig.is_active:
                    logger.info(
                        f"[ChainlinkModel] {cl_sig.direction} edge={cl_sig.edge:.4f} "
                        f"conf={cl_sig.confidence:.2f} T={time_remaining:.0f}s 市场={market.market_id}"
                    )
                    # Chainlink 信号与主信号方向一致或主信号无效时：采用 Chainlink 方向
                    if sig.action != "BUY" or sig.direction != cl_sig.direction:
                        if sig.action != "BUY":
                            # 主信号无入场，Chainlink 补充 — 须通过 min_confidence 门
                            if cl_sig.confidence < _min_conf:
                                logger.info(
                                    f"[ChainlinkModel] 补充入场置信度不足: conf={cl_sig.confidence:.2f} "
                                    f"< {_min_conf:.2f}，跳过 市场={market.market_id}"
                                )
                            elif (
                                (cl_sig.direction == "DOWN" and sig.market_mid_up > _consensus_thresh if hasattr(sig, 'market_mid_up') else False) or
                                (cl_sig.direction == "UP"   and (1 - sig.market_mid_up) > _consensus_thresh if hasattr(sig, 'market_mid_up') else False)
                            ):
                                _mid_cl = sig.market_mid_up if hasattr(sig, 'market_mid_up') else 0.5
                                logger.info(
                                    f"[ChainlinkModel] 补充入场逆市场共识: "
                                    f"方向={cl_sig.direction} mid_up={_mid_cl:.3f} 阈值={_consensus_thresh:.2f}，"
                                    f"跳过 市场={market.market_id[:16]}"
                                )
                            else:
                                sig.action = "BUY"
                                sig.direction = cl_sig.direction
                                sig.edge = cl_sig.edge
                                sig.fair_value_up = cl_sig.fair_value_up
                                sig.combined_score = cl_sig.confidence  # ★ Fix: 同步 combined_score 防止负值入场
                                sig.strategy = "chainlink"
                                logger.info(
                                    f"[ChainlinkModel] 补充入场信号 {cl_sig.direction} "
                                    f"edge={cl_sig.edge:.4f} 市场={market.market_id}"
                                )
                        else:
                            # 方向冲突：Chainlink 优先（更高 alpha），记录冲突
                            logger.warning(
                                f"[ChainlinkModel] 方向冲突: 主信号={sig.direction} "
                                f"CL={cl_sig.direction} → 采用 CL 方向 市场={market.market_id}"
                            )
                            sig.direction = cl_sig.direction
                            sig.edge = cl_sig.edge
                            sig.fair_value_up = cl_sig.fair_value_up
                            sig.combined_score = cl_sig.confidence  # ★ Fix: 同步 combined_score
                            sig.strategy = "chainlink_override"
                    self._signals[market.market_id] = sig

            # ====== 阶段 2.5：GTC 生命周期管理（每轮检查已挂 GTC 单）======
            if self.order_mgr.entry_mode == "gtc" and can_trade:
                gtc_state = await self.order_mgr.manage_gtc_lifecycle(sig, market)
                if gtc_state and gtc_state.status in ("FILLED", "PARTIAL"):
                    logger.info(f"GTC 成交确认: {market.market_id[:16]}")
                    continue  # 已成交，本轮不再入场

            if not can_trade:
                continue
            if current_market is None or market.market_id != current_market.market_id:
                if sig.action == "BUY":
                    logger.info(
                        f"信号 BUY 但非当前窗口市场: {market.market_id[:16]} "
                        f"(当前={current_market.market_id[:16] if current_market else 'None'})"
                    )
                continue  # 非当前窗口市场不入场
            if sig.action != "BUY":
                # GTC 模式：即使本轮无 BUY 信号，已挂的 GTC 由上方 lifecycle 管理
                continue
            if not vpin_ok:
                logger.info(f"VPIN 拦截入场: {market.market_id[:20]}")
                continue
            if pos:
                logger.info(f"已有持仓，不加仓: {market.market_id[:16]}")
                continue
            if self.pos_mgr.is_settled(market.market_id):
                logger.info(f"已结算市场跳过: {market.market_id[:16]}")
                continue
            # GTC 模式：已有挂单则跳过（由 lifecycle 管理）
            if self.order_mgr.entry_mode == "gtc" and self.order_mgr.get_gtc_order(market.market_id):
                continue
            # FAK 冷却防重复：纯 FAK 模式 或 GTC+force_fak 高edge场景均适用
            # 否则每 4s 交易循环对同一市场重复触发 FAK（FAK 不创建持仓/GTC记录，无法被原有 guard 拦截）
            import time as _time_mod
            # OB重定价保护：fv与市场mid差异>25c说明做市商正在撤单重挂，ask侧空置
            # 此时force_fak提交必然被拒（无对手方），禁用force_fak等OB重新稳定
            _fv_mid_gap = abs((sig.fair_value_up or 0.5) - mid_up)
            _is_force_fak = (
                self.order_mgr.entry_mode == "gtc"
                and sig.edge >= self.order_mgr.fak_edge_threshold
                and _fv_mid_gap < 0.25  # fv-mid差异≥25c时OB正在重定价，禁用force_fak
            )
            if _fv_mid_gap >= 0.25:
                logger.info(
                    f"[OB重定价] force_fak已禁用 fv_up={sig.fair_value_up:.3f} mid={mid_up:.3f} "
                    f"gap={_fv_mid_gap:.3f} 市场={market.market_id[:16]}"
                )
            _will_use_fak = self.order_mgr.entry_mode == "fak" or _is_force_fak
            if _will_use_fak:
                _fak_cooldown_s = self.config["execution"].get("fak_cooldown_s", 60)
                _last_fak = self._last_fak_attempt.get(market.market_id, 0.0)
                if (_time_mod.time() - _last_fak) < _fak_cooldown_s:
                    continue

            # ====== OB恢复冷却期：防止OB刚恢复后立即入场 ======
            # 复盘（2023023）：OB降级结束5s后 FAK入场，OB数据刚恢复时不稳定，BTC反向雪崩
            import time as _time_mod2
            _ob_cooldown_s = self.config["execution"].get("ob_recovery_cooldown_s", 60)
            _last_degraded = self._last_ob_degraded.get(market.market_id, 0.0)
            _since_degraded = _time_mod2.time() - _last_degraded
            if _last_degraded > 0 and _since_degraded < _ob_cooldown_s:
                logger.info(
                    f"[OB恢复冷却] 距上次降级 {_since_degraded:.0f}s < {_ob_cooldown_s}s，"
                    f"跳过入场 市场={market.market_id[:16]}"
                )
                continue

            # ====== 方案A：流动性截止门 ======
            # T < min_entry_remaining_s 时不发起新入场单：
            #   - 早入场窗口（T=120-240s）：Displacement/Bayesian 应已挂好 GTC
            #   - T<60s 时订单簿 asks 通常已被撤完，任何新单无法成交
            #   - Chainlink 在此阶段仅验证已有 GTC 方向，不发起新单
            _min_entry_t = self.config["execution"].get("min_entry_remaining_s", 60)
            if time_remaining < _min_entry_t:
                logger.info(
                    f"[方案A] 流动性窗口关闭 T={time_remaining:.0f}s < {_min_entry_t}s，"
                    f"跳过新入场 市场={market.market_id[:16]}"
                )
                continue

            # P2: OB降级入场门槛 — 无本地OB数据时要求更高 edge，且禁止 mean_reversion
            # 复盘（2035756）：OB降级切换15min市场后以 mean_reversion+edge=0.10 入场，BTC贝叶斯翻转亏损
            if _ob_fallback_active:
                _ob_fb_min_edge = self.config["execution"].get("ob_fallback_min_edge", 0.15)
                if sig.edge < _ob_fb_min_edge:
                    logger.info(
                        f"[OB降级门槛] edge={sig.edge:.4f} < {_ob_fb_min_edge} 跳过 市场={market.market_id[:16]}"
                    )
                    continue
                if getattr(sig, "strategy", "") == "mean_reversion":
                    logger.info(
                        f"[OB降级门槛] 禁止mean_reversion入场 市场={market.market_id[:16]}"
                    )
                    continue

            # P0: lag反向拦截二次门 — 防止补充模型（Chainlink/Displacement）绕过主信号过滤
            # 复盘（2035865）：主信号被lag拦截后，DisplacementModel重新置 action=BUY 绕过拦截 → -$4.41
            _btc_chg_30s_gate = self.btc_feed.price_change_pct(30) or 0.0
            if abs(_btc_chg_30s_gate) > 0.02:
                _lag_opposes_entry = (
                    (sig.direction == "UP" and mid_up < 0.50) or
                    (sig.direction == "DOWN" and mid_up > 0.50)
                )
                if _lag_opposes_entry:
                    logger.info(
                        f"[lag拦截-最终门] {sig.direction} mid={mid_up:.3f} "
                        f"btc_30s={_btc_chg_30s_gate:+.3f}% 策略={getattr(sig,'strategy','')} "
                        f"市场={market.market_id[:16]}"
                    )
                    continue

            # 风控
            order_size = sig.kelly_size_usdc if sig.kelly_size_usdc > 0 else self.config["execution"]["order_size_usdc"]
            allowed, allowed_size, reason = self.risk_mgr.check_order(
                market.market_id, order_size
            )
            if not allowed:
                logger.info(f"风控拦截: {reason} | size=${order_size:.2f}")
                continue

            # ====== combined_score 方向矛盾检查（已移除）======
            # BUG(2026-04-21): combined_edge DOWN时恒为负值，combined_score=combined_edge
            # 故 combined_score < 0 等价于 direction == "DOWN"，封锁所有DOWN入场
            # 真正的矛盾检测应检查方向与得分符号是否一致（但由构造恒一致，无需检查）
            # conf/edge/min_entry_price 过滤已足够，此处不再重复拦截

            # ====== REST ask一致性校验：防止WS快照陈旧导致基于错误定价入场 ======
            # 复盘（2058489）：OB降级后REST补偿数据bid=0.510被用于信号mid，
            # 冷却期22s >20s通过，实际市场SELL时REST bid=0.34，差0.17。
            # 根本修复：每次入场前强制查询REST ask，与WS ask比对，偏差过大则拦截。
            # fail-open：REST查询失败时不阻断入场，避免网络抖动误杀信号。
            if not self.client.dry_run:
                _entry_token = market.token_id_up if sig.direction == "UP" else market.token_id_down
                _ws_ask = sig.ask_up if sig.direction == "UP" else sig.ask_dn
                _rest_ask_max_div = self.config["execution"].get("entry_rest_max_ask_divergence", 0.05)
                try:
                    _rest_ob = self.client.get_order_book(_entry_token)
                    _rest_asks = getattr(_rest_ob, "asks", None) or []
                    if _rest_asks:
                        _rest_ask = min(
                            (float(getattr(a, "price", 0) or 0) for a in _rest_asks
                             if float(getattr(a, "price", 0) or 0) > 0),
                            default=None
                        )
                        if _rest_ask is not None:
                            _ask_div = abs(_rest_ask - _ws_ask)
                            if _ask_div > _rest_ask_max_div:
                                logger.warning(
                                    f"[REST入场校验] WS ask={_ws_ask:.3f} REST ask={_rest_ask:.3f} "
                                    f"偏差={_ask_div:.3f} > {_rest_ask_max_div} 拦截入场 "
                                    f"{sig.direction} 市场={market.market_id[:16]}"
                                )
                                continue
                            logger.debug(
                                f"[REST入场校验] WS ask={_ws_ask:.3f} REST ask={_rest_ask:.3f} "
                                f"偏差={_ask_div:.3f} OK 市场={market.market_id[:16]}"
                            )
                except Exception as _rest_chk_e:
                    logger.debug(f"[REST入场校验] 查询失败，跳过校验: {_rest_chk_e}")

            # ====== 入场下单：根据 entry_mode 分流 ======
            # _is_force_fak / _will_use_fak 已在上方冷却检查中计算
            if self.order_mgr.entry_mode == "gtc" and not _is_force_fak:
                logger.info(
                    f">>> GTC 入场: {sig.direction} 市场={market.market_id[:16]} "
                    f"size=${allowed_size:.2f} edge={sig.edge:.4f} "
                    f"confidence={sig.confidence:.2f} score={sig.combined_score:.2f}"
                )
                await self.order_mgr.place_gtc_entry(sig, market, allowed_size)
            else:
                mode_label = "FAK(高edge)" if _is_force_fak else "FAK"
                logger.info(
                    f">>> {mode_label} 入场: {sig.direction} 市场={market.market_id[:16]} "
                    f"size=${allowed_size:.2f} kelly=${sig.kelly_size_usdc:.2f} "
                    f"edge={sig.edge:.4f} "
                    f"confidence={sig.confidence:.2f} score={sig.combined_score:.2f}"
                )
                # 记录 FAK 尝试时间（冷却防重复）
                self._last_fak_attempt[market.market_id] = _time_mod.time()
                await self.order_mgr.refresh_orders(sig, market, allowed_size)

        # 更新 TUI
        self.dashboard.update(self._balance, self._active_markets, self._signals)

    # ------------------------------------------------------------------
    # 键盘监听
    # ------------------------------------------------------------------
    async def run_keyboard_loop(self) -> None:
        """
        键盘监听循环：
          S     → 启动实盘交易（需 Y 确认）
          Q/ESC → 紧急停止
          Ctrl+C → 退出
        """
        logger = logging.getLogger(__name__)

        def _read_key_windows():
            """Windows 非阻塞键盘读取。"""
            import msvcrt
            if msvcrt.kbhit():
                return msvcrt.getch()
            return None

        def _make_unix_reader():
            """Unix 非阻塞键盘读取器。"""
            import termios, tty, select
            fd = sys.stdin.fileno()
            old = termios.tcgetattr(fd)
            tty.setcbreak(fd)

            def read():
                if select.select([sys.stdin], [], [], 0)[0]:
                    return sys.stdin.read(1).encode()
                return None

            def restore():
                termios.tcsetattr(fd, termios.TCSADRAIN, old)

            return read, restore

        # 选择平台实现
        try:
            import msvcrt
            read_key = _read_key_windows
            cleanup = lambda: None
        except ImportError:
            read_key, cleanup = _make_unix_reader()

        try:
            while self._running:
                ch = read_key()
                if ch is None:
                    await asyncio.sleep(0.1)
                    continue

                # ── 紧急停止 ──
                if ch in (b'q', b'Q', b'\x1b'):
                    if self._state in (STATE_TRADING, STATE_CONFIRMING):
                        logger.warning(f"检测到紧急停止按键: {ch!r}")
                        await self.emergency_stop()
                    elif self._state == STATE_STOPPED:
                        # 已停止状态再按 Q = 回到观察
                        self._state = STATE_OBSERVING
                        self.dashboard.emergency_stopped = False
                        self._sync_state_to_dashboard()

                # ── 启动实盘 ──
                elif ch in (b's', b'S'):
                    if self.dry_run:
                        continue  # 纸交易模式无需手动启动
                    if self._state in (STATE_OBSERVING, STATE_STOPPED):
                        self._state = STATE_CONFIRMING
                        logger.info("用户按下 [S]，等待二次确认...")
                        self._sync_state_to_dashboard()

                # ── 二次确认 ──
                elif ch in (b'y', b'Y'):
                    if self._state == STATE_CONFIRMING:
                        logger.info("用户确认 [Y]，启动实盘交易")
                        self.start_trading()

                elif ch in (b'n', b'N'):
                    if self._state == STATE_CONFIRMING:
                        logger.info("用户取消 [N]，回到观察模式")
                        self._state = STATE_OBSERVING
                        self._sync_state_to_dashboard()

        finally:
            cleanup()

    async def run(self) -> None:
        """主入口：并发运行所有循环（含键盘监听）。"""
        await self.start()

        try:
            await asyncio.gather(
                self.run_scan_loop(),
                self.run_trading_loop(),
                self.run_keyboard_loop(),
            )
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()


async def async_main(config_path: str) -> None:
    config = load_config(config_path)
    setup_logging(config["logging"].get("level", "INFO"))

    engine = TradingEngine(config)

    # 注册 Ctrl+C 信号处理
    loop = asyncio.get_running_loop()

    def _shutdown():
        for task in asyncio.all_tasks(loop):
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _shutdown)
        except NotImplementedError:
            pass

    try:
        await engine.run()
    except (KeyboardInterrupt, asyncio.CancelledError):
        await engine.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Polymarket BTC 量化交易系统")
    parser.add_argument(
        "--config",
        default="config/config.yaml",
        help="配置文件路径（默认: config/config.yaml）",
    )
    args = parser.parse_args()

    try:
        asyncio.run(async_main(args.config))
    except KeyboardInterrupt:
        print("\n已退出")
        sys.exit(0)


if __name__ == "__main__":
    main()
