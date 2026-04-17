"""
VolStat 模型验证脚本

策略：比较新模型（5min vol）vs 旧模型（60min vol）的定价差异，
并在有结算数据时统计准确率。

由于日志中没有 BTC tick 序列，本脚本做两件事：
1. 分析 DIAG 中 fv_up（旧60min vol）vs mid 的偏差分布
2. 在实时 dry-run 中，通过 strategy="vol_stat" 标记跟踪准确率

使用方法：
    python tests/validate_model_vol_stat.py [--live]
    --live: 分析 model_performance.jsonl 中 vol_stat 模型的实时胜率
"""

import asyncio
import json
import math
import os
import re
import sys
from collections import defaultdict

import aiohttp

LOG_PATH = "logs/system.log"
PERF_PATH = "logs/model_performance.jsonl"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"

SECONDS_PER_YEAR = 365 * 24 * 3600


def lognormal_p_up(cl_price, start_price, time_remaining_s, vol_annual):
    """对数正态 P(Up) 计算"""
    from scipy.stats import norm
    if start_price <= 0 or cl_price <= 0 or time_remaining_s <= 0:
        return 0.5
    T = max(time_remaining_s, 5.0) / SECONDS_PER_YEAR
    vol = max(0.10, vol_annual)
    try:
        d = math.log(cl_price / start_price) / (vol * math.sqrt(T))
        return max(0.01, min(0.99, float(norm.cdf(d))))
    except Exception:
        return 0.5


def parse_diag_log():
    """解析 DIAG 行，提取 fv_up(旧模型) vs mid 的偏差"""
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    diag_pat = re.compile(
        r"\[DIAG\].*?T=([\d.]+)s.*?"
        r"fv_up=([\d.]+).*?mid=([\d.]+).*?"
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

    entries = []
    for line in lines:
        m = diag_pat.search(line)
        if m:
            t = float(m.group(1))
            fv_up = float(m.group(2))
            mid_up = float(m.group(3))
            start = float(m.group(4).replace(",", ""))
            cl_price = float(m.group(5).replace(",", ""))
            market_id = open_to_market.get(round(start, 1))
            if market_id and t > 15:
                entries.append({
                    "market_id": market_id,
                    "t": t,
                    "fv_up_old": fv_up,    # 旧模型（60min vol）
                    "mid_up": mid_up,
                    "start": start,
                    "cl_price": cl_price,
                })
    return entries, set(open_to_market.values())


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


def analyze_fv_vs_mid(entries, settlements):
    """分析 fv_up（旧模型）vs mid 的偏差，以及方向准确率"""
    matched = [e for e in entries if e["market_id"] in settlements]
    if not matched:
        print("无可匹配数据")
        return

    print(f"\n样本: {len(matched)} 条 DIAG / {len(set(e['market_id'] for e in matched))} 个市场")

    # 旧模型方向准确率（取最接近结算的点）
    last_by_market = {}
    for e in matched:
        mid = e["market_id"]
        if mid not in last_by_market or e["t"] < last_by_market[mid]["t"]:
            last_by_market[mid] = e

    # 对比：旧模型 vs 纯CL位移方向
    total = len(last_by_market)
    old_correct, cl_correct = 0, 0
    for mid, e in last_by_market.items():
        actual = settlements[mid]
        old_dir = "UP" if e["fv_up_old"] > 0.5 else "DOWN"
        cl_dir = "UP" if e["cl_price"] > e["start"] else "DOWN"
        old_correct += old_dir == actual
        cl_correct += cl_dir == actual

    print("\n--- 最近结算点方向准确率对比 ---")
    print(f"  旧模型(60min vol fv_up): {old_correct}/{total} = {old_correct/total*100:.1f}%")
    print(f"  CL位移方向(无vol):       {cl_correct}/{total} = {cl_correct/total*100:.1f}%")

    # fv vs mid 偏差分布（偏差大 = 旧模型可能有 edge）
    deviations = [abs(e["fv_up_old"] - e["mid_up"]) for e in matched]
    avg_dev = sum(deviations) / len(deviations)
    large_dev = sum(1 for d in deviations if d > 0.08)
    print(f"\n  fv vs mid 平均偏差: {avg_dev:.4f}")
    print(f"  偏差 > 0.08 占比: {large_dev}/{len(deviations)} = {large_dev/len(deviations)*100:.1f}%")

    # 不同 vol 假设下的 P(Up) 分析
    print("\n--- 不同 vol 对 P(Up) 的影响（取 T=120s 的点）---")
    t120 = [e for e in matched if 100 <= e["t"] <= 150]
    if t120:
        sample = t120[:5]
        print(f"  {'市场':12} {'start':>10} {'CL价格':>10} {'mid':>5} {'P(v=60min)':>11} {'P(v=5min≈0.5)':>13} {'实际':>5}")
        for e in sample:
            mid = e["market_id"]
            p_old = e["fv_up_old"]
            # 5min vol 通常约 0.3-0.8（高于60min）
            p_new_lo = lognormal_p_up(e["cl_price"], e["start"], e["t"], 0.5)
            actual = settlements.get(mid, "?")
            print(f"  {mid[:12]} {e['start']:>10.2f} {e['cl_price']:>10.2f} {e['mid_up']:>5.3f} "
                  f"{p_old:>11.3f} {p_new_lo:>13.3f} {actual:>5}")


def analyze_live_performance():
    """分析 model_performance.jsonl 中 vol_stat 模型的实时胜率"""
    if not os.path.exists(PERF_PATH):
        print(f"未找到 {PERF_PATH}")
        return

    records = []
    with open(PERF_PATH, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line.strip())
                if r.get("model_name") == "vol_stat":
                    records.append(r)
            except Exception:
                pass

    if not records:
        print("model_performance.jsonl 中无 vol_stat 记录")
        return

    settled = [r for r in records if r.get("correct") is not None]
    print(f"\nvol_stat 模型实时统计:")
    print(f"  总信号: {len(records)}")
    print(f"  已结算: {len(settled)}")
    if settled:
        correct = sum(1 for r in settled if r["correct"])
        print(f"  胜率: {correct}/{len(settled)} = {correct/len(settled)*100:.1f}%")


async def main():
    live = "--live" in sys.argv

    if live:
        analyze_live_performance()
        return

    print("解析日志...")
    entries, all_markets = parse_diag_log()
    print(f"DIAG 条目: {len(entries)}, 市场数: {len(all_markets)}")

    print("查询结算结果...")
    settlements = await fetch_settlements(all_markets)
    print(f"获得结算 {len(settlements)} 个")

    print("\n" + "=" * 55)
    print("VolStat 模型分析报告")
    print("=" * 55)
    analyze_fv_vs_mid(entries, settlements)

    print("\n注：vol_stat 模型需要实时 BTC tick 数据计算 5min vol，")
    print("    上述分析基于日志中的旧模型 fv_up 值作为参照。")
    print("    运行 --live 参数查看实时模型胜率（需先启动系统收集数据）。")


if __name__ == "__main__":
    asyncio.run(main())
