#!/usr/bin/env python3
"""OB Momentum Rider 全量回测
策略: 在 t=150s 时, 若某 token 的 ask 价格相对 t=30-50s 有显著正动量(velocity),
      且 ask 价格尚未完全调整(< max_ask), 则买入持有到结算。

用法:
  venv/bin/python ml/backtest_momentum_rider.py [--days 30] [--vmin 0.05] [--vmax 0.10] [--max-ask 0.65]
  venv/bin/python ml/backtest_momentum_rider.py --paths file1.sqlite file2.sqlite
  venv/bin/python ml/backtest_momentum_rider.py --date-range 2026-07-01 2026-07-31

参数:
  --days N        回测最近N天 (默认全部可用)
  --vmin F        最小 velocity 阈值 (默认 0.05)
  --vmax F        最大 velocity 阈值 (默认 0.10)
  --max-ask F     最大入场 ask 价格 (默认 0.65)
  --min-depth F   最小 ask 深度 (默认 20)
  --entry-t N     入场时间点/秒 (默认 150)
  --streak N      最小连续同方向窗口数过滤 (默认 0=不过滤)
  --paths ...     直接指定 sqlite 文件路径
  --date-range A B  指定日期范围
  --keep-tmp      保留解压的临时文件
"""
import sqlite3, sys, os, gzip, shutil, tempfile, argparse, time
import numpy as np
from collections import defaultdict
from pathlib import Path

# === 数据路径 ===
OB_DIR = Path.home() / 'kronos_lab' / 'obdata'
OB_ARCHIVE = Path('/Users/kross/Qoder/Quant_Poly/logs/ob_archive')
CL_FILE = Path('/Users/kross/Qoder/Quant_Poly/logs/regime_price_history.csv')

# === CL 价格加载 ===
def load_cl_prices():
    prices = {}
    if not CL_FILE.exists():
        return None
    with open(CL_FILE) as f:
        for line in f:
            parts = line.strip().split(',')
            if len(parts) == 2:
                try:
                    prices[int(parts[0])] = float(parts[1])
                except ValueError:
                    pass
    if not prices:
        return None
    return np.array(sorted(prices.items()))

def make_cl_lookup(price_arr):
    def get_cl(ts, max_d=90):
        if price_arr is None:
            return None
        idx = np.searchsorted(price_arr[:, 0], ts)
        for i in [idx - 1, idx]:
            if 0 <= i < len(price_arr) and abs(price_arr[i, 0] - ts) <= max_d:
                return price_arr[i, 1]
        return None
    return get_cl

# === 单天分析 ===
def analyze_day(db_path, get_cl, args):
    """分析单天数据, 返回交易列表"""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # 找完整市场 (span > 280s)
    cur.execute("""
        SELECT market_id, MIN(timestamp_ms), MAX(timestamp_ms)
        FROM ob_snapshots
        GROUP BY market_id
        HAVING (MAX(timestamp_ms) - MIN(timestamp_ms)) > 280000
    """)
    markets = cur.fetchall()

    trades = []
    entry_t = args.entry_t
    early_lo, early_hi = 30, 50  # 基准窗口
    entry_lo = entry_t - 5
    entry_hi = entry_t + 5

    for mid, mn, mx in markets:
        ws_s = mn // 1000

        # CL 价格: 判断结算方向
        start_px = get_cl(ws_s)
        settle_px = get_cl(ws_s + 295)
        if not start_px or not settle_px:
            continue
        btc_up = settle_px >= start_px

        # Streak 计算: 前 N 个窗口方向
        if args.streak > 0:
            prev_dirs = []
            for offset in range(300, 300 * (args.streak + 2), 300):
                sp = get_cl(ws_s - offset)
                ep = get_cl(ws_s - offset + 290)
                if sp and ep:
                    prev_dirs.append(ep >= sp)
                else:
                    break
            # 需要至少 streak 个连续同方向
            if len(prev_dirs) < args.streak:
                continue

        # 获取 level=0 数据
        cur.execute("""
            SELECT timestamp_ms, token_id, side, price, size
            FROM ob_snapshots
            WHERE market_id = ? AND level = 0
            ORDER BY timestamp_ms
        """, (mid,))
        rows = cur.fetchall()
        if not rows:
            continue

        # 确定 winner token (用最终价格)
        token_final = defaultdict(list)
        for ts, tid, side, px, sz in rows:
            if (mx - ts) < 20000 and side == 'bid':
                token_final[tid].append(px)
        tokens = list(token_final.keys())
        if len(tokens) < 2:
            continue
        t0_px = np.mean(token_final[tokens[0]])
        t1_px = np.mean(token_final[tokens[1]])
        winner = tokens[0] if t0_px > t1_px else tokens[1]

        # 确定 UP/DOWN token
        up_token = winner if btc_up else (tokens[1] if winner == tokens[0] else tokens[0])
        down_token = tokens[1] if up_token == tokens[0] else tokens[0]

        # 构建 per-token ask 时间序列
        token_asks = defaultdict(list)
        for ts, tid, side, px, sz in rows:
            if side == 'ask':
                elapsed = (ts - mn) / 1000.0
                token_asks[tid].append((elapsed, px, sz))

        # 对每个 token 计算 velocity
        for tid in tokens:
            asks = token_asks[tid]
            if len(asks) < 10:
                continue

            early_px = [px for t, px, sz in asks if early_lo <= t <= early_hi]
            entry_px = [px for t, px, sz in asks if entry_lo <= t <= entry_hi]
            entry_sz = [sz for t, px, sz in asks if entry_lo <= t <= entry_hi]

            if not early_px or not entry_px:
                continue

            velocity = np.mean(entry_px) - np.mean(early_px)
            ask_px = np.mean(entry_px)
            depth = np.mean(entry_sz)

            # 过滤条件
            if velocity < args.vmin or velocity >= args.vmax:
                continue
            if ask_px >= args.max_ask:
                continue
            if ask_px < args.min_ask:
                continue
            if depth < args.min_depth:
                continue

            # Streak 过滤
            if args.streak > 0:
                is_up = (tid == up_token)
                streak_count = 0
                for d in prev_dirs:
                    if d == is_up:
                        streak_count += 1
                    else:
                        break
                if streak_count < args.streak:
                    continue

            won = (tid == winner)
            trades.append({
                'market': mid,
                'velocity': velocity,
                'ask': ask_px,
                'depth': depth,
                'won': won,
                'is_up': tid == up_token,
            })

    conn.close()
    return trades, len(markets)

# === 文件发现 ===
def find_ob_files(args):
    """根据参数找到所有可用的 OB 文件"""
    files = []

    if args.paths:
        for p in args.paths:
            if os.path.exists(p):
                files.append(Path(p))
        return files

    # 确定日期范围
    if args.date_range:
        from datetime import datetime, timedelta
        d_start = datetime.strptime(args.date_range[0], '%Y-%m-%d')
        d_end = datetime.strptime(args.date_range[1], '%Y-%m-%d')
    else:
        # CL 数据范围: 2026-06-24 ~ 2026-08-01
        from datetime import datetime, timedelta
        d_start = datetime(2026, 6, 24)
        d_end = datetime(2026, 8, 1)

    if args.days:
        from datetime import timedelta
        d_start = d_end - timedelta(days=args.days - 1)

    # 搜索文件
    d = d_start
    from datetime import timedelta
    while d <= d_end:
        date_str = d.strftime('%Y-%m-%d')
        # 优先找已解压的
        for search_dir in [OB_DIR, OB_ARCHIVE]:
            sqlite_path = search_dir / f'ob_history_{date_str}.sqlite'
            gz_path = search_dir / f'ob_history_{date_str}.sqlite.gz'
            if sqlite_path.exists():
                files.append(sqlite_path)
                break
            elif gz_path.exists():
                files.append(gz_path)
                break
        d += timedelta(days=1)

    return files

def decompress_gz(gz_path, keep=False):
    """解压 gz 到临时目录, 返回 sqlite 路径"""
    # 检查同目录是否已有解压文件
    sqlite_path = gz_path.with_suffix('')  # remove .gz
    if sqlite_path.exists():
        return sqlite_path, False  # 已存在, 不需要清理

    # 解压到同目录
    print(f"  解压 {gz_path.name} ...", end='', flush=True)
    t0 = time.time()
    with gzip.open(gz_path, 'rb') as f_in:
        with open(sqlite_path, 'wb') as f_out:
            shutil.copyfileobj(f_in, f_out)
    elapsed = time.time() - t0
    size_gb = sqlite_path.stat().st_size / 1e9
    print(f" {size_gb:.1f}GB, {elapsed:.0f}s")
    return sqlite_path, not keep  # 需要清理(除非 --keep-tmp)

# === Main ===
def main():
    parser = argparse.ArgumentParser(description='OB Momentum Rider 回测')
    parser.add_argument('--days', type=int, default=None)
    parser.add_argument('--vmin', type=float, default=0.05)
    parser.add_argument('--vmax', type=float, default=0.10)
    parser.add_argument('--max-ask', type=float, default=0.65)
    parser.add_argument('--min-ask', type=float, default=0.0)
    parser.add_argument('--min-depth', type=float, default=20)
    parser.add_argument('--entry-t', type=int, default=150)
    parser.add_argument('--streak', type=int, default=0)
    parser.add_argument('--paths', nargs='+', default=None)
    parser.add_argument('--date-range', nargs=2, default=None)
    parser.add_argument('--keep-tmp', action='store_true')
    args = parser.parse_args()

    print("=" * 60)
    print("OB Momentum Rider 回测")
    print(f"参数: vmin={args.vmin}, vmax={args.vmax}, ask=[{args.min_ask},{args.max_ask}], "
          f"min_depth={args.min_depth}, entry_t={args.entry_t}s, streak>={args.streak}")
    print("=" * 60)

    # 加载 CL 价格
    price_arr = load_cl_prices()
    get_cl = make_cl_lookup(price_arr)
    if price_arr is not None:
        print(f"CL 价格: {len(price_arr)} 点, "
              f"{time.strftime('%Y-%m-%d', time.gmtime(price_arr[0,0]))} ~ "
              f"{time.strftime('%Y-%m-%d', time.gmtime(price_arr[-1,0]))}")
    else:
        print("WARNING: 无 CL 价格数据!")

    # 找文件
    files = find_ob_files(args)
    print(f"找到 {len(files)} 天数据")
    if not files:
        print("无可用数据!")
        return

    # 逐天分析
    all_trades = []
    daily_stats = []
    tmp_cleanup = []

    for fi, fpath in enumerate(files):
        date_label = fpath.stem.replace('ob_history_', '').replace('.sqlite', '')
        print(f"\n[{fi+1}/{len(files)}] {date_label}", end='')

        # 解压(如需要)
        if fpath.suffix == '.gz':
            try:
                sqlite_path, need_cleanup = decompress_gz(fpath, args.keep_tmp)
                if need_cleanup:
                    tmp_cleanup.append(sqlite_path)
            except Exception as e:
                print(f" 解压失败: {e}")
                continue
        else:
            sqlite_path = fpath

        # 分析
        try:
            trades, n_markets = analyze_day(str(sqlite_path), get_cl, args)
        except Exception as e:
            print(f" 分析失败: {e}")
            continue

        n_wins = sum(1 for t in trades if t['won'])
        n_trades = len(trades)
        wr = n_wins / n_trades * 100 if n_trades > 0 else 0
        avg_ask = np.mean([t['ask'] for t in trades]) if trades else 0
        ev = (n_wins / n_trades - avg_ask) if n_trades > 0 else 0

        print(f" | 市场:{n_markets} 信号:{n_trades} WR:{wr:.0f}% ask:{avg_ask:.3f} EV:{ev:+.3f}")

        all_trades.extend(trades)
        daily_stats.append({
            'date': date_label,
            'markets': n_markets,
            'trades': n_trades,
            'wins': n_wins,
            'wr': wr,
            'avg_ask': avg_ask,
            'ev': ev,
        })

    # 清理临时文件
    for p in tmp_cleanup:
        try:
            os.remove(p)
        except:
            pass

    # === 汇总 ===
    print("\n" + "=" * 60)
    print("汇总结果")
    print("=" * 60)

    if not all_trades:
        print("无交易信号!")
        return

    total = len(all_trades)
    wins = sum(1 for t in all_trades if t['won'])
    wr = wins / total
    avg_ask = np.mean([t['ask'] for t in all_trades])
    ev = wr - avg_ask
    roi = ev / avg_ask * 100

    print(f"总信号: {total}")
    print(f"胜率: {wins}/{total} = {wr*100:.1f}%")
    print(f"平均 ask: {avg_ask:.3f}")
    print(f"EV/股: {ev:+.4f} ({roi:+.1f}% ROI)")
    print(f"日均信号: {total/len(daily_stats):.1f}")

    # 按 velocity 分桶
    print(f"\n--- Velocity 分桶 ---")
    for lo, hi in [(0.02, 0.04), (0.04, 0.06), (0.06, 0.08), (0.08, 0.10), (0.10, 0.15)]:
        sub = [t for t in all_trades if lo <= t['velocity'] < hi]
        if sub:
            sw = sum(1 for t in sub if t['won'])
            sa = np.mean([t['ask'] for t in sub])
            print(f"  v=[{lo:.2f},{hi:.2f}): n={len(sub):3d}, WR={sw/len(sub)*100:.0f}%, "
                  f"ask={sa:.3f}, EV={sw/len(sub)-sa:+.3f}")

    # 按 ask 分桶
    print(f"\n--- Ask 价格分桶 ---")
    for lo, hi in [(0.40, 0.50), (0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 0.70)]:
        sub = [t for t in all_trades if lo <= t['ask'] < hi]
        if sub:
            sw = sum(1 for t in sub if t['won'])
            print(f"  ask=[{lo:.2f},{hi:.2f}): n={len(sub):3d}, WR={sw/len(sub)*100:.0f}%, "
                  f"EV={sw/len(sub)-np.mean([t['ask'] for t in sub]):+.3f}")

    # 跨天稳定性
    print(f"\n--- 跨天稳定性 ---")
    positive_days = sum(1 for d in daily_stats if d['ev'] > 0 and d['trades'] > 0)
    active_days = sum(1 for d in daily_stats if d['trades'] > 0)
    print(f"  有信号天数: {active_days}/{len(daily_stats)}")
    print(f"  EV>0 天数: {positive_days}/{active_days} ({positive_days/max(active_days,1)*100:.0f}%)")

    daily_evs = [d['ev'] for d in daily_stats if d['trades'] > 0]
    daily_wrs = [d['wr'] for d in daily_stats if d['trades'] > 0]
    if daily_evs:
        print(f"  日 EV: mean={np.mean(daily_evs):+.3f}, std={np.std(daily_evs):.3f}, "
              f"min={np.min(daily_evs):+.3f}, max={np.max(daily_evs):+.3f}")
        print(f"  日 WR: mean={np.mean(daily_wrs):.1f}%, std={np.std(daily_wrs):.1f}%")

    # 模拟 P&L (固定 10 股/单)
    shares = 10
    total_pnl = sum(shares * (1.0 - t['ask']) if t['won'] else shares * (-t['ask'])
                    for t in all_trades)
    print(f"\n--- 模拟 P&L ({shares}股/单) ---")
    print(f"  总投入: {sum(shares * t['ask'] for t in all_trades):.2f} USDC")
    print(f"  总 P&L: {total_pnl:+.2f} USDC")
    print(f"  日均 P&L: {total_pnl/max(active_days,1):+.2f} USDC")

if __name__ == '__main__':
    main()
