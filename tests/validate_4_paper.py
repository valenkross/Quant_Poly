"""
验证步骤 4: 纸交易（Dry Run）

运行方式: python -m tests.validate_4_paper [--duration 1800]

功能:
  - 强制 dry_run=True，运行完整 TradingEngine
  - 含 TUI 仪表盘、扫描循环、交易循环
  - 定时自动停止，打印交易统计
"""

import argparse
import asyncio
import sys

from tests._helpers import load_validated_config, make_console


async def main(duration_s: int) -> None:
    console = make_console()
    console.rule("[bold]Step 4: 纸交易[/bold]")

    config = load_validated_config({"execution": {"dry_run": True}})

    from src.main import TradingEngine, setup_logging

    setup_logging(config["logging"].get("level", "INFO"))

    console.print(
        f"[bold]启动纸交易，时长 {duration_s // 60} 分钟。按 Ctrl+C 提前退出。[/bold]"
    )
    console.print("[dim]dry_run=True — 不会提交真实订单[/dim]\n")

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

    # 交易统计
    console.print()
    console.rule("[bold]纸交易统计[/bold]")
    console.print(f"  交易笔数: {engine.pos_mgr.trade_count}")
    console.print(f"  累计 P&L:  ${engine.pos_mgr.total_pnl:+.2f}")
    console.print(
        f"  胜率:      {engine.pos_mgr.win_rate:.0%}"
        if engine.pos_mgr.trade_count > 0
        else "  胜率:      N/A（无已结算交易）"
    )
    console.print("[bold green]纸交易完成[/bold green]")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="纸交易验证")
    parser.add_argument(
        "--duration", type=int, default=1800, help="运行时长（秒，默认 1800 = 30min）"
    )
    args = parser.parse_args()

    try:
        asyncio.run(main(args.duration))
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(1)
