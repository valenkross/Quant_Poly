#!/usr/bin/env python3
"""结算对账/纠正: 用Gamma官方结果重核lag_sniper每一单, 纠正记反的记账。

用法:
  python3 reconcile_settlements.py           # dry-run: 只报告偏差, 不改文件(日常cron安全模式)
  python3 reconcile_settlements.py --apply    # 纠正模式: 改trades.csv记反的行(仅在进程停止时用)

纠正规则(记反的单, 系统WIN实为LOSS 或 反之):
  - outcome列 → 官方结果对应的 WIN/LOSS
  - amount_usdc(兑现) → 赢=shares, 输=0
  - pnl → 赢=shares-cost, 输=-cost   (真实兑现, 不含建模费, 与链上真金一致)
原子写: 写tmp再rename, 只在进程停止时--apply(防与实盘append竞态)。
"""
import csv, json, sys, os, time, urllib.request

TRADES = "/home/ubuntu/Quant_Poly/logs/trades.csv"
GAMMA = "https://gamma-api.polymarket.com"
APPLY = "--apply" in sys.argv

def gamma_outcome(mid):
    try:
        req = urllib.request.Request(f"{GAMMA}/markets/{mid}", headers={"User-Agent": "reconcile"})
        with urllib.request.urlopen(req, timeout=10) as r:
            m = json.load(r)
        if not m.get("closed", False):
            return None
        p = m.get("outcomePrices")
        if isinstance(p, str):
            p = json.loads(p)
        if not p or len(p) < 2:
            return None
        pu, pd = float(p[0]), float(p[1])
        if pu > 0.5 and pd < 0.5: return "UP"
        if pd > 0.5 and pu < 0.5: return "DOWN"
        return None
    except Exception:
        return None

# 读全部行(保序), 建 lag_sniper BUY 成本索引
rows = []
with open(TRADES) as f:
    reader = csv.reader(f)
    header = next(reader)
    rows.append(header)
    body = list(reader)

cost_of = {}   # market_id -> (cost, shares)
for r in body:
    if len(r) >= 11 and r[10] == "lag_sniper" and r[4] == "BUY":
        cost_of[r[1]] = (float(r[7]), float(r[5]))

# 逐 SETTLE 核对
corrections = []
for idx, r in enumerate(body):
    if len(r) < 11 or r[10] != "lag_sniper" or r[4] != "SETTLE":
        continue
    mid, slug, mydir, rec_outcome = r[1], r[2], r[3], r[9]
    official = gamma_outcome(mid)
    time.sleep(0.15)
    if official is None:
        continue  # 未结算/查不到, 跳过(不动)
    true_won = (mydir == official)
    rec_won = (rec_outcome == "WIN")
    if true_won == rec_won:
        continue  # 记账正确
    # 记反 → 纠正
    cost, shares = cost_of.get(mid, (float(r[7]) if r[7] else 5.0, float(r[5])))
    if true_won:
        new_outcome, new_amt, new_pnl = "WIN", shares, shares - cost
    else:
        new_outcome, new_amt, new_pnl = "LOSS", 0.0, -cost
    corrections.append({
        "row_idx": idx, "slug": slug, "mydir": mydir, "official": official,
        "old_outcome": rec_outcome, "old_pnl": float(r[8]),
        "new_outcome": new_outcome, "new_pnl": new_pnl,
    })
    if APPLY:
        # 字段索引(0基): 7=amount_usdc(兑现), 8=pnl, 9=outcome
        # 7-19修: 原误把pnl(r[8])写成兑现额且漏设amount_usdc(r[7]), 致纠正的亏损pnl=0
        r[7] = f"{new_amt:.4f}"   # 兑现额: 赢=shares, 输=0
        r[8] = f"{new_pnl:.4f}"   # pnl: 赢=shares-cost, 输=-cost
        r[9] = new_outcome

# 报告
print(f"=== 结算对账 ({'APPLY纠正' if APPLY else 'DRY-RUN只报告'}) ===")
print(f"记反单数: {len(corrections)}")
old_sum = sum(c['old_pnl'] for c in corrections)
new_sum = sum(c['new_pnl'] for c in corrections)
for c in corrections:
    print(f"  {c['slug'][-20:]}  我={c['mydir']} 官方={c['official']}  "
          f"{c['old_outcome']}({c['old_pnl']:+.2f}) → {c['new_outcome']}({c['new_pnl']:+.2f})")
print(f"P&L 修正: {old_sum:+.2f} → {new_sum:+.2f}  (净变化 {new_sum-old_sum:+.2f})")

if corrections and not APPLY:
    # cron 安全网: 发现记反(应为0, 因结算已修等Gamma到底) → 醒目告警供日志监控
    print(f"[ALERT] 结算对账发现 {len(corrections)} 单记反 — 结算修复可能回归, 需人工--apply纠正")

if APPLY and corrections:
    tmp = TRADES + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(body)
    os.replace(tmp, TRADES)
    print(f"[APPLY] 已原子写回 {TRADES} ({len(corrections)}行纠正)")
elif APPLY:
    print("[APPLY] 无需纠正")
else:
    print("(dry-run, 未改文件; --apply 生效纠正)")
