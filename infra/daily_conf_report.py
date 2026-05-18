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

CONF_THRESHOLDS = (0.50, 0.55, 0.60, 0.65, 0.70, 0.75, 0.80, 0.85)


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} [daily_conf_report] {msg}"
    print(line)
    INFRA_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(INFRA_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def parse_shadow(date_filter: str) -> list[dict]:
    """提取 date_filter 那一天的 [LSTM_SHADOW] 事件。"""
    if not SYSTEM_LOG.exists():
        log(f"system.log missing: {SYSTEM_LOG}")
        return []
    events = []
    date_prefix = date_filter  # e.g. "2026-05-17"
    with open(SYSTEM_LOG, encoding="utf-8", errors="ignore") as f:
        for line in f:
            if date_prefix not in line[:11]:
                continue  # 快速短路：行首不是目标日期
            m = SHADOW_RE.search(line)
            if not m:
                continue
            ts, direction, market, p_up, conf = m.groups()
            events.append({
                "ts": ts, "dir": direction, "market": market,
                "p_up": float(p_up), "conf": float(conf),
            })
    return events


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

    # Bucket
    buckets = {}
    for thr in CONF_THRESHOLDS:
        bucket = [d for d in decided if d["conf"] >= thr]
        if not bucket:
            buckets[f"{thr:.2f}"] = {"n": 0, "wr": None}
            continue
        wins = sum(1 for d in bucket if d["won"])
        buckets[f"{thr:.2f}"] = {"n": len(bucket), "wr": round(wins / len(bucket), 3)}

    # By direction
    by_dir = {}
    for direction in ("UP", "DOWN"):
        for thr in (0.70, 0.75, 0.80):
            sub = [d for d in decided if d["dir"] == direction and d["conf"] >= thr]
            if not sub:
                continue
            wins = sum(1 for d in sub if d["won"])
            by_dir[f"{direction}_conf>={thr}"] = {"n": len(sub), "wr": round(wins / len(sub), 3)}

    # Alert: conf>=0.75 7d 滚动均值（从 history.csv 算）
    alert = None
    hi_bucket = buckets.get("0.75", {"n": 0})
    if hi_bucket["n"] >= 5 and (hi_bucket["wr"] or 1.0) < 0.65:
        alert = f"conf>=0.75 WR {hi_bucket['wr']:.1%} < 65% — alpha 可能漂移"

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

    # Append history (CSV)
    hist_new = not HISTORY_CSV.exists()
    with open(HISTORY_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if hist_new:
            w.writerow(["date", "n_decisions", "n_decided", "wr_0.50", "wr_0.65",
                        "wr_0.70", "wr_0.75", "wr_0.80", "alert"])
        w.writerow([
            yest_str, len(unique), len(decided),
            buckets["0.50"]["wr"], buckets["0.65"]["wr"],
            buckets["0.70"]["wr"], buckets["0.75"]["wr"], buckets["0.80"]["wr"],
            alert or "",
        ])
    log(f"appended {HISTORY_CSV}")

    if alert:
        log(f"[ALERT] {alert}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
