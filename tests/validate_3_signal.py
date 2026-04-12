"""
验证步骤 3: 实时信号观测

运行方式: python -m tests.validate_3_signal [--duration 120]

功能:
  - 启动 BTC 价格源 + 订单簿 + 市场扫描
  - 每 10s 打印一次信号表（P(Up), OBI, Combined, Direction, Edge）
  - 结束后统计信号变化范围，判断信号是否随 BTC 价格变化
"""

import argparse
import asyncio
import sys
import time
from datetime import datetime, timezone

from tests._helpers import (
    load_validated_config,
    make_console,
    run_with_timeout,
    step,
)


async def main(duration_s: int) -> None:
    console = make_console()
    console.rule(f"[bold]Step 3: 信号观测（{duration_s}s）[/bold]")

    config = load_validated_config({"execution": {"dry_run": True}})

    from rich.table import Table

    from src.data.btc_feed import BtcFeed
    from src.data.orderbook import OrderbookManager
    from src.discovery.market_scanner import MarketScanner
    from src.strategy.signal import SignalAggregator

    btc_feed = BtcFeed(config)
    ob_manager = OrderbookManager()
    scanner = MarketScanner(config)
    signal_agg = SignalAggregator(config)

    # 用于追踪信号变化范围
    fv_values: list[float] = []
    obi_values: list[float] = []
    update_count = 0

    try:
        # 启动数据源
        step(console, 1, 4, "启动 BTC 价格源（最多等待 30s）", "INFO")
        await btc_feed.start()
        for _ in range(30):
            if btc_feed.is_ready():
                break
            await asyncio.sleep(1)
        if not btc_feed.is_ready():
            step(console, 1, 4, "BTC 价格源 30s 内未就绪", "FAIL")
            return
        step(console, 1, 4, f"BTC 价格源就绪: ${btc_feed.get_price():,.2f}", "PASS")

        # 扫描市场
        markets = await run_with_timeout(
            scanner.scan_active_markets(), 15.0, "市场扫描"
        )
        if not markets:
            step(console, 2, 4, "无活跃市场，无法观测信号", "WARN")
            console.print("[yellow]请在 Polymarket BTC 5min 交易时段重试。[/yellow]")
            return
        step(console, 2, 4, f"发现 {len(markets)} 个市场", "PASS")

        # 注入开盘价
        btc_now = btc_feed.get_price()
        for m in markets:
            scanner.set_start_price(m.market_id, btc_now)

        # 启动订单簿并订阅
        await ob_manager.start()
        all_tokens = []
        for m in markets:
            all_tokens.extend([m.token_id_up, m.token_id_down])
        if all_tokens:
            await ob_manager.subscribe(all_tokens)
        await asyncio.sleep(5)  # 等待订单簿快照
        step(console, 3, 4, "订单簿已订阅", "PASS")

        # 观测循环
        step(console, 4, 4, f"开始观测，每 10s 刷新一次", "INFO")
        console.print()

        start_time = time.time()
        while time.time() - start_time < duration_s:
            # 重新扫描以获取最新市场
            try:
                markets = await asyncio.wait_for(
                    scanner.scan_active_markets(), timeout=10
                )
            except asyncio.TimeoutError:
                pass

            now = datetime.now(timezone.utc).strftime("%H:%M:%S")
            btc_price = btc_feed.get_price()

            table = Table(
                title=f"[{now}] BTC: ${btc_price:,.2f}  Vol: {btc_feed.get_volatility():.2f}",
                show_lines=True,
            )
            table.add_column("Market", max_width=30)
            table.add_column("P(Up)")
            table.add_column("Mkt Mid")
            table.add_column("OBI")
            table.add_column("Score")
            table.add_column("Dir")
            table.add_column("Edge")
            table.add_column("T-rem")

            has_signal = False
            for m in markets:
                sig = signal_agg.compute(m, btc_feed, ob_manager)
                if sig is None:
                    continue
                has_signal = True

                fv_values.append(sig.fair_value_up)
                obi_values.append(sig.obi_signal)

                dir_style = {
                    "UP": "[green]UP[/green]",
                    "DOWN": "[red]DOWN[/red]",
                    "NONE": "[dim]NONE[/dim]",
                }.get(sig.direction, sig.direction)

                edge_str = f"{sig.edge:+.4f}"
                if sig.edge > 0.03:
                    edge_str = f"[green]{edge_str}[/green]"
                elif sig.edge < -0.03:
                    edge_str = f"[red]{edge_str}[/red]"

                table.add_row(
                    (m.question or m.market_id)[:30],
                    f"{sig.fair_value_up:.4f}",
                    f"{sig.market_mid_up:.4f}" if sig.market_mid_up else "N/A",
                    f"{sig.obi_signal:+.4f}",
                    f"{sig.combined_score:+.4f}",
                    dir_style,
                    edge_str,
                    f"{sig.time_remaining_s:.0f}s",
                )

            if has_signal:
                update_count += 1
                console.print(table)
                console.print()
            else:
                console.print(f"[{now}] [dim]无有效信号（市场数据不足）[/dim]")

            await asyncio.sleep(10)

    finally:
        await btc_feed.stop()
        await ob_manager.stop()
        await scanner.close()

    # 汇总
    console.rule("[bold]观测汇总[/bold]")
    console.print(f"  观测次数: {update_count}  时长: {duration_s}s  市场数: {len(markets)}")

    if fv_values:
        fv_range = max(fv_values) - min(fv_values)
        console.print(f"  P(Up) 范围: [{min(fv_values):.4f}, {max(fv_values):.4f}]  变幅: {fv_range:.4f}")
        if fv_range > 0.001:
            step(console, 1, 2, "P(Up) 信号有响应变化", "PASS")
        else:
            step(console, 1, 2, "P(Up) 信号几乎不变 — 检查数据源", "WARN")
    else:
        step(console, 1, 2, "无 P(Up) 数据", "WARN")

    if obi_values:
        obi_range = max(obi_values) - min(obi_values)
        console.print(f"  OBI 范围: [{min(obi_values):.4f}, {max(obi_values):.4f}]  变幅: {obi_range:.4f}")
        if obi_range > 0.001:
            step(console, 2, 2, "OBI 信号有响应变化", "PASS")
        else:
            step(console, 2, 2, "OBI 信号几乎不变 — 检查订单簿数据", "WARN")
    else:
        step(console, 2, 2, "无 OBI 数据", "WARN")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="信号观测验证")
    parser.add_argument("--duration", type=int, default=120, help="观测时长（秒，默认 120）")
    args = parser.parse_args()

    try:
        asyncio.run(main(args.duration))
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(1)
