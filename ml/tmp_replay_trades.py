#!/usr/bin/env python3
"""重放5笔实盘Breakout/Lag单: 入场前后逐秒 OB ask 轨迹 vs BTC位移轨迹

用途: 直观看到"买在什么时刻的什么价", ask是否在入场前已开始松动(做市商预期反转)
用法: python tmp_replay_trades.py <db.sqlite> <csv_path> <market_id> [...]
"""
import sqlite3
import sys

DB = sys.argv[1]
CSV_PATH = sys.argv[2]
MIDS = sys.argv[3:]

# trades.csv 中提取的5笔(时间, market_id, slug_epoch, 方向, 入场价, 结果)
TRADES = {
    "3269299": ("8-02 18:18", "DOWN", 0.70, "LOSS"),
    "3289286": ("8-03 13:48", "DOWN", 0.72, "LOSS"),
    "3289349": ("8-03 14:08", "DOWN", 0.59, "LOSS"),
    "3289696": ("8-03 14:38", "UP", 0.74, "WIN"),
    "3292004": ("8-03 17:38", "UP", 0.73, "LOSS"),
}

# CL价格
prices = {}
with open(CSV_PATH) as f:
    for line in f:
        p = line.strip().split(",")
        if len(p) == 2:
            try:
                prices[int(p[0])] = float(p[1])
            except ValueError:
                pass
tss = sorted(prices)

def px_at(ts, tol=45):
    import bisect
    i = bisect.bisect_left(tss, ts)
    best, bd = None, tol + 1
    for j in (i - 1, i):
        if 0 <= j < len(tss):
            d = abs(tss[j] - ts)
            if d < bd:
                bd, best = d, prices[tss[j]]
    return best if bd <= tol else None

con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
cur = con.cursor()

for mid in MIDS:
    if mid not in TRADES:
        continue
    label, direction, entry_ask, result = TRADES[mid]
    cur.execute("SELECT MIN(timestamp_ms), MAX(timestamp_ms), token_id FROM ob_snapshots "
                "WHERE market_id=? GROUP BY token_id", (mid,))
    toks = cur.fetchall()
    if len(toks) != 2:
        print(f"{mid}: token数={len(toks)} 跳过")
        continue
    t0 = min(t[0] for t in toks) // 1000
    ws_ep = (t0 // 300) * 300
    start_px = px_at(ws_ep)
    settle_px = px_at(ws_ep + 300)
    up_won = settle_px >= start_px if (start_px and settle_px) else None
    print(f"\n===== {mid} {label} 买{direction}@{entry_ask} {result} | 结算:{'UP' if up_won else 'DOWN'} =====")

    # 定UP token: 结算前bid>=0.85者为胜者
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
        print("  无法确定胜者token")
        continue
    up_tok = win_tok if up_won else [t[2] for t in toks if t[2] != win_tok][0]
    dir_tok = up_tok if direction == "UP" else [t[2] for t in toks if t[2] != up_tok][0]

    # 逐秒重建方向token best ask + BTC move
    cur.execute("SELECT timestamp_ms, side, level, price FROM ob_snapshots "
                "WHERE token_id=? AND timestamp_ms BETWEEN ? AND ? ORDER BY timestamp_ms",
                (dir_tok, (ws_ep + 150) * 1000, (ws_ep + 300) * 1000))
    rows = cur.fetchall()
    print(f"{'el':>4} {'move%':>8} {'ask':>6} {'bid':>6}")
    lv_ask, lv_bid = {}, {}
    last_ts = {}
    ri = 0
    for el in range(150, 301, 5):
        tgt = (ws_ep + el) * 1000
        while ri < len(rows) and rows[ri][0] <= tgt:
            _, side, level, price = rows[ri]
            (lv_ask if side == "ask" else lv_bid)[level] = price
            ri += 1
        ask = min(lv_ask.values()) if lv_ask else None
        bid = max(lv_bid.values()) if lv_bid else None
        mv_px = px_at(ws_ep + el)
        mv = 100.0 * (mv_px - start_px) / start_px if (mv_px and start_px) else None
        mark = " <== 入场" if (mv is not None and abs(mv) >= 0.06 and el >= 180 and ask and 0.50 <= ask <= 0.75) else ""
        def _f(v, nd=3):
            return f"{v:.{nd}f}" if v is not None else "  -"
        print(f"{el:>4} {_f(mv):>8} {_f(ask,2):>6} {_f(bid,2):>6}{mark}")
con.close()
