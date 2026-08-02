#!/usr/bin/env python3
"""Lag Sniper 正确回测: 只买顺BTC方向的token, 多天对比
用法: venv/bin/python ml/backtest_lag_sniper_ob.py <sqlite_path> [label]
"""
import sqlite3, sys, numpy as np
from collections import defaultdict

# === CL价格 ===
prices = {}
try:
    with open('logs/regime_price_history.csv') as f:
        for line in f:
            parts = line.strip().split(',')
            if len(parts) == 2:
                try: prices[int(parts[0])] = float(parts[1])
                except: pass
except FileNotFoundError:
    pass

price_arr = np.array(sorted(prices.items())) if prices else None

def get_cl(ts, max_d=60):
    if price_arr is None or len(price_arr) == 0:
        return None
    idx = np.searchsorted(price_arr[:, 0], ts)
    for i in [idx-1, idx]:
        if 0 <= i < len(price_arr) and abs(price_arr[i, 0] - ts) <= max_d:
            return price_arr[i, 1]
    return None

def analyze_day(db_path, label=""):
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    
    cur.execute("""
        SELECT market_id, MIN(timestamp_ms), MAX(timestamp_ms)
        FROM ob_snapshots
        GROUP BY market_id
        HAVING (MAX(timestamp_ms) - MIN(timestamp_ms)) > 200000 AND COUNT(*) > 50
    """)
    markets = cur.fetchall()
    
    results = []
    no_cl = 0
    
    for mid, min_ts, max_ts in markets:
        ws_s = min_ts // 1000
        
        # 用CL价格判方向和结算
        start_px = get_cl(ws_s)
        snipe_px = get_cl(ws_s + 225)
        settle_px = get_cl(ws_s + 300)
        
        if not all([start_px, snipe_px, settle_px]):
            no_cl += 1
            # fallback: 用OB token最终价格判结算
            # 仍然需要snipe_px来判方向, 没有就跳过
            continue
        
        move_at_snipe = 100.0 * (snipe_px - start_px) / start_px
        if abs(move_at_snipe) < 0.005:
            continue
        
        direction_up = move_at_snipe > 0
        up_wins = settle_px >= start_px
        
        # 查OB
        cur.execute("""
            SELECT timestamp_ms, token_id, price, size
            FROM ob_snapshots
            WHERE market_id = ? AND side = 'ask' AND level = 0
            ORDER BY timestamp_ms
        """, (mid,))
        rows = cur.fetchall()
        if not rows:
            continue
        
        ws_ms = rows[0][0]
        
        # 识别UP/DOWN token + 狙击窗口ask
        token_prices_late = defaultdict(list)
        sniper_asks = defaultdict(list)
        
        for ts, tid, px, sz in rows:
            elapsed = (ts - ws_ms) / 1000.0
            if elapsed > 280:
                token_prices_late[tid].append(px)
            if 180 <= elapsed <= 270:
                sniper_asks[tid].append((ts, px, sz))
        
        if len(token_prices_late) < 2:
            continue
        
        tokens = list(token_prices_late.keys())
        if len(tokens) < 2:
            continue
        
        t0_final = np.mean(token_prices_late[tokens[0]])
        t1_final = np.mean(token_prices_late[tokens[1]])
        
        if up_wins:
            up_token = tokens[0] if t0_final > t1_final else tokens[1]
        else:
            up_token = tokens[0] if t0_final < t1_final else tokens[1]
        down_token = tokens[1] if up_token == tokens[0] else tokens[0]
        
        target_token = up_token if direction_up else down_token
        
        if target_token not in sniper_asks or not sniper_asks[target_token]:
            continue
        
        asks = sniper_asks[target_token]
        min_ask = min(a[1] for a in asks)
        min_ask_size = [a[2] for a in asks if a[1] == min_ask][0]
        
        won = (direction_up and up_wins) or (not direction_up and not up_wins)
        
        results.append({
            'move': move_at_snipe,
            'ask': min_ask,
            'depth': min_ask_size,
            'won': won,
        })
    
    conn.close()
    return results, len(markets), no_cl

# === Main ===
if __name__ == '__main__':
    db_path = sys.argv[1] if len(sys.argv) > 1 else 'logs/ob_archive/ob_history_2026-07-28.sqlite'
    label = sys.argv[2] if len(sys.argv) > 2 else db_path.split('ob_history_')[1].split('.sqlite')[0]
    
    results, n_markets, no_cl = analyze_day(db_path, label)
    
    # 筛选: 顺向token ask 0.40-0.50
    in_band = [r for r in results if 0.40 <= r['ask'] <= 0.50]
    
    print(f"=== {label} ===")
    print(f"  5min窗口: {n_markets}, 有CL数据: {len(results)+no_cl}, 无CL跳过: {no_cl}")
    print(f"  有方向+有OB: {len(results)}")
    print(f"  顺向ask 0.40-0.50 (可狙击): {len(in_band)}")
    
    if in_band:
        w = sum(1 for r in in_band if r['won'])
        avg_ask = sum(r['ask'] for r in in_band) / len(in_band)
        print(f"  WR: {w}/{len(in_band)} = {w/len(in_band)*100:.1f}%")
        print(f"  平均ask: {avg_ask:.3f}")
        print(f"  EV/股: {w/len(in_band) - avg_ask:+.3f}")
        
        # 按move分
        for lo, hi, lbl in [(0.02, 0.03, '0.02-0.03%'), (0.03, 0.05, '0.03-0.05%'), (0.05, 99, '>=0.05%')]:
            sub = [r for r in in_band if lo <= abs(r['move']) < hi]
            if sub:
                sw = sum(1 for r in sub if r['won'])
                print(f"    move {lbl}: n={len(sub)}, WR={sw/len(sub)*100:.0f}%")
    else:
        print(f"  无机会!")
    print()
