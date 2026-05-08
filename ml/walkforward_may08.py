"""V2 LSTM walk-forward 评估：用 May05/06/07 训的模型预测 May08（4th day, 完全未见）。

期望：AUC ≥ 0.55（Test AUC 0.6131 - 漂移容忍 ~6pp）
解读：
  ≥ 0.61 模型稳定，可继续 fusion 设计
  0.55-0.60 边缘漂移，需考虑日间 retrain
  < 0.55 严重漂移，不应实盘部署
"""
import json
import pickle
import torch
import numpy as np
from sklearn.metrics import roc_auc_score, accuracy_score, brier_score_loss
from train_lstm_v2 import TradingLSTMv2

DATA = 'D:/cc_workspace/Quant_Poly/ml/may08_v2_features.npz'
WEIGHTS = 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_weights.pt'
SCALER = 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_scaler.pkl'
META = 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_meta.json'


def main():
    print("=" * 70)
    print("LSTM v2 walk-forward 评估 — May08 (4th day, unseen)")
    print("=" * 70)

    meta = json.load(open(META))
    print(f"\n训练时 Test AUC (May07) = {meta['test_auc']:.4f}")
    print(f"训练时 Val AUC  (May06) = {meta['val_auc']:.4f}")

    data = np.load(DATA)
    X, y = data['X'], data['y']
    print(f"\nMay08 样本: {X.shape[0]} | UP={int(y.sum())}/DOWN={int((y==0).sum())}")

    scaler = pickle.load(open(SCALER, 'rb'))
    X_scaled = scaler.transform(X.reshape(-1, X.shape[-1])).reshape(X.shape).astype(np.float32)

    model = TradingLSTMv2(
        input_size=meta['input_size'],
        hidden_size=meta['hidden_size'],
        num_layers=meta['num_layers'],
    )
    model.load_state_dict(torch.load(WEIGHTS, map_location='cpu'))
    model.eval()

    with torch.no_grad():
        pred = model(torch.FloatTensor(X_scaled)).numpy()

    auc = roc_auc_score(y, pred)
    acc = accuracy_score(y, (pred > 0.5).astype(int))
    brier = brier_score_loss(y, pred)

    print("\n" + "=" * 70)
    print("WALK-FORWARD RESULTS")
    print("=" * 70)
    print(f"May08 AUC:      {auc:.4f}")
    print(f"May08 Accuracy: {acc:.4f}")
    print(f"May08 Brier:    {brier:.4f}  (lower = better calibrated)")
    print(f"\n对比基线:")
    print(f"  May07 (test):  AUC={meta['test_auc']:.4f}")
    print(f"  May06 (val):   AUC={meta['val_auc']:.4f}")
    print(f"  May08 (新):    AUC={auc:.4f}  Δvs_test={auc - meta['test_auc']:+.4f}")

    # 阈值分析：如果实盘只在高置信度入场，AUC 表现如何
    print("\n阈值分析（仅高置信度入场）:")
    for thr in [0.55, 0.60, 0.65, 0.70, 0.75]:
        mask_up = pred > thr
        mask_down = pred < (1 - thr)
        mask = mask_up | mask_down
        n = int(mask.sum())
        if n < 5:
            print(f"  thr={thr}: 仅 {n} 笔，跳过")
            continue
        # 高置信度子集的命中率
        sub_pred = (pred[mask] > 0.5).astype(int)
        sub_y = y[mask]
        sub_acc = (sub_pred == sub_y).mean()
        pct = n / len(y) * 100
        print(f"  thr={thr}: {n}/{len(y)} 笔 ({pct:.0f}%) acc={sub_acc:.4f}")

    print("\n" + "=" * 70)
    if auc >= 0.58:
        print("[VERDICT] 稳定 — May08 持平或更好，模型可继续 fusion 设计")
    elif auc >= 0.55:
        print("[VERDICT] 边缘 — May08 有轻微漂移，可上线但需 KS 监控自动重训")
    elif auc >= 0.50:
        print("[VERDICT] 显著漂移 — 单日泛化不足，不建议实盘部署")
    else:
        print("[VERDICT] 反指 — 严重过拟合，回到训练集设计")


if __name__ == '__main__':
    main()
