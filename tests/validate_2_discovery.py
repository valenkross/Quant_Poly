"""
验证步骤 2: 市场发现

运行方式: python -m tests.validate_2_discovery

功能:
  - 扫描当前活跃的 BTC 5min 市场
  - 展示市场详情表格（market_id, question, token_ids, resolution_time）
  - 交叉验证 token_id 有效性（通过 CLOB 订单簿查询）
"""

import asyncio
import sys
from datetime import datetime, timezone

from tests._helpers import (
    load_validated_config,
    make_console,
    print_table,
    run_with_timeout,
    step,
)


async def main() -> None:
    console = make_console()
    console.rule("[bold]Step 2: 市场发现[/bold]")

    config = load_validated_config(
        {"markets": {"btc_5min": True}, "execution": {"dry_run": True}}
    )

    from src.client.polymarket import PolymarketClient
    from src.discovery.market_scanner import MarketScanner

    scanner = MarketScanner(config)
    client = PolymarketClient(config)

    # 连接客户端
    try:
        client.connect()
        step(console, 1, 3, "Polymarket 客户端连接", "PASS")
    except Exception as e:
        step(console, 1, 3, f"客户端连接失败: {e}", "FAIL")
        sys.exit(1)

    # 扫描活跃市场
    try:
        markets = await run_with_timeout(
            scanner.scan_active_markets(), 15.0, "市场扫描"
        )
        step(console, 2, 3, f"发现 {len(markets)} 个活跃市场", "PASS" if markets else "WARN")
    except Exception as e:
        step(console, 2, 3, f"市场扫描失败: {e}", "FAIL")
        await scanner.close()
        sys.exit(1)

    if not markets:
        console.print(
            "\n[yellow]未发现活跃市场 — 可能不在 Polymarket BTC 5min 交易时段。[/yellow]"
        )
        await scanner.close()
        sys.exit(0)

    # 展示市场表格
    rows = []
    for i, m in enumerate(markets, 1):
        if isinstance(m.resolution_time, datetime):
            res_time = m.resolution_time
        else:
            res_time = datetime.fromtimestamp(m.resolution_time, tz=timezone.utc)
        rows.append([
            str(i),
            m.market_id[:24] + "...",
            (m.question or "N/A")[:50],
            m.token_id_up[:20] + "...",
            m.token_id_down[:20] + "...",
            res_time.strftime("%H:%M:%S UTC"),
            f"{m.seconds_remaining:.0f}s",
            f"${m.start_price:,.2f}" if m.start_price else "N/A",
        ])

    print_table(
        console,
        "活跃 BTC 5min 市场",
        ["#", "Market ID", "Question", "Token Up", "Token Down", "Resolution", "Remaining", "Start Price"],
        rows,
    )

    # 交叉验证 token_id
    valid_count = 0
    for m in markets:
        try:
            book = client.get_order_book(m.token_id_up)
            if book:
                valid_count += 1
        except Exception:
            pass

    if valid_count == len(markets):
        step(console, 3, 3, f"订单簿验证: {valid_count}/{len(markets)} 市场 token_id 有效", "PASS")
    elif valid_count > 0:
        step(console, 3, 3, f"订单簿验证: {valid_count}/{len(markets)} 市场有效", "WARN")
    else:
        step(console, 3, 3, "订单簿验证: 所有 token_id 查询失败", "FAIL")

    await scanner.close()

    console.print(
        f"\n[bold]市场发现完成: {len(markets)} 个市场, {valid_count} 个 token_id 验证通过[/bold]"
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(1)
