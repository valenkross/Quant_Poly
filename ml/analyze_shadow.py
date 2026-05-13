"""LSTM v4 Phase 0 影子分析（服务器端运行）。

解析 system.log 中的 [LSTM_SHADOW] 事件，与服务器 sqlite 中的市场结算交叉验证。

每个 SHADOW 事件 = 一次 (规则信号方向, LSTM 决定 block?)：
  对每市场聚合 → 1 个独立决策点（同市场 N 条 SHADOW 算 1 个）
  反事实结算（最后 30s 平均 mid_up）：
    UP 入场: mid>0.7=WIN, mid<0.3=LOSS, 中间=skip
    DOWN 入场: mid<0.3=WIN, mid>0.7=LOSS, 中间=skip

2x2 matrix:
  allowed=True (LSTM 让进) + WIN  = TP（LSTM 让好的进 ✓）
  allowed=True + LOSS  = FP（LSTM 漏掉坏的 ✗）
  blocked=True + WIN   = FN（LSTM 误杀好的 ✗）
  blocked=True + LOSS  = TN（LSTM 拦掉坏的 ✓）

LSTM 有效条件: allowed_WR > unfiltered_WR  且  blocked_WR < unfiltered_WR
"""
import re
import sqlite3
import glob
from collections import defaultdict, Counter
from datetime import datetime, timezone, timedelta

SYSTEM_LOG = "/home/ubuntu/Quant_Poly/logs/system.log"
SQLITE_GLOB = "/home/ubuntu/Quant_Poly/logs/ob_history_2026-05-*.sqlite"

LOG_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ "
    r"\[\w+\] .*\[LSTM_SHADOW\] (UP|DOWN) "
    r"市场=(\w+) "
    r"p_up=([\d.]+) lstm_conf=([\d.]+) "
    r"would_block=(True|False)"
)

SINCE = "2026-05-12 03:50:24"


def parse_log():
    """读 system.log，提取所有 [LSTM_SHADOW] 事件。
    每市场+方向取最早一次（模拟实际入场决策点）。"""
    events = {}  # (market, direction) -> {ts, p_up, conf, would_block}
    with open(SYSTEM_LOG, encoding="utf-8", errors="ignore") as f:
        for line in f:
            if line < SINCE:
                continue
            m = LOG_RE.search(line)
            if not m:
                continue
            ts, direction, market, p_up, conf, would_block = m.groups()
            key = (market, direction)
            if key not in events:  # 取最早一次
                events[key] = {
                    "ts": ts,
                    "direction": direction,
                    "market": market,
                    "p_up": float(p_up),
                    "conf": float(conf),
                    "would_block": would_block == "True",
                }
    return events


def get_resolutions():
    """从所有可用 sqlite 收集 market_id → final_mid_up（最后 30s 平均 a_token 价格）。"""
    resolutions = {}
    sqlites = sorted(glob.glob(SQLITE_GLOB))
    for db_path in sqlites:
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            cur = conn.cursor()
            # 每市场的 first/last ts
            rows = cur.execute(
                "SELECT market_id, MIN(timestamp_ms), MAX(timestamp_ms) "
                "FROM ob_snapshots WHERE level=0 GROUP BY market_id"
            ).fetchall()
            for market_id, first_ms, last_ms in rows:
                if market_id in resolutions:
                    continue  # 第一个 sqlite 已记
                if last_ms - first_ms < 60_000:  # < 1min 数据太少
                    continue
                cutoff = last_ms - 30_000
                # 取最后 30s 内 a_token 的价格平均（结算时 winner bid≈1 loser ask≈0）
                price_rows = cur.execute(
                    "SELECT timestamp_ms, token_id, price FROM ob_snapshots "
                    "WHERE market_id=? AND level=0 AND timestamp_ms >= ? "
                    "ORDER BY timestamp_ms",
                    (market_id, cutoff)
                ).fetchall()
                if not price_rows:
                    continue
                tokens = []
                for _, tid, _ in price_rows:
                    if tid not in tokens and len(tokens) < 2:
                        tokens.append(tid)
                if not tokens:
                    continue
                t_up = tokens[0]
                prices = [p for _, tid, p in price_rows if tid == t_up]
                if not prices:
                    continue
                resolutions[market_id] = sum(prices) / len(prices)
            conn.close()
        except Exception as e:
            print(f"sqlite 错误 {db_path}: {e}")
    return resolutions


def main():
    print("=" * 78)
    print(f"LSTM v4 Phase 0 影子分析（自 {SINCE}）")
    print("=" * 78)

    events = parse_log()
    print(f"\n[1] SHADOW 决策点（去重 market+direction）: {len(events)}")

    counts = Counter(
        (e["direction"], "BLOCK" if e["would_block"] else "ALLOW")
        for e in events.values()
    )
    print("\nLSTM 决策分布:")
    for k, v in counts.most_common():
        print(f"  {k[0]:5} {k[1]:5}: {v:5d}")

    resolutions = get_resolutions()
    print(f"\n[2] 市场结算覆盖: {len(resolutions)} 个独立 market")

    # 反事实分类
    matrix = {
        "TP_allow_WIN": 0,    # LSTM 让进 + 会赢 = 好（让对了）
        "FP_allow_LOSS": 0,   # LSTM 让进 + 会亏 = 坏（漏掉了）
        "FN_block_WIN": 0,    # LSTM 拦 + 会赢 = 坏（误杀）
        "TN_block_LOSS": 0,   # LSTM 拦 + 会亏 = 好（救了）
        "skip_middle": 0,     # mid 在 0.3-0.7 中间区
        "no_resolution": 0,
    }

    for key, e in events.items():
        mid_final = resolutions.get(e["market"])
        if mid_final is None:
            matrix["no_resolution"] += 1
            continue
        if 0.3 <= mid_final <= 0.7:
            matrix["skip_middle"] += 1
            continue
        # 反事实：若 rule signal 真入场会赢吗？
        if e["direction"] == "UP":
            would_win = mid_final > 0.7
        else:
            would_win = mid_final < 0.3
        # LSTM 决定
        if e["would_block"]:
            if would_win:
                matrix["FN_block_WIN"] += 1
            else:
                matrix["TN_block_LOSS"] += 1
        else:
            if would_win:
                matrix["TP_allow_WIN"] += 1
            else:
                matrix["FP_allow_LOSS"] += 1

    print("\n[3] 反事实 2x2 矩阵:")
    print(f"  {'':22} {'WIN':>8} {'LOSS':>8}")
    print(f"  {'LSTM allow (要进)':22} {matrix['TP_allow_WIN']:8d} {matrix['FP_allow_LOSS']:8d}")
    print(f"  {'LSTM block (要拦)':22} {matrix['FN_block_WIN']:8d} {matrix['TN_block_LOSS']:8d}")
    print(f"  跳过（mid 中间区）: {matrix['skip_middle']}")
    print(f"  无结算数据:          {matrix['no_resolution']}")

    allow_total = matrix["TP_allow_WIN"] + matrix["FP_allow_LOSS"]
    block_total = matrix["FN_block_WIN"] + matrix["TN_block_LOSS"]
    total_decided = allow_total + block_total

    print("\n[4] 核心指标:")
    if allow_total > 0:
        allow_wr = matrix["TP_allow_WIN"] / allow_total * 100
        print(f"  LSTM 通过的 WR: {allow_wr:5.1f}% ({matrix['TP_allow_WIN']}/{allow_total})")
    if block_total > 0:
        block_wr = matrix["FN_block_WIN"] / block_total * 100
        print(f"  LSTM 拦截的 WR: {block_wr:5.1f}% ({matrix['FN_block_WIN']}/{block_total})")
    if total_decided > 0:
        baseline_wr = (matrix["TP_allow_WIN"] + matrix["FN_block_WIN"]) / total_decided * 100
        print(f"  不过滤 baseline WR: {baseline_wr:5.1f}%")

    # 判定
    print("\n" + "=" * 78)
    print("判定")
    print("=" * 78)
    if allow_total > 0 and block_total > 0:
        gap = allow_wr - block_wr
        baseline_gap = allow_wr - baseline_wr
        if allow_wr >= 60 and block_wr <= 40:
            print(f"[OK] LSTM 有显著 alpha — allow WR {allow_wr:.0f}% vs block WR {block_wr:.0f}%")
            print("     → 可考虑 Phase 1 (shadow_mode=false) 真拦截")
        elif allow_wr > baseline_wr + 5:
            print(f"[边缘] LSTM 改善 baseline WR {baseline_wr:.0f}% → {allow_wr:.0f}% (+{baseline_gap:.0f}pp)")
            print("     → 可考虑 Phase 1，但收益有限")
        elif abs(gap) < 5:
            print(f"[无效] LSTM 没拉开 WR gap (allow {allow_wr:.0f}% vs block {block_wr:.0f}%)")
            print("     → 不建议部署；重训 / 调阈值 / 用更多特征")
        else:
            print(f"[反指!] LSTM 拦的反而 WR 更高 (block {block_wr:.0f}% > allow {allow_wr:.0f}%)")
            print("     → 模型方向反了，立即停用，重训")

    # 按方向拆解
    print("\n[5] 按方向拆解:")
    for direction in ("UP", "DOWN"):
        sub_events = [e for e in events.values() if e["direction"] == direction]
        sub_allow_win = sum(
            1 for e in sub_events
            if not e["would_block"]
            and (resolutions.get(e["market"]) or 0.5) > (0.7 if direction == "UP" else 0)
            and (resolutions.get(e["market"]) or 0.5) < (1.1 if direction == "UP" else 0.3)
        )
        sub_allow = sum(
            1 for e in sub_events
            if not e["would_block"]
            and resolutions.get(e["market"]) is not None
            and not (0.3 <= resolutions[e["market"]] <= 0.7)
        )
        sub_block_win = sum(
            1 for e in sub_events
            if e["would_block"]
            and (resolutions.get(e["market"]) or 0.5) > (0.7 if direction == "UP" else 0)
            and (resolutions.get(e["market"]) or 0.5) < (1.1 if direction == "UP" else 0.3)
        )
        sub_block = sum(
            1 for e in sub_events
            if e["would_block"]
            and resolutions.get(e["market"]) is not None
            and not (0.3 <= resolutions[e["market"]] <= 0.7)
        )
        print(f"  {direction}: allow_WR={100*sub_allow_win/max(sub_allow,1):.1f}% ({sub_allow_win}/{sub_allow})  "
              f"block_WR={100*sub_block_win/max(sub_block,1):.1f}% ({sub_block_win}/{sub_block})")


if __name__ == "__main__":
    main()
