#!/usr/bin/env python3
"""成交时刻OB深度检查: 入场瞬间方向token的ask深度, 价带内能买多少手

用法: python tmp_depth_check.py <db.sqlite> <market_id,direction,ISO时间,成交价> ...
例: python tmp_depth_check.py db.sqlite "3296407,UP,2026-08-03T23:19:05,0.49"
"""
import sqlite3
import sys
from datetime import datetime, timezone

DB = sys.argv[1]
ARGS = sys.argv[2:]
MAX_ASK = 0.49  # lag_sniper 价带上限

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
cur = con.cursor()

for arg in ARGS:
    mid, direction, iso, entry_px = arg.split(",")
    entry_px = float(entry_px)
    entry_ts = int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp())

    cur.execute("SELECT MIN(timestamp_ms), MAX(timestamp_ms), token_id FROM ob_snapshots "
                "WHERE market_id=? GROUP BY token_id", (mid,))
    toks = cur.fetchall()
    if len(toks) != 2:
        print(f"{mid}: token数={len(toks)} 跳过")
        continue
    t0 = min(t[0] for t in toks) // 1000
    ws_ep = (t0 // 300) * 300
    el = entry_ts - ws_ep

    # 定UP token: 结算前bid>=0.85者为胜者
    cur.execute("SELECT price FROM ob_snapshots WHERE timestamp_ms BETWEEN ? AND ? "
                "AND side='bid' AND level=0 ORDER BY price DESC LIMIT 100",
                ((ws_ep + 280) * 1000, (ws_ep + 302) * 1000))
    # 逐token查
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
        print(f"{mid}: 无法确定胜者token")
        continue
    # 结算方向
    tok_end_bid = {}
    for _, _, tok in toks:
        cur.execute("SELECT price FROM ob_snapshots WHERE token_id=? AND side='bid' AND level=0 "
                    "AND timestamp_ms BETWEEN ? AND ? ORDER BY timestamp_ms DESC LIMIT 1",
                    (tok, (ws_ep + 290) * 1000, (ws_ep + 302) * 1000))
        r = cur.fetchone()
        tok_end_bid[tok] = r[0] if r else 0
    # 结算方向用CL价判定(胜者token不可靠时也不会错)
    prices = {}
    try:
        with open("/home/ubuntu/Quant_Poly/logs/regime_price_history.csv") as f:
            for line in f:
                p = line.strip().split(",")
                if len(p) == 2:
                    try:
                        prices[int(p[0])] = float(p[1])
                    except ValueError:
                        pass
    except FileNotFoundError:
        with open("logs/regime_price_history_new.csv") as f:
            for line in f:
                p = line.strip().split(",")
                if len(p) == 2:
                    try:
                        prices[int(p[0])] = float(p[1])
                    except ValueError:
                        pass
    def _px(ts):
        best = None
        for j in (ts - 60, ts - 30, ts, ts + 30, ts + 60):
            if j in prices:
                best = prices[j]
        for k in prices:
            if abs(k - ts) <= 45:
                best = prices[k]
                break
        return best
    sp, ep = _px(ws_ep), _px(ws_ep + 300)
    up_won = ep >= sp if (sp and ep) else None
    if up_won is None:
        up_won = tok_end_bid.get(win_tok, 0) >= 0.85
    up_tok = win_tok if up_won else [t[2] for t in toks if t[2] != win_tok][0]
    dir_tok = up_tok if direction == "UP" else [t[2] for t in toks if t[2] != up_tok][0]

    # 入场时刻前8s内的快照重建ask book
    cur.execute("SELECT timestamp_ms, level, price, size FROM ob_snapshots "
                "WHERE token_id=? AND side='ask' AND timestamp_ms BETWEEN ? AND ? "
                "ORDER BY timestamp_ms", (dir_tok, (entry_ts - 8) * 1000, entry_ts * 1000))
    rows = cur.fetchall()
    lv = {}
    for _, level, price, size in rows:
        lv[level] = (price, size)
    if not lv:
        print(f"{mid}: 入场时刻无ask快照")
        continue
    asks = sorted(lv.values(), key=lambda x: x[0])
    # 去重同价位合计
    book = {}
    for price, size in asks:
        book[price] = book.get(price, 0) + size

    print(f"\n===== {mid} 买{direction}@{entry_px} el={el}s 结算:{'UP' if up_won else 'DOWN'} =====")
    print(f"{'价位':>6} {'份额':>10} {'累计份额':>10} {'累计成本$':>10}")
    cum_sh, cum_cost = 0.0, 0.0
    band_sh, band_cost = 0.0, 0.0
    for price in sorted(book):
        size = book[price]
        cum_sh += size
        cum_cost += price * size
        flag = ""
        if price <= MAX_ASK:
            band_sh += size
            band_cost += price * size
            flag = " ←带内"
        print(f"{price:>6.2f} {size:>10.1f} {cum_sh:>10.1f} {cum_cost:>10.2f}{flag}")
        if price > MAX_ASK + 0.05:
            break
    vwap = band_cost / band_sh if band_sh > 0 else 0
    print(f"价带内(≤{MAX_ASK})可买: {band_sh:.0f} 份, 成本 ${band_cost:.2f}, VWAP {vwap:.3f}")
con.close()
