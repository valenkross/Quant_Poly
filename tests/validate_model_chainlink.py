"""
Chainlink 模型胜率验证脚本

从 system.log 回放 DIAG 行，模拟 ChainlinkModel 信号逻辑：
  signal = "UP" if cl_price > start_price + min_cl_disp else
           "DOWN" if cl_price < start_price - min_cl_disp else None

与 Gamma API 权威结算结果对比，输出准确率分析。

使用方法：
    python tests/validate_model_chainlink.py
"""

import asyncio
import math
import re
from collections import defaultdict

import aiohttp

LOG_PATH = "logs/system.log"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"

# 模型参数（与 config/config.yaml signal_models.chainlink 保持一致）
ACTIVE_WINDOW_S = 90
MIN_CL_DISP = 50.0       # $50
CL_DISP_SCALE = 300.0
MIN_EDGE = 0.05


def simulate_signal(cl_price, start_price, mid_up, time_remaining):
    """模拟 ChainlinkModel Layer1 信号，返回 (direction, edge, p_up) 或 None"""
    if time_remaining > ACTIVE_WINDOW_S or time_remaining < 15:
        return None

    settlement_disp = cl_price - start_price
    if abs(settlement_disp) < MIN_CL_DISP:
        return None

    direction = "UP" if settlement_disp > 0 else "DOWN"
    disp_norm = abs(settlement_disp) / CL_DISP_SCALE
    p_settle = 0.5 + 0.5 * math.tanh(disp_norm * 2)

    if direction == "UP":
        p_up = p_settle
        edge = abs(p_up - mid_up)
    else:
        p_up = 1.0 - p_settle
        edge = abs((1.0 - p_up) - (1.0 - mid_up))

    if edge < MIN_EDGE:
        return None

    return direction, edge, p_up


def parse_log():
    """解析 DIAG 行，按市场分组"""
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    # 窗口市场行：市场ID + 开盘价
    win_pat = re.compile(
        r"当前窗口市场: (\w+) 剩余(\d+)s 开盘价=\$([\d,]+\.\d+)"
    )
    # DIAG 行：T + mid + start + CL价格
    diag_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"\[DIAG\].*?T=([\d.]+)s.*?"
        r"mid=([\d.]+).*?"
        r"start=\$([\d,]+\.\d+).*?"
        r"BTC=\$([\d,]+\.\d+)\(CL\)"
    )

    # 建立 start_price → market_id 映射
    market_info = {}
    for line in lines:
        m = win_pat.search(line)
        if m:
            mid, rem, op = m.group(1), int(m.group(2)), float(m.group(3).replace(",", ""))
            if op > 0 and mid not in market_info:
                market_info[mid] = op

    open_to_market = {}
    for mid, op in market_info.items():
        key = round(op, 1)
        open_to_market[key] = mid

    # 解析 DIAG 行，按市场归组
    diag_by_market = defaultdict(list)
    for line in lines:
        m = diag_pat.search(line)
        if m:
            t = float(m.group(2))
            mid_up = float(m.group(3))
            start = float(m.group(4).replace(",", ""))
            cl_price = float(m.group(5).replace(",", ""))
            market_id = open_to_market.get(round(start, 1))
            if market_id:
                diag_by_market[market_id].append({
                    "t": t, "mid_up": mid_up,
                    "start": start, "cl_price": cl_price,
                })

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
            print(f"  {min(i+10, len(ids))}/{len(ids)} 已查，结算 {len(results)} 个")
            await asyncio.sleep(0.3)
    return results


def report(diag_by_market, settlements):
    total, correct = 0, 0
    by_disp = defaultdict(lambda: [0, 0])   # bucket → [correct, total]
    by_t = defaultdict(lambda: [0, 0])       # T bucket → [correct, total]
    by_market_detail = {}

    for market_id, entries in diag_by_market.items():
        if market_id not in settlements:
            continue
        actual = settlements[market_id]

        mkt_total, mkt_correct = 0, 0
        for e in entries:
            result = simulate_signal(e["cl_price"], e["start"], e["mid_up"], e["t"])
            if result is None:
                continue
            direction, edge, p_up = result
            is_correct = direction == actual
            total += 1
            correct += is_correct
            mkt_total += 1
            mkt_correct += is_correct

            # 分桶：位移大小
            disp = abs(e["cl_price"] - e["start"])
            if disp < 50:
                dk = "<$50"
            elif disp < 100:
                dk = "$50-100"
            elif disp < 200:
                dk = "$100-200"
            elif disp < 400:
                dk = "$200-400"
            else:
                dk = ">$400"
            by_disp[dk][1] += 1
            by_disp[dk][0] += is_correct

            # 分桶：剩余时间
            if e["t"] <= 30:
                tk = "T<=30s"
            elif e["t"] <= 60:
                tk = "T<=60s"
            else:
                tk = "T<=90s"
            by_t[tk][1] += 1
            by_t[tk][0] += is_correct

        if mkt_total > 0:
            by_market_detail[market_id] = (actual, mkt_correct, mkt_total)

    print("\n" + "=" * 60)
    print("Chainlink 模型信号验证报告")
    print("=" * 60)

    if total == 0:
        print("\n无有效信号（min_cl_disp 可能过高，或无晚窗口数据）")
        return

    base_up = sum(1 for mid, entries in diag_by_market.items()
                  if mid in settlements and settlements[mid] == "UP"
                  for e in entries
                  if simulate_signal(e["cl_price"], e["start"], e["mid_up"], e["t"]) is not None)
    pct = correct / total * 100
    base_pct = base_up / total * 100

    print(f"\n总信号: {total}  准确: {correct}  准确率: {pct:.1f}%")
    print(f"基准(盲猜UP): {base_up}/{total} = {base_pct:.1f}%")
    print(f"模型贡献: {pct - base_pct:+.1f}pp")

    print("\n--- CL 位移分桶 ---")
    for k in ["<$50", "$50-100", "$100-200", "$200-400", ">$400"]:
        c, t = by_disp[k]
        if t:
            print(f"  {k:12}: {c}/{t} = {c/t*100:.1f}%")

    print("\n--- 剩余时间分桶 ---")
    for k in ["T<=30s", "T<=60s", "T<=90s"]:
        c, t = by_t[k]
        if t:
            print(f"  {k:10}: {c}/{t} = {c/t*100:.1f}%")

    print("\n--- 各市场明细（信号>=3条）---")
    print(f"  {'市场':12} {'结算':5} {'信号':5} {'准确率'}")
    for mid, (actual, c, t) in sorted(by_market_detail.items(), key=lambda x: -x[1][2]):
        if t >= 3:
            print(f"  {mid[:12]} {actual:5} {t:5}   {c/t*100:.0f}%")


async def main():
    print("解析日志...")
    diag_by_market, all_markets = parse_log()
    print(f"找到 {len(all_markets)} 个市场含 DIAG 数据")

    print(f"查询 {len(all_markets)} 个市场结算结果...")
    settlements = await fetch_settlements(all_markets)
    print(f"获得结算 {len(settlements)} 个\n")

    report(diag_by_market, settlements)


if __name__ == "__main__":
    asyncio.run(main())
