"""5-20 失败案例归因 (A 任务)

抽 5-20 整天 conf>=0.75 的 SHADOW 决策 → 配对市场结算 →
关联同时段 BTC 价格、最近 5-min 涨跌、是否凌晨时段等上下文，
输出 CSV + 模式总结。
"""
import json, re, sys
import requests
from collections import defaultdict

LOG = "/home/ubuntu/Quant_Poly/logs/system.log"
WINDOW_START = "2026-05-20 00:20:16"
WINDOW_END = "2026-05-21 00:40:00"
CONF_MIN = 0.75

SHADOW_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
    r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+)'
)
BTC_RE = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*BTC=\$([\d,.]+)')


def main() -> int:
    # 1. 抽 SHADOW 高 conf 事件 + 收集 BTC 时序
    events = []
    btc_ts = []  # [(timestamp_str, price_float), ...]
    with open(LOG, encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = SHADOW_RE.search(line)
            if m:
                ts, direction, market, p_up, conf = m.groups()
                if ts < WINDOW_START or ts > WINDOW_END:
                    continue
                if float(conf) < CONF_MIN:
                    continue
                events.append({
                    "ts": ts, "dir": direction, "market": market,
                    "p_up": float(p_up), "conf": float(conf),
                })
                continue
            b = BTC_RE.search(line)
            if b:
                ts = b.group(1)
                if ts < WINDOW_START or ts > WINDOW_END:
                    continue
                try:
                    btc_ts.append((ts, float(b.group(2).replace(",", ""))))
                except ValueError:
                    pass

    print(f"# Raw conf>={CONF_MIN} events: {len(events)}, BTC ticks: {len(btc_ts)}")

    # 2. Dedupe by (market, dir) 取第一笔
    seen = {}
    for ev in events:
        key = (ev["market"], ev["dir"])
        if key not in seen or ev["ts"] < seen[key]["ts"]:
            seen[key] = ev
    unique = sorted(seen.values(), key=lambda x: x["ts"])
    print(f"# Unique (market, dir): {len(unique)}")

    # 3. Gamma 查每个 market 的结算 + slug/interval + start/end
    market_info = {}
    for u in unique:
        mid = u["market"]
        if mid in market_info:
            continue
        try:
            r = requests.get(f"https://gamma-api.polymarket.com/markets/{mid}", timeout=8)
            if r.status_code != 200:
                market_info[mid] = {"outcome": "ERROR"}
                continue
            m = r.json()
            slug = m.get("slug", "")
            end_date = m.get("endDate", "")  # ISO 字符串
            prices = m.get("outcomePrices")
            if isinstance(prices, str):
                prices = json.loads(prices)
            outcome = "UNCLEAR"
            if prices:
                if prices[0] in ("1", 1, "1.0", 1.0):
                    outcome = "UP"
                elif prices[1] in ("1", 1, "1.0", 1.0):
                    outcome = "DOWN"
            # 推断 interval：slug 形如 'bitcoin-up-or-down-may-20-3-25pm-et'
            interval = "5min" if "minute" not in slug.lower() else "15min"
            # 更简单：用 slug 有 hour 字符判断
            if "-hour" in slug or "-1h" in slug:
                interval = "1h"
            market_info[mid] = {
                "outcome": outcome, "slug": slug, "end_date": end_date,
                "interval": interval,
            }
        except Exception as e:
            market_info[mid] = {"outcome": "ERROR", "err": str(e)}

    # 4. 关联 BTC 上下文：信号时刻最近 BTC 价 + 信号前 5min BTC chg
    def get_btc_at(ts: str) -> float | None:
        # 找最接近 ts 的 BTC tick（不晚于 ts）
        best = None
        for t, p in btc_ts:
            if t <= ts:
                best = p
            else:
                break
        return best

    def get_btc_chg_pct(ts_now: str, mins_back: int) -> float | None:
        from datetime import datetime, timedelta
        try:
            now = datetime.strptime(ts_now, "%Y-%m-%d %H:%M:%S")
            past = (now - timedelta(minutes=mins_back)).strftime("%Y-%m-%d %H:%M:%S")
            now_p = get_btc_at(ts_now)
            past_p = get_btc_at(past)
            if now_p and past_p and past_p > 0:
                return (now_p - past_p) / past_p * 100
        except Exception:
            pass
        return None

    # 5. 输出每笔决策详情
    rows = []
    for u in unique:
        info = market_info.get(u["market"], {})
        outcome = info.get("outcome", "?")
        if outcome not in ("UP", "DOWN"):
            continue
        won = (u["dir"] == outcome)
        btc_at_signal = get_btc_at(u["ts"])
        chg_5min = get_btc_chg_pct(u["ts"], 5)
        chg_15min = get_btc_chg_pct(u["ts"], 15)
        # 提取 UTC hour
        hour = int(u["ts"][11:13])
        rows.append({
            **u,
            "outcome": outcome, "won": won,
            "slug": info.get("slug", ""),
            "interval": info.get("interval", "?"),
            "btc_at_signal": btc_at_signal,
            "btc_chg_5m": chg_5min, "btc_chg_15m": chg_15min,
            "hour": hour,
        })

    # 排序：先输 LOSERS 再输 WINNERS
    losers = [r for r in rows if not r["won"]]
    winners = [r for r in rows if r["won"]]
    print(f"\n# Decided: {len(rows)} | losers: {len(losers)} | winners: {len(winners)}")
    print(f"# WR: {len(winners)/len(rows)*100:.1f}%\n")

    # 输出 LOSERS 详情
    print("=" * 90)
    print(f"## LOSERS ({len(losers)} 笔)")
    print("=" * 90)
    print(f"{'time':19} {'h':>2} {'dir':4} {'conf':>5} {'p_up':>5} {'outcome':>7} {'btc':>9} {'5m%':>7} {'15m%':>7} {'iv':4}")
    for r in losers:
        print(f"{r['ts']} {r['hour']:>2} {r['dir']:4} {r['conf']:.3f} {r['p_up']:.3f} {r['outcome']:>7} "
              f"{r['btc_at_signal'] or 0:>9.0f} "
              f"{r['btc_chg_5m'] if r['btc_chg_5m'] is not None else 0:>+7.3f} "
              f"{r['btc_chg_15m'] if r['btc_chg_15m'] is not None else 0:>+7.3f} {r['interval']:4}")

    # 输出 WINNERS 详情（对照组）
    print("\n" + "=" * 90)
    print(f"## WINNERS ({len(winners)} 笔)")
    print("=" * 90)
    print(f"{'time':19} {'h':>2} {'dir':4} {'conf':>5} {'p_up':>5} {'outcome':>7} {'btc':>9} {'5m%':>7} {'15m%':>7} {'iv':4}")
    for r in winners:
        print(f"{r['ts']} {r['hour']:>2} {r['dir']:4} {r['conf']:.3f} {r['p_up']:.3f} {r['outcome']:>7} "
              f"{r['btc_at_signal'] or 0:>9.0f} "
              f"{r['btc_chg_5m'] if r['btc_chg_5m'] is not None else 0:>+7.3f} "
              f"{r['btc_chg_15m'] if r['btc_chg_15m'] is not None else 0:>+7.3f} {r['interval']:4}")

    # 6. 模式总结
    print("\n" + "=" * 90)
    print("## 模式总结")
    print("=" * 90)

    def stats(label: str, rs: list) -> None:
        if not rs:
            return
        n = len(rs)
        wins = sum(1 for r in rs if r["won"])
        avg_conf = sum(r["conf"] for r in rs) / n
        print(f"{label:35} n={n:3d}  WR={wins/n*100:5.1f}%  avg_conf={avg_conf:.3f}")

    print("\n--- 按 direction ---")
    stats("UP", [r for r in rows if r["dir"] == "UP"])
    stats("DOWN", [r for r in rows if r["dir"] == "DOWN"])

    print("\n--- 按 UTC 时段（4h bins）---")
    for h0 in range(0, 24, 4):
        stats(f"UTC {h0:02d}:00-{h0+4:02d}:00", [r for r in rows if h0 <= r["hour"] < h0 + 4])

    print("\n--- 按 conf 桶 ---")
    stats("0.75 <= conf < 0.80", [r for r in rows if 0.75 <= r["conf"] < 0.80])
    stats("conf >= 0.80", [r for r in rows if r["conf"] >= 0.80])

    print("\n--- 按 信号前 5min BTC 动量 ---")
    rs_up_mom = [r for r in rows if r["btc_chg_5m"] is not None and r["btc_chg_5m"] > 0.05]
    rs_down_mom = [r for r in rows if r["btc_chg_5m"] is not None and r["btc_chg_5m"] < -0.05]
    rs_flat = [r for r in rows if r["btc_chg_5m"] is not None and abs(r["btc_chg_5m"]) <= 0.05]
    stats("5min chg > +0.05% (UP momentum)", rs_up_mom)
    stats("5min chg < -0.05% (DOWN momentum)", rs_down_mom)
    stats("5min chg in ±0.05% (flat/chop)", rs_flat)

    print("\n--- 信号方向 vs 5min momentum 对齐 ---")
    aligned = [r for r in rows if r["btc_chg_5m"] is not None and (
        (r["dir"] == "UP" and r["btc_chg_5m"] > 0) or
        (r["dir"] == "DOWN" and r["btc_chg_5m"] < 0)
    )]
    against = [r for r in rows if r["btc_chg_5m"] is not None and (
        (r["dir"] == "UP" and r["btc_chg_5m"] < 0) or
        (r["dir"] == "DOWN" and r["btc_chg_5m"] > 0)
    )]
    stats("signal 顺动量 (跟随短期方向)", aligned)
    stats("signal 逆动量 (反向押注)", against)

    print("\n--- 按 interval ---")
    stats("5min markets", [r for r in rows if r["interval"] == "5min"])
    stats("15min markets", [r for r in rows if r["interval"] == "15min"])
    stats("1h markets", [r for r in rows if r["interval"] == "1h"])

    return 0


if __name__ == "__main__":
    sys.exit(main())
