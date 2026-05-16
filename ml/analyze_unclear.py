"""Analyze why 76/141 decisions are UNCLEAR."""
import csv
from collections import Counter

rows = list(csv.DictReader(open("data/sim_hold_to_settlement.csv", encoding="utf-8")))
print(f"Total rows: {len(rows)}")

# Bucket by outcome
by_outcome = Counter(r["outcome"] for r in rows)
print(f"By outcome: {dict(by_outcome)}")

# UNCLEAR analysis: settle_mid distribution + hold_s
unclear = [r for r in rows if r["outcome"] == "UNCLEAR"]
decided = [r for r in rows if r["outcome"] in ("WIN", "LOSS")]

print(f"\n--- UNCLEAR breakdown ---")
mids = sorted(float(r["settle_mid"]) for r in unclear)
print(f"  settle_mid p10={mids[len(mids)//10]:.3f} p50={mids[len(mids)//2]:.3f} p90={mids[len(mids)*9//10]:.3f}")
holds = sorted(float(r["hold_s"]) for r in unclear)
print(f"  hold_s    p10={holds[len(holds)//10]:.0f}s p50={holds[len(holds)//2]:.0f}s p90={holds[len(holds)*9//10]:.0f}s")

print(f"\n--- DECIDED hold_s ---")
holds_d = sorted(float(r["hold_s"]) for r in decided)
print(f"  hold_s    p10={holds_d[len(holds_d)//10]:.0f}s p50={holds_d[len(holds_d)//2]:.0f}s p90={holds_d[len(holds_d)*9//10]:.0f}s")

# Bucket UNCLEAR hold_s
print(f"\n--- UNCLEAR by hold_s ---")
short = sum(1 for r in unclear if float(r["hold_s"]) < 60)
mid = sum(1 for r in unclear if 60 <= float(r["hold_s"]) < 300)
long_ = sum(1 for r in unclear if 300 <= float(r["hold_s"]) < 900)
xlong = sum(1 for r in unclear if float(r["hold_s"]) >= 900)
print(f"  <60s:    {short}  (market 早期，没拿到结算数据)")
print(f"  60-300s: {mid}   (5min market 中途 数据截断)")
print(f"  300-900s:{long_} (5-15min 期间)")
print(f"  >900s:   {xlong} (>15min)")

# 推测: 如果 settle_mid 偏离 0.5，未来可能 resolve
print(f"\n--- UNCLEAR 中 settle_mid 偏向 ---")
likely_down = sum(1 for r in unclear if float(r["settle_mid"]) > 0.50)
likely_up = sum(1 for r in unclear if float(r["settle_mid"]) < 0.50)
print(f"  settle_mid > 0.50 (DOWN 趋势): {likely_down}")
print(f"  settle_mid < 0.50 (UP 趋势):   {likely_up}")
print(f"  (因为决策都是 DOWN，>0.50 趋势=对我们有利)")

# 如果按 settle_mid 推测剩余:
unclear_winrate_proj = likely_down / len(unclear)
print(f"  → 若 UNCLEAR 按当前趋势结算，DOWN WR={unclear_winrate_proj*100:.1f}%")

# 联合统计：把 UNCLEAR 按 mid 推测加入
print(f"\n--- 推测加入 UNCLEAR 后 ---")
# 决定的: WIN=38, LOSS=27
# UNCLEAR 按 mid > 0.5 视为 WIN 概率高
proj_w = 38 + likely_down
proj_l = 27 + likely_up
proj_total = proj_w + proj_l
print(f"  projected WIN:  {proj_w}")
print(f"  projected LOSS: {proj_l}")
print(f"  projected WR:   {proj_w/proj_total*100:.1f}% ({proj_w}/{proj_total})")
