#!/usr/bin/env python3
"""ask条件化回测 v2: 增加 ask 斜率维度, 验证"ask崩塌时不接刀"假设

在v1基础上, 每个事件额外记录15s前的best ask, 输出多种过滤变体:
  A) 基线: |move|>=th, ask在带内
  B) + ask_now >= ask_15s_ago - 0.02 (允许小幅回落)
  C) + ask_now >= ask_15s_ago       (ask不得回落)
用法: python backtest_breakout_ob_v2.py <csv> <db1> [db2 ...]
"""
import sqlite3
import sys
import numpy as np
from collections import defaultdict

CSV_PATH = sys.argv[1]
DBS = sys.argv[2:]
ASK_LO, ASK_HI = 0.50, 0.75
SAMPLES = list(range(180, 271, 10))

prices = {}
with open(CSV_PATH) as f:
    for line in f:
        p = line.strip().split(",")
        if len(p) == 2:
            try:
                prices[int(p[0])] = float(p[1])
            except ValueError:
                pass
parr = np.array(sorted(prices.items()))

def px_at(ts, tol=45):
    i = np.searchsorted(parr[:, 0], ts)
    best, bd = None, tol + 1
    for j in (i - 1, i):
        if 0 <= j < len(parr):
            d = abs(parr[j, 0] - ts)
            if d < bd:
                bd, best = d, parr[j, 1]
    return best if bd <= tol else None

def best_ask_at(rows, ts_arr, tgt, lookback_ms=10000):
    """tgt时刻(回看lookback内最新快照)的best ask"""
    i = np.searchsorted(ts_arr, tgt)
    lo = np.searchsorted(ts_arr, tgt - lookback_ms)
    if i <= lo:
        return None
    lv = {}
    for _, side, level, price in rows[lo:i]:
        if side == "ask":
            lv[level] = price
    return min(lv.values()) if lv else None

# events: (mid, el, move, ask_now, ask_prev15, win)
events = []

for DB in DBS:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    cur = con.cursor()
    cur.execute("SELECT market_id, COUNT(DISTINCT token_id) FROM ob_snapshots GROUP BY market_id")
    mk2 = [m for m, n in cur.fetchall() if n == 2]
    print(f"[{DB.split('_')[-1]}] 双token市场: {len(mk2)}", flush=True)

    for mi, mid in enumerate(mk2):
        cur.execute("SELECT MIN(timestamp_ms), MAX(timestamp_ms), token_id FROM ob_snapshots "
                    "WHERE market_id=? GROUP BY token_id", (mid,))
        toks = cur.fetchall()
        if len(toks) != 2:
            continue
        t0 = min(t[0] for t in toks) // 1000
        t1 = max(t[1] for t in toks) // 1000
        if t1 - t0 > 400:
            continue
        ws_ep = (t0 // 300) * 300
        if ws_ep + 300 > t1 + 15:
            continue
        start_px = px_at(ws_ep)
        settle_px = px_at(ws_ep + 300)
        if start_px is None or settle_px is None:
            continue
        up_won = settle_px >= start_px

        win_tok = None
        for _, _, tok in toks:
            cur.execute("SELECT price FROM ob_snapshots WHERE token_id=? AND side='bid' AND level=0 "
                        "AND timestamp_ms BETWEEN ? AND ? ORDER BY timestamp_ms DESC LIMIT 3",
                        (tok, (ws_ep + 280) * 1000, (ws_ep + 302) * 1000))
            bids = [r[0] for r in cur.fetchall()]
            if bids and max(bids) >= 0.85:
                win_tok = tok
                break
        if win_tok is None:
            continue
        up_tok = win_tok if up_won else [t[2] for t in toks if t[2] != win_tok][0]

        # 两个token都加载(方向取决于move符号)
        tok_rows = {}
        for _, _, tok in toks:
            cur.execute("SELECT timestamp_ms, side, level, price FROM ob_snapshots "
                        "WHERE token_id=? AND timestamp_ms BETWEEN ? AND ? ORDER BY timestamp_ms",
                        (tok, (ws_ep + 150) * 1000, (ws_ep + 275) * 1000))
            r = cur.fetchall()
            tok_rows[tok] = (r, np.array([x[0] for x in r]) if r else np.array([]))

        for el in SAMPLES:
            for th in (0.06,):
                tgt = (ws_ep + el) * 1000
                mv_px = px_at(ws_ep + el)
                if mv_px is None:
                    continue
                move = 100.0 * (mv_px - start_px) / start_px
                if abs(move) < th:
                    continue
                want_up = move > 0
                tok_use = up_tok if want_up else [t[2] for t in toks if t[2] != up_tok][0]
                rows, ts_arr = tok_rows[tok_use]
                if len(rows) == 0:
                    continue
                ask = best_ask_at(rows, ts_arr, tgt)
                ask_prev = best_ask_at(rows, ts_arr, tgt - 15000, lookback_ms=12000)
                if ask is None or not (ASK_LO <= ask <= ASK_HI):
                    continue
                win = (up_won and want_up) or ((not up_won) and (not want_up))
                events.append((mid, el, move, ask, ask_prev, win))
        if mi % 100 == 0:
            print(f"  进度 {mi}/{len(mk2)} 事件={len(events)}", flush=True)
    con.close()

print(f"\n总事件数: {len(events)}")

def report(name, evs):
    if not evs:
        print(f"{name}: 无事件")
        return
    a = np.array([(e[3], 1.0 if e[5] else 0.0) for e in evs])
    # 每窗口首事件
    first = {}
    for e in evs:
        if e[0] not in first:
            first[e[0]] = e
    fa = np.array([(e[3], 1.0 if e[5] else 0.0) for e in first.values()])
    print(f"{name:<32} 事件{len(a):>4} WR={a[:,1].mean()*100:5.1f}% EV={a[:,1].mean()-a[:,0].mean():+.3f} | "
          f"首事件{len(fa):>3}笔 WR={fa[:,1].mean()*100:5.1f}% 平均ask={fa[:,0].mean():.3f}")

report("A) 基线(带内即可)", events)
report("B) +ask15s降幅<=2c", [e for e in events if e[4] is None or e[3] >= e[4] - 0.02])
report("C) +ask15s不得回落", [e for e in events if e[4] is None or e[3] >= e[4]])
report("D) +ask15s须上涨>=1c", [e for e in events if e[4] is not None and e[3] >= e[4] + 0.01])
# 对照: ask崩塌组(毒性验证)
report("X) 对照组:ask15s降幅>2c", [e for e in events if e[4] is not None and e[3] < e[4] - 0.02])
