"""
验证步骤 5: 小额实盘测试

运行方式: python -m tests.validate_5_live_small [--duration 1800] [--max-position 10]

功能:
  - dry_run=False，真实下单
  - 强制保守风控: max_markets=1, max_position=10 USDC
  - 预检: 连接验证 + 余额检查 + 风控参数展示
  - 交互确认后才启动交易
  - 结束后打印 P&L 和余额变化
"""

import argparse
import asyncio
import sys

from tests._helpers import (
    confirm_proceed,
    load_validated_config,
    make_console,
    print_table,
    step,
)


async def main(duration_s: int, max_position: float) -> None:
    console = make_console()
    console.rule("[bold red]Step 5: Live Small Test[/bold red]")

    order_size = min(max_position, 10.0)
    config = load_validated_config({
        "execution": {
            "dry_run": False,
            "order_size_usdc": order_size,
        },
        "risk": {
            "max_position_usdc": max_position,
            "max_total_usdc": max_position * 2,
            "max_markets": 1,
        },
    })

    from src.client.polymarket import PolymarketClient

    client = PolymarketClient(config)

    # Pre-check 1: Connection
    try:
        client.connect()
        if not client.get_ok():
            step(console, 1, 3, "Polymarket connection failed", "FAIL")
            sys.exit(1)
        step(console, 1, 3, "Polymarket connected", "PASS")
    except Exception as e:
        step(console, 1, 3, f"Connection error: {e}", "FAIL")
        sys.exit(1)

    # Pre-check 2: Balance
    try:
        initial_balance = client.get_balance()
        if initial_balance < max_position:
            step(
                console, 2, 3,
                f"Insufficient balance: ${initial_balance:.2f} < ${max_position:.2f}",
                "FAIL",
            )
            sys.exit(1)
        step(console, 2, 3, f"USDC balance: ${initial_balance:.2f}", "PASS")
    except Exception as e:
        step(console, 2, 3, f"Balance query failed: {e}", "FAIL")
        sys.exit(1)

    # Pre-check 3: Risk params
    print_table(
        console,
        "Risk Parameters",
        ["Param", "Value"],
        [
            ["dry_run", "[bold red]False (LIVE)[/bold red]"],
            ["order_size_usdc", f"${order_size:.2f}"],
            ["max_position_usdc", f"${max_position:.2f}"],
            ["max_total_usdc", f"${max_position * 2:.2f}"],
            ["max_markets", "1"],
            ["duration", f"{duration_s // 60} min"],
        ],
    )
    step(console, 3, 3, "Risk params confirmed", "INFO")

    # Interactive confirmation
    confirmed = confirm_proceed(
        f"WARNING: LIVE TRADING MODE - Real USDC will be used!\n"
        f"  Order size:     ${order_size:.2f} USDC\n"
        f"  Max position:   ${max_position:.2f} USDC\n"
        f"  Max exposure:   ${max_position * 2:.2f} USDC\n"
        f"  Balance:        ${initial_balance:.2f} USDC\n"
        f"\nType 'yes' to proceed:"
    )
    if not confirmed:
        console.print("[yellow]Live test cancelled.[/yellow]")
        sys.exit(0)

    # Start trading engine
    from src.main import TradingEngine, setup_logging

    setup_logging(config["logging"].get("level", "INFO"))

    console.print(
        f"\n[bold red]Live trading started, duration {duration_s // 60} min. Ctrl+C to stop.[/bold red]"
    )

    engine = TradingEngine(config)

    async def _auto_stop():
        await asyncio.sleep(duration_s)
        engine._running = False

    try:
        await engine.start()

        await asyncio.gather(
            engine.run_scan_loop(),
            engine.run_trading_loop(),
            _auto_stop(),
        )
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        await engine.stop()

    # Trade summary
    console.print()
    console.rule("[bold]Live Test Summary[/bold]")

    final_balance = client.get_balance()
    balance_delta = final_balance - initial_balance

    console.print(f"  Trades:          {engine.pos_mgr.trade_count}")
    console.print(f"  Total P&L:       ${engine.pos_mgr.total_pnl:+.2f}")
    console.print(
        f"  Win rate:        {engine.pos_mgr.win_rate:.0%}"
        if engine.pos_mgr.trade_count > 0
        else "  Win rate:        N/A (no settled trades)"
    )
    console.print(f"  Initial balance: ${initial_balance:.2f}")
    console.print(f"  Final balance:   ${final_balance:.2f}")
    console.print(f"  Balance delta:   ${balance_delta:+.2f}")
    console.print(f"\n  Trade log: logs/trades.csv")

    # Check residual orders
    try:
        open_orders = client.get_open_orders()
        if open_orders:
            console.print(
                f"[yellow]  Warning: {len(open_orders)} residual orders (should have been cancelled)[/yellow]"
            )
        else:
            console.print("  [green]No residual orders[/green]")
    except Exception:
        pass

    console.print("[bold]Live test complete[/bold]")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Live small test")
    parser.add_argument(
        "--duration", type=int, default=1800, help="Duration in seconds (default 1800 = 30min)"
    )
    parser.add_argument(
        "--max-position",
        type=float,
        default=10.0,
        help="Max position per market in USDC (default 10)",
    )
    args = parser.parse_args()

    try:
        asyncio.run(main(args.duration, args.max_position))
    except KeyboardInterrupt:
        print("\nInterrupted")
        sys.exit(1)
