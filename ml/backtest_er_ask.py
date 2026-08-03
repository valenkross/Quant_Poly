#!/usr/bin/env python3
"""ER + 放宽ask 联合回测
验证: 在趋势期(ER>=0.15), 如果放宽max_ask到0.55, 方向WR是否仍>55%(+EV)?
数据: regime_price_history.csv (1min CL价格)
"""
import csv
import numpy as np
from collections import defaultdict

# === 加载价格数据 ===
prices = {}  # epoch -> price
with open('logs/regime_price_history.csv') as f:
    for line in f:
        parts = line.strip().split(',')
        if len(parts) == 2:
            try:
                ep, px = int(parts[0]), float(parts[1])
                prices[ep] = px
            except ValueError:
                continue

epochs = sorted(prices.keys())
print(f"价格数据: {len(epochs)} 点, {epochs[0]} ~ {epochs[-1]}")
print(f"时间跨度: {(epochs[-1]-epochs[0])/86400:.1f} 天")

# 构建快速查找: 给定target_ts, 找最近的价格
price_array = np.array([(ep, prices[ep]) for ep in epochs])

def get_price_at(target_ts, max_delta=45):
    """找最接近target_ts的价格, 允许max_delta秒偏差"""
    idx = np.searchsorted(price_array[:, 0], target_ts)
    best = None
    best_delta = max_delta + 1
    for i in [idx - 1, idx]:
        if 0 <= i < len(price_array):
            delta = abs(price_array[i, 0] - target_ts)
            if delta < best_delta:
                best_delta = delta
                best = price_array[i, 1]
    return best if best_delta <= max_delta else None

def calc_er60(window_start_ts):
    """计算开窗前1小时的效率比 ER60 = |净位移| / |路径长|"""
    # 收集 [window_start - 3600, window_start] 内的价格点
    start_range = window_start_ts - 3600
    mask = (price_array[:, 0] >= start_range) & (price_array[:, 0] <= window_start_ts)
    segment = price_array[mask, 1]
    if len(segment) < 10:  # 至少需要10个点
        return None
    net_displacement = abs(segment[-1] - segment[0])
    path_length = np.sum(np.abs(np.diff(segment)))
    if path_length == 0:
        return None
    return net_displacement / path_length

# === 回测: 遍历所有5min窗口 ===
WINDOW = 300  # 5min
# Polymarket 5min窗口对齐: epoch % 300 == 0 是开窗时间
first_window = (epochs[0] // WINDOW + 1) * WINDOW + 3600  # 跳过前1h(需要ER历史)
last_window = epochs[-1] - WINDOW  # 最后一个完整窗口

results = []
n_windows = 0

for ws in range(first_window, last_window, WINDOW):
    n_windows += 1
    # 1. 开窗价
    start_px = get_price_at(ws, max_delta=45)
    if start_px is None:
        continue
    
    # 2. ER60
    er = calc_er60(ws)
    if er is None:
        continue
    
    # 3. 狙击窗口: elapsed 180-270s 的价格(取中点225s)
    snipe_px = get_price_at(ws + 225, max_delta=45)
    if snipe_px is None:
        continue
    
    # 4. 计算move
    move_pct = 100.0 * (snipe_px - start_px) / start_px
    if abs(move_pct) < 0.02:  # 低于触发线
        continue
    
    direction = "UP" if move_pct > 0 else "DOWN"
    
    # 5. 结算价(开窗后300s)
    settle_px = get_price_at(ws + WINDOW, max_delta=45)
    if settle_px is None:
        continue
    
    # 6. 判定胜负
    if direction == "UP":
        win = settle_px >= start_px
    else:
        win = settle_px < start_px
    
    results.append({
        'window_start': ws,
        'er60': er,
        'move_pct': move_pct,
        'direction': direction,
        'win': win,
        'start_px': start_px,
        'snipe_px': snipe_px,
        'settle_px': settle_px,
    })

print(f"\n扫描窗口: {n_windows}")
print(f"触发(|move|>=0.02%): {len(results)}")

# === 分析 ===
print("\n" + "=" * 70)
print("ER + 方向准确率 联合分析")
print("=" * 70)

# 按ER分桶
er_buckets = [
    ("ER < 0.10 (强震荡)", lambda r: r['er60'] < 0.10),
    ("ER 0.10-0.15", lambda r: 0.10 <= r['er60'] < 0.15),
    ("ER 0.15-0.20", lambda r: 0.15 <= r['er60'] < 0.20),
    ("ER 0.20-0.30", lambda r: 0.20 <= r['er60'] < 0.30),
    ("ER >= 0.30 (强趋势)", lambda r: r['er60'] >= 0.30),
]

print(f"\n{'ER区间':<22} {'触发数':>6} {'胜':>4} {'负':>4} {'WR%':>6} {'EV@0.50':>8} {'EV@0.55':>8}")
print("-" * 65)

for label, cond in er_buckets:
    subset = [r for r in results if cond(r)]
    if not subset:
        print(f"{label:<22} {'0':>6}")
        continue
    wins = sum(1 for r in subset if r['win'])
    losses = len(subset) - wins
    wr = wins / len(subset) * 100
    ev50 = wr / 100 - 0.50
    ev55 = wr / 100 - 0.55
    print(f"{label:<22} {len(subset):>6} {wins:>4} {losses:>4} {wr:>5.1f}% {ev50:>+7.3f} {ev55:>+7.3f}")

# 关键组合: ER >= 0.15 (趋势期)
trending = [r for r in results if r['er60'] >= 0.15]
ranging = [r for r in results if r['er60'] < 0.15]

print(f"\n{'='*70}")
print("关键对比:")
print(f"  趋势期 (ER>=0.15): {len(trending)} 窗口, WR={sum(r['win'] for r in trending)/max(len(trending),1)*100:.1f}%")
print(f"  震荡期 (ER<0.15):  {len(ranging)} 窗口, WR={sum(r['win'] for r in ranging)/max(len(ranging),1)*100:.1f}%")

if trending:
    wr_t = sum(r['win'] for r in trending) / len(trending) * 100
    print(f"\n方案A可行性评估:")
    print(f"  趋势期 WR = {wr_t:.1f}%")
    print(f"  ask=0.50 → EV = {wr_t/100 - 0.50:+.3f}/股 {'✓ +EV' if wr_t > 50 else '✗ -EV'}")
    print(f"  ask=0.52 → EV = {wr_t/100 - 0.52:+.3f}/股 {'✓ +EV' if wr_t > 52 else '✗ -EV'}")
    print(f"  ask=0.55 → EV = {wr_t/100 - 0.55:+.3f}/股 {'✓ +EV' if wr_t > 55 else '✗ -EV'}")
    print(f"  ask=0.58 → EV = {wr_t/100 - 0.58:+.3f}/股 {'✓ +EV' if wr_t > 58 else '✗ -EV'}")
    print(f"  ask=0.60 → EV = {wr_t/100 - 0.60:+.3f}/股 {'✓ +EV' if wr_t > 60 else '✗ -EV'}")

# 按move大小细分(趋势期内)
print(f"\n{'='*70}")
print("趋势期(ER>=0.15) 按move大小细分:")
move_buckets = [
    ("0.02-0.03%", 0.02, 0.03),
    ("0.03-0.05%", 0.03, 0.05),
    ("0.05-0.07%", 0.05, 0.07),
    ("0.07-0.10%", 0.07, 0.10),
    (">=0.10%", 0.10, 999),
]
print(f"  {'move区间':<12} {'数量':>5} {'WR%':>6} {'EV@0.50':>8} {'EV@0.55':>8}")
print(f"  {'-'*45}")
for label, lo, hi in move_buckets:
    subset = [r for r in trending if lo <= abs(r['move_pct']) < hi]
    if not subset:
        continue
    wr = sum(r['win'] for r in subset) / len(subset) * 100
    print(f"  {label:<12} {len(subset):>5} {wr:>5.1f}% {wr/100-0.50:>+7.3f} {wr/100-0.55:>+7.3f}")

# 8-03追加: 全体(不分体制)按move细分 — 实盘breakout未做ER过滤, 应对照全体数据
print(f"\n全体窗口(不分体制) 按move细分:")
print(f"  {'move区间':<12} {'数量':>5} {'WR%':>6} {'盈亏平衡ask':>10}")
print(f"  {'-'*45}")
for label, lo, hi in move_buckets:
    subset = [r for r in results if lo <= abs(r['move_pct']) < hi]
    if not subset:
        continue
    wr = sum(r['win'] for r in subset) / len(subset) * 100
    print(f"  {label:<12} {len(subset):>5} {wr:>5.1f}%   {wr/100:>8.2f}")

# 日均机会数
days = (epochs[-1] - epochs[0]) / 86400
print(f"\n{'='*70}")
print(f"日均机会(触发|move|>=0.02%):")
print(f"  全部: {len(results)/days:.1f} 窗口/天")
print(f"  趋势期: {len(trending)/days:.1f} 窗口/天")
print(f"  震荡期: {len(ranging)/days:.1f} 窗口/天")
print(f"\n注: 这是'方向预测准确率', 不是'实际可成交量'")
print(f"实际成交还取决于ask是否在价带内(需要OB数据验证)")
