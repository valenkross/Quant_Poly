#!/usr/bin/env python3
"""OB归档分析: 狙击窗口内ask价带分布(纯OB驱动)
对今天OB中所有market, 按窗口内时间分析ask分布"""
import sqlite3, sys, os
from collections import defaultdict

BASE = '/home/ubuntu/Quant_Poly'
db_path = sys.argv[1] if len(sys.argv) > 1 else f'{BASE}/logs/ob_history_2026-08-01.sqlite'
print(f"DB: {db_path}")

conn = sqlite3.connect(db_path)
cur = conn.cursor()

# 1. 获取所有distinct market_id及其时间范围
cur.execute("""
    SELECT market_id, MIN(timestamp_ms), MAX(timestamp_ms), COUNT(*)
    FROM ob_snapshots
    GROUP BY market_id
    HAVING COUNT(*) > 10
""")
markets = cur.fetchall()
print(f"Markets in OB: {len(markets)}")

# 2. 对每个market, 查询ask level=0, 按elapsed分桶
# 窗口=300s, elapsed = (ts - market_first_ts)
# 狙击区 = elapsed 180-270s

sniper_asks = []  # all ask prices in sniper zone
all_asks_by_elapsed = defaultdict(list)  # elapsed_bucket -> [asks]

for mid, min_ts, max_ts, cnt in markets:
    # 只处理存在>=200s的market(5min窗口)
    duration_s = (max_ts - min_ts) / 1000
    if duration_s < 200:
        continue
    
    # 查询ask side level=0
    cur.execute("""
        SELECT timestamp_ms, price, size
        FROM ob_snapshots
        WHERE market_id = ? AND side = 'ask' AND level = 0
        ORDER BY timestamp_ms
    """, (mid,))
    
    rows = cur.fetchall()
    if not rows:
        continue
    
    # 用第一条记录时间作为窗口起始近似
    window_start_ms = rows[0][0]
    
    for ts, px, sz in rows:
        elapsed_s = (ts - window_start_ms) / 1000
        if 180 <= elapsed_s <= 270:
            sniper_asks.append((px, sz, mid, elapsed_s))
        # 全时段分桶
        bucket = int(elapsed_s // 30) * 30  # 30s桶
        all_asks_by_elapsed[bucket].append(px)

conn.close()

print(f"\n狙击区(elapsed 180-270s) ask记录: {len(sniper_asks)}")

if not sniper_asks:
    print("无数据!")
    sys.exit(0)

# 3. 狙击区ask分布
prices = [a[0] for a in sniper_asks]
buckets = defaultdict(int)
for p in prices:
    if p <= 0.40:
        buckets['<=0.40'] += 1
    elif p <= 0.45:
        buckets['0.40-0.45'] += 1
    elif p <= 0.50:
        buckets['0.45-0.50'] += 1
    elif p <= 0.55:
        buckets['0.50-0.55'] += 1
    elif p <= 0.60:
        buckets['0.55-0.60'] += 1
    elif p <= 0.70:
        buckets['0.60-0.70'] += 1
    else:
        buckets['>0.70'] += 1

print(f"\n=== 狙击窗口 best ask 分布 ===")
print(f"{'价带':<12} {'记录数':>7} {'占比':>6}")
print('-' * 30)
total = len(prices)
for b in ['<=0.40', '0.40-0.45', '0.45-0.50', '0.50-0.55', '0.55-0.60', '0.60-0.70', '>0.70']:
    n = buckets.get(b, 0)
    print(f"{b:<12} {n:>7} {n/total*100:>5.1f}%")

current = sum(buckets.get(b, 0) for b in ['0.40-0.45', '0.45-0.50'])
extended = current + buckets.get('0.50-0.55', 0)
print(f"\n当前(max_ask=0.50): {current} 条报价可狙击")
print(f"放宽(max_ask=0.55): {extended} 条报价可狙击 (+{extended-current})")
if current > 0:
    print(f"增幅: +{(extended-current)/current*100:.0f}%")

# 4. 按elapsed细分(30s桶) 看ask中位数变化
print(f"\n=== ask中位数 按elapsed变化 ===")
print(f"{'elapsed':>8} {'n':>6} {'median':>7} {'p10':>6} {'p25':>6} {'<=0.50':>7} {'<=0.55':>7}")
print('-' * 55)
import statistics
for elapsed in sorted(all_asks_by_elapsed.keys()):
    if elapsed < 0 or elapsed > 300:
        continue
    asks = all_asks_by_elapsed[elapsed]
    if len(asks) < 5:
        continue
    asks_sorted = sorted(asks)
    med = statistics.median(asks)
    p10 = asks_sorted[len(asks_sorted)//10]
    p25 = asks_sorted[len(asks_sorted)//4]
    le50 = sum(1 for a in asks if a <= 0.50)
    le55 = sum(1 for a in asks if a <= 0.55)
    print(f"{elapsed:>6}s {len(asks):>6} {med:>7.3f} {p10:>6.3f} {p25:>6.3f} {le50:>5}({le50/len(asks)*100:.0f}%) {le55:>5}({le55/len(asks)*100:.0f}%)")
