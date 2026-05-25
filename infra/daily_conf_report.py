"""基建 #3: 每日 conf 桶 WR 报告（昨日数据）

完全隔离设计：
  - 不 import src/*
  - 读 logs/system.log（grep [LSTM_SHADOW]）
  - 读 logs/positions.json + 调 Gamma API
  - 写 reports/daily_{YYYY-MM-DD}.json
  - append reports/conf_history.csv（rolling 趋势）

UTC 00:30 触发：昨日所有 5min/15min/1h 市场都已结算。
"""
from __future__ import annotations

import bisect
import csv
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    print("requests missing — pip install requests", file=sys.stderr)
    sys.exit(2)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SYSTEM_LOG = PROJECT_ROOT / "logs" / "system.log"
INFRA_LOG = PROJECT_ROOT / "logs" / "infra.log"
REPORTS = PROJECT_ROOT / "reports"
HISTORY_CSV = REPORTS / "conf_history.csv"

SHADOW_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
    r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+)'
)
TS_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')
ASK_RE = re.compile(r'ask_up=([\d.]+) ask_dn=([\d.]+)')

CONF_THRESHOLDS = (0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85)
FEE = 0.02  # Polymarket taker fee approx (May25 EV pivot)


def _to_sec(s: str) -> float:
    return datetime.fromisoformat(s.replace(" ", "T")).timestamp()


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} [daily_conf_report] {msg}"
    print(line)
    INFRA_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(INFRA_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def parse_shadow_with_ask(date_filter: str) -> list[dict]:
    """提取 date_filter 那一天的 [LSTM_SHADOW] 事件，并匹配 ±10s 内最近的 [DIAG] ask 价格。

    May25 EV pivot: ask 价对盈亏判断必需。
    """
    if not SYSTEM_LOG.exists():
        log(f"system.log missing: {SYSTEM_LOG}")
        return []
    events = []
    diag_records: list[tuple[float, float, float]] = []  # (ts_sec, ask_up, ask_dn)
    date_prefix = date_filter
    with open(SYSTEM_LOG, encoding="utf-8", errors="ignore") as f:
        for line in f:
            if date_prefix not in line[:11]:
                continue
            m = SHADOW_RE.search(line)
            if m:
                ts, direction, market, p_up, conf = m.groups()
                events.append({
                    "ts": ts, "ts_sec": _to_sec(ts),
                    "dir": direction, "market": market,
                    "p_up": float(p_up), "conf": float(conf),
                })
                continue
            if "[DIAG]" in line and "ask_up=" in line:
                tm = TS_RE.match(line)
                am = ASK_RE.search(line)
                if tm and am:
                    diag_records.append((_to_sec(tm.group(1)), float(am.group(1)), float(am.group(2))))

    # 时间匹配 ask（±10s）
    diag_records.sort()
    diag_ts = [d[0] for d in diag_records]
    matched = 0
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
            matched += 1
        else:
            ev["ask"] = None
    if events:
        log(f"matched ask: {matched}/{len(events)} ({matched/len(events)*100:.0f}%)")
    return events


# 兼容旧名称
def parse_shadow(date_filter: str) -> list[dict]:
    return parse_shadow_with_ask(date_filter)


def dedupe_first(events: list[dict]) -> list[dict]:
    """按 (market, direction) 取最早一笔。"""
    seen: dict[tuple[str, str], dict] = {}
    for ev in events:
        key = (ev["market"], ev["dir"])
        if key not in seen or ev["ts"] < seen[key]["ts"]:
            seen[key] = ev
    return sorted(seen.values(), key=lambda x: x["ts"])


def fetch_resolution(market_id: str) -> str:
    """查 Gamma API: 返回 'UP' / 'DOWN' / 'UNSETTLED' / 'ERROR'。"""
    try:
        r = requests.get(f"https://gamma-api.polymarket.com/markets/{market_id}", timeout=8)
        if r.status_code != 200:
            return "ERROR"
        m = r.json()
        if not m.get("closed", False):
            return "UNSETTLED"
        prices = m.get("outcomePrices")
        if isinstance(prices, str):
            prices = json.loads(prices)
        if not prices or len(prices) < 2:
            return "UNCLEAR"
        # outcomes ["Up", "Down"]
        if prices[0] in ("1", 1, "1.0", 1.0):
            return "UP"
        if prices[1] in ("1", 1, "1.0", 1.0):
            return "DOWN"
        return "UNCLEAR"
    except Exception:
        return "ERROR"


def main() -> int:
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date()
    yest_str = yesterday.isoformat()
    log(f"reporting for {yest_str}")

    events = parse_shadow(yest_str)
    log(f"raw SHADOW events: {len(events)}")
    if not events:
        log("no SHADOW events for yesterday — skip")
        return 0

    unique = dedupe_first(events)
    log(f"unique (market, direction): {len(unique)}")

    # Query Gamma for resolution
    log("querying Gamma API...")
    resolutions = {}
    for mid in sorted({u["market"] for u in unique}):
        resolutions[mid] = fetch_resolution(mid)
    settled = sum(1 for v in resolutions.values() if v in ("UP", "DOWN"))
    log(f"settled: {settled}/{len(resolutions)}")

    # Score
    decided = []
    for u in unique:
        res = resolutions.get(u["market"])
        if res not in ("UP", "DOWN"):
            continue
        decided.append({**u, "outcome": res, "won": (u["dir"] == res)})

    # Bucket — 含 EV (May25 pivot)
    def _bucket_stats(items: list[dict]) -> dict:
        n = len(items)
        if n == 0:
            return {"n": 0, "wr": None, "avg_ask": None, "be_wr": None, "ev_per_share": None, "roi": None}
        wins = sum(1 for d in items if d["won"])
        wr = wins / n
        items_with_ask = [d for d in items if d.get("ask") is not None]
        if not items_with_ask:
            return {"n": n, "wr": round(wr, 3), "avg_ask": None, "be_wr": None, "ev_per_share": None, "roi": None}
        avg_ask = sum(d["ask"] for d in items_with_ask) / len(items_with_ask)
        evs = [(1 - d["ask"] - FEE) if d["won"] else (-d["ask"] - FEE) for d in items_with_ask]
        ev_per_share = sum(evs) / len(evs)
        roi = ev_per_share / avg_ask if avg_ask > 0 else 0.0
        return {
            "n": n,
            "n_with_ask": len(items_with_ask),
            "wr": round(wr, 3),
            "avg_ask": round(avg_ask, 3),
            "be_wr": round(avg_ask + FEE, 3),
            "ev_per_share": round(ev_per_share, 4),
            "roi": round(roi, 3),
        }

    buckets = {f"{thr:.2f}": _bucket_stats([d for d in decided if d["conf"] >= thr])
               for thr in CONF_THRESHOLDS}

    by_dir = {}
    for direction in ("UP", "DOWN"):
        for thr in (0.70, 0.75, 0.80):
            sub = [d for d in decided if d["dir"] == direction and d["conf"] >= thr]
            if not sub:
                continue
            by_dir[f"{direction}_conf>={thr}"] = _bucket_stats(sub)

    # Alert: 改为 EV-based (May25 pivot)
    #   1. conf>=0.75 桶 EV<0 且 n>=5 → alpha 漂移 / 已被市场定价
    #   2. conf>=0.80 桶 EV>0 且 n>=10 → 可能 Step 3 触发候选
    alert = None
    hi075 = buckets.get("0.75") or {}
    hi080 = buckets.get("0.80") or {}
    if hi075.get("n", 0) >= 5 and hi075.get("ev_per_share") is not None:
        if hi075["ev_per_share"] < 0:
            alert = (f"conf>=0.75 EV/sh={hi075['ev_per_share']:+.3f}$ "
                     f"(WR {hi075['wr']:.1%} vs BE {hi075['be_wr']:.1%}) — 实际 -EV，alpha 可能漂移")
    if hi080.get("n", 0) >= 10 and hi080.get("ev_per_share") is not None and hi080["ev_per_share"] > 0.05:
        step3_msg = (f"conf>=0.80 EV/sh=+{hi080['ev_per_share']:.3f}$ "
                     f"WR {hi080['wr']:.1%} n={hi080['n']} — Step 3 候选")
        alert = (alert + " | " if alert else "") + step3_msg

    payload = {
        "date": yest_str,
        "total_shadow_events": len(events),
        "unique_decisions": len(unique),
        "decided": len(decided),
        "unsettled": sum(1 for v in resolutions.values() if v == "UNSETTLED"),
        "errors": sum(1 for v in resolutions.values() if v == "ERROR"),
        "buckets": buckets,
        "by_direction": by_dir,
        "alert": alert,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    # 写日报
    REPORTS.mkdir(parents=True, exist_ok=True)
    out = REPORTS / f"daily_{yest_str}.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    log(f"wrote {out}")

    # Append history (CSV) — May25: 增加 EV/avg_ask 列 (向后兼容旧 reader: 旧列不变)
    hist_new = not HISTORY_CSV.exists()
    with open(HISTORY_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if hist_new:
            w.writerow([
                "date", "n_decisions", "n_decided",
                "wr_0.50", "wr_0.65", "wr_0.70", "wr_0.75", "wr_0.80",
                # May25 EV columns
                "ev_0.75", "ev_0.80", "avg_ask_0.75", "avg_ask_0.80",
                "alert",
            ])
        w.writerow([
            yest_str, len(unique), len(decided),
            buckets["0.50"].get("wr"), buckets["0.65"].get("wr"),
            buckets["0.70"].get("wr"), buckets["0.75"].get("wr"), buckets["0.80"].get("wr"),
            buckets["0.75"].get("ev_per_share"), buckets["0.80"].get("ev_per_share"),
            buckets["0.75"].get("avg_ask"), buckets["0.80"].get("avg_ask"),
            alert or "",
        ])
    log(f"appended {HISTORY_CSV}")

    if alert:
        log(f"[ALERT] {alert}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
