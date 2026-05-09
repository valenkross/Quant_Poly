"""
诊断 0 BUY 根因 — 按 market_id 聚合每个 gate 的拦截统计

用法:
    python diagnose_no_buy.py <system.log> [--market MID] [--since "YYYY-MM-DD HH:MM"]

输出:
1. Funnel：信号生成 → 各 gate 通过率 → 实际 BUY
2. Per-market 漏斗（最近 N 个市场）：每个市场死在哪一关
3. Per-gate 拦截 Top reasons
"""
import sys
import re
import argparse
from collections import defaultdict, Counter

# 日志模式正则
PATTERNS = {
    # 信号生成（候选）："信号 UP edge=0.1827 conf=0.00 fv_up=0.843 mid=0.655 disp=0.021% 市场=2182315"
    'signal_emit':   re.compile(r'信号 (UP|DOWN|NONE) edge=([-+\d.]+) conf=([\d.]+) fv_up=([\d.]+) mid=([\d.]+) .*市场=(\d+)'),
    # OB_HEALTH_BLOCK
    'ob_health':     re.compile(r'OB_HEALTH_BLOCK 市场=(\d+) .*最近原因=(\S+)'),
    # D_KL 拦截
    'd_kl':          re.compile(r'\[D_KL\] Edge 不足: ([\d.]+) bits < ([\d.]+) \(fv_up=([\d.]+) mid=([\d.]+)\) 市场=(\w+)'),
    # 置信度不足
    'conf_low':      re.compile(r'置信度不足: (UP|DOWN|NONE) conf=([\d.]+) < ([\d.]+) edge=([\d.]+).*市场=(\d+)'),
    # GATE_BLOCK[xxx]
    'gate_block':    re.compile(r'GATE_BLOCK\[(\w+)\]: 市场=(\d+)'),
    # 流动性窗口关闭
    'liq_window':    re.compile(r'流动性窗口关闭 T=(\d+)s.*市场=(\d+)'),
    # vol_regime / volume_signal 等参考信号（不计为 gate）
    # 入场 / BUY 行为（严格：只匹配真实入场下单，排除信号候选与退出）
    # 实战实际关键字（May09 校准）：
    #   >>> FAK(高edge) 入场:    高 edge 路径
    #   >>> FAK 入场:           普通 FAK 入场
    #   GTC 挂单: (UP|DOWN)     新挂 GTC 入场（用 lookbehind 排除 "退出 GTC 挂单"）
    'buy_fak':       re.compile(r'>>> FAK\S* 入场:.*?市场=(\d+)'),
    'buy_gtc':       re.compile(r'(?<!退出 )GTC 挂单: (?:UP|DOWN) \d+份.*?市场=(\d+)'),
    # 模型信号（参考）
    'chainlink':     re.compile(r'\[ChainlinkModel\] (UP|DOWN) edge=([\d.]+) conf=([\d.]+) T=(\d+)s 市场=(\d+)'),
    'displacement':  re.compile(r'\[DisplacementModel\] (UP|DOWN) disp=.* edge=([\d.]+) conf=([\d.]+) T=(\d+)s 市场=(\d+)'),
}


def parse_log(path: str, since: str = None, only_market: str = None):
    """解析日志，按 market_id 收集每类事件计数。"""
    per_market: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    block_reasons: dict[str, Counter] = defaultdict(Counter)  # gate → Counter(reasons)
    edge_samples: dict[str, list] = defaultdict(list)         # market → list of (edge, conf)
    market_first_seen: dict[str, str] = {}
    market_last_seen: dict[str, str] = {}

    with open(path, 'r', encoding='utf-8', errors='ignore') as f:
        for line in f:
            # 时间过滤
            if since and not _line_ts_ge(line, since):
                continue
            # 信号
            m = PATTERNS['signal_emit'].search(line)
            if m:
                direction, edge, conf, fv, mid_p, market = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market]['signal_emit'] += 1
                if direction in ('UP', 'DOWN'):
                    per_market[market][f'signal_{direction}'] += 1
                    edge_samples[market].append((float(edge), float(conf)))
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['ob_health'].search(line)
            if m:
                market, reason = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market]['ob_health_block'] += 1
                # reason 形如 UP_stale_18.1s 或 UP_imb_1.000，归一化
                reason_norm = re.sub(r'_[\d.]+s?$', '', reason)
                block_reasons['ob_health'][reason_norm] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['d_kl'].search(line)
            if m:
                bits, thr, fv, mid_p, market = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market]['d_kl_block'] += 1
                # bits 桶
                fv_f, mid_f = float(fv), float(mid_p)
                if fv_f > mid_f:
                    block_reasons['d_kl']['fv > mid (UP signal)'] += 1
                else:
                    block_reasons['d_kl']['fv < mid (DOWN signal)'] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['conf_low'].search(line)
            if m:
                direction, conf, thr, edge, market = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market]['conf_low'] += 1
                if float(conf) == 0.0:
                    block_reasons['conf_low']['conf=0 (probably OB_HEALTH)'] += 1
                else:
                    block_reasons['conf_low'][f'conf={conf}'] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['gate_block'].search(line)
            if m:
                gate_name, market = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market][f'gate_{gate_name}'] += 1
                block_reasons['gate_block'][gate_name] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['liq_window'].search(line)
            if m:
                t, market = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market]['liq_window_closed'] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['buy_fak'].search(line)
            if m:
                market = m.group(1)
                if only_market and market != only_market:
                    continue
                per_market[market]['buy_attempt'] += 1
                per_market[market]['buy_fak'] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['buy_gtc'].search(line)
            if m:
                market = m.group(1)
                if only_market and market != only_market:
                    continue
                per_market[market]['buy_attempt'] += 1
                per_market[market]['buy_gtc'] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['chainlink'].search(line)
            if m:
                direction, edge, conf, T, market = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market][f'chainlink_signal'] += 1
                if float(edge) > 0.20 and float(conf) > 0.60:
                    per_market[market]['strong_chainlink'] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

            m = PATTERNS['displacement'].search(line)
            if m:
                direction, edge, conf, T, market = m.groups()
                if only_market and market != only_market:
                    continue
                per_market[market]['displacement_signal'] += 1
                if float(edge) > 0.20 and float(conf) > 0.60:
                    per_market[market]['strong_displacement'] += 1
                _track_seen(line, market, market_first_seen, market_last_seen)
                continue

    return per_market, block_reasons, edge_samples, market_first_seen, market_last_seen


def _track_seen(line: str, market: str, first_seen: dict, last_seen: dict):
    ts = line[:23]  # "2026-05-09 02:14:53,545"
    if market not in first_seen:
        first_seen[market] = ts
    last_seen[market] = ts


def _line_ts_ge(line: str, since: str) -> bool:
    if len(line) < 19:
        return False
    return line[:19] >= since


def report(per_market, block_reasons, edge_samples, first_seen, last_seen, top_n=20):
    print("=" * 78)
    print("0 BUY 诊断报告")
    print("=" * 78)

    n_markets = len(per_market)
    n_with_signal = sum(1 for m, c in per_market.items() if c.get('signal_emit', 0) > 0)
    n_with_strong = sum(1 for m, c in per_market.items()
                        if c.get('strong_chainlink', 0) > 0 or c.get('strong_displacement', 0) > 0)
    n_with_buy = sum(1 for m, c in per_market.items() if c.get('buy_attempt', 0) > 0)

    print(f"\n样本: {n_markets} 个独立市场")
    print(f"  有信号生成的市场: {n_with_signal} ({100*n_with_signal/max(n_markets,1):.0f}%)")
    print(f"  有强信号的市场 (edge>0.20 AND conf>0.60): {n_with_strong}")
    print(f"  实际尝试入场的市场: {n_with_buy}")

    # === 总 Funnel ===
    print(f"\n{'='*78}\n总 Gate 触发统计（所有市场聚合）\n{'='*78}")
    totals = defaultdict(int)
    for m, c in per_market.items():
        for k, v in c.items():
            totals[k] += v

    funnel_keys = [
        ('signal_emit',         '1. 信号生成'),
        ('ob_health_block',     '2. OB_HEALTH_BLOCK'),
        ('d_kl_block',          '3. [D_KL] Edge 不足'),
        ('conf_low',            '4. 置信度不足'),
        ('gate_obi_imbalance',  '5a. GATE_BLOCK[obi_imbalance]'),
        ('liq_window_closed',   '5b. 流动性窗口关闭'),
        ('strong_chainlink',    '6. 强 Chainlink 信号 (edge>0.20)'),
        ('strong_displacement', '6. 强 Displacement 信号 (edge>0.20)'),
        ('buy_attempt',         '7. BUY 尝试'),
    ]
    for key, label in funnel_keys:
        n = totals.get(key, 0)
        print(f"  {label:<45} {n:>10,}")

    # === 阻塞热点：哪些 gate reason 最多 ===
    print(f"\n{'='*78}\n各 Gate 拦截原因 Top reasons\n{'='*78}")
    for gate, c in block_reasons.items():
        print(f"\n[{gate}]")
        for reason, n in c.most_common(10):
            print(f"  {n:>8,}  {reason}")

    # === 强信号但被拦的市场（说明 gate 真在杀好信号）===
    strong_blocked = []
    for m, c in per_market.items():
        if c.get('strong_chainlink', 0) > 0 or c.get('strong_displacement', 0) > 0:
            if c.get('buy_attempt', 0) == 0:
                strong_blocked.append((m, c))

    print(f"\n{'='*78}")
    print(f"强信号但 0 BUY 的市场: {len(strong_blocked)}")
    print(f"{'='*78}")
    if strong_blocked:
        # 按 OB_HEALTH 拦截数排序，看哪些被打得最惨
        strong_blocked.sort(key=lambda x: x[1].get('ob_health_block', 0), reverse=True)
        print(f"\n{'市场':<14} {'OB_HEALTH':>10} {'D_KL':>8} {'conf_low':>10} {'GATE_BLOCK':>12} {'流动性':>8} {'信号数':>8}")
        print('-' * 78)
        for m, c in strong_blocked[:top_n]:
            gate_blocks = sum(v for k, v in c.items() if k.startswith('gate_'))
            print(f"{m:<14} {c.get('ob_health_block',0):>10} "
                  f"{c.get('d_kl_block',0):>8} {c.get('conf_low',0):>10} "
                  f"{gate_blocks:>12} {c.get('liq_window_closed',0):>8} "
                  f"{c.get('signal_emit',0):>8}")

    # === Top edge_samples 看分布 ===
    print(f"\n{'='*78}\n所有信号 edge / conf 分布（采样 {sum(len(v) for v in edge_samples.values())} 条）\n{'='*78}")
    all_edges = [e for vs in edge_samples.values() for e, _ in vs]
    all_confs = [c for vs in edge_samples.values() for _, c in vs]
    if all_edges:
        for label, vs in [('edge', all_edges), ('conf', all_confs)]:
            n = len(vs)
            vs_sorted = sorted(vs)
            print(f"  {label}: n={n:,}  min={vs_sorted[0]:.3f}  p25={vs_sorted[n//4]:.3f}  "
                  f"p50={vs_sorted[n//2]:.3f}  p75={vs_sorted[3*n//4]:.3f}  max={vs_sorted[-1]:.3f}")
        # conf 分布桶
        buckets = Counter()
        for c in all_confs:
            if c == 0.0: buckets['conf=0.00'] += 1
            elif c < 0.30: buckets['0.00-0.30'] += 1
            elif c < 0.60: buckets['0.30-0.60'] += 1
            elif c < 0.80: buckets['0.60-0.80'] += 1
            else: buckets['0.80-1.00'] += 1
        print("\n  conf 分布桶:")
        for k in ['conf=0.00', '0.00-0.30', '0.30-0.60', '0.60-0.80', '0.80-1.00']:
            n = buckets.get(k, 0)
            pct = 100*n/len(all_confs)
            bar = '#' * int(pct/2)
            print(f"    {k:<12}  {n:>8,} ({pct:5.1f}%) {bar}")

    # === 结论与建议 ===
    print(f"\n{'='*78}\n结论\n{'='*78}")
    if totals.get('buy_attempt', 0) == 0:
        # 找拦得最多的 gate
        gate_totals = {
            'OB_HEALTH': totals.get('ob_health_block', 0),
            'D_KL': totals.get('d_kl_block', 0),
            'conf_low': totals.get('conf_low', 0),
            'GATE_BLOCK': sum(v for k, v in totals.items() if k.startswith('gate_')),
            '流动性窗口': totals.get('liq_window_closed', 0),
        }
        ranked = sorted(gate_totals.items(), key=lambda x: -x[1])
        print(f"\n[BLOCKER 排名] 0 BUY 的最大 gate（按拦截次数）:")
        for gate, n in ranked:
            print(f"  {gate:<15} {n:>10,}")
        print(f"\n[建议] 调查 #1 gate 是否在合法拦截真信号 vs 误判")
    else:
        print(f"  发现 {totals['buy_attempt']} 次 BUY 尝试 — 系统在交易")


def main():
    p = argparse.ArgumentParser()
    p.add_argument('log', help='system.log path')
    p.add_argument('--market', default=None, help='单市场过滤')
    p.add_argument('--since', default=None, help='起始时间 YYYY-MM-DD HH:MM:SS')
    p.add_argument('--top', type=int, default=20, help='Top N 显示')
    args = p.parse_args()

    print(f"分析: {args.log}")
    if args.since: print(f"  since: {args.since}")
    if args.market: print(f"  market: {args.market}")

    per_market, block_reasons, edge_samples, first_seen, last_seen = parse_log(
        args.log, since=args.since, only_market=args.market
    )

    report(per_market, block_reasons, edge_samples, first_seen, last_seen, top_n=args.top)


if __name__ == '__main__':
    main()
