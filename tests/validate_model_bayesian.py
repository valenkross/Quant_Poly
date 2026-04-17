"""
贝叶斯序列更新模型验证脚本

从 system.log 重建 CL 价格序列，模拟 BayesianModel 的后验更新，
与 Gamma API 结算结果对比。

使用方法：
    python tests/validate_model_bayesian.py
"""

import asyncio
import json
import math
import re
from collections import defaultdict

import aiohttp

LOG_PATH = "logs/system.log"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"

CL_SIGNAL_SCALE = 30.0
MIN_POSTERIOR = 0.72
MIN_EDGE = 0.05
MIN_CL_UPDATES = 2
MAX_ACTIVE_WINDOW_S = 240
MIN_ACTIVE_WINDOW_S = 15


def sigmoid(x):
    return 1.0 / (1.0 + math.exp(-x))


def likelihood_ratio(delta):
    magnitude = abs(delta) / CL_SIGNAL_SCALE
    lr_raw = 1.0 + magnitude
    return (1.0 / lr_raw) if delta < 0 else lr_raw


def bayesian_update(prior, lr):
    num = prior * lr
    den = num + (1.0 - prior)
    return num / den if den > 0 else prior


def parse_log():
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except FileNotFoundError:
        print(f"日志文件不存在: {LOG_PATH}")
        return []

    # 解析 CL 价格更新（来自 chainlink_feed DEBUG 日志）
    cl_pat = re.compile(r"Chainlink BTC/USD: \$([\d,]+\.\d+)")
    # DIAG 行
    diag_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d+).*"
        r"\[DIAG\].*?T=([\d.]+)s.*?"
        r"mid=([\d.]+).*?"
        r"start=\$([\d,]+\.\d+).*?"
        r"BTC=\$([\d,]+\.\d+)\(CL\)"
    )

    # 按时间排序的 CL 价格列表
    cl_prices = []
    for line in lines:
        m = cl_pat.search(line)
        if m:
            price = float(m.group(1).replace(",", ""))
            # 提取时间戳
            ts_m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", line)
            if ts_m:
                cl_prices.append((ts_m.group(1), price))

    # 按市场分组 DIAG 行，建立 CL 价格序列
    market_diags = defaultdict(list)
    win_pat = re.compile(r"当前窗口市场: (\w+) 剩余(\d+)s 开盘价=\$([\d,]+\.\d+)")

    market_info = {}
    for line in lines:
        m = win_pat.search(line)
        if m:
            mid_id, secs, price_str = m.groups()
            market_info[price_str.replace(",", "")] = mid_id

    signals = []
    for line in lines:
        m = diag_pat.search(line)
        if not m:
            continue
        ts, t_str, mid_str, start_str, cl_str = m.groups()
        t = float(t_str)
        mid_up = float(mid_str)
        start = float(start_str.replace(",", ""))
        cl_now = float(cl_str.replace(",", ""))

        if not (MIN_ACTIVE_WINDOW_S < t <= MAX_ACTIVE_WINDOW_S):
            continue

        # 找市场ID
        market_id = market_info.get(str(start))
        if not market_id:
            for k, v in market_info.items():
                if abs(float(k) - start) < 1.0:
                    market_id = v
                    break
        if not market_id:
            continue

        # 取该时间点之前的 CL 价格序列
        cl_before = [p for ts_cl, p in cl_prices if ts_cl <= ts]
        if len(cl_before) < MIN_CL_UPDATES + 1:
            continue

        recent = cl_before[-9:]  # 最多 8 次更新

        # 贝叶斯更新
        prior = 0.5
        updates = []
        for i in range(1, len(recent)):
            delta = recent[i] - recent[i-1]
            if abs(delta) < 1.0:
                continue
            lr = likelihood_ratio(delta)
            prior = bayesian_update(prior, lr)
            updates.append((delta, lr, prior))

        if len(updates) < MIN_CL_UPDATES:
            continue

        posterior = prior

        # 方向一致性检查
        anchor_up = cl_now > start
        posterior_up = posterior > 0.5
        if posterior_up != anchor_up:
            continue

        if posterior >= MIN_POSTERIOR:
            direction = "UP"
        elif posterior <= 1.0 - MIN_POSTERIOR:
            direction = "DOWN"
        else:
            continue

        if direction == "UP":
            edge = abs(posterior - mid_up)
        else:
            edge = abs((1.0 - posterior) - (1.0 - mid_up))

        if edge < MIN_EDGE:
            continue

        # 每个市场只保留 T 最大（最早）的信号
        existing = next((s for s in signals if s["market_id"] == market_id), None)
        if existing is None or t > existing["t"]:
            entry = {
                "market_id": market_id,
                "direction": direction,
                "posterior": posterior,
                "t": t,
                "edge": edge,
                "n_updates": len(updates),
                "mid_up": mid_up,
            }
            if existing:
                signals.remove(existing)
            signals.append(entry)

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
            if float(outcome_prices[0]) > 0.9:
                return "UP"
            elif float(outcome_prices[1]) > 0.9:
                return "DOWN"
            return None
    except Exception:
        return None


async def main():
    signals = parse_log()
    print(f"解析到贝叶斯信号: {len(signals)} 个市场")

    if not signals:
        print("无有效信号。请运行系统至少 30min 以积累 CL 价格历史。")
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
    print(f"\n=== 整体准确率: {correct}/{total} = {correct/total:.1%} ===")
    print(f"平均后验概率: {sum(s['posterior'] for s, _ in settled)/total:.3f}")
    print(f"平均 CL 更新次数: {sum(s['n_updates'] for s, _ in settled)/total:.1f}")

    # 按后验强度分层
    print("\n=== 按后验概率分层 ===")
    print(f"{'后验段':<14} {'正确':>6} {'总计':>6} {'准确率':>8}")
    buckets = [(0.72, 0.80, "0.72-0.80"), (0.80, 0.90, "0.80-0.90"), (0.90, 1.01, ">0.90")]
    for lo, hi, label in buckets:
        # 正规化：posterior or 1-posterior
        bucket = [(s, o) for s, o in settled
                  if lo <= max(s["posterior"], 1-s["posterior"]) < hi]
        if not bucket:
            continue
        c = sum(1 for s, o in bucket if s["direction"] == o)
        print(f"{label:<14} {c:>6} {len(bucket):>6} {c/len(bucket):>8.1%}")


if __name__ == "__main__":
    asyncio.run(main())
