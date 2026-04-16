"""
Chainlink 模型胜率验证脚本

从 system.log 回放历史 DIAG 行，模拟 ChainlinkModel 的信号判断，
与 Gamma API 结算结果对比，输出准确率统计。

使用方法：
    python tests/validate_model_chainlink.py
"""

import asyncio
import re
import time
from collections import defaultdict

import aiohttp

LOG_PATH = "logs/system.log"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"

# ChainlinkModel 参数（与 config 保持一致）
ACTIVE_WINDOW_S = 90
MIN_CL_DELTA = 100.0
MIN_CL_AGE_S = 15.0
CL_UPDATE_INTERVAL_S = 27.0
CL_DELTA_SCALE = 500.0
MIN_EDGE = 0.05


def simulate_chainlink_signal(cl_price, spot, cl_age_s, mid_up, time_remaining):
    """模拟 ChainlinkModel.compute() 逻辑，返回 (direction, edge, confidence) 或 None"""
    import math

    if time_remaining > ACTIVE_WINDOW_S:
        return None
    if time_remaining < 15:
        return None

    cl_delta = spot - cl_price
    if abs(cl_delta) < MIN_CL_DELTA:
        return None
    if cl_age_s < MIN_CL_AGE_S:
        return None

    direction = "UP" if cl_delta > 0 else "DOWN"
    cl_delta_norm = abs(cl_delta) / CL_DELTA_SCALE
    cl_age_norm = min(cl_age_s / CL_UPDATE_INTERVAL_S, 1.5)
    confidence = min(cl_delta_norm * cl_age_norm, 2.0)

    if direction == "UP":
        p_up = 0.5 + 0.5 * math.tanh(cl_delta_norm * 2)
        edge = abs(p_up - (1.0 - mid_up))
    else:
        p_up = 0.5 - 0.5 * math.tanh(cl_delta_norm * 2)
        edge = abs((1.0 - p_up) - mid_up)

    if edge < MIN_EDGE:
        return None

    return direction, edge, confidence, p_up


def parse_log():
    """解析 system.log，提取 DIAG 行和窗口信息"""
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    # 格式: [DIAG] phase=X T=Xs ... start=$X BTC=$X(CL) ...
    # BTC=$X(CL) 表示 Chainlink 价格；BTC=$X 表示 exchange 价格
    diag_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"\[DIAG\].*?T=([\d.]+)s.*?"
        r"mid=([\d.]+).*?"
        r"start=\$([\d,]+\.\d+).*?"
        r"BTC=\$([\d,]+\.\d+)\(CL\)"
    )

    # 当前窗口市场行
    win_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"当前窗口市场: (\w+) 剩余(\d+)s 开盘价=\$([\d,]+\.\d+)"
    )

    market_info = {}  # market_id -> {open_price}
    for line in lines:
        m = win_pat.search(line)
        if m:
            mid, rem, op = m.group(2), int(m.group(3)), float(m.group(4).replace(",", ""))
            if op > 0 and mid not in market_info:
                market_info[mid] = {"open": op}

    # open_price → market_id 映射
    open_to_market = {round(v["open"], 1): k for k, v in market_info.items()}

    # DIAG 中没有市场 ID，用 start price 关联
    # 需要同时有 exchange price 和 CL price
    diag_full_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"\[DIAG\].*?T=([\d.]+)s.*?"
        r"mid=([\d.]+).*?ask_up=([\d.]+).*?"
        r"start=\$([\d,]+\.\d+).*?"
        r"BTC=\$([\d,]+\.\d+)\(CL\)"
    )

    # 按 start 归组
    diag_by_start = defaultdict(list)
    prev_ts = None
    for line in lines:
        m = diag_full_pat.search(line)
        if m:
            ts_str = m.group(1)
            t = float(m.group(2))
            mid_up = float(m.group(3))
            ask_up = float(m.group(4))
            start = float(m.group(5).replace(",", ""))
            cl_price = float(m.group(6).replace(",", ""))
            diag_by_start[round(start, 1)].append({
                "ts": ts_str, "t": t, "mid_up": mid_up,
                "ask_up": ask_up, "start": start, "cl_price": cl_price,
            })

    # 按市场关联 DIAG
    signals_by_market = defaultdict(list)
    for start_key, entries in diag_by_start.items():
        market_id = open_to_market.get(start_key)
        if not market_id:
            continue
        # 计算每条 DIAG 的 cl_age（相邻 CL 价格变化的时间间隔）
        entries_sorted = sorted(entries, key=lambda x: -x["t"])  # T 从大到小
        prev_cl = None
        prev_ts_epoch = None
        for e in entries_sorted:
            # 估算 cl_age：简化为固定 13s（CL 更新间隔的一半）
            # 实际上 log 没有记录 CL 上次更新时间，用固定值近似
            e["cl_age_s"] = 20.0  # 保守估计

            if t := simulate_chainlink_signal(
                e["cl_price"], e["cl_price"],  # spot 用 cl_price 替代（log 未记录 exchange price）
                e["cl_age_s"], e["mid_up"], e["t"]
            ):
                pass  # spot 不可用时跳过

            signals_by_market[market_id].append(e)

    return signals_by_market, market_info


async def fetch_settlements(market_ids):
    """批量查询结算结果"""
    connector = aiohttp.TCPConnector(ssl=False, limit=5)
    results = {}
    ids = list(market_ids)
    async with aiohttp.ClientSession(connector=connector) as session:
        import json as _json
        for i in range(0, len(ids), 10):
            chunk = ids[i:i+10]
            tasks = []
            for mid in chunk:
                url = f"{GAMMA_HOST}/markets/{mid}"
                tasks.append(session.get(url, proxy=PROXY,
                                         timeout=aiohttp.ClientTimeout(total=15), ssl=False))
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


async def main():
    print("解析日志...")
    signals_by_market, market_info = parse_log()
    all_markets = set(signals_by_market.keys())
    print(f"找到 {len(all_markets)} 个市场，含 DIAG 数据")

    print("查询结算结果...")
    settlements = await fetch_settlements(all_markets)
    print(f"获得结算 {len(settlements)} 个")

    # 模拟 Chainlink 信号并统计
    total, correct = 0, 0
    by_delta = defaultdict(lambda: [0, 0])  # [correct, total]

    for market_id, entries in signals_by_market.items():
        if market_id not in settlements:
            continue
        actual = settlements[market_id]
        start = market_info[market_id]["open"]

        # 取最接近结算的 DIAG 点，且在 active window 内
        candidates = [e for e in entries if e["t"] <= ACTIVE_WINDOW_S and e["t"] >= 15]
        if not candidates:
            continue

        # 按每个时间点模拟信号
        for e in candidates:
            # 用 start_price 和 cl_price 计算 cl_delta
            cl_delta = e["cl_price"] - start  # 相对开盘价的偏移（近似）
            result = simulate_chainlink_signal(
                cl_price=start,     # 基准：开盘价
                spot=e["cl_price"], # 当前 CL 价格作为 "spot"（实际 spot 未记录）
                cl_age_s=e["cl_age_s"],
                mid_up=e["mid_up"],
                time_remaining=e["t"],
            )
            if result is None:
                continue

            direction, edge, confidence, p_up = result
            is_correct = direction == actual
            total += 1
            correct += is_correct

            delta_bucket = abs(cl_delta)
            if delta_bucket < 50:
                key = "<$50"
            elif delta_bucket < 100:
                key = "$50-100"
            elif delta_bucket < 200:
                key = "$100-200"
            else:
                key = ">$200"
            by_delta[key][1] += 1
            by_delta[key][0] += is_correct

    print("\n" + "=" * 55)
    print("Chainlink 模型信号验证报告")
    print("=" * 55)
    if total:
        pct = correct / total * 100
        print(f"\n总信号: {total}  准确: {correct}  准确率: {pct:.1f}%")
        print("\n--- cl_delta 分桶 ---")
        for key in ["<$50", "$50-100", "$100-200", ">$200"]:
            c, t = by_delta[key]
            if t:
                print(f"  {key:12}: {c}/{t} = {c/t*100:.1f}%")
    else:
        print("无有效信号（可能需要更长日志或调整参数）")
        print("\n提示：当前日志中 DIAG 行是否包含 CL 价格？")
        print("格式应为: BTC=$74,600.39(CL)")


if __name__ == "__main__":
    asyncio.run(main())
