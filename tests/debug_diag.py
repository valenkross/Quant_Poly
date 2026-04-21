"""调试 DIAG 推断方法"""
import re
from collections import defaultdict

LOG_PATH = "logs/system.log"

known = {
    "1966341": "DOWN", "1971686": "DOWN", "1972047": "UP",
    "1977777": "UP",   "1978145": "UP",   "1980957": "UP",
    "1981305": "UP",   "1987938": "UP",   "1990041": "UP",
}

with open(LOG_PATH, encoding="utf-8", errors="replace") as f:
    content = f.read()

# 从「当前窗口」行找开盘价和最小剩余时间
window_pat = re.compile(
    r"\u5f53\u524d\u7a97\u53e3\u5e02\u573a: (\w+) \u5269\u4f59(\d+)s "
    r"\u5f00\u76d8\u4ef7=\$([\d,]+\.\d+)"
)
open_prices = {}
for m in window_pat.finditer(content):
    mid, rem, op = m.group(1), int(m.group(2)), float(m.group(3).replace(",", ""))
    if op > 0:
        if mid not in open_prices or rem < open_prices[mid]["min_rem"]:
            open_prices[mid] = {"open": op, "min_rem": rem}

print("已知结算市场的开盘价:")
for mid in known:
    info = open_prices.get(mid, {})
    print(f"  {mid}: open={info.get('open','?')}  min_rem={info.get('min_rem','?')}s  实际={known[mid]}")

# DIAG 行 (不含市场ID)
diag_pat = re.compile(
    r"\[DIAG\] phase=(\w+) T=([\d.]+)s.*?"
    r"start=\$([\d,]+\.\d+) BTC=\$([\d,]+\.\d+)"
)

op_to_mid = {round(v["open"], 2): k for k, v in open_prices.items() if k in known}
diag_by_mid = defaultdict(list)
for m in diag_pat.finditer(content):
    op_key = round(float(m.group(3).replace(",", "")), 2)
    mid = op_to_mid.get(op_key)
    if mid:
        diag_by_mid[mid].append({
            "t": float(m.group(2)),
            "btc": float(m.group(4).replace(",", "")),
            "phase": m.group(1),
        })

print("\nDIAG 最终状态:")
for mid in known:
    entries = diag_by_mid.get(mid, [])
    if not entries:
        print(f"  {mid}: 无DIAG")
        continue
    last = min(entries, key=lambda x: x["t"])
    op = open_prices[mid]["open"]
    inferred = "UP" if last["btc"] >= op else "DOWN"
    ok = "OK" if inferred == known[mid] else "WRONG"
    chg = (last["btc"] - op) / op * 100
    print(
        f"  {mid}: {len(entries)}条 最小T={last['t']:.0f}s "
        f"BTC={last['btc']:.2f} open={op:.2f} chg={chg:+.3f}% "
        f"推断={inferred} 实际={known[mid]} [{ok}]"
    )

# 找自动结算行拿到真实结算价
print("\n实际结算行:")
settle_pat = re.compile(
    r"\u81ea\u52a8\u7ed3\u7b97: \u5e02\u573a=(\w+) "
    r"\u5f00\u76d8\u4ef7=\$([\d,]+\.\d+) "
    r"\u7ed3\u7b97\u4ef7=\$([\d,]+\.\d+)"
)
for m in settle_pat.finditer(content):
    mid = m.group(1)
    if mid in known:
        op = float(m.group(2).replace(",", ""))
        sp = float(m.group(3).replace(",", ""))
        chg = (sp - op) / op * 100
        print(f"  {mid}: open={op:.2f} settle={sp:.2f} chg={chg:+.3f}% -> {known[mid]}")
