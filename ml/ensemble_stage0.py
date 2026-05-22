"""Ensemble 阶段 0：检查最近 N 个模型在同一 val set 上的多样性

判定标准：
  - 相关系数 > 0.9 → 模型 essentially 相同，ensemble 无效，建议放弃 A 路径
  - 相关系数 0.7-0.9 → ensemble 有空间
  - 相关系数 < 0.7 → ensemble 大概率有效

输出：
  - 每个模型的 AUC / acc / Brier
  - NxN 相关系数矩阵 (Pearson on p_up)
  - Disagreement rate (方向不一致的样本比例)
  - 简单均值 ensemble 的 AUC / acc 对比
"""
from __future__ import annotations

import json
import pickle
import sys
import warnings
import gzip
import shutil
from pathlib import Path

warnings.filterwarnings('ignore')

import numpy as np
import torch
import torch.nn as nn
from sklearn.metrics import roc_auc_score, accuracy_score, brier_score_loss

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 重用 rolling_retrain.py 的提取函数
from infra.rolling_retrain import extract_with_timestamps, OB_ARCHIVE, ML_DIR


class TradingLSTM(nn.Module):
    def __init__(self, input_size=8, hidden_size=48, num_layers=2, dropout=0.3):
        super().__init__()
        self.lstm = nn.LSTM(input_size, hidden_size, num_layers, dropout=dropout, batch_first=True)
        self.dropout = nn.Dropout(dropout)
        self.fc = nn.Linear(hidden_size, 1)

    def forward(self, x):
        out, _ = self.lstm(x)
        return torch.sigmoid(self.fc(self.dropout(out[:, -1, :]))).squeeze(-1)


def load_model(version: str) -> tuple:
    """返回 (model, scaler, meta) 或 None"""
    w_path = ML_DIR / f"lstm_v_{version}_weights.pt"
    s_path = ML_DIR / f"lstm_v_{version}_scaler.pkl"
    m_path = ML_DIR / f"lstm_v_{version}_meta.json"
    if not all(p.exists() for p in (w_path, s_path, m_path)):
        print(f"  ⚠️  {version} 缺失文件")
        return None
    with open(m_path, 'r') as f:
        meta = json.load(f)
    with open(s_path, 'rb') as f:
        scaler = pickle.load(f)
    model = TradingLSTM(input_size=meta['input_size'], hidden_size=meta['hidden_size'],
                        num_layers=meta['num_layers'])
    state = torch.load(str(w_path), map_location='cpu', weights_only=True)
    model.load_state_dict(state)
    model.eval()
    return model, scaler, meta


def predict_with_T(model, scaler, X: np.ndarray, T: float) -> np.ndarray:
    """跑推理，应用温度缩放"""
    X_scaled = scaler.transform(X.reshape(-1, X.shape[-1])).reshape(X.shape).astype(np.float32)
    with torch.no_grad():
        p = model(torch.FloatTensor(X_scaled)).numpy()
    if T != 1.0:
        p_clip = np.clip(p, 1e-6, 1 - 1e-6)
        logit = np.log(p_clip / (1 - p_clip))
        p = 1.0 / (1.0 + np.exp(-logit / T))
    return p


def resolve_sqlite(date_str: str) -> Path | None:
    """如果 .sqlite 不在但 .gz 在，解压到 tmp 后返回路径"""
    raw = OB_ARCHIVE / f"ob_history_{date_str}.sqlite"
    if raw.exists():
        return raw
    gz = OB_ARCHIVE / f"ob_history_{date_str}.sqlite.gz"
    if not gz.exists():
        return None
    tmp = Path("/home/ubuntu/tmp_train") / f"ob_history_{date_str}.sqlite"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    if not tmp.exists():
        print(f"  解压 {gz.name} -> {tmp}")
        with gzip.open(str(gz), 'rb') as gf, open(str(tmp), 'wb') as f:
            shutil.copyfileobj(gf, f)
    return tmp


def main():
    versions = ["2026-05-18", "2026-05-19", "2026-05-20", "2026-05-21", "2026-05-22"]
    val_date = "2026-05-21"  # 用最新 retrain 的 val_date

    print(f"# 加载模型: {versions}")
    models = {}
    for v in versions:
        r = load_model(v)
        if r is not None:
            models[v] = r

    print(f"\n# 提取 val 数据 ({val_date})")
    val_path = resolve_sqlite(val_date)
    if val_path is None:
        print(f"  ❌ 无 val data")
        return 1
    X_val, y_val, ts_val, mids_val = extract_with_timestamps(val_path)
    if X_val is None:
        print(f"  ❌ 提取失败")
        return 1
    print(f"  X={X_val.shape}, y={y_val.shape}, base_rate={y_val.mean()*100:.1f}% UP")

    # 跑每个模型
    print(f"\n# 跑推理...")
    preds = {}
    for v, (model, scaler, meta) in models.items():
        T = meta.get("temperature", 1.0)
        preds[v] = predict_with_T(model, scaler, X_val, T)
        auc = roc_auc_score(y_val, preds[v]) if len(set(y_val)) > 1 else 0.5
        acc = accuracy_score(y_val, (preds[v] > 0.5).astype(int))
        brier = brier_score_loss(y_val, preds[v])
        print(f"  {v}  T={T:.3f}  AUC={auc:.4f}  acc={acc:.4f}  brier={brier:.4f}")

    # 相关系数矩阵
    print(f"\n# Pearson correlation matrix (p_up)")
    vs = list(preds.keys())
    n = len(vs)
    corr = np.zeros((n, n))
    for i, vi in enumerate(vs):
        for j, vj in enumerate(vs):
            corr[i, j] = np.corrcoef(preds[vi], preds[vj])[0, 1]
    # 输出
    hdr = "          " + "  ".join(v[-5:] for v in vs)
    print(hdr)
    for i, vi in enumerate(vs):
        row = vi[-10:].rjust(10) + "  " + "  ".join(f"{corr[i,j]:.3f}" for j in range(n))
        print(row)

    # 平均相关
    off_diag = [corr[i, j] for i in range(n) for j in range(n) if i != j]
    avg_corr = np.mean(off_diag)
    min_corr = np.min(off_diag)
    print(f"\n  平均相关 = {avg_corr:.3f}")
    print(f"  最低相关 = {min_corr:.3f}")

    # Disagreement rate（方向不一致）
    print(f"\n# Direction disagreement (signal != 0.5 threshold)")
    direction_matrix = {v: (preds[v] > 0.5).astype(int) for v in vs}
    for i, vi in enumerate(vs):
        for j, vj in enumerate(vs):
            if j > i:
                disagree = np.mean(direction_matrix[vi] != direction_matrix[vj])
                print(f"  {vi} vs {vj}:  {disagree*100:.1f}% samples disagree")

    # Simple-mean ensemble vs best single
    print(f"\n# Ensemble 评估")
    pred_matrix = np.array([preds[v] for v in vs])  # (N, samples)
    p_mean = pred_matrix.mean(axis=0)
    # log-odds mean
    p_clip = np.clip(pred_matrix, 1e-6, 1 - 1e-6)
    logits = np.log(p_clip / (1 - p_clip))
    p_logit_mean = 1.0 / (1.0 + np.exp(-logits.mean(axis=0)))

    best_single_auc = max(roc_auc_score(y_val, preds[v]) for v in vs)
    ens_auc = roc_auc_score(y_val, p_mean)
    ens_logit_auc = roc_auc_score(y_val, p_logit_mean)
    print(f"  Best single AUC      = {best_single_auc:.4f}")
    print(f"  Simple-mean AUC      = {ens_auc:.4f}   (Δ={ens_auc-best_single_auc:+.4f})")
    print(f"  Log-odds-mean AUC    = {ens_logit_auc:.4f}   (Δ={ens_logit_auc-best_single_auc:+.4f})")

    # 判定
    print(f"\n# 判定")
    if avg_corr > 0.9:
        print("  🔴 模型高度相关 (>0.9) → ensemble 无效，放弃 A 路径")
        print("     建议: 走 B (regime-specific) 或 C (bagging)")
    elif avg_corr > 0.7:
        print("  🟡 模型中度相关 (0.7-0.9) → ensemble 可能有空间")
        print("     建议: 进入阶段 1（完整离线评估）")
    else:
        print("  🟢 模型低相关 (<0.7) → ensemble 大概率有效")
        print("     建议: 直接进入阶段 2（生产部署）")

    if ens_logit_auc > best_single_auc + 0.005:
        print(f"  ✅ Log-odds ensemble AUC 比最优单模型高 {(ens_logit_auc-best_single_auc)*100:+.2f}pp")
    elif ens_logit_auc > best_single_auc:
        print(f"  🟡 Log-odds ensemble 轻微优于最优单模型 (+{(ens_logit_auc-best_single_auc)*1000:.1f}‰)")
    else:
        print(f"  🔴 Log-odds ensemble 不比单模型好")

    return 0


if __name__ == "__main__":
    sys.exit(main())
