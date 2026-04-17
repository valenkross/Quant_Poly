"""
跨市场相对价值模型验证脚本

原理：从 system.log 解析 5min 和 15min 市场同时段的 mid_up，
计算两者偏离，模拟 CrossMarketModel 信号，与结算结果对比。

注意：此脚本需要 markets.btc_15min=true 运行后的日志，
目前 config 默认只开 5min，因此此脚本主要用于开启 15min 后的验证。

使用方法：
    python tests/validate_model_cross_market.py
"""

import asyncio
import json
import re
from collections import defaultdict

import aiohttp

LOG_PATH = "logs/system.log"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"

MIN_DIVERGENCE = 0.08
CORRECTION_FACTOR = 0.6
MIN_EDGE = 0.04


def parse_log():
    """
    从日志中找同一时间点 5min 和 15min 市场的 mid，
    计算偏离，模拟信号。
    """
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except FileNotFoundError:
        print(f"日志文件不存在: {LOG_PATH}")
        return []

    # DIAG 行：市场ID + mid + T
    diag_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"\[DIAG\].*?市场=(\w+).*?"
        r"T=([\d.]+)s.*?"
        r"mid=([\d.]+)"
    )

    # 按时间戳（分钟精度）和市场分组
    snapshots = defaultdict(dict)
    for line in lines:
        m = diag_pat.search(line)
        if not m:
            continue
        ts, market_id, t_str, mid_str = m.groups()
        minute_key = ts[:16]  # 精确到分钟
        snapshots[minute_key][market_id] = {
            "t": float(t_str),
            "mid_up": float(mid_str),
            "market_id": market_id,
        }

    # 寻找同时有 5min 和 15min 市场的时间点
    signals = []
    for ts_key, markets in snapshots.items():
        market_list = list(markets.values())
        if len(market_list) < 2:
            continue

        # 尝试找两个不同 interval 的市场（通过 mid 差异推断）
        for i, m1 in enumerate(market_list):
            for m2 in market_list[i+1:]:
                divergence = m2["mid_up"] - m1["mid_up"]
                if abs(divergence) < MIN_DIVERGENCE:
                    continue

                # 信号：m1 向 m2 方向纠偏
                direction = "UP" if divergence > 0 else "DOWN"
                edge = abs(divergence) * CORRECTION_FACTOR
                if edge < MIN_EDGE:
                    continue

                signals.append({
                    "ts": ts_key,
                    "market_id": m1["market_id"],
                    "sibling_id": m2["market_id"],
                    "direction": direction,
                    "divergence": divergence,
                    "edge": edge,
                    "t": m1["t"],
                    "current_mid": m1["mid_up"],
                    "sibling_mid": m2["mid_up"],
                })

    return signals


async def fetch_outcome(session, market_id):
    url = f"{GAMMA_HOST}/markets/{market_id}"
    try:
        async with session.get(url, proxy=PROXY, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            outcome_prices = data.get("outcomePrices")
            if isinstance(outcome_prices, str):
                outcome_prices = json.loads(outcome_prices)
            if not outcome_prices or len(outcome_prices) < 2:
                return None
            up_price = float(outcome_prices[0])
            dn_price = float(outcome_prices[1])
            if up_price > 0.9:
                return "UP"
            elif dn_price > 0.9:
                return "DOWN"
            return None
    except Exception:
        return None


async def main():
    signals = parse_log()
    print(f"解析到跨市场信号: {len(signals)} 个")

    if not signals:
        print("无跨市场信号。确认：")
        print("  1. config.yaml 中 markets.btc_15min: true")
        print("  2. 系统已运行并产生 DIAG 日志")
        return

    connector = aiohttp.TCPConnector(ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_outcome(session, s["market_id"]) for s in signals]
        outcomes = await asyncio.gather(*tasks)

    settled = [(s, o) for s, o in zip(signals, outcomes) if o is not None]
    print(f"已结算: {len(settled)} / {len(signals)}")
    if not settled:
        print("无已结算数据")
        return

    correct = sum(1 for s, o in settled if s["direction"] == o)
    total = len(settled)
    print(f"\n=== 整体准确率: {correct}/{total} = {correct/total:.1%} ===\n")

    # 按偏离大小分层
    print("=== 按偏离大小分层 ===")
    buckets = [(0.08, 0.12, "8-12c"), (0.12, 0.18, "12-18c"), (0.18, 1.0, ">18c")]
    print(f"{'偏离段':<10} {'正确':>6} {'总计':>6} {'准确率':>8}")
    for lo, hi, label in buckets:
        bucket = [(s, o) for s, o in settled if lo <= abs(s["divergence"]) < hi]
        if not bucket:
            continue
        c = sum(1 for s, o in bucket if s["direction"] == o)
        print(f"{label:<10} {c:>6} {len(bucket):>6} {c/len(bucket):>8.1%}")


if __name__ == "__main__":
    asyncio.run(main())
