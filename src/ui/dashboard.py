"""
Rich TUI 仪表盘：实时显示交易状态、持仓、信号和 P&L。
每秒刷新一次，使用 rich.Live + Layout。
"""

import logging
from collections import deque
from datetime import datetime, timezone
from typing import Optional

from rich.columns import Columns
from rich.console import Console
from rich.layout import Layout
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich import box


class LogBuffer(logging.Handler):
    """捕获最近 N 条日志记录，供 TUI 面板读取。"""

    def __init__(self, maxlen: int = 30):
        super().__init__()
        self._records: deque[logging.LogRecord] = deque(maxlen=maxlen)
        # 过滤掉 httpx 等噪音 logger
        self._skip_prefixes = ("httpx", "hpack", "h2", "urllib3")

    def emit(self, record: logging.LogRecord) -> None:
        if any(record.name.startswith(p) for p in self._skip_prefixes):
            return
        self._records.append(record)

    def recent(self) -> list[logging.LogRecord]:
        return list(self._records)

from src.data.btc_feed import BtcFeed
from src.execution.position_manager import PositionManager, TradeRecord, CompletedTrade
from src.execution.order_manager import OrderManager
from src.monitoring.network_monitor import NetworkMonitor, EndpointStatus
from src.strategy.signal import Signal
from src.discovery.market_scanner import Market


console = Console()


def _fmt_pnl(val: float) -> Text:
    if val > 0:
        return Text(f"+{val:.2f}", style="bold green")
    elif val < 0:
        return Text(f"{val:.2f}", style="bold red")
    return Text(f"{val:.2f}", style="dim")


def _fmt_direction(direction: str) -> Text:
    if direction == "UP":
        return Text("▲ UP", style="bold green")
    elif direction == "DOWN":
        return Text("▼ DOWN", style="bold red")
    return Text("— NONE", style="dim")


def _fmt_edge(edge: float) -> Text:
    if edge >= 0.05:
        return Text(f"{edge:+.3f}", style="bold green")
    elif edge >= 0.03:
        return Text(f"{edge:+.3f}", style="green")
    return Text(f"{edge:+.3f}", style="dim")


def build_header(btc_feed: BtcFeed, balance: float, dry_run: bool, state: str = "") -> Panel:
    price = btc_feed.get_price()
    vol = btc_feed.get_volatility()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    price_str = f"${price:,.2f}" if price else "N/A"

    if dry_run:
        mode_str = "[bold yellow]纸交易[/]"
    elif state == "TRADING":
        mode_str = "[bold green on black] ▶ 实盘交易中 [/]"
    elif state == "CONFIRMING":
        mode_str = "[bold yellow on black] ? 按 Y 确认启动 / N 取消 [/]"
    elif state == "STOPPED":
        mode_str = "[bold red on white] ■ 已紧急停止 [/]"
    elif state == "DAILY_STOPPED":
        mode_str = "[bold red on yellow] ⛔ 日内亏损停机 [/]"
    else:  # OBSERVING
        mode_str = "[bold cyan]观察模式[/]"

    content = (
        f"[bold cyan]BTC/USDT:[/] [bold white]{price_str}[/]  "
        f"[dim]Vol(60m): {vol:.2f}[/]  "
        f"[bold cyan]余额:[/] [bold white]${balance:.2f}[/]  "
        f"模式: {mode_str}  [dim]{now}[/]"
    )
    return Panel(content, title="[bold]BTC 5min Quant Trader[/]", border_style="blue")


def build_markets_table(
    markets: list[Market],
    signals: dict[str, Signal],
    pos_mgr: PositionManager,
    order_mgr: OrderManager,
) -> Panel:
    table = Table(
        box=box.SIMPLE_HEAVY,
        show_header=True,
        header_style="bold magenta",
        expand=True,
    )
    table.add_column("市场", style="cyan", no_wrap=True)
    table.add_column("剩余时间", justify="right")
    table.add_column("公允P(Up)", justify="right")
    table.add_column("市场价", justify="right")
    table.add_column("Edge", justify="right")
    table.add_column("信号", justify="center")
    table.add_column("持仓", justify="right")
    table.add_column("未实现P&L", justify="right")

    for market in markets:
        sig = signals.get(market.market_id)
        pos = pos_mgr.get_position(market.market_id)
        order = order_mgr.get_active_order(market.market_id)

        # 剩余时间格式化 mm:ss
        remaining = int(market.seconds_remaining)
        mm, ss = divmod(max(remaining, 0), 60)
        if remaining <= 30:
            time_str = f"[bold red]{mm:02d}:{ss:02d}[/]"
        elif remaining <= 60:
            time_str = f"[yellow]{mm:02d}:{ss:02d}[/]"
        else:
            time_str = f"{mm:02d}:{ss:02d}"

        # 信号列
        if sig:
            fv_str = f"{sig.fair_value_up:.3f}"
            mid_str = f"{sig.market_mid_up:.3f}"
            edge_text = _fmt_edge(sig.combined_score)
            dir_text = _fmt_direction(sig.direction)
        else:
            fv_str = "—"
            mid_str = "—"
            edge_text = Text("—", style="dim")
            dir_text = Text("—", style="dim")

        # 持仓列
        if pos:
            pos_str = f"${pos.cost:.2f} {pos.direction}"
            pnl_text = _fmt_pnl(pos.unrealized_pnl)
        elif order:
            pos_str = f"[dim]挂单 ${order.size:.2f}[/]"
            pnl_text = Text("—", style="dim")
        else:
            pos_str = "—"
            pnl_text = Text("—", style="dim")

        table.add_row(
            market.display_name,
            time_str,
            fv_str,
            mid_str,
            edge_text,
            dir_text,
            pos_str,
            pnl_text,
        )

    return Panel(table, title="[bold]活跃市场[/]", border_style="blue")


def _fmt_endpoint(st: EndpointStatus) -> Text:
    """格式化单个 HTTP 端点状态：● 延迟ms 或 ✕ 连续失败数。"""
    if st.last_check == 0.0:
        return Text("...", style="dim")
    if st.ok:
        ms = st.latency_ms
        style = "bold green" if ms < 300 else "yellow" if ms < 800 else "bold red"
        return Text(f"●{ms:.0f}ms", style=style)
    return Text(f"✕{st.fail_streak}", style="bold red")


def build_stats_panel(
    pos_mgr: PositionManager,
    order_mgr: OrderManager,
    net_mon: Optional[NetworkMonitor] = None,
) -> Panel:
    active_orders = len(order_mgr.all_active_orders())
    exposure = pos_mgr.total_exposure()
    pnl = pos_mgr.total_pnl
    win_rate = pos_mgr.win_rate
    trades = pos_mgr.trade_count

    # 行1：交易统计
    stats = Text()
    stats.append("挂单数: ", style="dim")
    stats.append(f"{active_orders}", style="bold white")
    stats.append("  总敞口: ", style="dim")
    stats.append(f"${exposure:.2f}", style="bold white")
    stats.append("  累计P&L: ", style="dim")
    stats.append_text(_fmt_pnl(pnl))
    stats.append("  胜率: ", style="dim")
    win_style = "bold green" if win_rate >= 0.5 else "bold red"
    stats.append(f"{win_rate:.0%} ({trades}笔)", style=win_style)

    # P1.2 Sharpe Ratio（May08 — Dipper_pol Information Theory）
    try:
        sr_stats = pos_mgr.sharpe_stats(recent_hours=24.0)
        if sr_stats["n_recent"] >= 2:
            sr_24h = sr_stats["recent_sr"]
            n24 = sr_stats["n_recent"]
            sr_color = (
                "bold green" if sr_24h >= 1.0
                else "yellow" if sr_24h >= 0.5
                else "bold red"
            )
            stats.append("  SR24h: ", style="dim")
            stats.append(f"{sr_24h:+.2f}({n24})", style=sr_color)
        if sr_stats["n_total"] >= 2 and sr_stats["n_total"] != sr_stats["n_recent"]:
            sr_all = sr_stats["session_sr"]
            stats.append(" SR全部: ", style="dim")
            stats.append(f"{sr_all:+.2f}({sr_stats['n_total']})", style="dim white")
    except Exception:
        pass

    # 行2：网络状态
    if net_mon is not None:
        stats.append("\n")
        stats.append("网络: ", style="dim")
        for name in ("CLOB", "Gamma"):
            st = net_mon.http_status(name)
            stats.append(f"{name} ", style="dim")
            stats.append_text(_fmt_endpoint(st))
            stats.append("  ")
        stats.append("│ BTC-WS: ", style="dim")
        src = net_mon.btc_ws_source()
        stats.append(src, style="bold cyan" if src != "—" else "dim")
        stats.append("  OB-WS: ", style="dim")
        connected, sub_n, inv_n = net_mon.ob_ws_info()
        ob_style = "bold green" if connected else "bold red"
        stats.append("●" if connected else "✕", style=ob_style)
        stats.append(f" {sub_n}订阅", style="dim")
        if inv_n:
            stats.append(f" {inv_n}无效", style="yellow")

    return Panel(stats, title="[bold]统计[/]", border_style="blue")


def _window_label(slug: str) -> str:
    """
    将 slug 转为 Polymarket 风格时间标签（东部时间 ET）。
    btc-updown-5m-1776137100 → "5m 11:25PM ET"（窗口开始时间）
    """
    if not slug:
        return "?"
    try:
        from zoneinfo import ZoneInfo
        ET = ZoneInfo("America/New_York")
        parts = slug.split("-")
        interval_str = parts[-2]   # "5m" / "15m"
        ts_start = int(parts[-1])  # slug 时间戳 = 窗口开始（与 Polymarket 显示一致）
        dt = datetime.fromtimestamp(ts_start, tz=ET)
        return f"{interval_str} {dt.strftime('%I:%M%p ET').lstrip('0')}"
    except Exception:
        return slug[-10:] if len(slug) > 10 else slug


def build_trades_panel(pos_mgr: PositionManager) -> Panel:
    table = Table(box=box.SIMPLE, show_header=True, header_style="bold", expand=True)
    table.add_column("窗口",    style="cyan",  no_wrap=True, min_width=8)
    table.add_column("方向",                   no_wrap=True, min_width=6)
    table.add_column("买价×份", justify="right", no_wrap=True, min_width=10)
    table.add_column("成本",    justify="right", no_wrap=True, min_width=6)
    table.add_column("出场",    justify="right", no_wrap=True, min_width=14)
    table.add_column("收益",    justify="right", no_wrap=True, min_width=6)
    table.add_column("P&L",     justify="right", no_wrap=True, min_width=7)
    table.add_column("结果",                   no_wrap=True, min_width=6)

    for ct in pos_mgr.completed_trades(8):
        dir_text  = _fmt_direction(ct.direction)
        label     = _window_label(ct.slug)

        buy_px    = f"{ct.buy_price:.2f}×{ct.buy_shares:.0f}"
        buy_cost  = f"${ct.buy_amount:.2f}"

        if ct.sell_time:
            sell_ts   = ct.sell_time[11:16] if len(ct.sell_time) > 16 else ct.sell_time[-5:]
            action    = ct.sell_action          # "SELL" / "SETTLE"
            sell_str  = f"{sell_ts} {action} {ct.sell_price:.2f}×{ct.sell_shares:.0f}"
            sell_amt  = f"${ct.sell_amount:.2f}"
            pnl_text  = _fmt_pnl(ct.pnl)
        else:
            sell_str  = "[dim]持仓中[/]"
            sell_amt  = "—"
            pnl_text  = Text("—", style="dim")

        if ct.outcome == "WIN":
            outcome_text = Text("✓ WIN",  style="bold green")
        elif ct.outcome == "LOSS":
            outcome_text = Text("✗ LOSS", style="bold red")
        else:
            outcome_text = Text("...",    style="dim")

        table.add_row(
            label, dir_text,
            buy_px, buy_cost,
            sell_str, sell_amt,
            pnl_text, outcome_text,
        )

    return Panel(table, title="[bold]交易记录[/]", border_style="blue")


def build_log_panel(log_buffer: LogBuffer) -> Panel:
    table = Table(box=box.SIMPLE, show_header=False, expand=True, padding=(0, 1))
    table.add_column("时间",  no_wrap=True, min_width=8,  style="dim")
    table.add_column("级别",  no_wrap=True, min_width=5)
    table.add_column("消息",  no_wrap=False)

    _level_style = {
        "DEBUG":    "dim",
        "INFO":     "white",
        "WARNING":  "bold yellow",
        "ERROR":    "bold red",
        "CRITICAL": "bold red reverse",
    }

    for record in log_buffer.recent():
        ts  = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%H:%M:%S")
        lvl = record.levelname
        msg = record.getMessage()
        # 截断过长消息
        if len(msg) > 80:
            msg = msg[:77] + "..."
        style = _level_style.get(lvl, "white")
        lvl_text = Text(lvl[:4], style=style)
        msg_text = Text(msg,     style=style if lvl != "INFO" else "white")
        table.add_row(ts, lvl_text, msg_text)

    return Panel(table, title="[bold]系统日志[/]", border_style="blue")


def build_footer(state: str = "", dry_run: bool = True) -> Panel:
    """底部快捷键提示栏，根据状态显示不同操作。"""
    if dry_run:
        content = "[dim]纸交易模式 — 不会下真实订单[/]  [bold yellow] [Ctrl+C] 退出 [/]"
        border = "dim"
    elif state == "TRADING":
        content = (
            "[bold red] [Q/ESC] 紧急停止 [/]  "
            "[dim]撤销所有挂单并暂停[/]  "
            "[bold yellow] [Ctrl+C] 退出 [/]"
        )
        border = "green"
    elif state == "CONFIRMING":
        content = (
            "[bold green on black] [Y] 确认启动实盘 [/]  "
            "[bold red] [N] 取消 [/]  "
            "[bold yellow] [Ctrl+C] 退出 [/]"
        )
        border = "yellow"
    elif state == "STOPPED":
        content = (
            "[bold red] ■ 已紧急停止 — 所有挂单已撤销 [/]  "
            "[bold green] [S] 重新启动 [/]  "
            "[bold yellow] [Ctrl+C] 退出 [/]"
        )
        border = "red"
    elif state == "DAILY_STOPPED":
        content = (
            "[bold red] ⛔ 日内亏损停机 — 今日不再交易 [/]  "
            "[dim]明日 UTC 00:00 自动重置[/]  "
            "[bold yellow] [Ctrl+C] 退出 [/]"
        )
        border = "red"
    else:  # OBSERVING
        content = (
            "[bold green] [S] 启动实盘交易 [/]  "
            "[dim]当前仅观察信号，不下单[/]  "
            "[bold yellow] [Ctrl+C] 退出 [/]"
        )
        border = "cyan"
    return Panel(content, border_style=border)


class Dashboard:
    """
    TUI 仪表盘控制器。
    在 asyncio 主循环中调用 update() 刷新显示。
    """

    def __init__(
        self,
        btc_feed: BtcFeed,
        pos_mgr: PositionManager,
        order_mgr: OrderManager,
        dry_run: bool = True,
        log_buffer: Optional[LogBuffer] = None,
        net_mon: Optional[NetworkMonitor] = None,
    ):
        self.btc_feed = btc_feed
        self.pos_mgr = pos_mgr
        self.order_mgr = order_mgr
        self.dry_run = dry_run
        self._log_buffer = log_buffer or LogBuffer()
        self._net_mon = net_mon
        self._balance: float = 0.0
        self._markets: list[Market] = []
        self._signals: dict[str, Signal] = {}
        self._live: Optional[Live] = None
        self.emergency_stopped: bool = False
        self.state: str = ""  # 由 TradingEngine 设置

    def start(self) -> None:
        layout = self._build_layout()
        self._live = Live(layout, console=console, refresh_per_second=1, screen=True)
        self._live.start()

    def stop(self) -> None:
        if self._live:
            self._live.stop()

    def set_state(self, state: str) -> None:
        """更新交易状态，刷新 TUI 显示。"""
        self.state = state
        self.emergency_stopped = (state == "STOPPED")
        if self._live:
            self._live.update(self._render())

    def mark_emergency_stopped(self) -> None:
        """标记为紧急停止状态，刷新 TUI 显示。"""
        self.set_state("STOPPED")

    def update(
        self,
        balance: float,
        markets: list[Market],
        signals: dict[str, Signal],
    ) -> None:
        self._balance = balance
        self._markets = markets
        self._signals = signals
        if self._live:
            self._live.update(self._render())

    def _render(self) -> Layout:
        bottom = Layout(name="bottom", ratio=4)
        bottom.split_row(
            Layout(build_trades_panel(self.pos_mgr), name="trades"),
            Layout(build_log_panel(self._log_buffer), name="log"),
        )

        layout = Layout()
        layout.split_column(
            Layout(
                build_header(self.btc_feed, self._balance, self.dry_run, self.state),
                size=3,
                name="header",
            ),
            Layout(
                build_markets_table(
                    self._markets, self._signals, self.pos_mgr, self.order_mgr
                ),
                ratio=3,
                name="markets",
            ),
            Layout(build_stats_panel(self.pos_mgr, self.order_mgr, self._net_mon), size=5, name="stats"),
            bottom,
            Layout(build_footer(self.state, self.dry_run), size=3, name="footer"),
        )
        return layout

    def _build_layout(self) -> Layout:
        return self._render()
