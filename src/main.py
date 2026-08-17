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
import fcntl
import logging
import os
import signal
import sys
import time
from collections import deque
from pathlib import Path

import yaml
from dotenv import load_dotenv

from datetime import datetime, timedelta, timezone
from typing import Optional

from src.client.polymarket import PolymarketClient
from src.data.btc_feed import BtcFeed
from src.data.chainlink_feed import ChainlinkFeed
from src.data.orderbook import OrderbookManager
from src.data.sharded_orderbook import ShardedOrderbookManager
from src.data.ob_recorder import OrderBookRecorder
from src.risk.entry_gates import EntryGateContext, GateConfig, check_all_gates, reset_edge_persistence
from src.discovery.market_scanner import Market, MarketScanner
from src.execution.order_manager import OrderManager
from src.execution.position_manager import PositionManager
from src.risk.risk_manager import RiskManager
from src.strategy.arbitrage import ArbitrageDetector
from src.strategy.async_arb_v2 import AsyncArbDetector
from src.execution.async_arb_executor import AsyncArbExecutor
from src.strategy.signal import Signal, SignalAggregator
from src.ui.dashboard import Dashboard, LogBuffer
from src.monitoring.network_monitor import NetworkMonitor

load_dotenv()


_log_buffer = LogBuffer(maxlen=30)


# 进程级文件锁句柄：必须保持全局引用，否则被 GC 关闭 fd → 锁释放 → 失去单例保护
_singleton_lock_fh = None


def acquire_singleton_lock(lock_path: str = "logs/quant_poly.lock") -> None:
    """单例守卫：用 flock 独占锁防止同一台机器双开 src.main。

    6-08 事故根因：手动 tmux session 与 cron 拉起的实例并行跑了 2 天，
    共享 trades.csv / system.log / state 文件。flock 在进程退出时由内核
    自动释放，不留 stale pidfile；cron 重启前 start.sh 会先强制清场，
    所以此锁只拦截"已有实例运行时的误双开"，不会阻塞权威重启。
    """
    global _singleton_lock_fh
    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        sys.stderr.write(
            f"[单例守卫] 已有 src.main 实例持有 {lock_path}，拒绝启动以防双开。\n"
            f"如需强制启动，先 kill 旧 python 进程（comm=python）再重试。\n"
        )
        sys.exit(1)
    fh.write(str(os.getpid()))
    fh.flush()
    _singleton_lock_fh = fh  # 保持引用至进程结束


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler("logs/system.log", encoding="utf-8"),
            _log_buffer,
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
        # OB 管理器：分片版（May04，多 WS 连接降低 INVALID 影响范围）
        # 单条 WS 订阅成功率仅 36%；分 N 条独立连接，单 INVALID 仅毁 1/N
        # 关闭分片：config.data.ob_shards = 1（等价 OrderbookManager 行为）
        _ob_shards = int(config.get("data", {}).get("ob_shards", 4))
        _rest_prefilter = bool(config.get("data", {}).get("ob_rest_prefilter", True))
        if _ob_shards > 1:
            self.ob_manager = ShardedOrderbookManager(num_shards=_ob_shards, rest_prefilter=_rest_prefilter)
        else:
            self.ob_manager = OrderbookManager()
            self.ob_manager.rest_prefilter_enabled = _rest_prefilter
        self.scanner = MarketScanner(config)
        # L2 OB 录制器（Sprint 1 S1.2）— 异步背景任务，不阻塞主流程
        # 默认 0.5s 采样 × 10 levels × 双侧，5s batch flush 到 SQLite
        self.ob_recorder = OrderBookRecorder(
            ob_manager=self.ob_manager,
            market_resolver=self._token_to_market_id,
            sample_interval_s=config.get("data", {}).get("ob_record_interval_s", 0.5),
            n_levels=config.get("data", {}).get("ob_record_levels", 10),
        )
        # 入场否决门系统（P0+P1，Homerun-inspired，2026-05-04）
        # 11 个 gates，在 risk_mgr 之后、order placement 之前过滤入场
        # 拒绝写入 logs/gate_rejections.sqlite 供离线分析（option B）
        _gate_cfg = GateConfig.from_dict(config.get("entry_gates", {}))
        self.gate_ctx = EntryGateContext(config=_gate_cfg)
        self.poly_client = PolymarketClient(config)
        self.poly_client.set_ob_manager(self.ob_manager)  # dry-run 订单簿深度检查
        self.pos_mgr = PositionManager(config)
        self.pos_mgr.set_balance_provider(lambda: self._balance)  # 6-20: Discord 推送显示交易后余额(缓存, 30s刷新)
        self.order_mgr = OrderManager(config, self.poly_client, self.pos_mgr, self.ob_manager)
        self.risk_mgr = RiskManager(
            config,
            self.pos_mgr,
            order_manager=self.order_mgr,
            balance_func=lambda: self._balance,
        )
        # 反向注入 risk_mgr 给 order_mgr 以读 HTS 实验额度/per_trade
        self.order_mgr.risk_mgr = self.risk_mgr
        self.signal_agg = SignalAggregator(config)
        self.arb_detector = ArbitrageDetector(config)
        # ARB 执行去重缓存（market_id → last_exec_ts）
        self._arb_last_exec: dict[str, float] = {}

        # === Async ARB v2（May05 替代旧 ARB）===
        # 决策层：扫描入场机会；执行层：lifecycle 推进。详见 src/strategy/async_arb_v2.py
        self.async_arb_detector = AsyncArbDetector(config)
        self.async_arb_executor = AsyncArbExecutor(
            config, self.poly_client, self.pos_mgr, self.ob_manager,
        )

        # Chainlink 链上喂价（狙击防御 + 信号模型）
        defense_cfg = config.get("strategy", {}).get("sniper_defense", {})
        cl_poll = defense_cfg.get("chainlink_poll_interval_s", 10)
        self.chainlink_feed = ChainlinkFeed(config, poll_interval_s=cl_poll)
        self.signal_agg.set_chainlink_feed(self.chainlink_feed)

        # 滞后狙击配置(7-12): 启动时缓存一次(review#5)。运行中改 exclusive 需重启(review#2)。
        self._lag_cfg = config.get("lag_sniper", {}) or {}
        self._lag_ask_hist: dict = {}  # 8-11 闸A数据源: market_id -> deque[(ts, ask_up, ask_down)]

        # LSTM v4 Fusion (May 12 Phase 0 — docs/lstm_fusion_design.md)
        _lstm_cfg = config["strategy"].get("lstm_filter", {})
        self.feature_buffer = None
        self.lstm_filter = None
        self.lstm_ensemble = None
        if _lstm_cfg.get("enabled", False):
            try:
                from src.ml.lstm_inference import LSTMSignalFilter, LSTMEnsembleFilter
                from src.data.feature_buffer import FeatureBuffer
                self.lstm_filter = LSTMSignalFilter(
                    model_path=_lstm_cfg["model_path"],
                    scaler_path=_lstm_cfg["scaler_path"],
                    meta_path=_lstm_cfg["meta_path"],
                )
                if self.lstm_filter.ready:
                    self.feature_buffer = FeatureBuffer(
                        lookback=int(_lstm_cfg.get("lookback", 120)),
                        sample_interval_s=float(_lstm_cfg.get("sample_interval_s", 0.5)),
                    )
                    # Ensemble consensus filter (May 22 D1)
                    _ens_cfg = _lstm_cfg.get("ensemble", {})
                    if _ens_cfg.get("enabled", False):
                        _specs = _ens_cfg.get("models", [])
                        if _specs:
                            self.lstm_ensemble = LSTMEnsembleFilter(_specs)
                            if not self.lstm_ensemble.ready:
                                self.lstm_ensemble = None
                else:
                    self.lstm_filter = None
            except Exception as _lstm_init_err:
                logging.getLogger(__name__).warning(
                    f"[LSTM] 初始化失败 fallback 关闭: {_lstm_init_err}"
                )
                self.lstm_filter = None
                self.feature_buffer = None
                self.lstm_ensemble = None
        self.signal_agg.set_lstm_filter(self.lstm_filter, self.feature_buffer)
        if self.lstm_ensemble is not None:
            self.signal_agg.set_lstm_ensemble(self.lstm_ensemble,
                                              int(_lstm_cfg.get("ensemble", {}).get("consensus_min", 999)))

        # 模型注册中心（多模型并行架构）
        from src.strategy.model_registry import ModelRegistry
        self.model_registry = ModelRegistry(config)
        self.model_registry.set_chainlink_feed(self.chainlink_feed)

        self.net_mon = NetworkMonitor()
        self.net_mon.btc_feed = self.btc_feed
        self.net_mon.ob_manager = self.ob_manager

        self.dashboard = Dashboard(
            self.btc_feed, self.pos_mgr, self.order_mgr, self.dry_run, _log_buffer,
            net_mon=self.net_mon,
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

        # OB等待追踪：market_id → 首次发现无OB的时间戳（用于超时判断）
        self._ob_no_data_since: dict[str, float] = {}

        # Q2: 日内停机 TUI 通知标记（防止重复 set_state）
        self._daily_stopped_notified = False

        # 交易状态机
        if self.dry_run:
            self._state = STATE_TRADING  # 纸交易直接进入交易状态
        else:
            self._state = STATE_OBSERVING  # 实盘默认观察模式，需手动启动

    def _token_to_market_id(self, token_id: str) -> str:
        """OB recorder 用的反查：token_id → market_id（找不到返回空字符串）。"""
        try:
            for mid, m in self.scanner._markets.items():
                if m.token_id_up == token_id or m.token_id_down == token_id:
                    return mid
        except Exception:
            pass
        return ""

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

        # 启动时持仓对账（task #15）：positions.json vs 链上 token_balance
        # 防"重启后 stale state"：前次会话 GTC 真成交但 record_sell 漏记导致
        # positions.json 多于链上，重启后系统按 stale shares 操作出错
        # 注：此时 ob_manager 尚未启动，bid 不可用，fallback 用 avg_price × 0.95
        if not self.dry_run:
            try:
                self.pos_mgr.reconcile_with_chain(self.poly_client, ob_manager=None)
            except Exception as e:
                logging.getLogger(__name__).warning(f"启动持仓对账失败（不影响启动）: {e}")

        # 启动数据源
        await self.btc_feed.start()
        await self.ob_manager.start()
        await self.chainlink_feed.start()
        # L2 OB 录制器启动（数据源就绪后）
        await self.ob_recorder.start()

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

        # 关闭网络监控
        await self.net_mon.stop()

        # 关闭 L2 OB 录制（先停录制，flush 缓冲到 SQLite）
        try:
            await self.ob_recorder.stop()
        except Exception as e:
            logging.getLogger(__name__).warning(f"OB 录制器停止异常: {e}")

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
        # 方式3 已触发结算的市场 ID，防止重启前重复创建后台任务
        _method3_triggered: set[str] = set()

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
                        if getattr(m, "asset", "btc") != "btc":
                            continue  # 7-12: ETH等仅录制市场不注入BTC开盘价(会污染start_price)
                        window_start = m.resolution_time - timedelta(
                            seconds=m.interval_minutes * 60
                        )
                        if window_start <= now:
                            # 优先：历史价格中最接近 window_start 的 Chainlink 价格
                            # 8-12 基准卫生: 容差从 30s 收紧到 3s——复盘 3471824 锁在窗口起点后
                            # 4s 的尖峰顶($63,998 偏差$75)，位移类模型全窗口被系统性误导。
                            # 容差内无 tick = 基准不可验证 → 标记污染，该市场禁入场
                            ws_ts = window_start.timestamp()
                            _lock_tol = self.config["execution"].get("baseline_lock_max_delay_s", 3.0)
                            cl_at_open = self.chainlink_feed.get_price_at(ws_ts, max_delta_s=_lock_tol)
                            if cl_at_open is not None:
                                self.scanner.set_start_price(
                                    m.market_id, cl_at_open, source="chainlink"
                                )
                            else:
                                # 基准不可验证：标记污染；价格仍写入供展示，但禁止入场
                                if not m.start_price_dirty:
                                    m.start_price_dirty = True
                                    logger.warning(
                                        f"[基准污染] {m.market_id[:16]} 窗口起点±{_lock_tol:.0f}s内无CL价格，"
                                        f"开盘基准不可验证，该市场禁止入场"
                                    )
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
                early_window = []   # 已开窗但 <60s，预注册供 REST 补偿提前抓取
                for m in sorted(markets, key=lambda m: m.resolution_time):
                    if m.seconds_remaining <= 0:
                        continue
                    window_start = m.resolution_time - timedelta(
                        seconds=m.interval_minutes * 60
                    )
                    if window_start <= now_dt:
                        # 开窗后至少等 90s 再订阅：Polymarket CLOB token 需要约 60-90s 才在 WS 上激活
                        # 过早订阅会收到 INVALID OPERATION，导致 WS 重连死循环
                        # 实测 60s 仍触发 INVALID（日志 2026-05-01 17:36:02），改为 90s
                        time_since_open = (now_dt - window_start).total_seconds()
                        if time_since_open >= 90:
                            eligible.append(m)
                        else:
                            early_window.append(m)
                # 早期开窗市场：预注册 token 让 REST 补偿轮询提前拉取快照（不触发 WS 订阅）
                if early_window:
                    early_ids = []
                    for m in early_window:
                        early_ids.extend([m.token_id_up, m.token_id_down])
                    self.ob_manager.pre_register_for_rest(early_ids)
                all_token_ids = []
                for m in eligible:
                    all_token_ids.extend([m.token_id_up, m.token_id_down])
                # cleanup_stale 使用全部活跃 token（包括早期开窗），避免误清理预注册数据
                all_active_ids = all_token_ids + (early_ids if early_window else [])
                if all_token_ids:
                    await self.ob_manager.subscribe(all_token_ids)
                self.ob_manager.cleanup_stale(set(all_active_ids))

                # May09 OB stale 修复：登记每个 token 的 market resolution time，
                # 让 ShardedOrderbookManager._expiry_cleanup_loop 在过期后主动移除，
                # 防 Polymarket WS 因订阅已结算 token 反复发 INVALID OPERATION 毒化连接
                if hasattr(self.ob_manager, "register_token_expiry"):
                    import time as _t_exp
                    _now_exp = _t_exp.time()
                    for m in eligible:
                        _exp_ts = _now_exp + max(m.seconds_remaining, 0.0)
                        self.ob_manager.register_token_expiry(m.token_id_up, _exp_ts)
                        self.ob_manager.register_token_expiry(m.token_id_down, _exp_ts)
                    if early_window:
                        for m in early_window:
                            _exp_ts = _now_exp + max(m.seconds_remaining, 0.0)
                            self.ob_manager.register_token_expiry(m.token_id_up, _exp_ts)
                            self.ob_manager.register_token_expiry(m.token_id_down, _exp_ts)

                # LSTM v4 Fusion — 每市场推一次 OB 快照到 feature_buffer（节流到 0.5s）
                if self.feature_buffer is not None:
                    import time as _t_fb
                    _now_fb = _t_fb.time()
                    for m in eligible:
                        try:
                            self.feature_buffer.push(
                                m.market_id, self.ob_manager,
                                m.token_id_up, m.token_id_down, _now_fb,
                            )
                        except Exception as _fb_err:
                            logger.debug(f"[feature_buffer] push 异常: {_fb_err}")
                    # 清理已结算市场避免内存泄漏
                    self.feature_buffer.cleanup({m.market_id for m in eligible})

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

                # 方式3：slug 时间戳过期的持仓 → 会话内结算补偿
                # 防止会话内部分卖出残余仓位永久阻塞风控（不依赖重启）
                for mid in self.pos_mgr.get_expired_position_ids(time.time()):
                    if mid in _method3_triggered:
                        continue
                    _method3_triggered.add(mid)
                    _pos = self.pos_mgr.get_position(mid)
                    logger.warning(
                        f"会话内过期持仓(方式3): 市场={mid[:20]} "
                        f"shares={_pos.shares:.4f} slug={_pos.slug} — 触发结算"
                    )
                    await self._settle_expired_market_async(mid, btc_now)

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
            await self._apply_gamma_settlement(market_id, outcome)
            return
        # Gamma 未就绪（closed=False，结算写入延迟约 20-60s）→ 后台重试，不阻塞 扫描循环
        # 复盘根因：市场关闭后 ~26s 才检测到，此时 Gamma 未更新，fallback Chainlink 当前价
        # 与链上结算时刻（T=0）价格不同，导致 3 笔 UP 仓位被误判为 WIN（实为 LOSS）
        # 8-10: 防并发守卫 — 扫描循环每轮都会再触发本方法，不加守卫会堆出多条并行重试链
        if not hasattr(self, "_settle_retry_inflight"):
            self._settle_retry_inflight: set = set()
        if market_id in self._settle_retry_inflight:
            return
        self._settle_retry_inflight.add(market_id)
        logger.info(f"Gamma 未就绪，启动后台重试: 市场={market_id[:20]}")
        asyncio.create_task(self._settle_with_gamma_retry(market_id, btc_now))

    def _settle_via_chain_balance(self, market_id: str, outcome: str):
        """链上 token balance 仲裁：查 UP/DOWN 双 token 余额，按 outcome 计算真实兑现。

        May05 #2154087 fix（Bug 3）：解决合并持仓中 token_id 字段为合成字符串
        （如 "ARB:up_id+dn_id"）导致 record_settlement 无法按真实 token 兑现的问题。
        通过 market_id → market 对象 → token_id_up/token_id_down 查双链上余额。

        Returns:
            (won: bool, actual_pnl: float, actual_recovered: float) 或 None（失败/不可用）
        """
        logger = logging.getLogger(__name__)
        try:
            market = self.scanner.get_market(market_id)
            if market is None:
                return None
            up_token = getattr(market, "token_id_up", None)
            dn_token = getattr(market, "token_id_down", None)
            if not up_token or not dn_token:
                return None
            up_bal = self.poly_client.get_token_balance(up_token)
            dn_bal = self.poly_client.get_token_balance(dn_token)
            # get_token_balance 失败返回 -1.0；任一失败 → 放弃链上仲裁走 fallback
            if up_bal is None or dn_bal is None or up_bal < 0 or dn_bal < 0:
                logger.warning(
                    f"[SETTLE_CHAIN] token 余额查询失败，跳过链上仲裁 市场={market_id[:20]} "
                    f"up_bal={up_bal} dn_bal={dn_bal}"
                )
                return None
            # 结算时刻：UP win → UP token = $1, DOWN = $0；反之亦然
            up_settle = 1.0 if outcome == "UP" else 0.0
            dn_settle = 1.0 if outcome == "DOWN" else 0.0
            actual_recovered = up_bal * up_settle + dn_bal * dn_settle
            pos = self.pos_mgr.get_position(market_id)
            if pos is None:
                return None
            actual_pnl = actual_recovered - pos.cost
            won = actual_pnl > 0
            # 与系统记账对账：差距大时报警
            # ARB_V2: 双腿对冲 won=True；ARB_V2_LEG_FAILED: expensive 单腿，结算时按链上 token 余额仲裁
            system_recovered = pos.shares * (
                1.0
                if (
                    pos.direction == outcome
                    or pos.direction == "ARB"
                    or pos.direction == "ARB_V2"
                    or (pos.direction == "ARB_UP_LEG" and outcome == "UP")
                    or (pos.direction == "ARB_DOWN_LEG" and outcome == "DOWN")
                )
                else 0.0
            )
            divergence = abs(actual_recovered - system_recovered)
            if divergence > 1.0:
                logger.error(
                    f"🚨 SETTLE_CHAIN_DIVERGE 市场={market_id[:20]} "
                    f"系统兑现=${system_recovered:.2f} 链上=${actual_recovered:.2f} "
                    f"差=${divergence:.2f} (UP_bal={up_bal:.2f} DN_bal={dn_bal:.2f}) "
                    f"持仓 direction={pos.direction} shares={pos.shares:.0f}"
                )
            else:
                logger.debug(
                    f"[SETTLE_CHAIN] 市场={market_id[:20]} "
                    f"链上对账一致 (差=${divergence:.2f})"
                )
            return (won, actual_pnl, actual_recovered)
        except Exception as e:
            logger.warning(f"[SETTLE_CHAIN] 链上结算查询失败 市场={market_id[:20]}: {e}")
            return None

    async def _apply_gamma_settlement(self, market_id: str, outcome: str) -> None:
        """应用 Gamma 权威结算结果（可从多处调用）。8-10: 改 async——原同步版内
        cancel_market_orders 无 await 从未执行，结算清理空转致 _active_orders 泄漏、
        风控槽位只增不减锁死全部入场（8-10 复盘 3447089/3448744 实证）"""
        logger = logging.getLogger(__name__)
        pos = self.pos_mgr.get_position(market_id)
        if pos is None or self.pos_mgr.is_settled(market_id):
            return
        # ARB 结算（May05）:
        # - "ARB" 双腿对冲总是赢 won=True
        # - "ARB_UP_LEG" 单腿赌 UP，仅 outcome==UP 赢
        # - "ARB_DOWN_LEG" 单腿赌 DOWN，仅 outcome==DOWN 赢
        # - "ARB_V2" async hedge 双腿成功 → 总是赢（双腿对冲 1.0 兑现）
        # - "ARB_V2_LEG_FAILED" expensive 单腿持仓 → 链上仲裁推断 won（按 token 实际兑现）
        if pos.direction == "ARB":
            won = True
        elif pos.direction == "ARB_V2":
            won = True
        elif pos.direction == "ARB_V2_LEG_FAILED":
            # 单腿持仓 expensive leg → 按 token_id 推断方向：
            # - token == market.token_id_up → 押 UP，outcome="UP" 时赢
            # - token == market.token_id_down → 押 DOWN，outcome="DOWN" 时赢
            # _settle_via_chain_balance 链上仲裁会覆盖此处推断
            _market_for_arb = self.scanner.get_market(market_id)
            if _market_for_arb is not None and pos.token_id == _market_for_arb.token_id_up:
                won = (outcome == "UP")
            elif _market_for_arb is not None and pos.token_id == _market_for_arb.token_id_down:
                won = (outcome == "DOWN")
            else:
                won = False  # 找不到 market 对象时保守判 LOSS
        elif pos.direction == "ARB_UP_LEG":
            won = (outcome == "UP")
        elif pos.direction == "ARB_DOWN_LEG":
            won = (outcome == "DOWN")
        else:
            won = (pos.direction == outcome)
        # 6-21/6-24 fix: 方向仓(UP/DOWN)与 dry-run 一律按 outcome 结算, 不走链上 token 余额仲裁。
        #   - dry-run: 无真实 token, 链上查 0 → 误判全 LOSS(30/30 真因)。
        #   - 实盘方向仓(6-24 发现): Polymarket 结算时自动把赢单 token 兑现成 USDC →
        #     结算检查时 token 余额=0 → 链上仲裁把"赢了已兑现"误判成"亏"(SETTLE_CHAIN_DIVERGE,
        #     把 2 赢单记成亏)。token 余额无法区分"亏"vs"赢了已兑现", 对方向仓不可靠。
        #   outcome(Gamma/Chainlink)才是赢亏权威。赢=兑现 shares×$1(已自动到 USDC), 输=$0。
        #   链上仲裁仅保留给 ARB 合成持仓(其 market_value 公式不准, 需 token 仲裁)。
        if self.dry_run or pos.direction in ("UP", "DOWN"):
            _shares = float(getattr(pos, "shares", 0.0) or 0.0)
            _fee = float(getattr(pos, "entry_fee", 0.0) or 0.0)
            sim_recovered = _shares if won else 0.0
            sim_pnl = sim_recovered - pos.cost - _fee
            self.pos_mgr.record_settlement(
                market_id, won,
                actual_pnl_override=sim_pnl,
                actual_recovered_override=sim_recovered,
            )
            await self.order_mgr.cancel_market_orders(market_id)
            if not won:
                self.risk_mgr.record_loss()        # 6-24补: 连亏缩量/日亏计数(原directional分支漏)
            else:
                self.risk_mgr.record_win()         # 7-12(review二审): Gamma主路径结算赢重置连亏(原只增不减)
            try:
                self.gate_ctx.record_outcome(won=won)  # 7-12: 熔断计数覆盖HTS/狙击(Gamma主路径)
            except Exception as _g_e:
                logger.warning(f"[结算] gate_ctx.record_outcome 异常: {_g_e}")
            self.model_registry.record_outcome(market_id, outcome)  # 6-24补: 模型outcome反馈(原漏)
            logger.info(
                f"[结算-outcome] {pos.direction} vs outcome={outcome} won={won} "
                f"pnl={sim_pnl:+.2f} ({'dry' if self.dry_run else 'live'}) 市场={market_id[:20]}"
            )
            return

        # ★ Bug 3 fix（May05 #2154087）：ARB 合成持仓走链上 token balance 仲裁
        chain_result = self._settle_via_chain_balance(market_id, outcome)
        if chain_result is not None:
            chain_won, chain_pnl, chain_recovered = chain_result
            self.pos_mgr.record_settlement(
                market_id,
                chain_won,
                actual_pnl_override=chain_pnl,
                actual_recovered_override=chain_recovered,
            )
            won = chain_won  # 用链上结果覆盖 won，下方 record_loss / log 一致
        else:
            self.pos_mgr.record_settlement(market_id, won)
        await self.order_mgr.cancel_market_orders(market_id)
        if not won:
            self.risk_mgr.record_loss()
        else:
            self.risk_mgr.record_win()   # 7-12(review二审): Gamma主路径结算赢重置连亏
        try:
            self.gate_ctx.record_outcome(won=won)  # 7-12: 熔断计数覆盖HTS/狙击(Gamma主路径)
        except Exception as _g_e:
            logger.warning(f"[结算] gate_ctx.record_outcome 异常: {_g_e}")
        self.model_registry.record_outcome(market_id, outcome)
        logger.info(
            f"自动结算(Gamma): 市场={market_id[:20]} 结果={outcome} | "
            f"我方={pos.direction} {'✓ WIN' if won else '✗ LOSS'} "
            f"P&L=${pos.market_value - pos.cost:+.2f}"
        )

    async def _settle_with_gamma_retry(self, market_id: str, btc_now: Optional[float]) -> None:
        """后台重试 Gamma 结算，默认 10 次×60s；全部失败后 fallback Chainlink 推断并入待对账队列。"""
        logger = logging.getLogger(__name__)
        # 8-10: 重试窗口 4×30s(120s)→10×60s。实证 Gamma 结算后 2-3 分钟内才标 closed，
        # 120s 窗口不够 → 全走 CL 推断兜底，8-09 六笔判反 2 笔虚增 P&L ~$40。
        _st_cfg = self.config.get("execution", {}).get("settlement", {})
        attempts = int(_st_cfg.get("gamma_retry_attempts", 10))
        interval_s = float(_st_cfg.get("gamma_retry_interval_s", 60))
        try:
            for attempt in range(attempts):
                await asyncio.sleep(interval_s)
                if self.pos_mgr.is_settled(market_id):
                    return  # 已被其他路径结算，跳出
                try:
                    outcome = await self.scanner.fetch_resolved_outcome(market_id)
                except Exception:
                    outcome = None
                if outcome in ("UP", "DOWN"):
                    logger.info(f"Gamma 重试成功({attempt + 1}/{attempts}): 市场={market_id[:20]} 结果={outcome}")
                    await self._apply_gamma_settlement(market_id, outcome)
                    return
                logger.info(f"Gamma 第{attempt + 1}/{attempts}次重试未就绪: 市场={market_id[:20]}")
            # 重试用完 → fallback Chainlink 推断（非权威，入待对账队列等 Gamma 纠错）
            if not self.pos_mgr.is_settled(market_id):
                logger.warning(
                    f"Gamma 重试耗尽({attempts}×{interval_s:.0f}s)，fallback Chainlink(待对账): 市场={market_id[:20]}"
                )
                await self._settle_expired_market(market_id, btc_now, estimated=True)
        except Exception as e:
            logger.error(f"结算重试任务异常: 市场={market_id[:20]} 错误={e}", exc_info=True)
        finally:
            self._settle_retry_inflight.discard(market_id)
        # 绝对兜底：无论上方是否异常，只要持仓还在就强制清零，防止永久阻塞风控
        if not self.pos_mgr.is_settled(market_id):
            logger.warning(f"结算兜底(强制LOSS): 市场={market_id[:20]} — Gamma/Chainlink均失败，防永久阻塞")
            self.pos_mgr.record_settlement(market_id, False, source="estimated")
            await self.order_mgr.cancel_market_orders(market_id)

    async def _settle_expired_market(self, market_id: str, btc_now: Optional[float],
                                     estimated: bool = False) -> None:
        """
        市场从扫描中消失 → 已结算。
        优先使用 Chainlink 喂价判定胜负（与 Polymarket 链上结算一致），
        Chainlink 不可用时 fallback 到交易所价格。

        estimated=True（8-10）: 调用方为 CL 推断兜底路径（非权威），结算记入
        待对账队列，后续由 run_settlement_reconcile_loop 用 Gamma outcome 纠错。
        """
        logger = logging.getLogger(__name__)
        _est_src = "estimated" if estimated else ""
        pos = self.pos_mgr.get_position(market_id)
        if pos is None:
            return  # 该市场没有持仓，无需结算

        # 获取该市场的开盘价
        cached_market = self.scanner.get_market(market_id)
        if cached_market is None or cached_market.start_price <= 0:
            logger.warning(f"结算: 市场 {market_id[:20]} 无开盘价，强制结算为LOSS防永久阻塞")
            self.pos_mgr.record_settlement(market_id, False, source=_est_src)
            await self.order_mgr.cancel_market_orders(market_id)
            return

        start_price = cached_market.start_price
        if btc_now is None or btc_now <= 0:
            logger.warning(f"结算: 市场 {market_id[:20]} 无当前BTC价格，强制结算为LOSS防永久阻塞")
            self.pos_mgr.record_settlement(market_id, False, source=_est_src)
            await self.order_mgr.cancel_market_orders(market_id)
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

        # 判定我们的持仓是否赢了（May05 扩展 ARB 单腿）
        # 方向性持仓: UP / DOWN
        # 套利合成持仓: ARB（双腿对冲，总是赢）
        # 套利单腿持仓: ARB_UP_LEG（仅 UP 赢）/ ARB_DOWN_LEG（仅 DOWN 赢）
        # async ARB v2 双腿: ARB_V2（双腿对冲，总是赢）
        # async ARB v2 单腿失败: ARB_V2_LEG_FAILED（链上仲裁覆盖 won；fallback 保守 LOSS）
        if pos.direction == "ARB":
            won = True  # 双腿对冲总有一腿赢
        elif pos.direction == "ARB_V2":
            won = True  # async hedge 双腿对冲必赢
        elif pos.direction == "ARB_V2_LEG_FAILED":
            # 单腿 expensive leg 按 token_id 推断方向
            _market_for_arb = self.scanner.get_market(market_id)
            if _market_for_arb is not None and pos.token_id == _market_for_arb.token_id_up:
                won = (winning_direction == "UP")
            elif _market_for_arb is not None and pos.token_id == _market_for_arb.token_id_down:
                won = (winning_direction == "DOWN")
            else:
                won = False  # fallback 保守 LOSS
        elif pos.direction == "ARB_UP_LEG":
            won = up_wins
        elif pos.direction == "ARB_DOWN_LEG":
            won = not up_wins
        else:
            won = (pos.direction == winning_direction)

        # 6-24 fix: 方向仓(UP/DOWN)与dry-run按 outcome 结算, 不走链上 token 仲裁。
        # (赢单结算时已被Polymarket自动兑现成USDC→token余额0→链上仲裁误判"亏", SETTLE_CHAIN_DIVERGE把赢记成亏)
        # outcome(winning_direction)才是权威。链上仲裁仅留给ARB合成持仓。
        if self.dry_run or pos.direction in ("UP", "DOWN"):
            _shares = float(getattr(pos, "shares", 0.0) or 0.0)
            _fee = float(getattr(pos, "entry_fee", 0.0) or 0.0)
            recovered = _shares if won else 0.0
            pnl = recovered - pos.cost - _fee
            self.pos_mgr.record_settlement(
                market_id, won,
                actual_pnl_override=pnl,
                actual_recovered_override=recovered,
                source=_est_src,
            )
        else:
            # ARB 合成持仓: 链上 token balance 仲裁（Bug 3 fix, May05 #2154087）
            chain_result = self._settle_via_chain_balance(market_id, winning_direction)
            if chain_result is not None:
                chain_won, chain_pnl, chain_recovered = chain_result
                self.pos_mgr.record_settlement(
                    market_id,
                    chain_won,
                    actual_pnl_override=chain_pnl,
                    actual_recovered_override=chain_recovered,
                )
                won = chain_won
            else:
                self.pos_mgr.record_settlement(market_id, won, source=_est_src)
        # 结算后清理该市场的挂单，防止风控仍计数
        await self.order_mgr.cancel_market_orders(market_id)
        # 结算亏损也计入日内亏损限制
        if not won:
            self.risk_mgr.record_loss()
        else:
            # 7-12 修(review#3连带): 结算赢也重置连亏计数。原仅SELL路径record_win,
            # HTS书(含lag_sniper)连亏计数只增不减 → "连续亏损"实为"累计亏损", 缩量被虚假触发。
            self.risk_mgr.record_win()
        try:
            # 7-12 (review#3): 熔断计数覆盖HTS/狙击结算(原仅SELL路径调用, HTS单对熔断隐形)
            self.gate_ctx.record_outcome(won=won)
        except Exception as _g_e:
            logger.warning(f"[结算] gate_ctx.record_outcome 异常: {_g_e}")
        logger.info(
            f"自动结算: 市场={market_id[:20]} "
            f"开盘价=${start_price:,.2f} 结算价=${settle_price:,.2f}({settle_source}) "
            f"结果={winning_direction} wins | "
            f"我方={pos.direction} {'✓ WIN' if won else '✗ LOSS'} "
            f"P&L=${pos.market_value - pos.cost:+.2f}"
        )

    async def run_settlement_reconcile_loop(self) -> None:
        """8-10: 结算对账纠错循环 — CL 推断兜底结算(estimated)后定期查 Gamma 权威 outcome。

        判反则纠错（改写 trades.csv SETTLE 行 + 调整累计 P&L/胜负计数）；
        超过 reconcile_max_age_h 仍不 closed 则放弃对账（仅日志告警）。
        背景：8-09 六笔结算全走 CL 兜底，判反 2 笔虚增 P&L ~$40。
        """
        logger = logging.getLogger(__name__)
        _st_cfg = self.config.get("execution", {}).get("settlement", {})
        interval_s = float(_st_cfg.get("reconcile_interval_s", 300))
        max_age_h = float(_st_cfg.get("reconcile_max_age_h", 24))
        logger.info(f"[结算对账] 循环启动: 每{interval_s:.0f}s 查Gamma, 超{max_age_h:.0f}h放弃")
        while True:
            try:
                await asyncio.sleep(interval_s)
                pending = self.pos_mgr.pending_reconcile_items()
                if not pending:
                    continue
                now_ts = time.time()
                for mid, item in pending.items():
                    try:
                        age_s = now_ts - datetime.fromisoformat(item["ts"]).timestamp()
                    except Exception:
                        age_s = 0.0
                    if age_s > max_age_h * 3600:
                        logger.warning(
                            f"[结算对账] Gamma 超{max_age_h:.0f}h未closed，放弃对账: 市场={mid[:20]}"
                        )
                        self.pos_mgr.drop_pending_reconcile(mid)
                        continue
                    try:
                        outcome = await self.scanner.fetch_resolved_outcome(mid)
                    except Exception:
                        continue
                    if outcome not in ("UP", "DOWN"):
                        continue  # 仍未 closed，下轮再查
                    direction = item.get("direction", "")
                    if direction in ("UP", "DOWN"):
                        correct_won = (direction == outcome)
                    elif direction == "ARB_UP_LEG":
                        correct_won = (outcome == "UP")
                    elif direction == "ARB_DOWN_LEG":
                        correct_won = (outcome == "DOWN")
                    elif direction in ("ARB", "ARB_V2"):
                        correct_won = True  # 双腿对冲总有一腿赢
                    else:
                        # ARB_V2_LEG_FAILED 等无法映射腿方向 → 放弃对账
                        logger.warning(f"[结算对账] 无法映射方向 {direction}，放弃: 市场={mid[:20]}")
                        self.pos_mgr.drop_pending_reconcile(mid)
                        continue
                    # 8-17修C: 启动残余仓位补记路径——无原SETTLE行，新增而非纠错
                    if item.get("missing_settle"):
                        self.pos_mgr.write_missing_settlement(mid, correct_won)
                    else:
                        self.pos_mgr.correct_settlement(mid, correct_won)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[结算对账] 循环异常: {e}")

    async def run_feature_push_loop(self) -> None:
        """LSTM v4 feature buffer 专用高频喂样循环（May 12 修复）。

        训练用 0.5s 采样，scan_loop 10s 太慢，trading_loop 5s 也不够。
        此循环按 feature_buffer.sample_interval_s（默认 0.5s）喂 OB 快照，
        让 LSTM 推理需要的 120-样本窗口能在合理时间（~60s）填满。
        """
        logger = logging.getLogger(__name__)
        if self.feature_buffer is None:
            return
        interval = max(0.2, self.feature_buffer.sample_interval_s)
        logger.info(f"[LSTM] feature_buffer 喂样循环启动: {interval}s 间隔")
        while True:
            try:
                import time as _t_fp
                _now_fp = _t_fp.time()
                # 只喂当前活跃的 5min/15min markets（与 trading_loop 选择一致）
                for m in self._active_markets:
                    if getattr(m, "asset", "btc") != "btc":
                        continue  # 7-12: ETH OB不喂LSTM(防污染训练数据)
                    if m.interval_minutes not in (5, 15):
                        continue
                    if m.seconds_remaining <= 0:
                        continue
                    try:
                        self.feature_buffer.push(
                            m.market_id, self.ob_manager,
                            m.token_id_up, m.token_id_down, _now_fp,
                        )
                    except Exception as _push_err:
                        logger.debug(f"[feature_buffer] push 异常 {m.market_id[:16]}: {_push_err}")
            except asyncio.CancelledError:
                raise
            except Exception as _loop_err:
                logger.debug(f"[feature_buffer] loop 异常: {_loop_err}")
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise

    async def run_trading_loop(self) -> None:
        """
        主交易循环：计算信号 → 风控 → 下单。

        触发机制（量能事件驱动）：
          - 正常：等待 BtcFeed 量能触发事件（spike 或 BVR 翻转）后立即执行
          - 兜底：最长等待 loop_interval_s 秒（防 WS 静默或初始化阶段）
        """
        logger = logging.getLogger(__name__)
        _vt_cfg = self.config.get("execution", {}).get("vol_trigger", {})
        _fallback_s: float = _vt_cfg.get("fallback_interval_s", float(self.loop_interval))
        _trigger_enabled: bool = _vt_cfg.get("enabled", True)

        while self._running:
            try:
                await self._trading_step()
            except Exception as e:
                logger.error(f"交易循环异常: {e}", exc_info=True)

            if _trigger_enabled and hasattr(self.btc_feed, "trigger_event"):
                self.btc_feed.trigger_event.clear()
                try:
                    await asyncio.wait_for(
                        self.btc_feed.trigger_event.wait(),
                        timeout=_fallback_s,
                    )
                except asyncio.TimeoutError:
                    pass  # 兜底定时执行
            else:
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

    def _select_current_markets(self) -> dict:
        """
        每种周期类型（5min/15min）各独立选一个当前窗口市场。
        返回 {interval_minutes: Market}，每类最多一个。

        修复：旧逻辑选"最早结算"导致5min市场永远抢占15min市场；
        现在按周期独立选，两类均可同时入场（共用风控限额）。
        """
        now = datetime.now(timezone.utc)
        best: dict = {}
        for m in self._active_markets:
            if getattr(m, "asset", "btc") != "btc":
                continue  # 7-12: 非BTC(如ETH仅录制)不占"当前窗口"槽位, 防抢占BTC入场
            if self.pos_mgr.is_settled(m.market_id):
                continue
            window_seconds = m.interval_minutes * 60
            window_start = m.resolution_time - timedelta(seconds=window_seconds)
            if window_start <= now <= m.resolution_time:
                interval = m.interval_minutes
                existing = best.get(interval)
                if existing is None or m.resolution_time < existing.resolution_time:
                    best[interval] = m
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
                _new_bal = await asyncio.to_thread(self.poly_client.get_balance)
                if _new_bal >= 0:  # -1.0 表示查询失败，保留上次有效值
                    self._balance = _new_bal
                    self._last_balance_refresh_ts = _time_bal.time()
                    self.risk_manager.update_balance(self._balance)
                else:
                    # 查询失败：不更新余额，30s后重试（不更新时间戳）
                    logger.debug("余额查询返回无效值，保留上次值")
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
        current_markets_dict = self._select_current_markets()
        current_market = current_markets_dict.get(5)   # 5min市场，用于日志
        current_market_ids = {m.market_id for m in current_markets_dict.values()}
        # 每 30s 打印当前市场选择（避免太频繁）
        import time as _time
        _now_ts = int(_time.time())
        if not hasattr(self, '_last_market_log_ts') or _now_ts - self._last_market_log_ts >= 30:
            self._last_market_log_ts = _now_ts
            books_with_data = sum(
                1 for b in self.ob_manager._books.values()
                if (b.bids or b.asks) and not b.from_rest
            )
            def _ob_status(b) -> str:
                if b is None: return "无"
                if b.from_rest: return "REST"
                return "WS"
            if current_markets_dict:
                for _interval, _m in sorted(current_markets_dict.items()):
                    _bu = self.ob_manager.get_book(_m.token_id_up)
                    _bd = self.ob_manager.get_book(_m.token_id_down)
                    logger.info(
                        f"当前窗口[{_interval}min]: {_m.market_id[:16]} "
                        f"剩余{_m.seconds_remaining:.0f}s "
                        f"开盘价=${_m.start_price:,.2f} "
                        f"OB_UP={_ob_status(_bu)} OB_DN={_ob_status(_bd)} "
                        f"WS活跃={books_with_data}/{len(self.ob_manager._books)}"
                    )
            else:
                logger.info("当前无活跃窗口市场")

        # ====== 当前市场OB数据等待 ======
        # 新token激活有延迟，持续等待；超时后跳过本市场入场，不切换兄弟市场
        import time as _t_ob

        def _has_any_ob(token_id: str) -> bool:
            book = self.ob_manager.get_book(token_id)
            return book is not None and book.best_ask is not None

        # OB等待日志：对每个当前窗口市场，若无OB则打印等待进度
        _ob_wait_s = self.config["execution"].get("ob_wait_timeout_s", 60)
        for _cm in current_markets_dict.values():
            _cur_has_ob = (
                _has_any_ob(_cm.token_id_up)
                or _has_any_ob(_cm.token_id_down)
            )
            if not _cur_has_ob:
                _first_no_ob = self._ob_no_data_since.setdefault(_cm.market_id, _t_ob.time())
                _elapsed = _t_ob.time() - _first_no_ob
                logger.info(
                    f"[OB等待] {_cm.market_id[:16]} 无OB数据 "
                    f"已等待{_elapsed:.0f}s / 超时{_ob_wait_s}s"
                )

        # ====== 阶段 0：套利扫描（v7 — 启用 + log_only 模式验证）======
        # 修复点（vs v6 禁用前）：
        #   1) min_seconds_remaining 从 30 → 120s（避免一腿失败 + 结算归零）
        #   2) max_order_usdc 从 50 → 5（小额验证）
        #   3) log_only 默认 true（先验证 detector 准确性，后开执行）
        # 触发条件: ask_up + ask_down < 1.0 - fees - min_profit
        # 来源: Roan 文章 #5 + Polymarket mint/merge 机制保证 P(YES)+P(NO)=$1
        _arb_log_only = self.config.get("arbitrage", {}).get("log_only", True)
        _arb_cooldown_s = float(self.config.get("arbitrage", {}).get("cooldown_s", 30))
        if can_trade and self._active_markets:
            _btc_mkts = [m for m in self._active_markets if getattr(m, "asset", "btc") == "btc"]  # 7-12: ETH仅录制不入套利
            arb_opps = self.arb_detector.scan(_btc_mkts, self.ob_manager)
            import time as _arb_t
            _arb_now = _arb_t.time()
            for opp in arb_opps:
                if _arb_log_only:
                    logger.info(
                        f"[ARB-DETECT] {opp.question[:40]} | "
                        f"Up@{opp.ask_up:.3f} + Down@{opp.ask_down:.3f} = {opp.total_cost:.3f} | "
                        f"净利={opp.net_profit:+.3f}USDC ({opp.net_profit_pct:.1%}) | "
                        f"可执行=${opp.max_executable:.2f} | "
                        f"市场={opp.market_id[:16]} (LOG_ONLY 不执行)"
                    )
                else:
                    # === 守卫 A：已有任何持仓的市场都跳过 ARB ===
                    # May05 #2154087 教训：原"not startswith('ARB')" 漏掉 ARB_UP_LEG/ARB_DOWN_LEG 持仓
                    # → 同市场 4 次重 ARB → record_fill 合并成 ARB_UP_LEG 15 share，DOWN 5 share 漏算
                    # 现在：任何持仓（UP/DOWN/ARB/ARB_UP_LEG/ARB_DOWN_LEG）都拦截重入场
                    _existing_pos = self.pos_mgr.get_position(opp.market_id)
                    if _existing_pos is not None:
                        logger.debug(
                            f"[ARB] 守卫A 跳过 — 市场 {opp.market_id[:16]} 已有持仓 "
                            f"{_existing_pos.direction} {_existing_pos.shares}份"
                        )
                        continue
                    # Cooldown：同一市场 N 秒内不重复执行（防止重复检测同一机会）
                    last_exec = self._arb_last_exec.get(opp.market_id, 0.0)
                    if _arb_now - last_exec < _arb_cooldown_s:
                        continue
                    order_size = opp.max_executable
                    allowed, allowed_size, reason = self.risk_mgr.check_order(
                        opp.market_id, order_size
                    )
                    if allowed:
                        # 找到对应 market 对象（execute_arbitrage 需要）
                        _arb_market = next(
                            (m for m in self._active_markets if m.market_id == opp.market_id),
                            None,
                        )
                        if _arb_market:
                            logger.info(
                                f"[ARB-EXECUTE] 触发 {opp.market_id[:16]} "
                                f"净利={opp.net_profit:+.3f} ({opp.net_profit_pct:.1%}) "
                                f"金额=${allowed_size:.2f}"
                            )
                            self._arb_last_exec[opp.market_id] = _arb_now
                            await self.order_mgr.execute_arbitrage(opp, _arb_market, allowed_size)
                        else:
                            logger.warning(f"[ARB] 找不到 market 对象 {opp.market_id[:16]}")
                    else:
                        logger.info(f"[ARB] 风控拦截: {reason}")

        # ARB lifecycle tick（May05 Polybot GTC maker 模式）
        # 推进所有 active arbs 的状态机：poll 成交、skew、taker fallback
        try:
            _market_by_id = {m.market_id: m for m in self._active_markets}
            await self.order_mgr.tick_arb_lifecycle(
                market_lookup_fn=lambda mid: _market_by_id.get(mid)
            )
        except Exception as _e_arb:
            logger.warning(f"[ARB] tick_arb_lifecycle 异常: {_e_arb}")

        # === Async ARB v2 入场扫描 + lifecycle tick（May05 替代旧 ARB）===
        # detector 找入场机会（5min + T+30s + exp_cost ∈ [0.45,0.55] + vol > 0.012）
        # executor 推进 active arbs（cheap leg / deadline / fail_exit）
        if self.async_arb_detector.enabled and can_trade and self.btc_feed.get_price() is not None:
            try:
                for _m in self._active_markets:
                    if getattr(_m, "asset", "btc") != "btc":
                        continue  # 7-12: ETH仅录制不入async套利
                    _opp = self.async_arb_detector.should_enter(
                        _m, self.ob_manager, self.btc_feed
                    )
                    if _opp is not None:
                        _arb_state = await self.async_arb_executor.enter_expensive_leg(_m, _opp)
                        if _arb_state is not None:
                            self.async_arb_detector.mark_entered(_m.market_id)
            except Exception as _e_av2:
                logger.warning(f"[ARB_V2] 入场扫描异常: {_e_av2}")
        if self.async_arb_detector.enabled:
            try:
                _market_by_id_v2 = {m.market_id: m for m in self._active_markets}
                await self.async_arb_executor.tick_arb_v2_lifecycle(
                    market_lookup_fn=lambda mid: _market_by_id_v2.get(mid)
                )
            except Exception as _e_av2t:
                logger.warning(f"[ARB_V2] tick_arb_v2_lifecycle 异常: {_e_av2t}")

        # VPIN 检查
        all_token_ids = []
        for m in self._active_markets:
            if getattr(m, "asset", "btc") != "btc":
                continue  # 7-12: VPIN只依据BTC市场OB(防ETH模式误触发killswitch)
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
                        # 判定 win/loss（用 exit_reason 推断）
                        _is_loss = exit_sig.exit_reason in (
                            "stop_loss", "chainlink_stop", "reversal_stop",
                            "market_price_stop", "cl_warning_exit", "bayesian_flip",
                            "closing_loss_stop", "btc_reversal_loss_stop",
                            "model_reversal_stop", "hard_sl",
                        )
                        if _is_loss:
                            self.risk_mgr.record_loss()
                            # 止损/翻转后永久阻止同市场重入，防止二次入场扩大亏损
                            # 2013294 复盘：UP bayesian_flip(-$0.10)后20s重入DOWN → Chainlink跳空-$4.77
                            self.pos_mgr._settled_ids.add(market.market_id)
                        else:
                            self.risk_mgr.record_win()
                        # P0 hooks: 通知 entry_gates 更新 win/loss + 退出冷却
                        self.gate_ctx.record_outcome(won=not _is_loss)
                        self.gate_ctx.record_exit(market.market_id, pos.direction)
                        # 清除该方向的 edge_persistence 计时（持仓已关）
                        reset_edge_persistence(self.gate_ctx, market.market_id, pos.direction)
                    continue  # 本轮不再对该市场做入场

            # ====== 阶段 2：入场检查（仅 5/15 min 市场）======
            # May06：1h 市场仅录制 OB 数据，不入场（信号 / gates / 风控未针对 1h 校准）
            if market.interval_minutes not in (5, 15):
                continue
            # 7-12: 非BTC市场(ETH等)仅录OB, 绝不入场/算信号/狙击
            # (start_price是ETH价而喂价是BTC, 任何比较都是荒谬值 → 必须最早拦)
            if getattr(market, "asset", "btc") != "btc":
                continue

            # ====== 闸0 (8-12): 基准污染禁入 ======
            # 复盘 3471824: 开盘价锁定恰逢尖峰顶，所有基于 start_price 的位移类信号
            # （微结构/位移模型/Lag Sniper 触发）被系统性误导。基准不可验证 → 全部禁入
            if market.start_price_dirty:
                continue

            # ====== LAG_SNIPER 滞后狙击(7-12): BTC已动而报价未跟 → FAK吃单 ======
            # 独立于信号路径。exclusive 的 continue 在下方 sig 计算之后(保持TUI显示+聚合器状态热, review#2)。
            if self._lag_cfg.get("enabled") and can_trade and market.interval_minutes == 5 \
                    and not self.pos_mgr.is_settled(market.market_id):
                _lag_elapsed = market.interval_minutes * 60 - market.seconds_remaining
                if (self._lag_cfg.get("min_elapsed_s", 150) <= _lag_elapsed
                        <= self._lag_cfg.get("max_elapsed_s", 270) and market.start_price > 0):
                    # ====== 8-11 闸A数据源: 每轮记录双腿 ask 快照(供 ask 动量闸) ======
                    _hist_q = self._lag_ask_hist.setdefault(market.market_id, deque(maxlen=120))
                    _bk_up_h = self.ob_manager.get_book(market.token_id_up)
                    _bk_dn_h = self.ob_manager.get_book(market.token_id_down)
                    _hist_q.append((time.time(),
                                    _bk_up_h.best_ask if _bk_up_h else None,
                                    _bk_dn_h.best_ask if _bk_dn_h else None))
                    while _hist_q and time.time() - _hist_q[0][0] > 20.0:
                        _hist_q.popleft()
                    # ====== 8-10 重构: 现货触发 + CL 确认（价带逻辑不变）======
                    # 旧版 CL 优先触发是信息链下游: 等 CL 位移过线时做市商早已重定价,
                    # ask>max_ask 与价带互斥 → 趋势行情几乎不开火(8-10 复盘实证)。
                    # 新版: btc_feed 现货位移触发(毫秒级, 抢回信息链上游);
                    #       CL 同向位移过确认线才放行(锚结算源, 且顺带过滤
                    #       现货 vs CL 开盘价的静态基差——纯基差触发拿不到 CL 确认)。
                    _spot_px = self.btc_feed.get_price()
                    if _spot_px:
                        _spot_move = 100.0 * (_spot_px - market.start_price) / market.start_price
                        if abs(_spot_move) >= self._lag_cfg.get("min_move_pct", 0.02):
                            # ====== 8-11 现货极值锚: 开火瞬间现货必须还没反转 ======
                            # 复盘 3447089: 现货尖峰已掉头, UP ask 6秒内 0.70→0.40 砸穿价带。
                            # CL 确认是信息链下游, 对反转无预判力(看到的全是过去)——
                            # 反转检测必须锚现货: 现价从近 W 秒同向极值回撤超 R 成
                            # → 定性为砸穿反转而非滞后错位, 拦截。FAK 无成交前撤单窗口,
                            # 等价保护前移到开火决策。成交后仍 HOLD_TO_SETTLE 不反复(8-11 拍板)
                            _persist_w = self._lag_cfg.get("spot_persist_window_s", 5)
                            _persist_r = self._lag_cfg.get("spot_persist_max_retrace_ratio", 0.30)
                            _persist_ok = True
                            _px_win = [p for _, p in self.btc_feed.get_prices_window(_persist_w)]
                            if _px_win and self._lag_cfg.get("spot_persist_enabled", True):  # 8-15: 开关停用
                                if _spot_move > 0:
                                    _extreme_leg = max(_px_win) - market.start_price
                                    _cur_leg = _spot_px - market.start_price
                                else:
                                    _extreme_leg = market.start_price - min(_px_win)
                                    _cur_leg = market.start_price - _spot_px
                                if _extreme_leg > 0 and _cur_leg < (1.0 - _persist_r) * _extreme_leg:
                                    _persist_ok = False
                                    logger.info(
                                        f"[LAG_SNIPE] 现货极值锚拦截: spot={_spot_move:+.3f}% "
                                        f"从近{_persist_w}s极值回撤>{_persist_r:.0%}位移 "
                                        f"方向={'UP' if _spot_move > 0 else 'DOWN'} 市场={market.market_id[:16]}"
                                    )
                            # ====== 8-11 闸A(主) ask动量闸: ask急砸是盘口的反转判词, 不是滞后空档 ======
                            # 3447089 再复盘: 砸穿瞬间现货仍+0.02%(一切现货类闸门皆盲),
                            # 唯一判别信息是 ask 轨迹本身——6秒内 0.70→0.40(5c/s) 是全市场
                            # 在实时改写定价, 此刻吃单=逆着实时判词下注。真滞后=ask 冻结
                            # 在旧价附近(动量≈0), 自然放行; 缓慢漂入(≤阈值)亦放行
                            _mom_w = self._lag_cfg.get("ask_mom_window_s", 5)
                            _mom_rate = self._lag_cfg.get("ask_mom_max_drop_c_per_s", 4) / 100.0
                            _mom_ok = True
                            _dir_up = _spot_move > 0
                            _lag_tok = market.token_id_up if _dir_up else market.token_id_down
                            _hist_q2 = self._lag_ask_hist.get(market.market_id)
                            if _hist_q2:
                                _now_ts = time.time()
                                _base_idx = next((i for i, (_t, _au, _ad) in enumerate(_hist_q2)
                                                  if _now_ts - _t <= _mom_w), None)
                                if _base_idx is not None:
                                    _t0, _au0, _ad0 = _hist_q2[_base_idx]
                                    _ask0 = _au0 if _dir_up else _ad0
                                    _bk_t = self.ob_manager.get_book(_lag_tok)
                                    _ask_now = _bk_t.best_ask if _bk_t else None
                                    _span = _now_ts - _t0
                                    if (_ask0 is not None and _ask_now is not None and _span >= 2.0
                                            and self._lag_cfg.get("ask_mom_enabled", True)):  # 8-15: 开关停用
                                        _drop = _ask0 - _ask_now
                                        if _drop > _mom_rate * _span:
                                            _mom_ok = False
                                            logger.info(
                                                f"[LAG_SNIPE] ask动量闸拦截: {'UP' if _dir_up else 'DOWN'} ask "
                                                f"{_ask0:.2f}->{_ask_now:.2f} {_span:.0f}s跌{_drop*100:.1f}c "
                                                f"(>{_mom_rate*100:.0f}c/s) 市场={market.market_id[:16]}"
                                            )
                            # ====== 8-11 闸B(辅) 现货速度闸: 现货已开始逆向回撤 ======
                            _vel_w = self._lag_cfg.get("spot_vel_window_s", 3)
                            _vel_th = self._lag_cfg.get("spot_vel_max_adverse_pct", 0.01)
                            _vel_ok = True
                            _px_vel = [p for _, p in self.btc_feed.get_prices_window(_vel_w)]
                            if (len(_px_vel) >= 2
                                    and self._lag_cfg.get("spot_vel_enabled", True)):  # 8-15: 开关停用
                                _recent_move = 100.0 * (_spot_px - _px_vel[0]) / _px_vel[0]
                                if _recent_move * _spot_move < 0 and abs(_recent_move) >= _vel_th:
                                    _vel_ok = False
                                    logger.info(
                                        f"[LAG_SNIPE] 现货速度闸拦截: 近{_vel_w}s现货={_recent_move:+.3f}% "
                                        f"逆向于触发方向({_spot_move:+.3f}%) 市场={market.market_id[:16]}"
                                    )
                            if _persist_ok and _mom_ok and _vel_ok:
                                _cl_px = self.chainlink_feed.get_price()
                                _cl_confirm = self._lag_cfg.get("cl_confirm_move_pct", 0.015)
                                if _cl_px is None:
                                    logger.debug("[LAG_SNIPE] CL价缺失, 本轮跳过(确认锚结算源, 不降级)")
                                else:
                                    _cl_move = 100.0 * (_cl_px - market.start_price) / market.start_price
                                    if abs(_cl_move) >= _cl_confirm and _spot_move * _cl_move > 0:
                                        _l_ok, _l_size, _l_reason = self.risk_mgr.check_order(
                                            market.market_id, self._lag_cfg.get("order_usdc", 5.0)
                                        )
                                        if _l_ok:
                                            await self.order_mgr.try_lag_snipe(
                                                market, _cl_move, _l_size
                                            )
                                        else:
                                            logger.debug(f"[LAG_SNIPE] 风控拦截: {_l_reason}")
                                    else:
                                        logger.debug(
                                            f"[LAG_SNIPE] CL确认未过: spot={_spot_move:+.3f}% "
                                            f"cl={_cl_move:+.3f}% 确认线={_cl_confirm}% 市场={market.market_id[:16]}"
                                        )
            # 计算入场信号（所有市场都计算，供 TUI 显示）
            sig = self.signal_agg.compute(
                market, self.btc_feed, self.ob_manager, balance=self._balance
            )
            if sig is None:
                continue
            self._signals[market.market_id] = sig
            # Fix B (8-13): compute 内部刚算过的 OB 健康封锁标志（复盘 3515444）
            _ob_health_blocked = getattr(self.signal_agg, "_ob_health_blocked_now", False)

            # LAG_SNIPER 独占模式(7-12): 传统信号入场停用(5min与15min均停, 有意为之——
            # 452单分析显示除滞后单外净-$22.6)。sig 仍每轮计算: TUI显示+聚合器状态保持热(review#1/#2)。
            if self._lag_cfg.get("enabled") and self._lag_cfg.get("exclusive"):
                continue

            # ====== 模型信号层（Chainlink 晚窗口 + OBI 早中窗口）======
            time_remaining = market.seconds_remaining
            book_up = self.ob_manager.get_book(market.token_id_up)
            mid_up = book_up.mid_price if (book_up and book_up.mid_price) else 0.5
            # Fix A (8-13): _mid_is_real 与 mid_up 同帧快照——复盘 8-12 晚 5h：闸 4 条件
            # 全满足却漏拦 6 笔亏损单。原因：原 _mid_is_real 在下方 await(GTC lifecycle)
            # 之后才重读 book，REST 刷新并发清空盘口的瞬间 mid_price=None → 闸 2/闸 4
            # 被静默跳过。同帧读取消除竞态
            _mid_is_real = bool(book_up and book_up.mid_price)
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
                if getattr(m2, "asset", "btc") != "btc":
                    continue  # 7-12: ETH不可当sibling(mid是ETH概率, 会污染CrossMarket信号)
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

            # ====== 8-12 修复: 补充入场复用 chop 闸判定（复盘 3471824）======
            # LSTM chop 闸在 signal.compute() 内部，而补充入场（OBI/displacement 等）在
            # compute 返回后改写 sig，绕过闸门—— 8-10 23:12:29 chop 判定后 52ms，
            # displacement 补充入场照样 DOWN $20。chop 市场=噪声上抛硬币，补充入场一律禁止
            _aux_chop_blocked = False
            _aux_5m_pct = None
            if (self.signal_agg.lstm_enabled_flag
                    and self.signal_agg.lstm_filter is not None):
                _aux_5m_pct = self.btc_feed.price_change_pct(300)
                if (_aux_5m_pct is not None
                        and abs(_aux_5m_pct) < self.signal_agg.lstm_gate_chop_pct):
                    _aux_chop_blocked = True

            # OBI 模型（早/中窗口：T>90s）
            obi_sig = model_signals.get("obi")
            if obi_sig and obi_sig.is_active and time_remaining > ACTIVE_WINDOW_CL:
                if sig.action != "BUY":
                    if _aux_chop_blocked:
                        logger.info(
                            f"[补充入场chop闸] obi 拦截: chop |5m|={abs(_aux_5m_pct):.3f}%"
                            f"<{self.signal_agg.lstm_gate_chop_pct}% 市场={market.market_id[:16]}"
                        )
                    elif _ob_health_blocked:
                        logger.info(
                            f"[补充入场OB健康封锁] obi 跳过: OB_HEALTH_BLOCK 生效"
                            f" 市场={market.market_id[:16]}"
                        )
                    else:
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
                        # 8-12: 补充入场复用 chop 闸（原闸在 compute 内，此处绕过）
                        if _aux_chop_blocked:
                            logger.info(
                                f"[补充入场chop闸] {strategy_label} 拦截: chop |5m|={abs(_aux_5m_pct):.3f}%"
                                f"<{self.signal_agg.lstm_gate_chop_pct}% 市场={market.market_id[:16]}"
                            )
                            continue
                        # Fix B (8-13): OB 健康封锁生效时补充入场同样禁止（复盘 3515444：
                        # conf×0 后 displacement 用自己的 conf=0.82 照样进场 → -$10.78）
                        if _ob_health_blocked:
                            logger.info(
                                f"[补充入场OB健康封锁] {strategy_label} 跳过: OB_HEALTH_BLOCK 生效"
                                f" 市场={market.market_id[:16]}"
                            )
                            continue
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
                            elif _ob_health_blocked:
                                logger.info(
                                    f"[补充入场OB健康封锁] chainlink 跳过: OB_HEALTH_BLOCK 生效"
                                    f" 市场={market.market_id[:16]}"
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
            # === 守卫 B：已有 ARB 持仓/挂单的市场不允许方向入场（May05 双向隔离）===
            # 防 record_fill 同 market_id 把 direction 从 ARB 覆盖成 UP/DOWN
            if (
                market.market_id in self.order_mgr._active_arbs
                or (
                    self.pos_mgr.get_position(market.market_id) is not None
                    and str(self.pos_mgr.get_position(market.market_id).direction or "").startswith("ARB")
                )
            ):
                if sig.action == "BUY":
                    logger.info(
                        f"[守卫B] 信号 BUY 跳过 — 市场 {market.market_id[:16]} 已有 ARB 活动"
                    )
                continue
            # === 守卫 C：async_arb_v2 持仓拦截方向交易（May05 替代旧 ARB）===
            # 与守卫 B 互补：B 检查 OrderManager._active_arbs（旧 ARB）和 ARB* direction，
            # C 检查 AsyncArbExecutor._active_arbs（新 ARB v2 入场后但持仓尚未 record 完成的窗口）
            if market.market_id in self.async_arb_executor._active_arbs:
                if sig.action == "BUY":
                    logger.info(
                        f"[守卫C] 信号 BUY 跳过 — 市场 {market.market_id[:16]} 已有 async_arb_v2 活动"
                    )
                continue
            if market.market_id not in current_market_ids:
                if sig.action == "BUY":
                    _cur_desc = ",".join(
                        f"{iv}min:{m.market_id[:12]}"
                        for iv, m in sorted(current_markets_dict.items())
                    ) or "None"
                    logger.info(
                        f"信号 BUY 但非当前窗口市场: {market.market_id[:16]} "
                        f"(当前={_cur_desc})"
                    )
                continue  # 非当前窗口市场不入场
            # 检查该市场的 OB 数据（5min/15min 各自独立检查）
            _market_has_ob = (
                _has_any_ob(market.token_id_up)
                or _has_any_ob(market.token_id_down)
            )
            if not _market_has_ob:
                _ob_wait_s = self.config["execution"].get("ob_wait_timeout_s", 60)
                _first_no_ob = self._ob_no_data_since.setdefault(market.market_id, _t_ob.time())
                _elapsed = _t_ob.time() - _first_no_ob
                if _elapsed > _ob_wait_s:
                    logger.warning(
                        f"[OB超时] {market.market_id[:16]} 超过{_ob_wait_s}s无OB，跳过本轮入场"
                    )
                continue  # 无OB数据，等待下次循环
            self._ob_no_data_since.pop(market.market_id, None)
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
            # ====== 闸5 (8-13): 置信度封顶闸 ======
            # 校准研究(401笔成交按conf分桶): C桶(1.0-1.2) 胜率65.7%/ROI+19.6% 是真 alpha；
            # D桶(1.2-1.5) 胜率49.6%/ROI-23.0%、E桶(≥1.5封顶) ROI-3.9% —— conf>1.2 系统性
            # 反向。机制：conf 冲高 = fv 大幅偏离盘口共识的"模型赢辩论、市场赢结算"形态，
            # 且 Kelly 按 edge 放大仓位，错的确信亏得最多(3539516 conf=1.57 -$13.05)。
            # 封顶闸拦截 conf 超阈值的入场；<=0 关闭
            _max_conf = self.config["execution"].get("max_entry_confidence", 0)
            if _max_conf > 0 and (sig.confidence or 0) > _max_conf:
                logger.info(
                    f"[置信度封顶闸] 拦截 conf={sig.confidence:.2f}>{_max_conf:.2f} "
                    f"edge={sig.edge:.3f} 方向={sig.direction} 市场={market.market_id[:16]}"
                )
                continue
            # ====== 闸2 (8-10): 临结算 fv-mid 共识闸 ======
            # 复盘 3434284: 低波动窗口 fv 失真，与盘口 mid 分歧 55c+ 持续 2 分钟，
            # edge=fv-price 把模型失真误判为大 edge，临结算逆盘口共识入场 → -$20.7。
            # 临结算时盘口比低波动 fv 可信：大分歧 = 我们处于信息劣势，不是 edge。
            # 8-10 卫生修复: OB 无数据时 mid_up 是 0.5 兜底值不是真实盘口，gap 是虚高的
            # （当时闸拦截日志全是 mid=0.500）——无真实 mid 时不判定，该区间由闸1 T<90s 覆盖
            # Fix A (8-13): _mid_is_real 已上移至模型信号层与 mid_up 同帧快照，防 await 后竞态
            _settle_gate_s = self.config["execution"].get("settle_gate_remaining_s", 120)
            _settle_gate_gap = self.config["execution"].get("settle_gate_fv_mid_max_gap", 0.25)
            if _mid_is_real and time_remaining < _settle_gate_s and _fv_mid_gap > _settle_gate_gap:
                logger.info(
                    f"[临结算共识闸] 拦截 T={time_remaining:.0f}s<{_settle_gate_s}s "
                    f"fv_up={sig.fair_value_up:.3f} mid={mid_up:.3f} gap={_fv_mid_gap:.3f}"
                    f">{_settle_gate_gap:.2f} 方向={sig.direction} 市场={market.market_id[:16]}"
                )
                continue
            # ====== 闸4 (8-12): 低位移 fv-mid 共识闸（任意 T）======
            # 复盘 3474945: T=124s 刚出闸2(<120s)范围，噪声位移 0.019%，fv_up=0.84 vs
            # mid=0.475 分歧 36c 照样入场 → 25 秒后反转，-$11.67。
            # 微位移 + 模型/盘口大分歧 = 在噪声上逆市场实时判词下注，任意 T 都拦
            _g4_max_disp = self.config["execution"].get("fv_mid_gate_max_disp_pct", 0.05)
            _g4_spot = self.btc_feed.get_price()
            if (_mid_is_real and _g4_spot and market.start_price > 0
                    and time_remaining >= _settle_gate_s):
                _g4_disp = 100.0 * abs(_g4_spot - market.start_price) / market.start_price
                if _g4_disp < _g4_max_disp and _fv_mid_gap > _settle_gate_gap:
                    logger.info(
                        f"[低位移共识闸] 拦截 T={time_remaining:.0f}s "
                        f"disp={_g4_disp:.3f}%<{_g4_max_disp}% fv_up={sig.fair_value_up:.3f} "
                        f"mid={mid_up:.3f} gap={_fv_mid_gap:.3f}>{_settle_gate_gap:.2f} "
                        f"方向={sig.direction} 市场={market.market_id[:16]}"
                    )
                    continue
            # ====== 闸3 (8-10): 开盘噪声闸 ======
            # 复盘 3448744: 开盘 14 秒对 0.02% 微位移高置信入场(edge=0.26 conf=1.65)，
            # 7 秒后 BTC 反向，全窗口在开盘价±$18 震荡，结算 UP → -$12.48。
            # elapsed < 闸限内位移未达阈值 = 纯噪声，方向无信息量，禁入场；
            # 位移足够大（真正的开盘急拉/急杀）则放行
            _window_total_s = market.interval_minutes * 60
            _elapsed_in_window = _window_total_s - time_remaining
            _early_gate_s = self.config["execution"].get("early_noise_gate_elapsed_s", 30)
            if _elapsed_in_window < _early_gate_s and market.start_price > 0:
                _btc_px_early = self.btc_feed.get_price()
                _early_disp_pct = (
                    100.0 * abs(_btc_px_early - market.start_price) / market.start_price
                    if _btc_px_early else 0.0
                )
                _early_min_disp = self.config["execution"].get("early_noise_gate_min_disp_pct", 0.05)
                if _early_disp_pct < _early_min_disp:
                    logger.info(
                        f"[开盘噪声闸] 拦截 elapsed={_elapsed_in_window:.0f}s<{_early_gate_s}s "
                        f"disp={_early_disp_pct:.3f}%<{_early_min_disp}% "
                        f"方向={sig.direction} 市场={market.market_id[:16]}"
                    )
                    continue

            # ====== 闸6 (8-16): 中窗死区闸 ======
            # 全量577笔micro成交分层: 窗口起点后60-90s是头号亏损源(n=79, WR 44.3%, -$105.6)，
            # W26-W33 连续5周全部低于盈亏平衡线(36%-57%)，无一周例外。
            # 机制: 该时段FV易飙至0.8+但现货位移仅0.02-0.04%(过度自信)，入场后GTC被动
            # 成交=接飞刀(8-12验尸9连亏路径)。此时间段一律禁新开仓；验证后可随时改enabled关闭
            _dz_enabled = self.config["execution"].get("mid_deadzone_gate_enabled", True)
            _dz_start = self.config["execution"].get("mid_deadzone_start_s", 60)
            _dz_end = self.config["execution"].get("mid_deadzone_end_s", 90)
            if _dz_enabled and _dz_start <= _elapsed_in_window < _dz_end:
                logger.info(
                    f"[闸6死区闸] 拦截 elapsed={_elapsed_in_window:.0f}s "
                    f"在[{_dz_start},{_dz_end})s死区 方向={sig.direction} "
                    f"策略={getattr(sig,'strategy','')} 市场={market.market_id[:16]}"
                )
                continue
            # P3-2 (8-06): 高价区间优先 GTC maker 入场（省 7% taker fee）
            # 当入场价 ≥ 0.55 时，不强制 FAK，让 GTC 被动挂单成交
            _implied_entry_price = max(mid_up, 1.0 - mid_up)  # 买入价≈mid或补集
            _is_force_fak = (
                self.order_mgr.entry_mode == "gtc"
                and sig.edge >= self.order_mgr.fak_edge_threshold
                and _fv_mid_gap < 0.25  # fv-mid差异≥25c时OB正在重定价，禁用force_fak
                and _implied_entry_price < 0.55  # P3-2: 高价入场用GTC省taker费
            )
            # HTS 实验信号强制 FAK：HTS 要求 ask≥0.55，吃单 +1c 成本可控；GTC 挂着可能错过实验额度
            if getattr(sig, 'hold_to_settlement', False):
                _is_force_fak = True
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

            # ====== 方案A：流动性截止门（=闸1：T<90s 禁止新开仓，8-10 用户拍板）======
            # T < min_entry_remaining_s 时不发起新入场单：
            #   - 复盘 3434284: T=31s 入场后 1 秒盘口反转，临结算二元事件暴露 → -$20.7
            #   - 信号类入场（micro/displacement/chainlink/补充模型）全部走此漏斗；
            #     Lag Sniper 独立于本路径不受影响（其栖息地本就是晚窗口，且前提是 CL 已实际位移）
            #   - 强信号延伸窗口默认一并收紧（min_entry_remaining_s_strong=90），
            #     3434284 正是 edge=0.425 的"强信号"，延伸窗口会把它放进来的
            _min_entry_t = self.config["execution"].get("min_entry_remaining_s", 90)
            _min_entry_t_strong = self.config["execution"].get("min_entry_remaining_s_strong", 90)
            _strong_edge_thr = self.config["execution"].get("strong_signal_edge_threshold", 0.30)
            _strong_conf_thr = self.config["execution"].get("strong_signal_conf_threshold", 0.90)
            _is_strong_signal = sig.edge >= _strong_edge_thr and sig.confidence >= _strong_conf_thr
            _effective_min_t = _min_entry_t_strong if _is_strong_signal else _min_entry_t
            if time_remaining < _effective_min_t:
                logger.info(
                    f"[方案A] 流动性窗口关闭 T={time_remaining:.0f}s < {_effective_min_t}s"
                    f"{'(强信号窗口)' if _is_strong_signal else ''}，"
                    f"跳过新入场 市场={market.market_id[:16]}"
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

            # P0+P1 入场否决门（11 gates，Homerun-inspired）
            # 把 size 注入 sig 供 entry_exitability gate 使用
            try:
                setattr(sig, "size_usdc", float(allowed_size))
            except Exception:
                pass
            _gate_blocked = check_all_gates(
                self.gate_ctx, market, sig, self.ob_manager, self.btc_feed
            )
            if _gate_blocked is not None:
                # 已被 gate 拦截 + 写 SQLite 拒绝日志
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
            if not self.poly_client.dry_run:
                _entry_token = market.token_id_up if sig.direction == "UP" else market.token_id_down
                _ws_ask = sig.ask_up if sig.direction == "UP" else sig.ask_dn
                _rest_ask_max_div = self.config["execution"].get("entry_rest_max_ask_divergence", 0.05)
                try:
                    _rest_ob = self.poly_client.get_order_book(_entry_token)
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
                # GTC 下单冷却：place_gtc_entry 返回 None（ask超限/OB缺失等）时，
                # 避免每 tick 重试直到方案A截止（与 FAK 冷却逻辑对称）
                _gtc_cooldown_s = self.config["execution"].get("fak_cooldown_s", 60)
                _last_gtc = self._last_fak_attempt.get(f"gtc_{market.market_id}", 0.0)
                if (_time_mod.time() - _last_gtc) < _gtc_cooldown_s:
                    continue
                logger.info(
                    f">>> GTC 入场: {sig.direction} 市场={market.market_id[:16]} "
                    f"size=${allowed_size:.2f} edge={sig.edge:.4f} "
                    f"confidence={sig.confidence:.2f} score={sig.combined_score:.2f}"
                )
                _gtc_result = await self.order_mgr.place_gtc_entry(sig, market, allowed_size)
                if _gtc_result is None:
                    # 记录失败时间，同冷却周期内不再重试
                    self._last_fak_attempt[f"gtc_{market.market_id}"] = _time_mod.time()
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
            """Unix 非阻塞键盘读取器。非 tty 环境（systemd/SSH重定向）返回 None 读取器。"""
            import termios, tty, select
            fd = sys.stdin.fileno()
            if not sys.stdin.isatty():
                # 非交互终端（systemd/后台运行）：键盘循环静默休眠
                return lambda: None, lambda: None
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
            try:
                read_key, cleanup = _make_unix_reader()
            except Exception:
                read_key, cleanup = lambda: None, lambda: None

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

    async def run(self, auto_start: bool = False) -> None:
        """主入口：并发运行所有循环（含键盘监听）。"""
        await self.start()

        if auto_start and not self.dry_run:
            self.start_trading()

        await self.net_mon.start()
        try:
            await asyncio.gather(
                self.run_scan_loop(),
                self.run_trading_loop(),
                self.run_feature_push_loop(),
                self.run_settlement_reconcile_loop(),
                self.run_keyboard_loop(),
            )
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()


async def async_main(config_path: str, auto_start: bool = False) -> None:
    config = load_config(config_path)
    setup_logging(config["logging"].get("level", "INFO"))

    engine = TradingEngine(config)
    if auto_start and not engine.dry_run:
        logger = logging.getLogger(__name__)
        logger.info("--auto-start: 跳过观察模式，直接进入实盘交易")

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
        await engine.run(auto_start=auto_start)
    except (KeyboardInterrupt, asyncio.CancelledError):
        await engine.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description="Polymarket BTC 量化交易系统")
    parser.add_argument(
        "--config",
        default="config/config.yaml",
        help="配置文件路径（默认: config/config.yaml）",
    )
    parser.add_argument(
        "--auto-start",
        action="store_true",
        help="跳过观察模式，启动后直接进入实盘交易（用于服务器无人值守部署）",
    )
    args = parser.parse_args()

    # 单例守卫：必须在任何交易逻辑前获取文件锁，防止双实例并行下单（6-08 事故）
    acquire_singleton_lock()

    try:
        asyncio.run(async_main(args.config, auto_start=args.auto_start))
    except KeyboardInterrupt:
        print("\n已退出")
        sys.exit(0)


if __name__ == "__main__":
    main()
