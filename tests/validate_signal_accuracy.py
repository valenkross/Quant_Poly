"""
信号真实准确率验证
策略：
  1. 从「当前窗口市场」行确定每个时间戳对应的活跃市场
  2. 从 DIAG 行提取该市场各时刻的 (T, start, btc)
  3. 用最接近结算的 DIAG 点推断实际结算方向
  4. 与信号方向比对，计算真实准确率
"""
import re
from collections import defaultdict

LOG_PATH = "logs/system.log"


def parse_log():
    with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    # 按时间戳追踪当前活跃市场
    # 格式: 当前窗口市场: XXXXX 剩余Xs 开盘价=$X
    window_pattern = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*当前窗口市场: (\w+) 剩余(\d+)s 开盘价=\$([\d,]+\.\d+)"
    )
    diag_pattern = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*\[DIAG\] phase=(\w+) T=([\d.]+)s.*"
        r"start=\$([\d,]+\.\d+) BTC=\$([\d,]+\.\d+)"
    )
    signal_pattern = re.compile(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*"
        r"信号 (UP|DOWN) edge=([\d.]+) conf=([\d.]+).*?"
        r"fv_up=([\d.]+).*?mid=([\d.]+).*?市场=(\w+)"
    )

    # 第一步：建立每个时间戳 → 当前市场 + 开盘价的映射
    active_windows = []  # list of (ts_str, market_id, remaining_s, open_price)
    for line in lines:
        m = window_pattern.search(line)
        if m:
            active_windows.append((m.group(1), m.group(2), int(m.group(3)),
                                   float(m.group(4).replace(",", ""))))

    # 第二步：解析 DIAG 行，用 start price 关联市场
    # start price 在同一窗口内是固定的，可以用来关联
    diag_entries = []  # (ts, phase, T, start, btc)
    for line in lines:
        m = diag_pattern.search(line)
        if m:
            diag_entries.append({
                "ts": m.group(1),
                "phase": m.group(2),
                "t": float(m.group(3)),
                "start": float(m.group(4).replace(",", "")),
                "btc": float(m.group(5).replace(",", "")),
            })

    # 第三步：解析所有信号行
    signals = []
    for line in lines:
        m = signal_pattern.search(line)
        if m:
            signals.append({
                "ts": m.group(1), "dir": m.group(2),
                "edge": float(m.group(3)), "conf": float(m.group(4)),
                "fv_up": float(m.group(5)), "mid": float(m.group(6)),
                "market": m.group(7),
            })

    # 第四步：从「当前窗口市场」行提取每个市场的开盘价和观察到的最小剩余时间
    market_info = {}  # market_id -> {open_price, min_remaining}
    for ts, mid, remaining, open_price in active_windows:
        if open_price <= 0:
            continue
        if mid not in market_info:
            market_info[mid] = {"open": open_price, "min_remaining": remaining}
        else:
            market_info[mid]["min_remaining"] = min(market_info[mid]["min_remaining"], remaining)

    # 第五步：用 DIAG 的 start price 匹配市场
    # 每个市场的开盘价是唯一的（大多数情况）
    open_to_market = {}
    for mid, info in market_info.items():
        op = round(info["open"], 2)
        open_to_market[op] = mid  # 若有冲突取后者（实际上很少冲突）

    # 按市场分组 DIAG 数据
    diag_by_market = defaultdict(list)
    for entry in diag_entries:
        start_rounded = round(entry["start"], 2)
        mid = open_to_market.get(start_rounded)
        if mid:
            diag_by_market[mid].append(entry)

    print(f"当前窗口市场记录数: {len(active_windows)}")
    print(f"有开盘价的市场数: {len(market_info)}")
    print(f"DIAG 匹配到市场数: {len(diag_by_market)}")
    print(f"信号总数: {len(signals)}")

    # 第六步：推断每个市场结算方向（取最小 T 的 DIAG 点）
    inferred = {}
    for mid, entries in diag_by_market.items():
        # 优先用 T<=30s 的点（最接近结算）
        close = [e for e in entries if e["t"] <= 30]
        pool = close if close else [e for e in entries if e["t"] <= 120]
        if not pool:
            pool = entries
        last = min(pool, key=lambda x: x["t"])
        direction = "UP" if last["btc"] >= last["start"] else "DOWN"
        inferred[mid] = {
            "direction": direction,
            "final_t": last["t"],
            "start": last["start"],
            "btc": last["btc"],
            "chg_pct": (last["btc"] - last["start"]) / last["start"] * 100,
            "min_remaining": market_info[mid]["min_remaining"],
        }

    return signals, inferred, market_info


def report(signals, inferred):
    matched = [s for s in signals if s["market"] in inferred]
    # 只用「最小剩余时间 <= 60s」的市场（说明我们监控到了接近结算的状态）
    reliable_markets = {mid for mid, d in inferred.items() if d["final_t"] <= 60}
    reliable = [s for s in matched if s["market"] in reliable_markets]

    def acc(sigs):
        if not sigs:
            return 0, 0, 0.0
        c = sum(1 for s in sigs if s["dir"] == inferred[s["market"]]["direction"])
        return c, len(sigs), c / len(sigs) * 100

    print("\n" + "=" * 65)
    print("信号真实准确率验证报告")
    print("=" * 65)

    # 已知结算核对
    known = {
        "1966341": "DOWN", "1971686": "DOWN", "1972047": "UP",
        "1977777": "UP",   "1978145": "UP",   "1980957": "UP",
        "1981305": "UP",   "1987938": "UP",   "1990041": "UP",
    }
    ok = sum(1 for mid, d in known.items()
             if mid in inferred and inferred[mid]["direction"] == d)
    print(f"\nDIAG 推断 vs 已知结算核对: {ok}/{len(known)} 正确")

    c, t, pct = acc(reliable)
    base_up = sum(1 for s in reliable if inferred[s["market"]]["direction"] == "UP")
    print(f"\n可用样本(T<=60s): {t} 个信号, {len(reliable_markets)} 个市场")
    print(f"整体信号准确率: {c}/{t} = {pct:.1f}%")
    print(f"基准概率(盲猜UP): {base_up}/{t} = {base_up/t*100:.1f}%  贡献={pct-base_up/t*100:+.1f}pp")

    # 方向分解
    print("\n--- 方向 ---")
    for d in ["UP", "DOWN"]:
        sigs = [s for s in reliable if s["dir"] == d]
        c2, t2, pct2 = acc(sigs)
        base2 = sum(1 for s in sigs if inferred[s["market"]]["direction"] == d)
        if t2:
            print(f"  {d}: {c2}/{t2} = {pct2:.1f}%  基准={base2/t2*100:.1f}%  贡献={pct2-base2/t2*100:+.1f}pp")

    # edge 段
    print("\n--- edge 段 ---")
    for label, lo, hi in [("<0.10", 0, 0.10), ("0.10-0.15", 0.10, 0.15),
                           ("0.15-0.20", 0.15, 0.20), ("0.20-0.30", 0.20, 0.30), (">0.30", 0.30, 99)]:
        sigs = [s for s in reliable if lo <= s["edge"] < hi]
        c2, t2, pct2 = acc(sigs)
        if t2:
            print(f"  {label:12}: {c2}/{t2} = {pct2:.1f}%")

    # conf 段
    print("\n--- conf 段 ---")
    for label, lo, hi in [("<0.40", 0, 0.40), ("0.40-0.70", 0.40, 0.70),
                           ("0.70-1.00", 0.70, 1.00), (">1.00", 1.00, 99)]:
        sigs = [s for s in reliable if lo <= s["conf"] < hi]
        c2, t2, pct2 = acc(sigs)
        if t2:
            print(f"  {label:12}: {c2}/{t2} = {pct2:.1f}%")

    # 逆势 vs 顺势
    print("\n--- 模型与市场方向一致性 ---")
    with_mkt = [s for s in reliable if
                (s["fv_up"] >= s["mid"] and s["dir"] == "UP") or
                (s["fv_up"] < s["mid"] and s["dir"] == "DOWN")]
    against_mkt = [s for s in reliable if s not in set(id(x) for x in with_mkt)]
    against_mkt = [s for s in reliable if not (
        (s["fv_up"] >= s["mid"] and s["dir"] == "UP") or
        (s["fv_up"] < s["mid"] and s["dir"] == "DOWN"))]
    c2, t2, pct2 = acc(with_mkt)
    if t2:
        print(f"  fv_up 与 mid 方向一致: {c2}/{t2} = {pct2:.1f}%")
    c2, t2, pct2 = acc(against_mkt)
    if t2:
        print(f"  fv_up 与 mid 方向相反(逆市场): {c2}/{t2} = {pct2:.1f}%")

    # BTC 实际变动幅度分组
    print("\n--- BTC 窗口实际变动幅度 ---")
    for label, lo, hi in [("<0.03%", 0, 0.03), ("0.03-0.05%", 0.03, 0.05),
                           ("0.05-0.10%", 0.05, 0.10), ("0.10-0.20%", 0.10, 0.20), (">0.20%", 0.20, 99)]:
        sigs = [s for s in reliable if lo <= abs(inferred[s["market"]]["chg_pct"]) < hi]
        c2, t2, pct2 = acc(sigs)
        if t2:
            avg_chg = sum(abs(inferred[s["market"]]["chg_pct"]) for s in sigs) / t2
            print(f"  {label:12}: {c2}/{t2} = {pct2:.1f}%  avg_move={avg_chg:.3f}%")

    # 市场维度明细（只显示有 5+ 信号的）
    print("\n--- 各市场明细（信号>=3个）---")
    by_market = defaultdict(list)
    for s in reliable:
        by_market[s["market"]].append(s)
    print(f"  {'市场':12} {'结算':5} {'BTC变动':9} {'信号数':5} {'UP':4} {'DWN':4} {'准确率'}")
    for mid, sigs in sorted(by_market.items(), key=lambda x: -len(x[1])):
        if len(sigs) < 3:
            continue
        actual = inferred[mid]["direction"]
        c2, t2, pct2 = acc(sigs)
        up_n = sum(1 for s in sigs if s["dir"] == "UP")
        dn_n = t2 - up_n
        chg = inferred[mid]["chg_pct"]
        print(f"  {mid[:12]} {actual:5} {chg:+.3f}%   {t2:5}  {up_n:3}  {dn_n:4}   {pct2:.0f}%")


def main():
    signals, inferred, market_info = parse_log()
    report(signals, inferred)


if __name__ == "__main__":
    main()
