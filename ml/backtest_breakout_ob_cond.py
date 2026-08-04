#!/usr/bin/env python3
"""Breakout ask条件化回测 — 查回测WR92-99%与实盘1/5背离的根因

方法: 对每个5min窗口, 在elapsed 180-270s每10s采样:
  move = (CL价 - 开盘价)/开盘价; |move|>=阈值 且 方向token的ask在[0.50,0.75]
  → 记一次"可入场事件", 对照结算方向。
与backtest_er_ask.py(无条件方向准确率)的差异: 这里只在OB上真实存在
带内ask时才计数——即实盘真正能买到的样本总体的胜率。
"""
import sqlite3
import sys
import numpy as np
from collections import defaultdict

DB = sys.argv[1] if len(sys.argv) > 1 else "/home/ubuntu/Quant_Poly/logs/ob_history_2026-08-03.sqlite"
CSV_PATH = sys.argv[2] if len(sys.argv) > 2 else "/home/ubuntu/Quant_Poly/logs/regime_price_history.csv"
MOVE_TH = 0.06
ASK_LO, ASK_HI = 0.50, 0.75
SAMPLES = list(range(180, 271, 10))

# === 加载CL 1min价格 ===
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
print(f"CL价格: {len(parr)}点, {parr[0,0]} ~ {parr[-1,0]}")

def px_at(ts, tol=45):
    i = np.searchsorted(parr[:, 0], ts)
    best, bd = None, tol + 1
    for j in (i - 1, i):
        if 0 <= j < len(parr):
            d = abs(parr[j, 0] - ts)
            if d < bd:
                bd, best = d, parr[j, 1]
    return best if bd <= tol else None

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
cur = con.cursor()

# === 找出5min市场: 恰好2个token ===
cur.execute("SELECT market_id, COUNT(DISTINCT token_id) FROM ob_snapshots GROUP BY market_id")
mk2 = [m for m, n in cur.fetchall() if n == 2]
print(f"双token市场: {len(mk2)}")

events = []      # (elapsed, move, ask, win)
skipped = defaultdict(int)

for mi, mid in enumerate(mk2):
    ws = int(mid) if mid.isdigit() else None
    # market_id 是数字ID不是epoch; 用第一个快照时间对齐到300s
    cur.execute("SELECT MIN(timestamp_ms), MAX(timestamp_ms), token_id FROM ob_snapshots "
                "WHERE market_id=? GROUP BY token_id", (mid,))
    toks = cur.fetchall()
    if len(toks) != 2:
        continue
    t0 = min(t[0] for t in toks) // 1000
    t1 = max(t[1] for t in toks) // 1000
    if t1 - t0 > 400:   # 15min市场, 结算口径不同, 排除
        skipped["m15min"] += 1
        continue
    # 窗口对齐: 5min市场开窗在 epoch%300==0
    ws_ep = (t0 // 300) * 300
    if ws_ep + 300 > t1 + 15:   # 覆盖不足
        skipped["coverage"] += 1
        continue
    start_px = px_at(ws_ep)
    settle_px = px_at(ws_ep + 300)
    if start_px is None or settle_px is None:
        skipped["no_price"] += 1
        continue
    up_won = settle_px >= start_px

    # 结算前20s定token方向: 胜者token的best_bid应>=0.85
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
        skipped["no_winner"] += 1
        continue
    up_tok = win_tok if up_won else toks[0][2] if toks[0][2] != win_tok else toks[1][2]

    # === 采样入场事件 ===
    cur.execute("SELECT timestamp_ms, side, level, price FROM ob_snapshots "
                "WHERE token_id=? AND timestamp_ms BETWEEN ? AND ? ORDER BY timestamp_ms",
                (up_tok, (ws_ep + 170) * 1000, (ws_ep + 275) * 1000))
    rows = cur.fetchall()
    if not rows:
        skipped["no_ob"] += 1
        continue
    ts_arr = np.array([r[0] for r in rows])

    for el in SAMPLES:
        tgt = (ws_ep + el) * 1000
        mv_px = px_at(ws_ep + el)
        if mv_px is None:
            continue
        move = 100.0 * (mv_px - start_px) / start_px
        if abs(move) < MOVE_TH:
            continue
        # 方向token: move>0买UP, 否则买DOWN(=另一token)
        want_up = move > 0
        tok_use = up_tok if want_up else (toks[0][2] if toks[0][2] != up_tok else toks[1][2])
        # 取tgt前10s内最新快照重建best ask
        i = np.searchsorted(ts_arr, tgt)
        lo = np.searchsorted(ts_arr, tgt - 10000)
        if i <= lo:
            continue
        seg = rows[lo:i]
        if seg[-1][0] < tgt - 10000:
            continue
        # 该token最新每个level的ask
        lv = {}
        for _, side, level, price in seg:
            if side == "ask":
                lv[level] = price
        if not lv:
            continue
        ask = min(lv.values())
        if ASK_LO <= ask <= ASK_HI:
            win = (up_won and want_up) or ((not up_won) and (not want_up))
            events.append((el, move, ask, win, mid))

    if mi % 50 == 0:
        print(f"  进度 {mi}/{len(mk2)} 事件={len(events)}", flush=True)

print(f"\n跳过: {dict(skipped)}")
print(f"可入场事件(|move|>={MOVE_TH}, ask在[{ASK_LO},{ASK_HI}]): {len(events)}")
if not events:
    sys.exit(0)

# === 分桶统计 ===
evs = np.array([(e[2], 1.0 if e[3] else 0.0) for e in events])
wr_all = evs[:, 1].mean()
print(f"\n总体: WR={wr_all*100:.1f}%  EV/股={wr_all - evs[:,0].mean():+.3f} (平均ask={evs[:,0].mean():.3f})")
print(f"\n{'ask区间':<12} {'事件':>5} {'WR%':>6} {'EV/股':>8}")
for lo, hi in [(0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 0.70), (0.70, 0.76)]:
    m = (evs[:, 0] >= lo) & (evs[:, 0] < hi)
    if m.sum() == 0:
        continue
    wr = evs[m, 1].mean()
    avgp = evs[m, 0].mean()
    print(f"{lo:.2f}-{hi:.2f}    {m.sum():>5} {wr*100:>5.1f}% {wr-avgp:>+7.3f}")

# 每窗口首事件口径(与实盘一致: 每窗口最多一笔)
first = {}
for e in events:
    if e[4] not in first:
        first[e[4]] = e
fev = np.array([(e[2], 1.0 if e[3] else 0.0) for e in first.values()])
print(f"\n每窗口首事件(实盘口径): {len(fev)}笔 WR={fev[:,1].mean()*100:.1f}% 平均ask={fev[:,0].mean():.3f}")
con.close()
