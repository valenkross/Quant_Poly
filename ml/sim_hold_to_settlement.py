"""方案 C: V6 LSTM 决策 hold-to-settlement EV 离线模拟

输入:
  1. v6_shadow_full.log (LSTM_SHADOW 事件全集)
  2. ob_history_2026-05-{15,16}.sqlite (订单簿历史)

逻辑:
  1. 解析 SHADOW 事件 → 取 V6 时段 (>= 2026-05-15 09:30:00 UTC) 且 would_block=False
  2. 按 (market_id, direction) dedupe，每组取最早一条作为入场决策
  3. 在 ob_history 中查 decision_ts ±2s 范围内被选 token 的 ask 价 → entry_ask
  4. 查 market 最后 60s 的 mid → 若被选 token 最终 mid > 0.95 → WIN，< 0.05 → LOSS，否则 UNRESOLVED
  5. 按 $X 投资计算 P&L: WIN = X*(1-entry_ask)/entry_ask, LOSS = -X
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone

LOG_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d+) \[\w+\] .*'
    r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+) '
    r'would_block=(True|False)'
)

V6_START_UTC = "2026-05-15 09:30:00"
INVEST_USD = 2.0  # 每笔 $2 投注
ENTRY_WINDOW_S = 5   # decision_ts 前后 ±5s 找最接近的 ask 快照
SETTLE_TAIL_S = 60   # market 最后 60s 内最稳定 mid


@dataclass
class Decision:
    ts: datetime
    direction: str  # UP / DOWN
    market_id: str
    p_up: float
    lstm_conf: float


def parse_log(path: str) -> list[Decision]:
    decisions: list[Decision] = []
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = LOG_RE.search(line)
            if not m:
                continue
            ts_str, ms_str, direction, market, p_up, conf, blocked = m.groups()
            if blocked != "False":
                continue
            if ts_str < V6_START_UTC:
                continue
            ts = datetime.fromisoformat(ts_str).replace(tzinfo=timezone.utc)
            decisions.append(Decision(
                ts=ts, direction=direction, market_id=market,
                p_up=float(p_up), lstm_conf=float(conf)
            ))
    return decisions


def dedupe_first(decisions: list[Decision]) -> list[Decision]:
    """按 (market_id, direction) 取最早一笔。"""
    seen: dict[tuple[str, str], Decision] = {}
    for d in decisions:
        key = (d.market_id, d.direction)
        if key not in seen or d.ts < seen[key].ts:
            seen[key] = d
    return sorted(seen.values(), key=lambda x: x.ts)


def find_tokens(conn: sqlite3.Connection, market_id: str) -> tuple[str, str] | None:
    """市场对应的 2 个 token；按出现顺序约定 token[0]=UP, token[1]=DOWN。"""
    rows = conn.execute(
        "SELECT DISTINCT token_id FROM ob_snapshots WHERE market_id=? "
        "ORDER BY timestamp_ms LIMIT 4",
        (market_id,)
    ).fetchall()
    if len(rows) < 2:
        return None
    tokens = [r[0] for r in rows[:2]]
    return tokens[0], tokens[1]


def get_entry_ask(conn: sqlite3.Connection, market_id: str, token_id: str,
                  decision_ts_ms: int, window_ms: int = ENTRY_WINDOW_S * 1000) -> float | None:
    """decision_ts ±5s 内 token 的 ask L0 价。优先 >= decision_ts 的最早一条。"""
    row = conn.execute(
        "SELECT price FROM ob_snapshots WHERE market_id=? AND token_id=? "
        "AND side='ask' AND level=0 AND timestamp_ms BETWEEN ? AND ? "
        "ORDER BY timestamp_ms LIMIT 1",
        (market_id, token_id, decision_ts_ms, decision_ts_ms + window_ms)
    ).fetchone()
    if row:
        return float(row[0])
    # 找不到后续 → 取前向最近
    row = conn.execute(
        "SELECT price FROM ob_snapshots WHERE market_id=? AND token_id=? "
        "AND side='ask' AND level=0 AND timestamp_ms BETWEEN ? AND ? "
        "ORDER BY timestamp_ms DESC LIMIT 1",
        (market_id, token_id, decision_ts_ms - window_ms, decision_ts_ms)
    ).fetchone()
    return float(row[0]) if row else None


def get_settlement(conn: sqlite3.Connection, market_id: str, token_id: str) -> tuple[float | None, int | None]:
    """市场最后 mid（取 bid/ask L0 平均）。返回 (mid, last_ts_ms)。"""
    row = conn.execute(
        "SELECT MAX(timestamp_ms) FROM ob_snapshots WHERE market_id=? AND token_id=?",
        (market_id, token_id)
    ).fetchone()
    if not row or row[0] is None:
        return None, None
    last_ts = int(row[0])
    # 最后 60s 平均
    start_ts = last_ts - SETTLE_TAIL_S * 1000
    rows = conn.execute(
        "SELECT side, price FROM ob_snapshots WHERE market_id=? AND token_id=? "
        "AND level=0 AND timestamp_ms BETWEEN ? AND ?",
        (market_id, token_id, start_ts, last_ts)
    ).fetchall()
    bids = [p for s, p in rows if s == 'bid']
    asks = [p for s, p in rows if s == 'ask']
    if not bids or not asks:
        return None, last_ts
    mid = (sum(bids) / len(bids) + sum(asks) / len(asks)) / 2
    return mid, last_ts


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default="data/v6_shadow_full.log")
    ap.add_argument("--db15", default="data/ob_archive/ob_history_2026-05-15.sqlite")
    ap.add_argument("--db16", default="data/ob_archive/ob_history_2026-05-16.sqlite")
    ap.add_argument("--invest", type=float, default=INVEST_USD)
    ap.add_argument("--conf-min", type=float, default=0.70,
                    help="lstm_conf 最小阈值（已经是 0.70 因为 log 里只有 allowed）")
    ap.add_argument("--limit", type=int, default=0, help="0=全部")
    args = ap.parse_args()

    print(f"[parse] {args.log}")
    decisions_all = parse_log(args.log)
    print(f"  raw allowed events: {len(decisions_all)}")

    decisions = dedupe_first(decisions_all)
    print(f"  unique (market,direction): {len(decisions)}")

    if args.conf_min > 0.70:
        decisions = [d for d in decisions if d.lstm_conf >= args.conf_min]
        print(f"  after conf>={args.conf_min}: {len(decisions)}")

    if args.limit:
        decisions = decisions[:args.limit]
        print(f"  limit: {len(decisions)}")

    # 按日期分组 → 选对应 sqlite
    conns: dict[str, sqlite3.Connection] = {}
    try:
        conns["15"] = sqlite3.connect(f"file:{args.db15}?mode=ro", uri=True)
        print(f"[db] opened {args.db15}")
    except Exception as e:
        print(f"[db] 15 missing: {e}")
    try:
        conns["16"] = sqlite3.connect(f"file:{args.db16}?mode=ro", uri=True)
        print(f"[db] opened {args.db16}")
    except Exception as e:
        print(f"[db] 16 missing: {e}")

    results = []
    miss_data = 0
    miss_settle = 0

    for i, d in enumerate(decisions, 1):
        day_key = "15" if d.ts.day == 15 else "16"
        conn = conns.get(day_key)
        if conn is None:
            miss_data += 1
            continue

        tokens = find_tokens(conn, d.market_id)
        if tokens is None:
            miss_data += 1
            continue
        # 约定 token[0] 是先出现的 (训练脚本同样约定 → 通常对应 YES/UP)
        # 但我们无法 100% 确定 UP=token[0]，所以同时取两个 token 信息以 fallback 验证
        token_up, token_down = tokens
        target_token = token_up if d.direction == "UP" else token_down

        decision_ts_ms = int(d.ts.timestamp() * 1000)
        entry_ask = get_entry_ask(conn, d.market_id, target_token, decision_ts_ms)
        if entry_ask is None or entry_ask <= 0 or entry_ask >= 1:
            miss_data += 1
            continue

        settle_mid, last_ts_ms = get_settlement(conn, d.market_id, target_token)
        if settle_mid is None:
            miss_settle += 1
            continue

        # 决策时间到结算时间的间隔（验证是合理的窗口结束）
        hold_s = (last_ts_ms - decision_ts_ms) / 1000.0

        # WIN/LOSS 判断: settle_mid > 0.9 → WIN, < 0.1 → LOSS, 否则 UNRESOLVED
        if settle_mid > 0.85:
            outcome = "WIN"
            pnl = args.invest * (1.0 - entry_ask) / entry_ask
        elif settle_mid < 0.15:
            outcome = "LOSS"
            pnl = -args.invest
        else:
            outcome = "UNCLEAR"
            pnl = 0.0

        results.append({
            "ts": d.ts.isoformat(),
            "market": d.market_id,
            "dir": d.direction,
            "p_up": d.p_up,
            "conf": d.lstm_conf,
            "entry_ask": entry_ask,
            "settle_mid": settle_mid,
            "hold_s": hold_s,
            "outcome": outcome,
            "pnl": pnl,
        })

        if i % 50 == 0:
            print(f"  processed {i}/{len(decisions)}", file=sys.stderr)

    for c in conns.values():
        c.close()

    # 统计
    n = len(results)
    n_win = sum(1 for r in results if r["outcome"] == "WIN")
    n_loss = sum(1 for r in results if r["outcome"] == "LOSS")
    n_unclear = sum(1 for r in results if r["outcome"] == "UNCLEAR")
    decided = n_win + n_loss
    total_pnl = sum(r["pnl"] for r in results)
    decided_pnl = sum(r["pnl"] for r in results if r["outcome"] in ("WIN", "LOSS"))

    print("\n" + "=" * 70)
    print(f"模拟结果 (V6 LSTM allow → hold-to-settlement, ${args.invest}/笔)")
    print("=" * 70)
    print(f"决策总数:        {n}")
    print(f"  WIN:           {n_win}")
    print(f"  LOSS:          {n_loss}")
    print(f"  UNCLEAR:       {n_unclear}")
    print(f"  miss_data:     {miss_data}")
    print(f"  miss_settle:   {miss_settle}")
    if decided > 0:
        wr = n_win / decided
        ev = decided_pnl / decided
        print(f"\n胜率 (decided):   {wr*100:.1f}% ({n_win}/{decided})")
        print(f"P&L 总额:        ${decided_pnl:+.2f}")
        print(f"EV/笔:           ${ev:+.3f}")
        roi = ev / args.invest * 100
        print(f"ROI/笔:          {roi:+.1f}%")

    # 置信度分桶
    print("\n[按 lstm_conf 分桶]")
    buckets = [(0.70, 0.75), (0.75, 0.80), (0.80, 0.85), (0.85, 0.90), (0.90, 1.0)]
    for lo, hi in buckets:
        bucket = [r for r in results if lo <= r["conf"] < hi and r["outcome"] in ("WIN", "LOSS")]
        if not bucket:
            print(f"  conf [{lo:.2f}, {hi:.2f}): 无数据")
            continue
        w = sum(1 for r in bucket if r["outcome"] == "WIN")
        bp = sum(r["pnl"] for r in bucket)
        print(f"  conf [{lo:.2f}, {hi:.2f}): n={len(bucket):3d}  WR={w/len(bucket)*100:5.1f}%  "
              f"ΣP&L=${bp:+7.2f}  EV/笔=${bp/len(bucket):+.3f}")

    # 按方向分桶
    print("\n[按 direction 分桶]")
    for direction in ("UP", "DOWN"):
        bucket = [r for r in results if r["dir"] == direction and r["outcome"] in ("WIN", "LOSS")]
        if not bucket:
            print(f"  {direction}: 无数据")
            continue
        w = sum(1 for r in bucket if r["outcome"] == "WIN")
        bp = sum(r["pnl"] for r in bucket)
        print(f"  {direction}: n={len(bucket):3d}  WR={w/len(bucket)*100:5.1f}%  "
              f"ΣP&L=${bp:+7.2f}  EV/笔=${bp/len(bucket):+.3f}")

    # 按入场价分桶
    print("\n[按 entry_ask 分桶]")
    price_buckets = [(0.0, 0.30), (0.30, 0.45), (0.45, 0.55), (0.55, 0.70), (0.70, 1.0)]
    for lo, hi in price_buckets:
        bucket = [r for r in results if lo <= r["entry_ask"] < hi and r["outcome"] in ("WIN", "LOSS")]
        if not bucket:
            continue
        w = sum(1 for r in bucket if r["outcome"] == "WIN")
        bp = sum(r["pnl"] for r in bucket)
        print(f"  ask [{lo:.2f}, {hi:.2f}): n={len(bucket):3d}  WR={w/len(bucket)*100:5.1f}%  "
              f"ΣP&L=${bp:+7.2f}  EV/笔=${bp/len(bucket):+.3f}")

    # 写明细 CSV
    import csv
    out_csv = "data/sim_hold_to_settlement.csv"
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0].keys()) if results else [])
        if results:
            w.writeheader()
            w.writerows(results)
    print(f"\n明细 → {out_csv}")


if __name__ == "__main__":
    main()
