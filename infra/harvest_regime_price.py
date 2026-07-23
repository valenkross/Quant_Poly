#!/usr/bin/env python3
"""regime前向验证: 从system.log增量提取1min Chainlink BTC价格, merge到持久CSV。
独立脚本, 不碰交易逻辑。防system.log轮转丢历史。cron每日跑。
输出: logs/regime_price_history.csv (epoch,price)"""
import re, time, calendar, os
BASE = '/home/ubuntu/Quant_Poly'
OUT = f'{BASE}/logs/regime_price_history.csv'
LOG = f'{BASE}/logs/system.log'
seen = set()
if os.path.exists(OUT):
    for line in open(OUT):
        try: seen.add(int(line.split(',')[0]))
        except: pass
pat = re.compile(r'BTC=\$([0-9,]+\.[0-9]+)\(CL\)')
last_min, new = None, 0
with open(LOG) as f, open(OUT, 'a') as w:
    for line in f:
        if len(line) < 19: continue
        m = pat.search(line)
        if not m: continue
        tmin = line[:16]
        if tmin == last_min: continue
        last_min = tmin
        try: ep = calendar.timegm(time.strptime(line[:19], '%Y-%m-%d %H:%M:%S'))
        except ValueError: continue
        if ep in seen: continue
        seen.add(ep)
        w.write(f"{ep},{m.group(1).replace(',','')}\n"); new += 1
print(f"[harvest] 新增{new}点, 累计{len(seen)}")
