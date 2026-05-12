"""验证 ENTROPY_BLOCK_ENTRY 拦截的假阳/假阴

每个 block 事件：
  - 我们要 BUY direction 在某个 timestamp，被拦
  - 反事实：如果没拦真去 BUY，最终会赢还是亏？

判定方法：取 market 在 last_30s 的 mid_up 平均：
  - BUY UP + 最终 mid_up > 0.7 → 应该入场 (block 是假阳)
  - BUY UP + 最终 mid_up < 0.7 → 拦得对 (block 是真阳)
  - BUY DOWN + 最终 mid_up < 0.3 → 应该入场 (block 是假阳)
  - BUY DOWN + 最终 mid_up > 0.3 → 拦得对 (block 是真阳)
  - mid_up 在 [0.3, 0.7] 不确定 → 跳过

汇总：
  true_pos = 拦得对的次数（避免亏损）
  false_pos = 拦错的次数（误拦盈利信号）
  precision = true_pos / (true_pos + false_pos)
"""
import sqlite3
import re
from collections import Counter, defaultdict

LOG = 'D:/cc_workspace/Quant_Poly/data/entropy_blocks_may10_clean.log'
DB = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-10.sqlite'

# 日志格式: 2026-05-10 20:08:58,758 [WARNING] ... [ENTROPY_BLOCK_ENTRY] DOWN 入场被 entropy collapse 拦截: collapse→UP (alert 0s 前) 与入场方向反 市场=2217121
LOG_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
    r'\[ENTROPY_BLOCK_ENTRY\] (UP|DOWN) .*'
    r'collapse→(UP|DOWN) .*市场=(\d+)'
)


def get_market_resolution(conn, market_id: str) -> float | None:
    """获取 market 的最终结算（last_30s 平均 mid_up）。

    返回 None 表示数据不足或不可结算。
    """
    # 找市场的 first/last timestamp
    row = conn.execute(
        "SELECT MIN(timestamp_ms), MAX(timestamp_ms), COUNT(*) "
        "FROM ob_snapshots WHERE market_id=? AND level=0",
        (market_id,)
    ).fetchone()
    if not row or row[2] < 100:
        return None
    first_ms, last_ms = row[0], row[1]
    if last_ms - first_ms < 30_000:
        return None

    # 取最后 30s 数据
    cutoff_ms = last_ms - 30_000
    rows = conn.execute(
        "SELECT timestamp_ms, token_id, side, price FROM ob_snapshots "
        "WHERE market_id=? AND level=0 AND timestamp_ms >= ? "
        "ORDER BY timestamp_ms",
        (market_id, cutoff_ms)
    ).fetchall()
    if not rows:
        return None

    # 识别 UP token（第一个出现的）
    tokens = []
    for _, tid, _, _ in rows:
        if tid not in tokens and len(tokens) < 2:
            tokens.append(tid)
    if not tokens:
        return None
    t_up = tokens[0]

    # 结算时市场常常只有一侧报价（loser 仅 ask=0.01，winner 仅 bid=0.999），
    # 不能等 bid+ask 双边。直接取 t_up token 的最近价格（bid 或 ask 任一）
    prices = [price for _, tid, _, price in rows if tid == t_up]
    if not prices:
        return None
    return sum(prices) / len(prices)


def main():
    # 解析 log
    events = []
    with open(LOG, encoding='utf-8') as f:
        for line in f:
            m = LOG_RE.search(line)
            if m:
                ts, direction, collapse_dir, market = m.groups()
                events.append({
                    'ts': ts,
                    'direction': direction,
                    'collapse_dir': collapse_dir,
                    'market': market,
                })
    print(f"解析到 {len(events)} 个 block 事件\n")

    # 去重：同 market + 同 direction 算 1 次（连续拦截）
    deduped = {}
    for e in events:
        key = (e['market'], e['direction'])
        if key not in deduped:
            deduped[key] = e
    print(f"去重后 (market+direction) 独立 block: {len(deduped)}\n")

    conn = sqlite3.connect(DB)

    true_pos = 0   # 拦得对：BUY 方向会亏
    false_pos = 0  # 拦错：BUY 方向会赢
    indeterminate = 0  # mid 在 0.3-0.7 中间，不确定
    no_data = 0    # 无 OB 数据

    print(f"{'市场':<10} {'想入场':<8} {'collapse':<10} {'最终mid_up':<10} {'反事实':<10}")
    print("-" * 60)

    for key, e in deduped.items():
        mid_final = get_market_resolution(conn, e['market'])
        if mid_final is None:
            verdict = '[无数据]'
            no_data += 1
        elif e['direction'] == 'UP':
            if mid_final > 0.7:
                verdict = '✗ 拦错(会赢)'
                false_pos += 1
            elif mid_final < 0.3:
                verdict = '✓ 拦对(会亏)'
                true_pos += 1
            else:
                verdict = '? 中间区(跳过)'
                indeterminate += 1
        else:  # DOWN
            if mid_final < 0.3:
                verdict = '✗ 拦错(会赢)'
                false_pos += 1
            elif mid_final > 0.7:
                verdict = '✓ 拦对(会亏)'
                true_pos += 1
            else:
                verdict = '? 中间区(跳过)'
                indeterminate += 1

        mid_str = f'{mid_final:.3f}' if mid_final is not None else 'N/A'
        print(f"{e['market']:<10} {e['direction']:<8} {e['collapse_dir']:<10} {mid_str:<10} {verdict}")

    conn.close()

    total_decided = true_pos + false_pos
    print()
    print("=" * 60)
    print("汇总")
    print("=" * 60)
    print(f"总 block 事件:     {len(events)} 次")
    print(f"独立 market+方向:  {len(deduped)}")
    print(f"  ✓ 拦对（避免亏损）：{true_pos}")
    print(f"  ✗ 拦错（误杀盈利）：{false_pos}")
    print(f"  ? 中间区跳过:       {indeterminate}")
    print(f"  ⚠ 无数据:           {no_data}")
    if total_decided > 0:
        precision = 100 * true_pos / total_decided
        print(f"\n精度 (true_pos / decided): {precision:.1f}%")
        if precision >= 60:
            print("[判定] gate 有效：拦截大多数是该拦的")
        elif precision >= 50:
            print("[判定] gate 边缘：略胜随机")
        else:
            print("[判定] gate 反指：拦的多数本来会赢，应回滚")


if __name__ == '__main__':
    main()
