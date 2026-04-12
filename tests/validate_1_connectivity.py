"""
验证步骤 1: 连通性测试

运行方式: python -m tests.validate_1_connectivity

检查项:
  1. 加载配置文件
  2. 实例化 PolymarketClient
  3. 连接并派生 API 凭证
  4. CLOB 健康检查
  5. USDC 余额查询
  6. BTC 价格数据源
  7. Polymarket 订单簿 WebSocket
"""

import asyncio
import sys

from tests._helpers import load_validated_config, make_console, step

TOTAL = 7


async def main() -> None:
    console = make_console()
    console.rule("[bold]Step 1: 连通性测试[/bold]")
    passed = 0

    # 1. 加载配置
    try:
        config = load_validated_config({"execution": {"dry_run": True}})
        step(console, 1, TOTAL, "加载 config.yaml + .env", "PASS")
        passed += 1
    except Exception as e:
        step(console, 1, TOTAL, f"加载配置失败: {e}", "FAIL")
        console.print(f"\n[bold red]连通性: {passed}/{TOTAL} 通过[/bold red]")
        sys.exit(1)

    # 2. 实例化 PolymarketClient
    try:
        from src.client.polymarket import PolymarketClient

        client = PolymarketClient(config)
        step(console, 2, TOTAL, "实例化 PolymarketClient", "PASS")
        passed += 1
    except Exception as e:
        step(console, 2, TOTAL, f"实例化失败: {e}", "FAIL")
        console.print(f"\n[bold red]连通性: {passed}/{TOTAL} 通过[/bold red]")
        sys.exit(1)

    # 3. 连接（派生 API 凭证）
    try:
        client.connect()
        step(console, 3, TOTAL, "连接 Polymarket（派生 API 凭证）", "PASS")
        passed += 1
    except Exception as e:
        step(console, 3, TOTAL, f"连接失败: {e}", "FAIL")
        console.print(f"\n[bold red]连通性: {passed}/{TOTAL} 通过[/bold red]")
        sys.exit(1)

    # 4. CLOB 健康检查
    try:
        ok = client.get_ok()
        if ok:
            step(console, 4, TOTAL, "CLOB 健康检查 (get_ok)", "PASS")
            passed += 1
        else:
            step(console, 4, TOTAL, "CLOB 健康检查返回 False", "FAIL")
    except Exception as e:
        step(console, 4, TOTAL, f"健康检查异常: {e}", "FAIL")

    # 5. 余额查询
    try:
        balance = client.get_balance()
        if balance >= 1.0:
            step(console, 5, TOTAL, f"USDC 余额: ${balance:.2f}", "PASS")
            passed += 1
        else:
            step(
                console,
                5,
                TOTAL,
                f"USDC 余额过低: ${balance:.2f}（建议 >= $1.00）",
                "WARN",
            )
            passed += 1  # WARN 仍计为通过
    except Exception as e:
        step(console, 5, TOTAL, f"余额查询失败: {e}", "FAIL")

    # 6. BTC 价格数据源
    btc_feed = None
    try:
        from src.data.btc_feed import BtcFeed

        btc_feed = BtcFeed(config)
        await btc_feed.start()

        for _ in range(30):
            if btc_feed.is_ready():
                break
            await asyncio.sleep(1)

        if btc_feed.is_ready():
            price = btc_feed.get_price()
            step(console, 6, TOTAL, f"BTC 价格源就绪: ${price:,.2f}", "PASS")
            passed += 1
        else:
            step(console, 6, TOTAL, "BTC 价格源 30s 内未就绪", "FAIL")
    except Exception as e:
        step(console, 6, TOTAL, f"BTC 价格源异常: {e}", "FAIL")
    finally:
        if btc_feed:
            await btc_feed.stop()

    # 7. Polymarket 订单簿 WebSocket
    ob_manager = None
    try:
        from src.data.orderbook import OrderbookManager

        ob_manager = OrderbookManager()
        await ob_manager.start()
        await asyncio.sleep(3)
        step(console, 7, TOTAL, "Polymarket 订单簿 WS 连接正常", "PASS")
        passed += 1
    except Exception as e:
        step(console, 7, TOTAL, f"订单簿 WS 异常: {e}", "FAIL")
    finally:
        if ob_manager:
            await ob_manager.stop()

    # 汇总
    console.print()
    if passed == TOTAL:
        console.print(f"[bold green]连通性: {passed}/{TOTAL} 全部通过[/bold green]")
    else:
        console.print(f"[bold red]连通性: {passed}/{TOTAL} 通过[/bold red]")
        sys.exit(1)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(1)
