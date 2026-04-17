"""
OBI 模型胜率验证脚本

从 system.log 回放 DIAG 行（需含 obi= 字段，即新格式日志），
模拟 OBIModel 信号逻辑，与 Gamma API 结算对比。

使用方法：
    python tests/validate_model_obi.py

注意：需要新格式日志（DIAG 行含 obi= 字段）。
      如日志为旧格式，先启动系统收集 1 小时数据再运行。
"""

import asyncio
import math
import re
from collections import defaultdict

import aiohttp

LOG_PATH = "logs/system.log"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"

# OBIModel 参数
MIN_OBI_STRENGTH = 0.65
STEEPNESS = 2.5
MIN_EDGE = 0.04
MAX_ACTIVE_WINDOW_S = 270
MIN_ACTIVE_WINDOW_S = 30


def simulate_obi_signal(obi_raw, mid_up, time_remaining):
    """模拟 OBIModel.compute() 逻辑"""
    if not (MIN_ACTIVE_WINDOW_S < time_remaining < MAX_ACTIVE_WINDOW_S):
        return None
    if abs(obi_raw) < MIN_OBI_STRENGTH:
        return None

    direction = "UP" if obi_raw > 0 else "DOWN"
    p_up = 0.5 + 0.5 * math.tanh(obi_raw * STEEPNESS)

    if direction == "UP":
        edge = p_up - mid_up
    else:
        edge = (1.0 - p_up) - (1.0 - mid_up)
    edge = abs(edge)

    # 追高过滤
    if direction == "UP" and mid_up > p_up - 0.02:
        return None
    if direction == "DOWN" and (1.0 - mid_up) > (1.0 - p_up) - 0.02:
        return None

    if edge < MIN_EDGE:
        return None

    confidence = min(abs(obi_raw) / MIN_OBI_STRENGTH, 2.0)
    return direction, edge, confidence, p_up


def parse_log():
    """解析含 obi= 字段的新格式 DIAG 行"""
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    # 新格式 DIAG（含 obi=）
    diag_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"\[DIAG\].*?T=([\d.]+)s.*?"
        r"mid=([\d.]+).*?"
        r"obi=([-\d.]+).*?"
        r"start=\$([\d,]+\.\d+).*?"
        r"BTC=\$([\d,]+\.\d+)\(CL\)"
    )

    win_pat = re.compile(
        r"当前窗口市场: (\w+) 剩余(\d+)s 开盘价=\$([\d,]+\.\d+)"
    )

    market_info = {}
    for line in lines:
        m = win_pat.search(line)
        if m:
            mid, rem, op = m.group(1), int(m.group(2)), float(m.group(3).replace(",", ""))
            if op > 0 and mid not in market_info:
                market_info[mid] = op

    open_to_market = {round(v, 1): k for k, v in market_info.items()}

    diag_by_market = defaultdict(list)
    new_format_count = 0
    for line in lines:
        m = diag_pat.search(line)
        if m:
            new_format_count += 1
            t = float(m.group(2))
            mid_up = float(m.group(3))
            obi = float(m.group(4))
            start = float(m.group(5).replace(",", ""))
            market_id = open_to_market.get(round(start, 1))
            if market_id:
                diag_by_market[market_id].append({
                    "t": t, "mid_up": mid_up, "obi": obi, "start": start,
                })

    print(f"新格式 DIAG 行: {new_format_count}")
    return diag_by_market, set(diag_by_market.keys())


async def fetch_settlements(market_ids):
    import json as _json
    results = {}
    ids = list(market_ids)
    connector = aiohttp.TCPConnector(ssl=False, limit=5)
    async with aiohttp.ClientSession(connector=connector) as session:
        for i in range(0, len(ids), 10):
            chunk = ids[i:i+10]
            tasks = [
                session.get(f"{GAMMA_HOST}/markets/{mid}",
                            proxy=PROXY, timeout=aiohttp.ClientTimeout(total=15), ssl=False)
                for mid in chunk
            ]
            resps = await asyncio.gather(*tasks, return_exceptions=True)
            for mid, resp in zip(chunk, resps):
                try:
                    if isinstance(resp, Exception):
                        continue
                    async with resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json(content_type=None)
                        outcomes_raw = data.get("outcomes", [])
                        prices_raw = data.get("outcomePrices", [])
                        outcomes = _json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
                        prices = _json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
                        for o, p in zip(outcomes, prices):
                            if float(p) >= 0.99:
                                results[mid] = o.strip().upper()
                except Exception:
                    pass
            await asyncio.sleep(0.3)
    return results


def report(diag_by_market, settlements):
    total, correct = 0, 0
    by_obi = defaultdict(lambda: [0, 0])
    by_t = defaultdict(lambda: [0, 0])

    for market_id, entries in diag_by_market.items():
        if market_id not in settlements:
            continue
        actual = settlements[market_id]

        for e in entries:
            result = simulate_obi_signal(e["obi"], e["mid_up"], e["t"])
            if result is None:
                continue
            direction, edge, conf, p_up = result
            is_correct = direction == actual
            total += 1
            correct += is_correct

            obi_abs = abs(e["obi"])
            if obi_abs < 0.70:
                ok = "0.65-0.70"
            elif obi_abs < 0.80:
                ok = "0.70-0.80"
            elif obi_abs < 0.90:
                ok = "0.80-0.90"
            else:
                ok = ">0.90"
            by_obi[ok][1] += 1
            by_obi[ok][0] += is_correct

            if e["t"] <= 90:
                tk = "T<=90s"
            elif e["t"] <= 180:
                tk = "T<=180s"
            else:
                tk = "T<=270s"
            by_t[tk][1] += 1
            by_t[tk][0] += is_correct

    print("\n" + "=" * 55)
    print("OBI 模型信号验证报告")
    print("=" * 55)

    if total == 0:
        print("\n无有效信号。可能原因：")
        print("  1. 日志为旧格式（无 obi= 字段）")
        print("  2. OBI 强度不足（|OBI| < 0.65）")
        print("  3. 需要更多数据")
        return

    pct = correct / total * 100
    print(f"\n总信号: {total}  准确: {correct}  准确率: {pct:.1f}%")

    print("\n--- OBI 强度分桶 ---")
    for k in ["0.65-0.70", "0.70-0.80", "0.80-0.90", ">0.90"]:
        c, t = by_obi[k]
        if t:
            print(f"  {k:12}: {c}/{t} = {c/t*100:.1f}%")

    print("\n--- 剩余时间分桶 ---")
    for k in ["T<=90s", "T<=180s", "T<=270s"]:
        c, t = by_t[k]
        if t:
            print(f"  {k:10}: {c}/{t} = {c/t*100:.1f}%")


async def main():
    print("解析日志...")
    diag_by_market, all_markets = parse_log()
    print(f"找到 {len(all_markets)} 个市场含新格式 DIAG")

    if not all_markets:
        print("\n需要先收集新格式日志数据：")
        print("  1. 启动系统（dry_run=true）运行 1 小时")
        print("  2. 停机后重新运行本脚本")
        return

    print(f"查询结算结果...")
    settlements = await fetch_settlements(all_markets)
    print(f"获得结算 {len(settlements)} 个")

    report(diag_by_market, settlements)


if __name__ == "__main__":
    asyncio.run(main())
