"""
模型性能结算回填脚本

读取 logs/model_performance.jsonl，找出 correct=None 的记录，
向 Gamma API 查询各市场结算结果，批量写回 settled 和 correct 字段。

使用方法：
    python tests/backfill_model_outcomes.py

运行完后再执行：
    python tests/validate_model_compare.py
"""

import asyncio
import json
import os
from collections import defaultdict

import aiohttp

PERF_PATH = "logs/model_performance.jsonl"
GAMMA_HOST = "https://gamma-api.polymarket.com"
PROXY = "http://127.0.0.1:7890"


async def fetch_outcome(session, market_id: str) -> str | None:
    url = f"{GAMMA_HOST}/markets/{market_id}"
    try:
        async with session.get(
            url, proxy=PROXY, timeout=aiohttp.ClientTimeout(total=10)
        ) as resp:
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
    if not os.path.exists(PERF_PATH):
        print(f"文件不存在: {PERF_PATH}")
        return

    # 读取所有记录
    records = []
    with open(PERF_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                pass

    print(f"共 {len(records)} 条记录")

    # 找出需要回填的市场（correct=None）
    pending_ids = {
        r["market_id"]
        for r in records
        if r.get("correct") is None and r.get("market_id")
    }
    print(f"需要查询结算结果的市场: {len(pending_ids)} 个")

    if not pending_ids:
        print("所有记录已有结算结果，无需回填。")
        print("运行: python tests/validate_model_compare.py 查看报告")
        return

    # 批量查询 Gamma API
    connector = aiohttp.TCPConnector(ssl=False)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = {mid: fetch_outcome(session, mid) for mid in pending_ids}
        outcomes: dict[str, str | None] = {}
        for mid, coro in tasks.items():
            outcomes[mid] = await coro

    settled_count = sum(1 for v in outcomes.values() if v is not None)
    pending_count = sum(1 for v in outcomes.values() if v is None)
    print(f"已结算: {settled_count} / 尚未结算: {pending_count}")

    # 回填
    updated = 0
    for r in records:
        if r.get("correct") is not None:
            continue
        mid = r.get("market_id")
        outcome = outcomes.get(mid)
        if outcome:
            r["settled"] = outcome
            r["correct"] = r["direction"] == outcome
            updated += 1

    # 写回文件
    with open(PERF_PATH, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")

    print(f"回填完成: 更新 {updated} 条记录")

    # 按模型汇总
    from collections import defaultdict
    by_model = defaultdict(list)
    for r in records:
        if r.get("correct") is not None:
            by_model[r["model_name"]].append(r)

    if by_model:
        print("\n=== 快速汇总 ===")
        print(f"  {'模型':<22} {'已结算':>6} {'胜率':>7}")
        for name, recs in sorted(by_model.items()):
            wr = sum(1 for r in recs if r["correct"]) / len(recs) * 100
            flag = " [OK]" if wr > 68 else (" [WARN]" if wr < 55 and len(recs) >= 20 else "")
            print(f"  {name:<22} {len(recs):>6} {wr:>6.1f}%{flag}")
        print("\n运行完整报告: python tests/validate_model_compare.py")


if __name__ == "__main__":
    asyncio.run(main())
