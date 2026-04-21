"""
从 Gamma API 批量查询历史市场结算结果，验证信号准确率。
outcomePrices: ["1","0"] → Up赢; ["0","1"] → Down赢
"""
import asyncio
import re
import aiohttp
from collections import defaultdict

GAMMA_HOST = "https://gamma-api.polymarket.com"
LOG_PATH = "logs/system.log"
PROXY = "http://127.0.0.1:7890"


def parse_log(content):
    signals = []
    sig_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"\u4fe1\u53f7 (UP|DOWN) edge=([\d.]+) conf=([\d.]+).*?"
        r"fv_up=([\d.]+).*?mid=([\d.]+).*?\u5e02\u573a=(\w+)"
    )
    for m in sig_pat.finditer(content):
        signals.append({
            "ts": m.group(1), "dir": m.group(2),
            "edge": float(m.group(3)), "conf": float(m.group(4)),
            "fv_up": float(m.group(5)), "mid": float(m.group(6)),
            "market": m.group(7),
        })

    win_pat = re.compile(r"\u5f53\u524d\u7a97\u53e3\u5e02\u573a: (\w+)")
    all_markets = set(m.group(1) for m in win_pat.finditer(content))
    return signals, all_markets


async def fetch_one(session, market_id):
    url = f"{GAMMA_HOST}/markets/{market_id}"
    try:
        async with session.get(url, proxy=PROXY, timeout=aiohttp.ClientTimeout(total=15),
                               ssl=False) as resp:
            if resp.status != 200:
                return market_id, None
            data = await resp.json(content_type=None)
            import json as _json
            outcomes_raw = data.get("outcomes", [])
            prices_raw = data.get("outcomePrices", [])
            outcomes = _json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
            prices = _json.loads(prices_raw) if isinstance(prices_raw, str) else prices_raw
            for o, p in zip(outcomes, prices):
                try:
                    if float(p) >= 0.99:
                        return market_id, o.strip().upper()
                except (ValueError, TypeError):
                    pass
            return market_id, None
    except Exception:
        return market_id, None


async def fetch_all(market_ids):
    connector = aiohttp.TCPConnector(ssl=False, limit=5)
    async with aiohttp.ClientSession(connector=connector) as session:
        results = {}
        ids = list(market_ids)
        batch = 10
        for i in range(0, len(ids), batch):
            chunk = ids[i:i+batch]
            outs = await asyncio.gather(*[fetch_one(session, mid) for mid in chunk])
            for mid, outcome in outs:
                if outcome in ("UP", "DOWN"):
                    results[mid] = outcome
            done = min(i + batch, len(ids))
            print(f"  {done}/{len(ids)} 已查，获得结算 {len(results)} 个")
            await asyncio.sleep(0.3)
        return results


def report(signals, settlements):
    matched = [s for s in signals if s["market"] in settlements]
    if not matched:
        print("无可匹配信号")
        return

    markets_in_sample = set(s["market"] for s in matched)

    def acc(sigs):
        if not sigs:
            return 0, 0, 0.0
        c = sum(1 for s in sigs if s["dir"] == settlements[s["market"]])
        return c, len(sigs), c / len(sigs) * 100

    c, t, pct = acc(matched)
    base_up = sum(1 for s in matched if settlements[s["market"]] == "UP")
    up_rate = base_up / t * 100

    # 市场方向分布
    mkt_up = sum(1 for mid in markets_in_sample if settlements[mid] == "UP")
    mkt_dn = sum(1 for mid in markets_in_sample if settlements[mid] == "DOWN")

    print("\n" + "=" * 65)
    print("信号真实准确率验证报告（Gamma API 权威结算）")
    print("=" * 65)
    print(f"\n样本: {t} 条信号 / {len(markets_in_sample)} 个市场")
    print(f"市场方向分布: UP={mkt_up} ({mkt_up/len(markets_in_sample)*100:.0f}%)  "
          f"DOWN={mkt_dn} ({mkt_dn/len(markets_in_sample)*100:.0f}%)")
    print(f"\n整体信号准确率: {c}/{t} = {pct:.1f}%")
    print(f"基准(盲猜UP):   {base_up}/{t} = {up_rate:.1f}%")
    print(f"模型实际贡献:   {pct - up_rate:+.1f}pp")

    print("\n--- 方向 ---")
    for d in ["UP", "DOWN"]:
        sigs = [s for s in matched if s["dir"] == d]
        c2, t2, pct2 = acc(sigs)
        base2 = sum(1 for s in sigs if settlements[s["market"]] == d)
        if t2:
            print(f"  {d}: {c2}/{t2} = {pct2:.1f}%  "
                  f"基准={base2/t2*100:.1f}%  贡献={pct2-base2/t2*100:+.1f}pp")

    print("\n--- edge 段 ---")
    for label, lo, hi in [("<0.10", 0, 0.10), ("0.10-0.15", 0.10, 0.15),
                           ("0.15-0.20", 0.15, 0.20), ("0.20-0.30", 0.20, 0.30),
                           (">0.30", 0.30, 99)]:
        sigs = [s for s in matched if lo <= s["edge"] < hi]
        c2, t2, pct2 = acc(sigs)
        if t2:
            print(f"  {label:12}: {c2}/{t2} = {pct2:.1f}%")

    print("\n--- conf 段 ---")
    for label, lo, hi in [("<0.40", 0, 0.40), ("0.40-0.70", 0.40, 0.70),
                           ("0.70-1.00", 0.70, 1.00), (">1.00", 1.00, 99)]:
        sigs = [s for s in matched if lo <= s["conf"] < hi]
        c2, t2, pct2 = acc(sigs)
        if t2:
            print(f"  {label:12}: {c2}/{t2} = {pct2:.1f}%")

    print("\n--- 模型 vs 市场方向一致性 ---")
    with_mkt = [s for s in matched if
                (s["fv_up"] >= s["mid"] and s["dir"] == "UP") or
                (s["fv_up"] < s["mid"] and s["dir"] == "DOWN")]
    against_mkt = [s for s in matched if not (
        (s["fv_up"] >= s["mid"] and s["dir"] == "UP") or
        (s["fv_up"] < s["mid"] and s["dir"] == "DOWN"))]
    for label, sigs in [("fv与mid方向一致", with_mkt), ("fv与mid方向相反(逆市场)", against_mkt)]:
        c2, t2, pct2 = acc(sigs)
        if t2:
            print(f"  {label}: {c2}/{t2} = {pct2:.1f}%")

    print("\n--- 各市场明细（信号>=3条） ---")
    by_market = defaultdict(list)
    for s in matched:
        by_market[s["market"]].append(s)
    print(f"  {'市场':12} {'结算':5} {'信号数':5} {'UP':4} {'DWN':4} {'准确率'}")
    for mid, sigs in sorted(by_market.items(), key=lambda x: -len(x[1])):
        if len(sigs) < 3:
            continue
        actual = settlements[mid]
        c2, t2, pct2 = acc(sigs)
        up_n = sum(1 for s in sigs if s["dir"] == "UP")
        print(f"  {mid[:12]} {actual:5} {t2:5}  {up_n:3}  {t2-up_n:4}   {pct2:.0f}%")


async def main():
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        content = f.read()

    signals, all_markets = parse_log(content)
    print(f"日志信号数: {len(signals)},  涉及市场数: {len(all_markets)}")
    print("正在从 Gamma API 查询结算结果...")

    settlements = await fetch_all(all_markets)
    print(f"\n获得结算结果: {len(settlements)} 个市场")

    # 核对已知结算
    known = {
        "1966341": "DOWN", "1971686": "DOWN", "1972047": "UP",
        "1977777": "UP",   "1978145": "UP",   "1980957": "UP",
        "1981305": "UP",   "1987938": "UP",   "1990041": "UP",
    }
    ok = sum(1 for mid, d in known.items()
             if settlements.get(mid) == d)
    print(f"核对已知结算: {ok}/{len(known)} 正确")

    report(signals, settlements)


if __name__ == "__main__":
    asyncio.run(main())
