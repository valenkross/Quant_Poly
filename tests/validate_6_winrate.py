"""
胜率验证测试

Dry-run 模式运行系统，等待市场自然结算，统计信号方向胜率。
默认运行 30 分钟（约 6 个 5min 市场周期）。

用法:
  python -m tests.validate_6_winrate               # 运行 30 分钟
  python -m tests.validate_6_winrate --minutes 60   # 运行 60 分钟
"""

import argparse
import asyncio
import logging
import signal
import sys
import time
from datetime import datetime, timezone

import yaml

from src.main import TradingEngine, load_config, setup_logging

logger = logging.getLogger("winrate_test")


async def run_winrate_test(config_path: str, run_minutes: float) -> None:
    config = load_config(config_path)
    setup_logging("INFO")

    # 强制 dry_run
    config["execution"]["dry_run"] = True
    # 减少循环间隔，加快采集
    config["execution"]["loop_interval_s"] = 3

    engine = TradingEngine(config)

    logger.info("=" * 60)
    logger.info(f"胜率测试启动 — dry_run 模式，运行 {run_minutes:.0f} 分钟")
    logger.info("=" * 60)

    try:
        await engine.start()
    except Exception as e:
        logger.error(f"启动失败: {e}")
        return

    start_time = time.time()
    deadline = start_time + run_minutes * 60

    # 并发运行所有循环
    async def run_with_timeout():
        tasks = [
            asyncio.create_task(engine.run_scan_loop(), name="scan"),
            asyncio.create_task(engine.run_trading_loop(), name="trading"),
        ]
        try:
            while time.time() < deadline and engine._running:
                await asyncio.sleep(5)
                elapsed = time.time() - start_time
                pm = engine.pos_mgr

                # 每 60s 打印一次中期统计
                if int(elapsed) % 60 < 6:
                    active_pos = len(pm.all_positions())
                    logger.info(
                        f"[{elapsed/60:.1f}min] "
                        f"已结算={pm.trade_count}笔 "
                        f"胜率={pm.win_rate:.0%} "
                        f"累计P&L=${pm.total_pnl:+.2f} "
                        f"活跃持仓={active_pos} "
                        f"BTC=${engine.btc_feed.get_price() or 0:,.2f}"
                    )
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        await run_with_timeout()
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass

    # ====== 最终报告 ======
    pm = engine.pos_mgr
    elapsed = time.time() - start_time

    logger.info("")
    logger.info("=" * 60)
    logger.info("胜率测试最终报告")
    logger.info("=" * 60)
    logger.info(f"运行时长: {elapsed/60:.1f} 分钟")
    logger.info(f"已结算市场: {pm.trade_count} 笔")
    logger.info(f"胜率: {pm.win_rate:.1%} ({pm._win_count}W / {pm.trade_count - pm._win_count}L)")
    logger.info(f"累计 P&L: ${pm.total_pnl:+.2f}")
    logger.info(f"未结算持仓: {len(pm.all_positions())} 笔")

    if pm.trade_count > 0:
        avg_pnl = pm.total_pnl / pm.trade_count
        logger.info(f"平均每笔 P&L: ${avg_pnl:+.2f}")

    # 打印每笔交易明细
    logger.info("-" * 60)
    logger.info("交易明细:")
    sell_count = 0
    settle_count = 0
    for trade in pm._trade_history:
        if trade.action in ("SETTLE", "SELL"):
            if trade.action == "SELL":
                sell_count += 1
                action_label = "SELL  "
            else:
                settle_count += 1
                action_label = "SETTLE"
            logger.info(
                f"  {trade.outcome:4s} | {action_label} | {trade.direction:5s} | "
                f"{trade.shares:.1f}份 @{trade.price:.2f} | "
                f"P&L=${trade.pnl:+.2f} | 市场={trade.market_id[:20]}"
            )
    if sell_count > 0 or settle_count > 0:
        logger.info(f"  提前退出(SELL): {sell_count}笔 | 自然结算(SETTLE): {settle_count}笔")

    # 未结算持仓
    if pm.all_positions():
        logger.info("-" * 60)
        logger.info("未结算持仓:")
        for pos in pm.all_positions():
            logger.info(
                f"  {pos.direction:5s} | {pos.shares:.1f}份 "
                f"@{pos.avg_price:.3f} | "
                f"当前={pos.current_price:.3f} | "
                f"未实现={pos.unrealized_pnl_pct:+.1%} | "
                f"市场={pos.market_id[:20]}"
            )

    logger.info("=" * 60)

    # 控制台也输出
    print("\n" + "=" * 60)
    print(f"胜率测试完成 — {elapsed/60:.1f} 分钟")
    print(f"结算: {pm.trade_count}笔 | 胜率: {pm.win_rate:.1%} | P&L: ${pm.total_pnl:+.2f}")
    if pm.trade_count > 0:
        print(f"胜: {pm._win_count} | 负: {pm.trade_count - pm._win_count} | 平均: ${pm.total_pnl/pm.trade_count:+.2f}/笔")
    print(f"未结算: {len(pm.all_positions())}笔")
    print("=" * 60)

    await engine.stop()


def main():
    parser = argparse.ArgumentParser(description="Polymarket BTC 信号胜率测试")
    parser.add_argument("--config", default="config/config.yaml")
    parser.add_argument("--minutes", type=float, default=30, help="运行时长（分钟）")
    args = parser.parse_args()

    try:
        asyncio.run(run_winrate_test(args.config, args.minutes))
    except KeyboardInterrupt:
        print("\n手动中断")
        sys.exit(0)


if __name__ == "__main__":
    main()
