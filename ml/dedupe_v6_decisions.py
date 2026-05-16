"""Dedupe V6 SHADOW allowed decisions by (market_id, direction) — earliest event."""
import re
from collections import Counter
from datetime import datetime, timezone

LOG = "data/v6_shadow_full.log"
V6_START = "2026-05-15 09:30:00"

LOG_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d+) \[\w+\] .*'
    r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+) '
    r'would_block=(True|False)'
)

events = []
with open(LOG, "r", encoding="utf-8", errors="ignore") as f:
    for line in f:
        m = LOG_RE.search(line)
        if not m:
            continue
        ts_s, ms, direction, market, p_up, conf, blocked = m.groups()
        if blocked != "False":
            continue
        if ts_s < V6_START:
            continue
        events.append({
            "ts": ts_s,
            "ms": int(ms),
            "dir": direction,
            "market": market,
            "p_up": float(p_up),
            "conf": float(conf),
        })

print(f"V6 allowed events: {len(events)}")

# 按 (market, direction) dedupe (取最早)
seen = {}
for ev in events:
    key = (ev["market"], ev["dir"])
    if key not in seen or ev["ts"] < seen[key]["ts"]:
        seen[key] = ev
unique = sorted(seen.values(), key=lambda x: x["ts"])
print(f"unique (market, direction) groups: {len(unique)}")

# 按 market 统计：每个市场有几个方向被允许？
market_dirs = Counter()
for u in unique:
    market_dirs[u["market"]] += 1
both = sum(1 for c in market_dirs.values() if c == 2)
single = sum(1 for c in market_dirs.values() if c == 1)
print(f"\nmarkets with BOTH directions allowed: {both}")
print(f"markets with ONE direction allowed:   {single}")
print(f"total unique markets:                 {len(market_dirs)}")

# 方向分布
print(f"\n方向分布:")
ups = sum(1 for u in unique if u["dir"] == "UP")
downs = sum(1 for u in unique if u["dir"] == "DOWN")
print(f"  UP:   {ups} ({ups/len(unique)*100:.1f}%)")
print(f"  DOWN: {downs} ({downs/len(unique)*100:.1f}%)")

# 置信度分布
buckets = [(0.70, 0.75), (0.75, 0.80), (0.80, 0.85), (0.85, 0.90), (0.90, 1.0)]
print(f"\n置信度分桶:")
for lo, hi in buckets:
    n = sum(1 for u in unique if lo <= u["conf"] < hi)
    print(f"  [{lo:.2f}, {hi:.2f}): {n}")

# 时间分布（按日）
print(f"\n按日:")
day_count = Counter()
for u in unique:
    day_count[u["ts"][:10]] += 1
for d in sorted(day_count):
    print(f"  {d}: {day_count[d]}")
