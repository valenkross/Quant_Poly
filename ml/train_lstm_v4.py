"""
LSTM v4 — 6 天严格 walk-forward
  Train: May 5/6/7/8 (4 天)
  Val:   May 9
  Test:  May 10 (informed-flow 屠杀日，0% WR realization)

关键问题：训练加入 4 天 ≠ AUC 一定提升。May 9/10 有：
  (a) P0 调整、entropy fix 部署日
  (b) May 10 实战 -$4.92 / 0% WR 的极端波动日

若 v4 在 May 10 还能拿到 AUC ≥ 0.55，说明模型有抗噪能力。
若 AUC 跌穿 baseline，说明 May 10 的样本是 OOD（out-of-distribution）。
"""
import sqlite3
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset
from sklearn.metrics import roc_auc_score, accuracy_score, brier_score_loss
from sklearn.preprocessing import StandardScaler
import warnings
warnings.filterwarnings('ignore')

DB_TRAIN = [
    'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-05.sqlite',
    'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-06.sqlite',
    'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-07.sqlite',
    'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-08.sqlite',
]
DB_VAL = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-09.sqlite'
DB_TEST = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-10.sqlite'

LOOKBACK = 120
SAMPLE_AT_S = 90
WIN_THRESHOLD = 0.7
HIDDEN_SIZE = 48
NUM_LAYERS = 2
DROPOUT = 0.3
LR = 0.001
EPOCHS = 50
BATCH = 32
PATIENCE = 6
OBI_DEPTH = 5

torch.manual_seed(42)
np.random.seed(42)


def extract_market_samples(db_path: str):
    conn = sqlite3.connect(db_path)
    market_ids = [r[0] for r in conn.execute(
        "SELECT market_id FROM ob_snapshots WHERE level=0 GROUP BY market_id HAVING COUNT(*) > 500"
    )]

    X_list, y_list = [], []
    skipped = {'no_data': 0, 'short': 0, 'unclear_label': 0}

    for mid in market_ids:
        rows = conn.execute(
            "SELECT timestamp_ms, token_id, side, level, price, size "
            "FROM ob_snapshots WHERE market_id=? AND level<? "
            "ORDER BY timestamp_ms",
            (mid, OBI_DEPTH)
        ).fetchall()
        if len(rows) < 1000:
            skipped['no_data'] += 1
            continue

        state = {}
        tokens = []
        samples = []
        last_ts = None
        for ts, tid, side, level, price, size in rows:
            if tid not in tokens and len(tokens) < 2:
                tokens.append(tid)
            if tid not in tokens:
                continue
            state[(tid, side, level)] = (price, size)
            if last_ts is None:
                last_ts = ts
                continue
            if ts != last_ts:
                if len(tokens) == 2:
                    ta, tb = tokens
                    a_bid_l0 = state.get((ta, 'bid', 0), (0.0, 0.0))
                    a_ask_l0 = state.get((ta, 'ask', 0), (1.0, 0.0))
                    b_bid_l0 = state.get((tb, 'bid', 0), (0.0, 0.0))
                    b_ask_l0 = state.get((tb, 'ask', 0), (1.0, 0.0))
                    a_bid_size = sum(state.get((ta, 'bid', l), (0, 0))[1] for l in range(OBI_DEPTH))
                    a_ask_size = sum(state.get((ta, 'ask', l), (0, 0))[1] for l in range(OBI_DEPTH))
                    a_total = a_bid_size + a_ask_size
                    a_obi = (a_bid_size - a_ask_size) / a_total if a_total > 0 else 0.0
                    samples.append((last_ts, a_bid_l0[0], a_ask_l0[0],
                                    b_bid_l0[0], b_ask_l0[0], a_obi))
                last_ts = ts
        if len(samples) < 200:
            skipped['short'] += 1
            continue

        df = pd.DataFrame(samples, columns=['ts', 'a_bid', 'a_ask', 'b_bid', 'b_ask', 'obi_a'])
        df['rel_s'] = (df['ts'] - df['ts'].iloc[0]) / 1000.0
        df['mid_a'] = (df['a_bid'] + df['a_ask']) / 2
        df['mid_b'] = (df['b_bid'] + df['b_ask']) / 2

        df['log_ret_1'] = np.log(df['mid_a'] / df['mid_a'].shift(1)).replace([np.inf, -np.inf], 0).fillna(0)
        df['log_ret_5'] = np.log(df['mid_a'] / df['mid_a'].shift(10)).replace([np.inf, -np.inf], 0).fillna(0)
        df['log_ret_20'] = np.log(df['mid_a'] / df['mid_a'].shift(40)).replace([np.inf, -np.inf], 0).fillna(0)
        df['mid_diff_1'] = df['mid_a'].diff().fillna(0)
        vol_5 = df['log_ret_1'].rolling(10).std().fillna(0)
        vol_30 = df['log_ret_1'].rolling(60).std().fillna(0)
        df['vol_ratio'] = (vol_5 / vol_30.replace(0, 1e-8)).clip(-10, 10).fillna(0)

        df['spread'] = df['a_ask'] - df['a_bid']
        sm = df['spread'].rolling(120, min_periods=20).mean()
        sd = df['spread'].rolling(120, min_periods=20).std()
        df['spread_z'] = ((df['spread'] - sm) / sd.replace(0, 1e-8)).clip(-5, 5).fillna(0)
        df['obi_a'] = df['obi_a'].rolling(5, min_periods=1).mean().fillna(0)
        log_ret_b = np.log(df['mid_b'] / df['mid_b'].shift(1)).replace([np.inf, -np.inf], 0).fillna(0)
        df['cross_log_ret'] = (df['log_ret_1'] - log_ret_b).fillna(0)

        idx = df['rel_s'].searchsorted(SAMPLE_AT_S)
        if idx < LOOKBACK:
            skipped['short'] += 1
            continue
        feat_cols = ['log_ret_1', 'log_ret_5', 'log_ret_20', 'mid_diff_1', 'vol_ratio',
                     'spread_z', 'obi_a', 'cross_log_ret']
        feat = df.iloc[idx - LOOKBACK:idx][feat_cols].values
        if feat.shape != (LOOKBACK, len(feat_cols)):
            skipped['short'] += 1
            continue

        last_30s_idx = df['rel_s'].searchsorted(df['rel_s'].iloc[-1] - 30)
        last_mids = df['mid_a'].iloc[last_30s_idx:].mean()
        if last_mids > WIN_THRESHOLD:
            label = 1
        elif last_mids < (1 - WIN_THRESHOLD):
            label = 0
        else:
            skipped['unclear_label'] += 1
            continue

        X_list.append(feat)
        y_list.append(label)

    conn.close()
    print(f"  {db_path[-30:]}: {len(X_list)} 样本（跳过 {skipped})")
    return np.array(X_list, dtype=np.float32), np.array(y_list)


class TradingLSTMv4(nn.Module):
    def __init__(self, input_size=8, hidden_size=HIDDEN_SIZE, num_layers=NUM_LAYERS, dropout=DROPOUT):
        super().__init__()
        self.lstm = nn.LSTM(input_size, hidden_size, num_layers, dropout=dropout, batch_first=True)
        self.dropout = nn.Dropout(dropout)
        self.fc = nn.Linear(hidden_size, 1)

    def forward(self, x):
        out, _ = self.lstm(x)
        out = self.dropout(out[:, -1, :])
        return torch.sigmoid(self.fc(out)).squeeze(-1)


def train(model, train_loader, val_loader):
    optimizer = torch.optim.Adam(model.parameters(), lr=LR)
    criterion = nn.BCELoss()
    best_val_auc = 0
    best_weights = None
    patience_counter = 0

    for epoch in range(EPOCHS):
        model.train()
        train_losses = []
        for X, y in train_loader:
            optimizer.zero_grad()
            pred = model(X)
            loss = criterion(pred, y)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            train_losses.append(loss.item())

        model.eval()
        all_pred, all_y = [], []
        with torch.no_grad():
            for X, y in val_loader:
                pred = model(X)
                all_pred.extend(pred.numpy())
                all_y.extend(y.numpy())
        val_auc = roc_auc_score(all_y, all_pred) if len(set(all_y)) > 1 else 0.5
        val_acc = accuracy_score(all_y, [1 if p > 0.5 else 0 for p in all_pred])
        train_loss = np.mean(train_losses)
        print(f"Epoch {epoch+1:2d} | train_loss={train_loss:.4f} | val_auc={val_auc:.4f} | val_acc={val_acc:.4f}")

        if val_auc > best_val_auc:
            best_val_auc = val_auc
            best_weights = {k: v.clone() for k, v in model.state_dict().items()}
            patience_counter = 0
        else:
            patience_counter += 1
            if patience_counter >= PATIENCE:
                print(f"  Early stop at epoch {epoch+1}")
                break

    model.load_state_dict(best_weights)
    return model, best_val_auc


def main():
    print("=" * 70)
    print("LSTM v4 — 6 天 walk-forward (4 train / May9 val / May10 test)")
    print("=" * 70)

    print("\n[1/4] 抽取数据...")
    train_Xs, train_ys = [], []
    for db in DB_TRAIN:
        X, y = extract_market_samples(db)
        train_Xs.append(X)
        train_ys.append(y)
    X_train = np.concatenate(train_Xs, axis=0)
    y_train = np.concatenate(train_ys, axis=0)
    X_val, y_val = extract_market_samples(DB_VAL)
    X_test, y_test = extract_market_samples(DB_TEST)

    print(f"\nTrain: {len(X_train)} 样本（May5+6+7+8） | UP/DOWN: {sum(y_train==1)}/{sum(y_train==0)}")
    print(f"Val:   {len(X_val)} 样本（May9）       | UP/DOWN: {sum(y_val==1)}/{sum(y_val==0)}")
    print(f"Test:  {len(X_test)} 样本（May10）     | UP/DOWN: {sum(y_test==1)}/{sum(y_test==0)}")

    print("\n[2/4] 特征标准化...")
    scaler = StandardScaler()
    X_train_2d = X_train.reshape(-1, X_train.shape[-1])
    scaler.fit(X_train_2d)
    X_train = scaler.transform(X_train_2d).reshape(X_train.shape).astype(np.float32)
    X_val = scaler.transform(X_val.reshape(-1, X_val.shape[-1])).reshape(X_val.shape).astype(np.float32)
    X_test = scaler.transform(X_test.reshape(-1, X_test.shape[-1])).reshape(X_test.shape).astype(np.float32)

    X_train_t = torch.FloatTensor(X_train)
    y_train_t = torch.FloatTensor(y_train.astype(np.float32))
    X_val_t = torch.FloatTensor(X_val)
    y_val_t = torch.FloatTensor(y_val.astype(np.float32))
    X_test_t = torch.FloatTensor(X_test)
    y_test_t = torch.FloatTensor(y_test.astype(np.float32))

    train_loader = DataLoader(TensorDataset(X_train_t, y_train_t), batch_size=BATCH, shuffle=True)
    val_loader = DataLoader(TensorDataset(X_val_t, y_val_t), batch_size=BATCH)

    print(f"\n[3/4] 训练 LSTM v4 (input=8, hidden={HIDDEN_SIZE}, lookback={LOOKBACK})...")
    model = TradingLSTMv4(input_size=X_train.shape[-1])
    model, best_val_auc = train(model, train_loader, val_loader)

    print(f"\n[4/4] 测试集评估 (best val AUC {best_val_auc:.4f})...")
    model.eval()
    with torch.no_grad():
        test_pred = model(X_test_t).numpy()
    test_auc = roc_auc_score(y_test_t.numpy(), test_pred) if len(set(y_test_t.numpy())) > 1 else 0.5
    test_acc = accuracy_score(y_test_t.numpy(), (test_pred > 0.5).astype(int))
    test_brier = brier_score_loss(y_test_t.numpy(), test_pred)

    print("\n阈值分析（仅高置信度入场）:")
    pred = test_pred
    y = y_test_t.numpy()
    for thr in [0.55, 0.60, 0.65, 0.70, 0.75]:
        mask = (pred > thr) | (pred < (1 - thr))
        n = int(mask.sum())
        if n < 5:
            print(f"  thr={thr}: 仅 {n} 笔，跳过")
            continue
        sub_acc = ((pred[mask] > 0.5).astype(int) == y[mask]).mean()
        pct = n / len(y) * 100
        print(f"  thr={thr}: {n}/{len(y)} 笔 ({pct:5.1f}%) acc={sub_acc:.4f}")

    import pickle, json
    torch.save(model.state_dict(), 'D:/cc_workspace/Quant_Poly/ml/lstm_v4_weights.pt')
    with open('D:/cc_workspace/Quant_Poly/ml/lstm_v4_scaler.pkl', 'wb') as f:
        pickle.dump(scaler, f)
    with open('D:/cc_workspace/Quant_Poly/ml/lstm_v4_meta.json', 'w') as f:
        json.dump({
            'lookback': LOOKBACK,
            'sample_at_s': SAMPLE_AT_S,
            'input_size': 8,
            'hidden_size': HIDDEN_SIZE,
            'num_layers': NUM_LAYERS,
            'features': ['log_ret_1', 'log_ret_5', 'log_ret_20', 'mid_diff_1', 'vol_ratio',
                         'spread_z', 'obi_a', 'cross_log_ret'],
            'val_auc': float(best_val_auc),
            'test_auc': float(test_auc),
            'test_acc': float(test_acc),
            'test_brier': float(test_brier),
            'train_size': len(X_train),
            'val_size': len(X_val),
            'test_size': len(X_test),
            'split': 'walk-forward: May5+6+7+8 train / May9 val / May10 test (informed flow day)',
            'baseline_v3_test_auc': 0.7260,
        }, f, indent=2)

    print("=" * 70)
    print("V4 FINAL RESULTS")
    print("=" * 70)
    print(f"Test AUC:      {test_auc:.4f}  (v3 May08 test 0.7260)")
    print(f"Test Accuracy: {test_acc:.4f}")
    print(f"Test Brier:    {test_brier:.4f}")
    print()
    if test_auc >= 0.65:
        print("[VERDICT v4] May 10 informed-flow 日仍可预测 — 模型稳健")
    elif test_auc >= 0.55:
        print("[VERDICT v4] May 10 部分可预测 — 但低于 v3 标准")
    elif test_auc >= 0.50:
        print("[VERDICT v4] May 10 显著漂移 — informed flow 是 OOD")
    else:
        print("[VERDICT v4] 反指 — informed flow 日模型完全失效")


if __name__ == '__main__':
    main()
