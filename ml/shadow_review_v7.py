"""SHADOW 复盘：抓 SHADOW 事件 + Gamma API 查结算 + 分桶 WR/EV (May25 增加 EV)

CLI:
  --since YYYY-MM-DDTHH:MM:SS   显式起点（覆盖自动检测）
  --until YYYY-MM-DDTHH:MM:SS   显式终点（默认 = 无上限）

默认: 自动检测 system.log 中最近一次 '[LSTM] filter 已激活' 时间作为起点。

May25 更新（关键发现：WR 高不等于赚钱）:
  - 高 conf 信号往往伴随高 ask 价 → 盈亏平衡 WR 也高
  - 5-24 conf>=0.75 桶 WR 68.2% 但 avg_ask=0.676 → BE=69.6% → 实际 -EV
  - 真正能赚钱的桶是 conf>=0.80（avg_ask 还能容忍，WR 90.9% >> BE 76.5%）
  → 报告同时显示 WR + avg_ask + EV/share + ROI
  → Step 3 触发改为基于 EV 而非 WR
"""
import argparse, re, sys, json, bisect
from collections import defaultdict
from datetime import datetime
import requests

LOG = "/home/ubuntu/Quant_Poly/logs/system.log"
FEE = 0.02  # Polymarket taker fee approx


def _detect_latest_start() -> str:
    last = "2026-05-17 23:50:00"  # fallback
    try:
        with open(LOG, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "[LSTM] filter 已激活" in line:
                    last = line[:19]
    except Exception:
        pass
    return last


def _norm_ts(s: str) -> str:
    return s.replace("T", " ").strip()[:19]


def _to_sec(s: str) -> float:
    return datetime.fromisoformat(s.replace(" ", "T")).timestamp()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="起点 YYYY-MM-DDTHH:MM:SS（覆盖自动检测）")
    ap.add_argument("--until", help="终点 YYYY-MM-DDTHH:MM:SS（默认无上限）")
    args = ap.parse_args()

    since = _norm_ts(args.since) if args.since else _detect_latest_start()
    until = _norm_ts(args.until) if args.until else "9999-12-31 23:59:59"
    print(f"# Window: [{since}, {until}]")

    shadow_re = re.compile(
        r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
        r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+)'
    )
    ts_re = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')
    ask_re = re.compile(r'ask_up=([\d.]+) ask_dn=([\d.]+)')

    events = []
    diag_records = []  # [(ts_sec, ask_up, ask_dn), ...]
    with open(LOG, encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = shadow_re.search(line)
            if m:
                ts, direction, market, p_up, conf = m.groups()
                if ts < since or ts > until: continue
                events.append({
                    "ts": ts, "ts_sec": _to_sec(ts),
                    "dir": direction, "market": market,
                    "p_up": float(p_up), "conf": float(conf),
                })
                continue
            if '[DIAG]' in line and 'ask_up=' in line:
                tm = ts_re.match(line)
                am = ask_re.search(line)
                if tm and am:
                    ts = tm.group(1)
                    if ts < since or ts > until: continue
                    diag_records.append((_to_sec(ts), float(am.group(1)), float(am.group(2))))

    print(f"SHADOW events in window: {len(events)}")

    # Match SHADOW → DIAG (within ±10s 找 ask)
    diag_records.sort()
    diag_ts = [d[0] for d in diag_records]
    n_matched_ask = 0
    for ev in events:
        idx = bisect.bisect_left(diag_ts, ev["ts_sec"])
        best, best_dt = None, 999
        for i in (idx - 1, idx, idx + 1):
            if 0 <= i < len(diag_records):
                dt = abs(diag_records[i][0] - ev["ts_sec"])
                if dt < best_dt and dt <= 10:
                    best_dt = dt
                    best = diag_records[i]
        if best:
            _, ask_up, ask_dn = best
            ev["ask"] = ask_up if ev["dir"] == "UP" else ask_dn
            n_matched_ask += 1
        else:
            ev["ask"] = None
    if events:
        print(f"  matched ask (within 10s of DIAG): {n_matched_ask}/{len(events)} ({n_matched_ask/len(events)*100:.0f}%)")

    seen = {}
    for ev in events:
        key = (ev["market"], ev["dir"])
        if key not in seen or ev["ts"] < seen[key]["ts"]:
            seen[key] = ev
    unique = sorted(seen.values(), key=lambda x: x["ts"])
    print(f"Unique (market, direction): {len(unique)}")

    print("Querying Gamma API for resolutions...")
    resolutions = {}
    unique_markets = sorted({u["market"] for u in unique})
    for mid in unique_markets:
        try:
            r = requests.get(f"https://gamma-api.polymarket.com/markets/{mid}", timeout=8)
            if r.status_code != 200:
                resolutions[mid] = "ERROR"; continue
            m = r.json()
            if not m.get("closed", False):
                resolutions[mid] = "UNSETTLED"; continue
            prices = m.get("outcomePrices")
            if isinstance(prices, str):
                prices = json.loads(prices)
            if prices and prices[0] in ("1", 1, "1.0", 1.0):
                resolutions[mid] = "UP"
            elif prices and prices[1] in ("1", 1, "1.0", 1.0):
                resolutions[mid] = "DOWN"
            else:
                resolutions[mid] = "UNCLEAR"
        except Exception:
            resolutions[mid] = "ERROR"

    n_settled = sum(1 for v in resolutions.values() if v in ("UP", "DOWN"))
    print(f"Markets settled: {n_settled}/{len(unique_markets)}")

    decided = []
    for u in unique:
        res = resolutions.get(u["market"])
        if res not in ("UP", "DOWN"): continue
        won = (u["dir"] == res)
        decided.append({**u, "outcome": res, "won": won})

    print(f"Decided decisions: {len(decided)}\n")

    # === Conf 分桶：WR + EV ===
    print("=== Conf Threshold Buckets (with EV) ===")
    print(f"{'thr':>5} {'n':>4} {'WR':>6} {'avg_ask':>8} {'BE_WR':>7} {'EV/sh':>9} {'ROI':>7} {'OOS16':>6} {'verdict':>9}")
    oos16 = {0.50:0.609,0.55:0.635,0.60:0.644,0.65:0.776,0.70:0.851,0.75:0.923,0.80:0.962,0.85:1.000}
    for thr in (0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85):
        bucket = [d for d in decided if d["conf"] >= thr]
        n = len(bucket)
        if n < 1:
            print(f"  {thr:.2f} {0:4d}      n/a")
            continue
        w = sum(1 for d in bucket if d["won"])
        wr = w / n
        # EV 计算 — 跳过没 ask 的事件
        bucket_with_ask = [d for d in bucket if d.get("ask") is not None]
        if bucket_with_ask:
            asks = [d["ask"] for d in bucket_with_ask]
            avg_ask = sum(asks) / len(asks)
            evs = [(1 - d["ask"] - FEE) if d["won"] else (-d["ask"] - FEE) for d in bucket_with_ask]
            ev_share = sum(evs) / len(evs)
            roi = ev_share / avg_ask if avg_ask > 0 else 0
            be_wr = avg_ask + FEE
            verdict = "+EV" if ev_share > 0 else "-EV"
            print(f"  {thr:.2f} {n:4d} {wr*100:5.1f}% {avg_ask:7.3f} {be_wr*100:6.1f}% {ev_share:+8.3f}$ {roi*100:+6.1f}% {oos16.get(thr,0)*100:5.1f}% {verdict:>9}")
        else:
            print(f"  {thr:.2f} {n:4d} {wr*100:5.1f}%    --no ask data--   {oos16.get(thr,0)*100:5.1f}%      n/a")

    # === 方向拆 + EV ===
    print("\n=== By Direction (conf>=0.75, with EV) ===")
    for direction in ("UP", "DOWN"):
        bucket = [d for d in decided if d["dir"] == direction and d["conf"] >= 0.75]
        if len(bucket) < 1: continue
        w = sum(1 for d in bucket if d["won"])
        wr = w / len(bucket)
        bwa = [d for d in bucket if d.get("ask") is not None]
        if bwa:
            avg_ask = sum(d["ask"] for d in bwa) / len(bwa)
            evs = [(1 - d["ask"] - FEE) if d["won"] else (-d["ask"] - FEE) for d in bwa]
            ev = sum(evs) / len(evs)
            verdict = "+EV ✅" if ev > 0 else "-EV ❌"
            print(f"  {direction:4} n={len(bucket):3d} WR={wr*100:5.1f}% avg_ask={avg_ask:.3f} EV/sh={ev:+.3f}$ ({verdict})")
        else:
            print(f"  {direction:4} n={len(bucket):3d} WR={wr*100:5.1f}% (no ask data)")

    # === Step 3 Trigger Check — 改为 EV based ===
    print("\n=== Step 3 Trigger Check (EV-based, May25 new) ===")
    # 主门槛：conf>=0.80 段
    hi80 = [d for d in decided if d["conf"] >= 0.80 and d.get("ask") is not None]
    if len(hi80) >= 15:
        n = len(hi80)
        w = sum(1 for d in hi80 if d["won"])
        wr = w / n
        evs = [(1 - d["ask"] - FEE) if d["won"] else (-d["ask"] - FEE) for d in hi80]
        ev = sum(evs) / n
        roi = ev / (sum(d["ask"] for d in hi80) / n)
        if ev > 0.05:
            print(f"  ✓ TRIGGER: conf>=0.80 n={n} WR={wr*100:.1f}% EV/sh=+{ev:.3f}$ ROI={roi*100:+.1f}% → 建议 Step 3")
        elif ev > 0:
            print(f"  ~ MARGINAL: conf>=0.80 n={n} WR={wr*100:.1f}% EV/sh=+{ev:.3f}$ ROI={roi*100:+.1f}% (低于 0.05 边际)")
        else:
            print(f"  ✗ NEGATIVE: conf>=0.80 n={n} WR={wr*100:.1f}% EV/sh={ev:+.3f}$ → 仍 -EV，继续 SHADOW")
    elif hi80:
        n = len(hi80)
        w = sum(1 for d in hi80 if d["won"])
        wr = w / n
        evs = [(1 - d["ask"] - FEE) if d["won"] else (-d["ask"] - FEE) for d in hi80]
        ev = sum(evs) / n
        print(f"  ⏳ conf>=0.80 样本不足: n={n} < 15 (当前 WR={wr*100:.1f}% EV/sh={ev:+.3f}$，继续等)")
    else:
        print(f"  ⏳ conf>=0.80 暂无数据")

    # 旧 conf>=0.75 仍展示供对照
    hi_conf = [d for d in decided if d["conf"] >= 0.75 and d.get("ask") is not None]
    if hi_conf:
        n = len(hi_conf)
        w = sum(1 for d in hi_conf if d["won"])
        wr = w / n
        evs = [(1 - d["ask"] - FEE) if d["won"] else (-d["ask"] - FEE) for d in hi_conf]
        ev = sum(evs) / n
        print(f"  [参考 conf>=0.75]: n={n} WR={wr*100:.1f}% EV/sh={ev:+.3f}$ {'(WR 误导，看 EV)' if (wr >= 0.65 and ev < 0) else ''}")

    unsettled = sum(1 for v in resolutions.values() if v == "UNSETTLED")
    print(f"\n(注: {unsettled} 个 market 还未结算，无法纳入统计)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
