"""May 10 屠杀微结构重放 — 验证 entropy collapse 修复能否提前预警

对每笔 May 10 的 BUY：
  1. 从 OB DB 拉取该 market 入场前 60-90s 的 level=0 OB tick
  2. 重建 mid_up(t) 时间序列
  3. 模拟运行修复后的 entropy collapse 检测器
  4. 记录入场时刻是否会被 ENTROPY_BLOCK_ENTRY 拦截

输出：每笔 BUY 的 entropy 状态、是否会拦、若拦实际是否避免亏损
"""
import sqlite3
import math
from collections import deque

DB = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-10.sqlite'

# May 10 实战 BUY 列表（从 trades.csv）
# (entry_ts_utc, market_id, direction, buy_price, sell_price, pnl)
BUYS = [
    ('2026-05-10T01:32:54Z', '2204177', 'DOWN', 0.44, 0.43, -0.18),
    ('2026-05-10T01:33:48Z', '2204178', 'DOWN', 0.40, 0.31, -1.14),
    ('2026-05-10T04:16:57Z', '2206524', 'UP',   0.59, 0.55, -0.22),
    ('2026-05-10T05:16:25Z', '2206682', 'UP',   0.55, 0.42, -0.82),
    ('2026-05-10T06:27:57Z', '2207527', 'DOWN', 0.60, 0.46, -0.59),
    ('2026-05-10T09:30:09Z', '2209382', 'DOWN', 0.54, 0.43, -0.47),
    ('2026-05-10T10:02:05Z', '2209582', 'UP',   0.61, 0.41, -0.82),
    ('2026-05-10T10:41:40Z', '2209743', 'DOWN', 0.50, 0.40, -0.44),
    ('2026-05-10T10:57:18Z', '2209808', 'UP',   0.41, 0.37, -0.24),
]

# Entropy collapse 参数（与 signal.py 一致）
SAMPLE_INTERVAL_S = 5.0
BASELINE_WINDOW = 24       # 24 × 5s = 2min
K_SIGMA = 3.0
MIN_DH_ABS = 0.02
BLOCK_WINDOW_S = 30.0


def entropy_binary(p: float) -> float:
    p = max(0.01, min(0.99, p))
    q = 1.0 - p
    return -(p * math.log2(p) + q * math.log2(q))


def iso_to_unix(iso: str) -> float:
    """2026-05-10T01:32:54Z → unix timestamp"""
    import datetime as dt
    t = dt.datetime.fromisoformat(iso.replace('Z', '+00:00'))
    return t.timestamp()


def reconstruct_mid_series(conn, market_id: str, buy_ts: float, lookback_s: int = 180):
    """重建 market_id 在 buy_ts 前 lookback_s 秒的 mid_up(t) 时间序列。

    返回: [(timestamp_unix, mid_up), ...]
    """
    start_ms = int((buy_ts - lookback_s) * 1000)
    end_ms = int(buy_ts * 1000)
    rows = conn.execute(
        "SELECT timestamp_ms, token_id, side, price "
        "FROM ob_snapshots WHERE market_id=? AND level=0 "
        "AND timestamp_ms >= ? AND timestamp_ms <= ? ORDER BY timestamp_ms",
        (market_id, start_ms, end_ms)
    ).fetchall()
    if not rows:
        return []

    # 识别 UP token（出现最少的一个 token 视为 DOWN，但通常按价格更稳）
    # 简化：选第一个 token 作为 reference（UP 或 DOWN 不重要，只关心 mid 走势）
    tokens = []
    for _, tid, _, _ in rows:
        if tid not in tokens and len(tokens) < 2:
            tokens.append(tid)
    if len(tokens) < 2:
        return []
    t_up = tokens[0]  # 任意一个，不影响 entropy 分析（entropy(p)=entropy(1-p)）

    # 维护 bid/ask 状态
    state = {}  # (tid, side) → price
    samples = []
    last_ts = None
    for ts_ms, tid, side, price in rows:
        state[(tid, side)] = price
        # 等待 UP token 至少有 bid+ask
        if (t_up, 'bid') in state and (t_up, 'ask') in state:
            mid = (state[(t_up, 'bid')] + state[(t_up, 'ask')]) / 2
            if last_ts is None or ts_ms != last_ts:
                samples.append((ts_ms / 1000.0, mid))
                last_ts = ts_ms
    return samples


def simulate_entropy_collapse(mid_samples: list) -> dict:
    """对给定 mid 时间序列模拟运行 entropy collapse 检测器。

    返回入场时刻（最后一个样本）前的 alert 状态:
      {
        'samples_seen': N,
        'last_dH': float,
        'last_sigma': float,
        'last_alert_dir': '' | 'UP' | 'DOWN',
        'last_alert_age_s': float,  # 距最后样本时刻多少秒
        'would_block': bool,  # 假设入场方向是 dir_at_entry，是否会拦
      }
    """
    hist = deque(maxlen=BASELINE_WINDOW + 5)
    last_alert_ts = 0.0
    last_alert_dir = ''
    last_dH = 0.0
    last_sigma = 0.0
    last_sample_ts = mid_samples[-1][0] if mid_samples else 0.0

    for ts, mid in mid_samples:
        # 节流：只在 ≥ sample_interval_s 才采样
        if hist and (ts - hist[-1][0]) < SAMPLE_INTERVAL_S:
            continue
        H = entropy_binary(mid)
        prev_H = hist[-1][1] if hist else None
        hist.append((ts, H))
        if prev_H is None or len(hist) < BASELINE_WINDOW:
            continue
        # 计算 dH 和 sigma
        dH = H - prev_H
        diffs = [hist[i][1] - hist[i - 1][1] for i in range(1, len(hist))]
        n = len(diffs)
        mean_d = sum(diffs) / n
        var = sum((d - mean_d) ** 2 for d in diffs) / max(n - 1, 1)
        sigma = var ** 0.5
        last_dH, last_sigma = dH, sigma
        if sigma < 1e-6:
            continue
        is_alert = (abs(dH) > K_SIGMA * sigma) and (abs(dH) > MIN_DH_ABS)
        if is_alert and dH < 0:
            collapse_dir = 'UP' if mid > 0.5 else 'DOWN'
            last_alert_ts = ts
            last_alert_dir = collapse_dir

    return {
        'samples_seen': len(hist),
        'last_dH': last_dH,
        'last_sigma': last_sigma,
        'last_alert_dir': last_alert_dir,
        'last_alert_age_s': last_sample_ts - last_alert_ts if last_alert_ts > 0 else None,
        'last_sample_ts': last_sample_ts,
        'last_alert_ts': last_alert_ts,
    }


def main():
    conn = sqlite3.connect(DB)
    print("=" * 90)
    print("May 10 屠杀 9 笔 BUY 微结构重放 — 验证 entropy collapse 修复")
    print("=" * 90)

    saved = 0
    not_saved = 0
    for entry_iso, mid, direction, buy_px, sell_px, pnl in BUYS:
        buy_ts = iso_to_unix(entry_iso)
        samples = reconstruct_mid_series(conn, mid, buy_ts, lookback_s=180)
        if not samples:
            print(f"\n[{entry_iso}] {mid} {direction}: 无 OB 数据，跳过")
            continue

        result = simulate_entropy_collapse(samples)
        # 入场时刻是否会被拦？
        # 我们要 BUY <direction>，若 last_alert_dir 反向且在 30s 内 → 拦
        would_block = False
        block_reason = ''
        if result['last_alert_dir'] and result['last_alert_age_s'] is not None:
            if result['last_alert_age_s'] < BLOCK_WINDOW_S:
                unfavorable = (
                    (direction == 'UP' and result['last_alert_dir'] == 'DOWN') or
                    (direction == 'DOWN' and result['last_alert_dir'] == 'UP')
                )
                if unfavorable:
                    would_block = True
                    block_reason = f"collapse→{result['last_alert_dir']} {result['last_alert_age_s']:.0f}s 前"

        verdict = ('✓ 拦 (避免 ' + f'${-pnl:.2f}' + ')') if would_block else '✗ 未拦'
        if would_block:
            saved += -pnl  # pnl 是负数
        else:
            not_saved += -pnl

        # 序列健康度信息
        mid_at_entry = samples[-1][1] if samples else None
        n_buckets = result['samples_seen']
        print(f"\n[{entry_iso[11:19]}] 市场 {mid} {direction} @{buy_px:.2f} → SELL @{sell_px:.2f} P&L=${pnl:+.2f}")
        print(f"  OB samples 60s 前: {len(samples)}, entropy 序列 {n_buckets} 桶")
        print(f"  入场时 mid={mid_at_entry:.3f}  最近 dH={result['last_dH']:+.4f}  σ={result['last_sigma']:.4f}")
        if result['last_alert_dir']:
            print(f"  最近 alert: collapse→{result['last_alert_dir']} {result['last_alert_age_s']:.0f}s 前 ({block_reason or '同向不拦'})")
        else:
            print(f"  最近 alert: 无")
        print(f"  → {verdict}")

    conn.close()

    print()
    print("=" * 90)
    print("汇总")
    print("=" * 90)
    print(f"修复后能拦截避免: ${saved:.2f}")
    print(f"仍然漏过去亏损:   ${not_saved:.2f}")
    print(f"原始总亏损:        ${saved + not_saved:.2f}")
    if saved + not_saved > 0:
        print(f"修复节省比例:      {100*saved/(saved+not_saved):.0f}%")


if __name__ == '__main__':
    main()
