"""
信号校准分析脚本

解析 system.log，提取所有信号（含置信度/共识过滤拦截的）+ 实际结算方向，
分析不同 conf 区间的方向准确率，指导参数调整。

用法:
  python -m tests.analyze_signal_calibration
  python -m tests.analyze_signal_calibration --log logs/system.log
"""

import argparse
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional


# ──────────────────────────────────────────────────────────────────────────────
# 数据结构
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class MarketWindow:
    market_id: str
    open_price: float
    open_ts: str = ""
    close_price: Optional[float] = None  # 下一窗口开盘价 = 本窗口结算价
    settlement: Optional[str] = None     # "UP" / "DOWN" / "DRAW"

    # 信号列表（每次通过 edge 阈值触发）
    signals: list = field(default_factory=list)


@dataclass
class RawSignal:
    ts: str
    market_id: str
    direction: str          # "UP" / "DOWN"
    edge: float
    conf: float
    fv_up: float
    mid: float
    disp_pct: float
    strategy: str           # "lag" / "mean_reversion" / "fallback" / ""
    phase: str
    t_remaining: float
    # 过滤结果
    blocked_by: str         # "" / "置信度" / "共识_lag" / "共识_mr" / "确认周期" / "cl偏差"
    # 结算结果（填充后）
    settlement: Optional[str] = None   # "UP" / "DOWN" / "DRAW"
    correct: Optional[bool] = None


# ──────────────────────────────────────────────────────────────────────────────
# 正则
# ──────────────────────────────────────────────────────────────────────────────

RE_OPEN = re.compile(
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*开盘价锁定\(CL\): (\d+) \$([0-9.]+)"
)
RE_SIGNAL = re.compile(
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*信号 (UP|DOWN) edge=([0-9.]+) conf=([0-9.]+) "
    r"fv_up=([0-9.]+) mid=([0-9.]+) disp=([0-9.]+)% 市场=([0-9A-Za-z]+)"
)
RE_ENTRY = re.compile(
    r"入场信号 (UP|DOWN).*strategy=(\w+) phase=(\w+) T=([0-9.]+)s"
)
RE_BLOCKED_CONF = re.compile(
    r"置信度不足: (UP|DOWN) conf=([0-9.]+)"
)
RE_BLOCKED_CONSENSUS = re.compile(
    r"共识过滤\((\w+)\): (UP|DOWN) mid=([0-9.]+) edge=([0-9.]+)"
)
RE_BLOCKED_CONFIRM = re.compile(
    r"信号未确认: (UP|DOWN) 计数=(\d+)/(\d+)"
)
RE_BLOCKED_CL = re.compile(
    r"Chainlink 止损|Chainlink 方向相悖|CL 偏差超限"
)
RE_DIAG = re.compile(
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}).*\[DIAG\] phase=(\w+) T=([0-9.]+)s.*"
    r"市场=([0-9A-Za-z]+)"
)
RE_WINDOW_LINE = re.compile(
    r"当前窗口市场: (\d+) 剩余(\d+)s 开盘价=\$([0-9.]+)"
)


# ──────────────────────────────────────────────────────────────────────────────
# 解析
# ──────────────────────────────────────────────────────────────────────────────

def parse_log(path: str) -> tuple[list[MarketWindow], list[RawSignal]]:
    windows: dict[str, MarketWindow] = {}   # market_id → window
    window_order: list[str] = []            # 按出现顺序
    signals: list[RawSignal] = []

    # 状态机：追踪当前信号行 + 后续过滤行
    pending_signal: Optional[RawSignal] = None

    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()

    for line in lines:
        # 开盘价锁定 → 新窗口
        m = RE_OPEN.search(line)
        if m:
            ts, market_id, price_str = m.group(1), m.group(2), m.group(3)
            price = float(price_str)
            w = MarketWindow(market_id=market_id, open_price=price, open_ts=ts)
            windows[market_id] = w
            window_order.append(market_id)
            # 同时填充上一个窗口的 close_price（如果开盘价不同）
            # 上一窗口的结算价 = 本窗口开盘价（通过 Chainlink 确定）
            continue

        # "信号 UP/DOWN" — 通过 edge 阈值，进入过滤链
        m = RE_SIGNAL.search(line)
        if m:
            ts = m.group(1)
            direction = m.group(2)
            edge = float(m.group(3))
            conf = float(m.group(4))
            fv_up = float(m.group(5))
            mid = float(m.group(6))
            disp = float(m.group(7))
            market_id_short = m.group(8)

            # 找完整 market_id（通过前缀匹配）
            full_id = None
            for mid_full in reversed(window_order):
                if mid_full.startswith(market_id_short) or market_id_short in mid_full:
                    full_id = mid_full
                    break
            if full_id is None:
                full_id = market_id_short

            sig = RawSignal(
                ts=ts,
                market_id=full_id,
                direction=direction,
                edge=edge,
                conf=conf,
                fv_up=fv_up,
                mid=mid,
                disp_pct=disp,
                strategy="",
                phase="",
                t_remaining=0,
                blocked_by="",
            )
            pending_signal = sig
            signals.append(sig)
            if full_id in windows:
                windows[full_id].signals.append(sig)
            continue

        # "入场信号" — 信号通过所有过滤（记录 strategy/phase/T）
        m = RE_ENTRY.search(line)
        if m and pending_signal:
            pending_signal.strategy = m.group(2)
            pending_signal.phase = m.group(3)
            pending_signal.t_remaining = float(m.group(4))
            pending_signal = None
            continue

        # 置信度不足
        m = RE_BLOCKED_CONF.search(line)
        if m and pending_signal:
            pending_signal.blocked_by = "置信度"
            pending_signal.conf = float(m.group(2))
            pending_signal = None
            continue

        # 共识过滤
        m = RE_BLOCKED_CONSENSUS.search(line)
        if m and pending_signal:
            label = m.group(1)
            if "lag" in label:
                pending_signal.blocked_by = "共识_lag"
            else:
                pending_signal.blocked_by = "共识_mr"
            pending_signal = None
            continue

        # 信号未确认
        m = RE_BLOCKED_CONFIRM.search(line)
        if m and pending_signal:
            pending_signal.blocked_by = "确认周期"
            pending_signal = None
            continue

        # 通过所有检查（">>> FAK" 或 ">>> GTC"）
        if (">>> FAK" in line or ">>> GTC" in line) and pending_signal:
            pending_signal.blocked_by = ""
            pending_signal = None
            continue

    # ── 填充结算方向 ──
    # 利用窗口的开盘价序列推算结算价
    # 每个窗口的结算价 = 下一个窗口的开盘价
    for i, mid in enumerate(window_order):
        w = windows[mid]
        # 从日志中找最接近的下一窗口开盘价
        # 如果下一窗口存在
        if i + 1 < len(window_order):
            next_id = window_order[i + 1]
            next_w = windows[next_id]
            # 用下一窗口的开盘价作为结算价（近似）
            close = next_w.open_price
        else:
            close = None

        if close is not None:
            w.close_price = close
            diff = close - w.open_price
            if abs(diff) < 0.50:  # $0.5 以内视为平局
                w.settlement = "DRAW"
            elif diff > 0:
                w.settlement = "UP"
            else:
                w.settlement = "DOWN"

        # 填充该窗口内所有信号的结算结果
        for sig in w.signals:
            sig.settlement = w.settlement
            if w.settlement is not None and w.settlement != "DRAW":
                sig.correct = (sig.direction == w.settlement)

    return list(windows.values()), signals


# ──────────────────────────────────────────────────────────────────────────────
# 分析报告
# ──────────────────────────────────────────────────────────────────────────────

def analyze(windows: list[MarketWindow], signals: list[RawSignal]) -> None:
    print("\n" + "=" * 70)
    print("信号校准分析报告")
    print("=" * 70)

    # 过滤掉 DRAW 和无结算数据的信号
    valid = [s for s in signals if s.correct is not None]

    print(f"\n总市场窗口: {len(windows)}")
    settled = [w for w in windows if w.settlement is not None]
    print(f"已结算窗口: {len(settled)} (UP={sum(1 for w in settled if w.settlement=='UP')}, "
          f"DOWN={sum(1 for w in settled if w.settlement=='DOWN')}, "
          f"DRAW={sum(1 for w in settled if w.settlement=='DRAW')})")
    print(f"有效信号总数: {len(valid)} (已结算且非平局)")

    if not valid:
        print("没有足够数据进行分析。")
        return

    # ── 1. 按 conf 区间分析准确率 ──────────────────────────────────────────
    print("\n─── 1. 按置信度区间 (conf) 分析 ───")
    print(f"{'区间':<14} {'信号数':>6} {'正确':>6} {'准确率':>8} {'拦截数':>8} {'主要拦截原因'}")
    print("-" * 70)

    bands = [
        (0.0,  0.20, "0.00-0.20"),
        (0.20, 0.30, "0.20-0.30"),
        (0.30, 0.40, "0.30-0.40"),
        (0.40, 0.50, "0.40-0.50"),
        (0.50, 0.60, "0.50-0.60"),
        (0.60, 0.75, "0.60-0.75"),
        (0.75, 1.01, "0.75-1.00"),
    ]
    for lo, hi, label in bands:
        band_sigs = [s for s in valid if lo <= s.conf < hi]
        if not band_sigs:
            continue
        correct = sum(1 for s in band_sigs if s.correct)
        blocked = sum(1 for s in band_sigs if s.blocked_by)
        reasons = defaultdict(int)
        for s in band_sigs:
            if s.blocked_by:
                reasons[s.blocked_by] += 1
        top_reason = max(reasons, key=reasons.get) if reasons else "-"
        pct = correct / len(band_sigs)
        print(f"{label:<14} {len(band_sigs):>6} {correct:>6} {pct:>8.1%} "
              f"{blocked:>8}   {top_reason}")

    # ── 2. 已入场 vs 被拦截 对比 ────────────────────────────────────────────
    print("\n─── 2. 已入场 vs 被拦截对比 ───")
    entered = [s for s in valid if not s.blocked_by]
    blocked_conf = [s for s in valid if s.blocked_by == "置信度"]
    blocked_consensus = [s for s in valid if s.blocked_by in ("共识_lag", "共识_mr")]
    blocked_other = [s for s in valid if s.blocked_by and s.blocked_by not in ("置信度", "共识_lag", "共识_mr")]

    def pct_str(lst):
        if not lst:
            return "N/A (0笔)"
        c = sum(1 for s in lst if s.correct)
        return f"{c/len(lst):.1%} ({c}/{len(lst)}笔)"

    print(f"  已入场(通过所有过滤):   {pct_str(entered)}")
    print(f"  拦截-置信度不足:        {pct_str(blocked_conf)}")
    print(f"  拦截-共识_lag反向:      {pct_str([s for s in valid if s.blocked_by=='共识_lag'])}")
    print(f"  拦截-共识_mr反向:       {pct_str([s for s in valid if s.blocked_by=='共识_mr'])}")
    print(f"  拦截-其他:              {pct_str(blocked_other)}")

    # ── 3. 置信度拦截信号详细 ───────────────────────────────────────────────
    if blocked_conf:
        print("\n─── 3. 被「置信度不足」拦截的信号详情 ───")
        print(f"{'时间':<20} {'方向':<6} {'conf':>6} {'edge':>7} {'策略':<16} {'结算':<6} {'正确?'}")
        print("-" * 70)
        for s in sorted(blocked_conf, key=lambda x: x.conf):
            print(f"{s.ts:<20} {s.direction:<6} {s.conf:>6.3f} {s.edge:>7.4f} "
                  f"{s.strategy or '(pre-filter)':<16} {s.settlement or '?':<6} "
                  f"{'Y' if s.correct else 'N' if s.correct is False else '?'}")

    # ── 4. 按 strategy × blocked 分析 ──────────────────────────────────────
    print("\n─── 4. 按策略类型分析 ───")
    strategies = sorted(set(s.strategy or "unknown" for s in valid))
    for strat in strategies:
        strat_sigs = [s for s in valid if (s.strategy or "unknown") == strat]
        if not strat_sigs:
            continue
        entered_s = [s for s in strat_sigs if not s.blocked_by]
        blocked_s = [s for s in strat_sigs if s.blocked_by]
        print(f"  [{strat or 'pre-filter'}] 总{len(strat_sigs)}笔: "
              f"入场{pct_str(entered_s)} | 被拦{pct_str(blocked_s)}")

    # ── 5. 建议 ────────────────────────────────────────────────────────────
    print("\n─── 5. 参数调整建议 ───")
    # 置信度建议
    if blocked_conf:
        conf_acc = sum(1 for s in blocked_conf if s.correct) / len(blocked_conf)
        if conf_acc > 0.55:
            # 找出最低的能保持>55%的 conf 值
            for threshold in [0.30, 0.35, 0.40, 0.45, 0.50]:
                above = [s for s in valid if s.conf >= threshold and not s.blocked_by in ("共识_lag", "共识_mr")]
                if above:
                    acc = sum(1 for s in above if s.correct) / len(above)
                    if acc > 0.55:
                        print(f"  [YES] 置信度阈值可降低至 {threshold:.2f}（conf>={threshold}的信号准确率={acc:.1%}）")
                        break
        else:
            print(f"  [NO] 置信度拦截信号准确率仅 {conf_acc:.1%}，保持当前 0.60 阈值")

    # 共识过滤建议
    lag_oppose = [s for s in valid if s.blocked_by == "共识_lag"]
    if lag_oppose:
        lag_acc = sum(1 for s in lag_oppose if s.correct) / len(lag_oppose)
        if lag_acc > 0.55:
            print(f"  [YES] lag反向共识过滤可适当放宽（被拦信号准确率={lag_acc:.1%}）")
        else:
            print(f"  [NO] lag反向共识过滤有效（被拦信号准确率={lag_acc:.1%}，维持当前过滤）")

    mr_oppose = [s for s in valid if s.blocked_by == "共识_mr"]
    if mr_oppose:
        mr_acc = sum(1 for s in mr_oppose if s.correct) / len(mr_oppose)
        if mr_acc > 0.55:
            print(f"  [YES] mr反向共识过滤可适当放宽（被拦信号准确率={mr_acc:.1%}）")
        else:
            print(f"  [NO] mr反向共识过滤有效（被拦信号准确率={mr_acc:.1%}，维持当前过滤）")

    print()


# ──────────────────────────────────────────────────────────────────────────────
# 主入口
# ──────────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="信号校准分析")
    parser.add_argument("--log", default="logs/system.log", help="日志路径")
    args = parser.parse_args()

    print(f"解析日志: {args.log}")
    windows, signals = parse_log(args.log)
    analyze(windows, signals)


if __name__ == "__main__":
    main()
