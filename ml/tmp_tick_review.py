#!/usr/bin/env python3
"""复盘用: 从 btc_ticks 库提取窗口内价格走势(窗口起点/入场/结算)"""
import sqlite3
import sys

db = sys.argv[1]
win_start = int(sys.argv[2])   # 市场窗口起点 epoch
entry_ts = int(sys.argv[3])    # 入场 epoch

con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
cur = con.cursor()
tbl = cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone()[0]
cols = [r[1] for r in cur.execute(f"PRAGMA table_info({tbl})").fetchall()]
print("表:", tbl, cols)

tcol = "ts_ms" if "ts_ms" in cols else ("timestamp_ms" if "timestamp_ms" in cols else cols[0])
pcol = "price" if "price" in cols else cols[1]
mult = 1000 if tcol.endswith("_ms") else 1

def px_at(ts):
    r = cur.execute(f"SELECT {pcol} FROM {tbl} WHERE {tcol}<=? ORDER BY {tcol} DESC LIMIT 1", (ts * mult,)).fetchone()
    return r[0] if r else None

s0 = px_at(win_start)
print(f"窗口开盘 S0 = {s0}")
for off in (60, 120, 180, 240):
    p = px_at(win_start + off)
    if p and s0:
        print(f"  el={off:3d}s  {p:.1f}  move={(p/s0-1)*100:+.4f}%")
pe = px_at(entry_ts)
print(f"入场 el={entry_ts-win_start}s  {pe:.1f}  move={(pe/s0-1)*100:+.4f}%")
# 入场后每 10s 直到结算
for off in range(entry_ts - win_start + 10, 301, 10):
    p = px_at(win_start + off)
    if p and pe:
        print(f"  el={off:3d}s  {p:.1f}  vs入场={(p/pe-1)*100:+.4f}%  vs开盘={(p/s0-1)*100:+.4f}%")
p_end = px_at(win_start + 300)
print(f"结算 el=300s  {p_end:.1f}  最终move={(p_end/s0-1)*100:+.4f}%")
con.close()
