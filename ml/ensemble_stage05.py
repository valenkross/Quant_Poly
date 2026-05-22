"""Ensemble 阶段 0.5：测试 consensus gate 在 val data 上的效果

复用 stage0 的模型加载和数据提取，但聚焦：
  - 用 top-3 最近模型 (5-20, 5-21, 5-22) 投票
  - 计算 N=3 全部一致 / N-1=2 一致 / 分歧 三类样本的 WR
  - 评估 consensus gate 是否真的提升被通过样本的 WR
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import torch
from sklearn.metrics import roc_auc_score, accuracy_score

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Reuse stage 0 helpers
from ml.ensemble_stage0 import load_model, predict_with_T, resolve_sqlite
from infra.rolling_retrain import extract_with_timestamps


def main():
    # Top-3 最近模型（排除弱的 5-18, 5-19）
    versions = ["2026-05-20", "2026-05-21", "2026-05-22"]
    val_date = "2026-05-21"

    print(f"# 加载 top-3 模型: {versions}")
    models = {}
    for v in versions:
        r = load_model(v)
        if r is None:
            print(f"  ❌ 缺失 {v}")
            return 1
        models[v] = r

    print(f"\n# 提取 val 数据 ({val_date})")
    val_path = resolve_sqlite(val_date)
    X_val, y_val, _, _ = extract_with_timestamps(val_path)
    print(f"  X={X_val.shape}, base_rate={y_val.mean()*100:.1f}% UP")

    # 每个模型预测
    preds = {}
    for v, (model, scaler, meta) in models.items():
        T = meta.get("temperature", 1.0)
        preds[v] = predict_with_T(model, scaler, X_val, T)

    # 计算每个样本的方向投票
    primary = preds["2026-05-22"]  # 最新模型作为主信号
    primary_dir = (primary > 0.5).astype(int)  # 1=UP, 0=DOWN

    # 每个模型方向
    dirs = np.array([(preds[v] > 0.5).astype(int) for v in versions])  # (3, N)
    # consensus: 3 个方向相同的样本数
    n_up_votes = dirs.sum(axis=0)  # (N,) 取值 0-3
    consensus_3_up = (n_up_votes == 3)
    consensus_3_down = (n_up_votes == 0)
    consensus_3 = consensus_3_up | consensus_3_down  # 3/3 一致
    consensus_2 = ((n_up_votes == 2) | (n_up_votes == 1))  # 2/3 一致（分歧）

    n_total = len(y_val)
    n_cons3 = consensus_3.sum()
    n_cons2 = consensus_2.sum()
    print(f"\n# 样本分布")
    print(f"  3/3 一致:  {n_cons3} ({n_cons3/n_total*100:.1f}%)")
    print(f"  2/3 一致:  {n_cons2} ({n_cons2/n_total*100:.1f}%)")

    # primary 模型在不同 consensus 段的表现
    def acc_at(mask: np.ndarray) -> tuple:
        if mask.sum() == 0:
            return 0, 0.0
        n = int(mask.sum())
        p = primary[mask]
        y = y_val[mask]
        # 二元决策：p > 0.5 即 UP
        pred = (p > 0.5).astype(int)
        acc = (pred == y).mean()
        return n, acc

    n_all, acc_all = acc_at(np.ones(n_total, dtype=bool))
    n_3, acc_3 = acc_at(consensus_3)
    n_2, acc_2 = acc_at(consensus_2)
    print(f"\n# Primary (v_2026-05-22) 在不同 consensus 段的准确率")
    print(f"  全部样本    n={n_all}  acc={acc_all*100:.1f}%")
    print(f"  3/3 一致    n={n_3}  acc={acc_3*100:.1f}%  ← consensus gate 通过的样本")
    print(f"  2/3 一致    n={n_2}  acc={acc_2*100:.1f}%  ← consensus gate 拦截的样本")

    delta = (acc_3 - acc_all) * 100
    if delta > 2:
        print(f"\n  🟢 consensus gate 提升准确率 +{delta:.1f}pp  → D1 值得做")
    elif delta > 0:
        print(f"\n  🟡 consensus gate 微弱提升 +{delta:.1f}pp  → 边界")
    else:
        print(f"\n  🔴 consensus gate 没用 (Δ={delta:+.1f}pp)  → 不要做 D1")

    # 按 primary 置信度分桶 vs consensus 联合
    print(f"\n# Primary conf 分桶 × consensus 联合分析")
    print(f"{'thr':>6} {'all_n':>6} {'all_acc':>8} {'cons_n':>7} {'cons_acc':>9} {'delta':>7}")
    for thr in (0.55, 0.60, 0.65, 0.70, 0.75, 0.80):
        # primary conf = max(p, 1-p) 或这里直接 p_up>thr 的 UP 信号
        primary_conf = np.where(primary > 0.5, primary, 1 - primary)
        bucket = primary_conf >= thr
        b_n, b_acc = acc_at(bucket)
        bc = bucket & consensus_3
        bc_n, bc_acc = acc_at(bc)
        d = (bc_acc - b_acc) * 100 if b_n > 0 and bc_n > 0 else 0
        print(f"  {thr:.2f}  {b_n:6d}  {b_acc*100:6.1f}%   {bc_n:6d}   {bc_acc*100:6.1f}%   {d:+5.1f}pp")

    # AUC 对比：3 模型平均 vs primary
    p_logit = np.clip(np.array([preds[v] for v in versions]), 1e-6, 1 - 1e-6)
    logit_avg = np.log(p_logit / (1 - p_logit)).mean(axis=0)
    p_ens3 = 1.0 / (1.0 + np.exp(-logit_avg))
    auc_primary = roc_auc_score(y_val, primary)
    auc_ens3 = roc_auc_score(y_val, p_ens3)
    print(f"\n# AUC 对比 (top-3)")
    print(f"  primary (v_2026-05-22)  AUC = {auc_primary:.4f}")
    print(f"  top-3 log-odds mean     AUC = {auc_ens3:.4f}  (Δ={auc_ens3-auc_primary:+.4f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
