"""
Displacement 模型胜率验证脚本

从 system.log 回放 DIAG 行，模拟 DisplacementModel 信号逻辑：
  - 按 TIERED_THRESHOLDS 表查找最匹配的层级
  - direction = "UP" if cl_price > start_price else "DOWN"
  - 与 Gamma API 权威结算结果对比

输出准确率按 (time_bucket × displacement_bucket) 矩阵分析。

使用方法：
    python tests/validate_model_displacement.py
"""

import asyncio
import re
from collections import defaultdict

import aiohttp

LOG_PATH = "logs/system.log"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"

# 与 displacement_model.py 保持一致
MIN_HIST_ACCURACY = 0.82
MAX_ACTIVE_WINDOW_S = 300
MIN_EDGE = 0.04

TIERED_THRESHOLDS = [
    (30,  0.10, 1.00),
    (30,  0.05, 0.94),
    (60,  0.10, 0.96),
    (60,  0.05, 0.91),
    (90,  0.10, 0.96),
    (90,  0.05, 0.81),
    (120, 0.10, 0.93),
    (120, 0.08, 0.85),
    (180, 0.10, 0.94),
    (180, 0.08, 0.85),
    (300, 0.15, 0.82),
    (300, 0.20, 1.00),
]


def lookup_tier(t, disp_pct):
    for max_t, min_disp, hist_acc in sorted(TIERED_THRESHOLDS, key=lambda x: (x[0], -x[1])):
        if t <= max_t and disp_pct >= min_disp and hist_acc >= MIN_HIST_ACCURACY:
            return hist_acc
    return None


def simulate_signal(cl_price, start_price, mid_up, time_remaining):
    """模拟 DisplacementModel 信号，返回 (direction, edge, hist_acc) 或 None"""
    if time_remaining > MAX_ACTIVE_WINDOW_S or time_remaining <= 5:
        return None
    if start_price <= 0:
        return None

    disp_raw = cl_price - start_price
    disp_pct = abs(disp_raw) / start_price * 100

    hist_acc = lookup_tier(time_remaining, disp_pct)
    if hist_acc is None:
        return None

    direction = "UP" if disp_raw > 0 else "DOWN"

    if direction == "UP":
        p_up = hist_acc
        edge = abs(p_up - mid_up)
    else:
        p_up = 1.0 - hist_acc
        edge = abs((1.0 - p_up) - (1.0 - mid_up))

    if edge < MIN_EDGE:
        return None

    return direction, edge, hist_acc, disp_pct


def parse_log():
    """解析 DIAG 行，按市场分组"""
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    win_pat = re.compile(
        r"当前窗口市场: (\w+) 剩余(\d+)s 开盘价=\$([\d,]+\.\d+)"
    )
    diag_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"\[DIAG\].*?T=([\d.]+)s.*?"
        r"mid=([\d.]+).*?"
        r"start=\$([\d,]+\.\d+).*?"
        r"BTC=\$([\d,]+\.\d+)\(CL\)"
    )

    market_info = {}
    for line in lines:
        m = win_pat.search(line)
        if m:
            mid_id, secs, price_str = m.groups()
            market_info[price_str.replace(",", "")] = mid_id

    # 按市场收集最早的 DIAG 信号（T 尽量大，代表入场点）
    market_signals = {}
    for line in lines:
        m = diag_pat.search(line)
        if not m:
            continue
        ts, t_str, mid_str, start_str, cl_str = m.groups()
        t = float(t_str)
        mid_up = float(mid_str)
        start = float(start_str.replace(",", ""))
        cl = float(cl_str.replace(",", ""))

        # 找市场ID
        market_id = market_info.get(str(start))
        if not market_id:
            # 近似匹配
            for k, v in market_info.items():
                if abs(float(k) - start) < 1.0:
                    market_id = v
                    break
        if not market_id:
            continue

        result = simulate_signal(cl, start, mid_up, t)
        if result is None:
            continue

        direction, edge, hist_acc, disp_pct = result

        # 每个市场只保留最靠近窗口中间的有效信号（T最大值）
        if market_id not in market_signals or t > market_signals[market_id]["t"]:
            market_signals[market_id] = {
                "market_id": market_id,
                "direction": direction,
                "t": t,
                "edge": edge,
                "hist_acc": hist_acc,
                "disp_pct": disp_pct,
            }

    return list(market_signals.values())


async def fetch_outcome(session, market_id):
    """从 Gamma API 获取市场结算结果"""
    url = f"{GAMMA_HOST}/markets/{market_id}"
    try:
        async with session.get(url, proxy=PROXY, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            outcome_prices = data.get("outcomePrices")
            if isinstance(outcome_prices, str):
                import json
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
    except Exception as e:
        return None


async def main():
    signals = parse_log()
    print(f"解析到有效 Displacement 信号: {len(signals)} 个市场")

    if not signals:
        print("无有效信号，请先运行系统收集 DIAG 日志")
        return

    connector = aiohttp.TCPConnector(ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [fetch_outcome(session, s["market_id"]) for s in signals]
        outcomes = await asyncio.gather(*tasks)

    settled = [
        (s, o) for s, o in zip(signals, outcomes) if o is not None
    ]
    print(f"已结算市场: {len(settled)} / {len(signals)}")
    if not settled:
        print("无已结算数据，无法计算胜率")
        return

    # 整体胜率
    correct = sum(1 for s, o in settled if s["direction"] == o)
    total = len(settled)
    print(f"\n=== 整体准确率: {correct}/{total} = {correct/total:.1%} ===\n")

    # 按时间窗口分层
    time_buckets = [
        ("T≤30s",  0,   30),
        ("T≤60s",  31,  60),
        ("T≤90s",  61,  90),
        ("T≤120s", 91,  120),
        ("T≤180s", 121, 180),
        ("T≤300s", 181, 300),
    ]

    print("=== 按剩余时间分层 ===")
    print(f"{'时间段':<12} {'正确':>6} {'总计':>6} {'准确率':>8} {'期望hist_acc':>12}")
    for label, lo, hi in time_buckets:
        bucket = [(s, o) for s, o in settled if lo <= s["t"] <= hi]
        if not bucket:
            continue
        c = sum(1 for s, o in bucket if s["direction"] == o)
        n = len(bucket)
        avg_hist = sum(s["hist_acc"] for s, _ in bucket) / n
        print(f"{label:<12} {c:>6} {n:>6} {c/n:>8.1%} {avg_hist:>12.1%}")

    # 按位移大小分层
    disp_buckets = [
        ("disp<0.05%",  0,     0.05),
        ("disp<0.10%",  0.05,  0.10),
        ("disp<0.15%",  0.10,  0.15),
        ("disp<0.20%",  0.15,  0.20),
        ("disp≥0.20%",  0.20,  999),
    ]

    print("\n=== 按位移大小分层 ===")
    print(f"{'位移段':<14} {'正确':>6} {'总计':>6} {'准确率':>8}")
    for label, lo, hi in disp_buckets:
        bucket = [(s, o) for s, o in settled if lo <= s["disp_pct"] < hi]
        if not bucket:
            continue
        c = sum(1 for s, o in bucket if s["direction"] == o)
        n = len(bucket)
        print(f"{label:<14} {c:>6} {n:>6} {c/n:>8.1%}")

    # 明细（错误信号）
    errors = [(s, o) for s, o in settled if s["direction"] != o]
    if errors:
        print(f"\n=== 错误信号明细 ({len(errors)}个) ===")
        for s, o in errors[:10]:
            print(
                f"  市场={s['market_id'][:20]} 预测={s['direction']} 实际={o} "
                f"T={s['t']:.0f}s disp={s['disp_pct']:.4f}% hist_acc={s['hist_acc']:.0%}"
            )


if __name__ == "__main__":
    asyncio.run(main())
