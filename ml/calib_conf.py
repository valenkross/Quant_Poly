# -*- coding: utf-8 -*-
"""校准研究：按入场 confidence 分桶统计成交单胜率与 P&L
数据源: /tmp/gtc_entries.txt（GTC 入场行 + 成交记录行）+ logs/trades.csv（结算结果）
"""
import re, csv
from collections import defaultdict

ENT_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ .*>>> GTC 入场: (\w+) 市场=(\d+) '
    r'size=\$([\d.]+) edge=([-\d.]+) confidence=([-\d.]+)')
FILL_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ .*GTC 入场记录: (\w+) (\d+)份 BUY@([\d.]+) 成本=\$([\d.]+)')

# 1) 解析入场与成交
entries = []   # (ts, market, edge, conf)
fills = []     # (ts, market, cost)
with open('/tmp/gtc_entries.txt', errors='replace') as f:
    for line in f:
        m = ENT_RE.match(line)
        if m:
            entries.append((m.group(1), m.group(3), float(m.group(5)), float(m.group(6))))
            continue
        m = FILL_RE.match(line)
        if m:
            fills.append((m.group(1), m.group(3), float(m.group(5))))

# 2) 结算结果 (market -> (outcome, pnl))
settle = {}
with open('logs/trades.csv') as f:
    for row in csv.DictReader(f):
        if row['action'] == 'SETTLE' and row['outcome'] in ('WIN', 'LOSS'):
            settle[row['market_id']] = (row['outcome'], float(row['pnl']))

# 3) 成交行不含 market_id，用时序就近匹配：成交前 120s 内最近一条入场行
from datetime import datetime
import bisect
fmt = '%Y-%m-%d %H:%M:%S'
ent_ts = [e[0] for e in entries]
rows = []
n_win = n_set = 0
for fts, _dir, cost in fills:
    ft = datetime.strptime(fts, fmt)
    i = bisect.bisect_right(ent_ts, fts) - 1
    if i >= 0:
        ets, m2, edge, conf = entries[i]
        et = datetime.strptime(ets, fmt)
        delta = (ft - et).total_seconds()
        if delta <= 120:
            n_win += 1
            if m2 in settle:
                n_set += 1
                out, pnl = settle[m2]
                rows.append((m2, fts[:10], conf, edge, cost, out, pnl))
print(f'窗口内匹配={n_win}  其中在settle={n_set}')

print(f'entries={len(entries)}  fills={len(fills)}  settle={len(settle)}')
if entries: print('E样例:', entries[-1])
if fills: print('F样例:', fills[-1])
print(f'成交单总数={len(fills)}  可匹配入场+结算={len(rows)}')

# 4) 分桶
def bucket(c):
    if c <= 0.80: return 'A: ≤0.80'
    if c <= 1.00: return 'B: 0.81-1.00'
    if c <= 1.20: return 'C: 1.01-1.20'
    if c <  1.50: return 'D: 1.21-1.49'
    return 'E: ≥1.50(封顶)'

stats = defaultdict(lambda: [0, 0, 0.0, 0.0])  # n, wins, pnl, cost
for mkt, d, conf, edge, cost, out, pnl in rows:
    s = stats[bucket(conf)]
    s[0] += 1; s[1] += (out == 'WIN'); s[2] += pnl; s[3] += cost

print(f'\n{"桶":<14}{"笔数":>5}{"胜率":>8}{"净P&L":>10}{"均成本":>8}{"ROI":>8}')
for b in sorted(stats):
    n, w, pnl, cost = stats[b]
    print(f'{b:<14}{n:>5}{100*w/n:>7.1f}%{pnl:>+10.2f}{cost/n:>8.2f}{100*pnl/cost:>+7.1f}%')

# 5) 近两周同口径
print('\n=== 近两周 (8-01 起) 同口径 ===')
stats2 = defaultdict(lambda: [0, 0, 0.0, 0.0])
for mkt, d, conf, edge, cost, out, pnl in rows:
    if d < '2026-08-01': continue
    s = stats2[bucket(conf)]
    s[0] += 1; s[1] += (out == 'WIN'); s[2] += pnl; s[3] += cost
print(f'{"桶":<14}{"笔数":>5}{"胜率":>8}{"净P&L":>10}{"均成本":>8}{"ROI":>8}')
for b in sorted(stats2):
    n, w, pnl, cost = stats2[b]
    print(f'{b:<14}{n:>5}{100*w/n:>7.1f}%{pnl:>+10.2f}{cost/n:>8.2f}{100*pnl/cost:>+7.1f}%')
