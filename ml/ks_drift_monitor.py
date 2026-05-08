"""KS 漂移检测 — 比较两天 OB 数据的特征分布，触发 LSTM retrain 决策

用法：python ks_drift_monitor.py <baseline_npz> <current_npz>
返回每个特征的 KS 统计量 + p-value，红/黄/绿建议。

阈值（per-feature）：
  KS < 0.05 → 分布稳定（绿）
  0.05 - 0.10 → 轻微漂移（黄，监控）
  > 0.10 → 显著漂移（红，建议 retrain）

聚合判定：
  如果 ≥ 3 个特征红 → 必须 retrain
  如果 ≥ 5 个特征黄 → 计划 retrain
  否则 → 维持现模型
"""
import sys
import json
import numpy as np
from scipy.stats import ks_2samp


META = 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_meta.json'


def load_features(npz_path: str) -> np.ndarray:
    """加载 (n, lookback, 8) 特征数据，flatten 到 (n*lookback, 8)。"""
    data = np.load(npz_path)
    X = data['X']
    return X.reshape(-1, X.shape[-1]), data['y']


def main():
    if len(sys.argv) < 3:
        print("用法: python ks_drift_monitor.py <baseline.npz> <current.npz>")
        print("\n示例: 对比 May07 训练分布 vs May08 实盘分布")
        sys.exit(1)

    baseline_path, current_path = sys.argv[1], sys.argv[2]
    print("=" * 70)
    print("KS 漂移检测")
    print("=" * 70)
    print(f"Baseline: {baseline_path}")
    print(f"Current:  {current_path}")

    meta = json.load(open(META))
    feat_names = meta['features']

    X_base, y_base = load_features(baseline_path)
    X_curr, y_curr = load_features(current_path)

    print(f"\n样本: baseline={X_base.shape[0]:,} ticks  current={X_curr.shape[0]:,} ticks")
    print(f"标签平衡: baseline UP={int(y_base.sum())}/{len(y_base)}  current UP={int(y_curr.sum())}/{len(y_curr)}")

    print(f"\n{'Feature':<18} {'KS':>8} {'p-value':>10} {'状态':<20}")
    print("-" * 60)

    n_red = 0
    n_yellow = 0
    n_green = 0
    summary = {}
    for i, name in enumerate(feat_names):
        ks, pval = ks_2samp(X_base[:, i], X_curr[:, i])
        if ks < 0.05:
            verdict = "[绿] 稳定"
            n_green += 1
        elif ks < 0.10:
            verdict = "[黄] 轻微漂移"
            n_yellow += 1
        else:
            verdict = "[红] 显著漂移"
            n_red += 1
        print(f"{name:<18} {ks:>8.4f} {pval:>10.2e} {verdict:<20}")
        summary[name] = {"ks": float(ks), "p": float(pval), "verdict": verdict}

    # 标签分布也检查（防 base rate 漂移）
    y_ks, y_pval = ks_2samp(y_base.astype(float), y_curr.astype(float))
    print("-" * 60)
    print(f"{'(label)':<18} {y_ks:>8.4f} {y_pval:>10.2e}")

    print("\n" + "=" * 70)
    print(f"汇总: 绿={n_green}  黄={n_yellow}  红={n_red}")
    print("=" * 70)

    if n_red >= 3:
        verdict = "[ACTION] 必须 retrain — 多特征显著漂移，模型分布假设已破"
    elif n_yellow >= 5:
        verdict = "[WATCH] 计划 retrain — 多特征轻微漂移积累"
    elif n_red >= 1:
        verdict = "[CAUTION] 单点漂移 — 监控该特征 1-2 天，加 KS 告警"
    else:
        verdict = "[OK] 分布稳定 — 维持现模型"
    print(verdict)

    return summary


if __name__ == '__main__':
    main()
