"""
模型横向对比报告

读取 logs/model_performance.jsonl，按模型分组统计胜率、样本数、平均 edge。
结算数据来自 Gamma API（延迟填入）或手动核对。

使用方法：
    python tests/validate_model_compare.py
"""

import json
import os
from collections import defaultdict

PERF_PATH = "logs/model_performance.jsonl"


def load_records():
    if not os.path.exists(PERF_PATH):
        print(f"文件不存在: {PERF_PATH}")
        return []
    records = []
    with open(PERF_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return records


def report(records):
    if not records:
        print("无记录")
        return

    by_model = defaultdict(list)
    for r in records:
        by_model[r["model_name"]].append(r)

    print("\n" + "=" * 65)
    print("信号模型横向对比报告")
    print("=" * 65)
    print(f"\n总记录: {len(records)} 条 / {len(by_model)} 个模型\n")

    header = f"  {'模型':<20} {'样本':>5} {'已结算':>6} {'胜率':>6} {'avg_edge':>9} {'avg_conf':>9}"
    print(header)
    print("  " + "-" * 60)

    rows = []
    for name, recs in by_model.items():
        settled = [r for r in recs if r.get("correct") is not None]
        if settled:
            winrate = sum(1 for r in settled if r["correct"]) / len(settled) * 100
        else:
            winrate = None
        avg_edge = sum(r["edge"] for r in recs) / len(recs)
        avg_conf = sum(r["confidence"] for r in recs) / len(recs)
        rows.append((name, len(recs), len(settled), winrate, avg_edge, avg_conf))

    rows.sort(key=lambda x: -(x[3] or -1))
    for name, total, settled, winrate, avg_edge, avg_conf in rows:
        wr_str = f"{winrate:.1f}%" if winrate is not None else "—"
        flag = ""
        if winrate is not None and settled >= 20:
            if winrate < 55:
                flag = " [WARN] 低于阈值"
            elif winrate > 68:
                flag = " [OK] 优秀"
        print(f"  {name:<20} {total:>5} {settled:>6} {wr_str:>6} {avg_edge:>9.4f} {avg_conf:>9.3f}{flag}")

    print("\n注：胜率 < 55% 且样本 >= 30 → 建议降权或停用")


if __name__ == "__main__":
    records = load_records()
    report(records)
