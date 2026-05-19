"""V7 SHADOW 4h 复盘：抓 SHADOW 事件 + Gamma API 查结算 + 分桶 WR"""
import re, sys, json
from collections import defaultdict
import requests

LOG = "/home/ubuntu/Quant_Poly/logs/system.log"


def _detect_latest_start() -> str:
    """从 system.log 找最近一次 '[LSTM] filter 已激活' 行，作为 SHADOW 切分点。"""
    last = "2026-05-17 23:50:00"  # fallback
    try:
        with open(LOG, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "[LSTM] filter 已激活" in line:
                    last = line[:19]  # "YYYY-MM-DD HH:MM:SS"
    except Exception:
        pass
    return last


V7_START = _detect_latest_start()
print(f"# V7_START (auto): {V7_START}")

LOG_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
    r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+)'
)

events = []
with open(LOG, encoding="utf-8", errors="ignore") as f:
    for line in f:
        m = LOG_RE.search(line)
        if not m: continue
        ts, direction, market, p_up, conf = m.groups()
        if ts < V7_START: continue
        events.append({
            "ts": ts, "dir": direction, "market": market,
            "p_up": float(p_up), "conf": float(conf),
        })

print(f"SHADOW events since V7 deploy: {len(events)}")

# Dedupe by (market, direction) — keep first event per group
seen = {}
for ev in events:
    key = (ev["market"], ev["dir"])
    if key not in seen or ev["ts"] < seen[key]["ts"]:
        seen[key] = ev
unique = sorted(seen.values(), key=lambda x: x["ts"])
print(f"Unique (market, direction): {len(unique)}")

# Query Gamma API for each unique market
print("Querying Gamma API for resolutions...")
resolutions = {}  # market_id -> 'UP' / 'DOWN' / 'UNSETTLED' / 'ERROR'
unique_markets = sorted({u["market"] for u in unique})
for mid in unique_markets:
    try:
        r = requests.get(f"https://gamma-api.polymarket.com/markets/{mid}", timeout=8)
        if r.status_code != 200:
            resolutions[mid] = "ERROR"
            continue
        m = r.json()
        if not m.get("closed", False):
            resolutions[mid] = "UNSETTLED"
            continue
        prices = m.get("outcomePrices")
        if isinstance(prices, str):
            prices = json.loads(prices)
        # outcomes ["Up", "Down"], prices like ["1", "0"]
        if prices and prices[0] in ("1", 1, "1.0", 1.0):
            resolutions[mid] = "UP"
        elif prices and prices[1] in ("1", 1, "1.0", 1.0):
            resolutions[mid] = "DOWN"
        else:
            resolutions[mid] = "UNCLEAR"
    except Exception as e:
        resolutions[mid] = "ERROR"

n_settled = sum(1 for v in resolutions.values() if v in ("UP", "DOWN"))
print(f"Markets settled: {n_settled}/{len(unique_markets)}")

# Score each unique decision
decided = []
for u in unique:
    res = resolutions.get(u["market"])
    if res not in ("UP", "DOWN"): continue
    won = (u["dir"] == res)
    decided.append({**u, "outcome": res, "won": won})

print(f"Decided decisions: {len(decided)}\n")

# Bucket by conf
print("=== Conf Threshold Buckets ===")
print(f"{'thr':>6} {'n':>4} {'WR':>7} {'OOS-May16':>10} {'OOS-May17':>10}")
oos16 = {0.50:0.609,0.55:0.635,0.60:0.644,0.65:0.776,0.70:0.851,0.75:0.923,0.80:0.962,0.85:1.000}
oos17 = {0.50:0.652,0.55:0.689,0.60:0.728,0.65:0.808,0.70:0.829,0.75:0.862,0.80:0.826,0.85:0.824}
for thr in (0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85):
    bucket = [d for d in decided if d["conf"] >= thr]
    n = len(bucket)
    if n < 1:
        print(f"  {thr:.2f}    0      n/a")
        continue
    w = sum(1 for d in bucket if d["won"])
    print(f"  {thr:.2f} {n:4d} {w/n*100:5.1f}%      {oos16.get(thr,0)*100:5.1f}%      {oos17.get(thr,0)*100:5.1f}%")

# By direction
print("\n=== By Direction ===")
for direction in ("UP", "DOWN"):
    for thr in (0.70, 0.75):
        bucket = [d for d in decided if d["dir"] == direction and d["conf"] >= thr]
        if len(bucket) < 1: continue
        w = sum(1 for d in bucket if d["won"])
        print(f"  {direction:4} conf>={thr}: {len(bucket):3d}, WR={w/max(1,len(bucket))*100:.1f}%")

# Step 3 trigger check
print("\n=== Step 3 Trigger Check (conf>=0.75) ===")
hi_conf = [d for d in decided if d["conf"] >= 0.75]
if len(hi_conf) >= 10:
    wr = sum(1 for d in hi_conf if d["won"]) / len(hi_conf)
    if wr >= 0.75:
        print(f"  ✓ TRIGGER: {len(hi_conf)} samples, WR {wr*100:.1f}% >= 75% → 建议 Step 3")
    elif wr < 0.65:
        print(f"  ✗ NEGATIVE: {len(hi_conf)} samples, WR {wr*100:.1f}% < 65% → SHADOW 反指 OOS")
    else:
        print(f"  ~ NEUTRAL: {len(hi_conf)} samples, WR {wr*100:.1f}% (65-75%) → 再等一个 4h 窗口")
else:
    print(f"  ⏳ 样本不足: {len(hi_conf)} < 10，继续等")

# Unsettled count for context
unsettled = sum(1 for v in resolutions.values() if v == "UNSETTLED")
print(f"\n(注: {unsettled} 个 market 还未结算，无法纳入统计)")
