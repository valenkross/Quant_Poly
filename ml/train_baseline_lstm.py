"""
Baseline LSTM 训练 — 用 ADF 验证的 5 个平稳特征预测 5min 市场方向

数据: 3 天 OB DB（May05/06/07）= ~1100 markets
特征（仅平稳）: log_ret_1/5/20, vol_ratio, mid_diff_1
目标: 最后 30s mid > 0.7 → UP win (1) / < 0.3 → DOWN win (0) / 中间跳过
架构: LSTM hidden=32, 2 layers, dropout 0.3, lookback=60 (30s @ 0.5s)
分割: May05 train / May06 val / May07 test
评估: AUC + accuracy（目标 AUC > 0.55）
"""
import sqlite3
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset
from sklearn.metrics import roc_auc_score, accuracy_score
from sklearn.preprocessing import StandardScaler
import warnings
warnings.filterwarnings('ignore')

# === 配置 ===
DB_TRAIN = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-05.sqlite'
DB_VAL = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-06.sqlite'
DB_TEST = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-07.sqlite'

LOOKBACK = 60          # 30s @ 0.5s 采样
SAMPLE_AT_S = 60       # 开盘后 60s 抽特征序列（30s lookback 覆盖 t=30-60s）
WIN_THRESHOLD = 0.7    # 最后 30s mid > 0.7 → UP，< 0.3 → DOWN
HIDDEN_SIZE = 32
NUM_LAYERS = 2
DROPOUT = 0.3
LR = 0.001
EPOCHS = 50
BATCH = 32
PATIENCE = 5

torch.manual_seed(42)
np.random.seed(42)


def extract_market_samples(db_path):
    """从一个 db 抽 (X, y) 样本，每个 5min market 一个样本"""
    conn = sqlite3.connect(db_path)
    market_ids = [r[0] for r in conn.execute(
        "SELECT market_id FROM ob_snapshots WHERE level=0 GROUP BY market_id HAVING COUNT(*) > 500"
    )]

    X_list, y_list = [], []
    skipped = {'no_data': 0, 'short': 0, 'unclear_label': 0}

    for mid in market_ids:
        rows = conn.execute(
            "SELECT timestamp_ms, token_id, side, price FROM ob_snapshots WHERE market_id=? AND level=0 ORDER BY timestamp_ms",
            (mid,)
        ).fetchall()
        if len(rows) < 200:
            skipped['no_data'] += 1
            continue

        # 还原双 token bid/ask 状态
        state = {}
        samples = []
        tokens = []
        for ts, tid, side, price in rows:
            if tid not in tokens and len(tokens) < 2:
                tokens.append(tid)
            if tid not in tokens:
                continue
            state[(tid, side)] = price
            if len(state) == 4:
                ta, tb = tokens
                samples.append((
                    ts,
                    state.get((ta, 'bid'), 0), state.get((ta, 'ask'), 1),
                    state.get((tb, 'bid'), 0), state.get((tb, 'ask'), 1),
                ))
        if len(samples) < 200:
            skipped['short'] += 1
            continue

        df = pd.DataFrame(samples, columns=['ts', 'a_bid', 'a_ask', 'b_bid', 'b_ask'])
        df['rel_s'] = (df['ts'] - df['ts'].iloc[0]) / 1000.0  # 相对开盘秒数
        df['mid_a'] = (df['a_bid'] + df['a_ask']) / 2

        # 特征序列（基于 a_token mid）
        df['log_ret_1'] = np.log(df['mid_a'] / df['mid_a'].shift(1)).replace([np.inf, -np.inf], 0).fillna(0)
        df['log_ret_5'] = np.log(df['mid_a'] / df['mid_a'].shift(10)).replace([np.inf, -np.inf], 0).fillna(0)  # 5s @ 0.5s
        df['log_ret_20'] = np.log(df['mid_a'] / df['mid_a'].shift(40)).replace([np.inf, -np.inf], 0).fillna(0)  # 20s
        df['mid_diff_1'] = df['mid_a'].diff().fillna(0)
        vol_5 = df['log_ret_1'].rolling(10).std().fillna(0)
        vol_30 = df['log_ret_1'].rolling(60).std().fillna(0)
        df['vol_ratio'] = (vol_5 / vol_30.replace(0, 1e-8)).clip(-10, 10).fillna(0)

        # 在 t=60s 抽 lookback=60 (30s) 特征序列
        idx_60 = df['rel_s'].searchsorted(SAMPLE_AT_S)
        if idx_60 < LOOKBACK:
            skipped['short'] += 1
            continue
        feat_window = df.iloc[idx_60 - LOOKBACK:idx_60][
            ['log_ret_1', 'log_ret_5', 'log_ret_20', 'mid_diff_1', 'vol_ratio']
        ].values  # shape (60, 5)
        if feat_window.shape != (LOOKBACK, 5):
            skipped['short'] += 1
            continue

        # 标签: 最后 30s mid 平均
        last_30s_idx = df['rel_s'].searchsorted(df['rel_s'].iloc[-1] - 30)
        last_mids = df['mid_a'].iloc[last_30s_idx:].mean()
        if last_mids > WIN_THRESHOLD:
            label = 1  # a_token wins (UP if a is UP)
        elif last_mids < (1 - WIN_THRESHOLD):
            label = 0
        else:
            skipped['unclear_label'] += 1
            continue

        X_list.append(feat_window)
        y_list.append(label)

    conn.close()
    print(f"  {db_path[-30:]}: {len(X_list)} 样本（跳过 {skipped})")
    return np.array(X_list), np.array(y_list)


class TradingLSTM(nn.Module):
    def __init__(self, input_size=5, hidden_size=HIDDEN_SIZE, num_layers=NUM_LAYERS, dropout=DROPOUT):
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

        # Validation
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
    print("Baseline LSTM 训练 — ADF 平稳特征预测 5min 市场方向")
    print("=" * 70)

    print("\n[1/4] 抽取数据...")
    X_train, y_train = extract_market_samples(DB_TRAIN)
    X_val, y_val = extract_market_samples(DB_VAL)
    X_test, y_test = extract_market_samples(DB_TEST)

    print(f"\nTrain: {len(X_train)} 样本 | UP/DOWN: {sum(y_train==1)}/{sum(y_train==0)}")
    print(f"Val:   {len(X_val)} 样本 | UP/DOWN: {sum(y_val==1)}/{sum(y_val==0)}")
    print(f"Test:  {len(X_test)} 样本 | UP/DOWN: {sum(y_test==1)}/{sum(y_test==0)}")

    # 标准化（用 train 统计量，防泄漏）
    print("\n[2/4] 特征标准化...")
    scaler = StandardScaler()
    X_train_2d = X_train.reshape(-1, X_train.shape[-1])
    scaler.fit(X_train_2d)
    X_train = scaler.transform(X_train_2d).reshape(X_train.shape)
    X_val = scaler.transform(X_val.reshape(-1, X_val.shape[-1])).reshape(X_val.shape)
    X_test = scaler.transform(X_test.reshape(-1, X_test.shape[-1])).reshape(X_test.shape)

    # PyTorch Tensors
    X_train_t = torch.FloatTensor(X_train)
    y_train_t = torch.FloatTensor(y_train.astype(np.float32))
    X_val_t = torch.FloatTensor(X_val)
    y_val_t = torch.FloatTensor(y_val.astype(np.float32))
    X_test_t = torch.FloatTensor(X_test)
    y_test_t = torch.FloatTensor(y_test.astype(np.float32))

    train_loader = DataLoader(TensorDataset(X_train_t, y_train_t), batch_size=BATCH, shuffle=True)
    val_loader = DataLoader(TensorDataset(X_val_t, y_val_t), batch_size=BATCH)

    print(f"\n[3/4] 训练 LSTM (hidden={HIDDEN_SIZE}, layers={NUM_LAYERS}, lookback={LOOKBACK})...")
    model = TradingLSTM(input_size=X_train.shape[-1])
    model, best_val_auc = train(model, train_loader, val_loader)

    print(f"\n[4/4] 测试集评估 (best val AUC {best_val_auc:.4f})...")
    model.eval()
    with torch.no_grad():
        test_pred = model(X_test_t).numpy()
    test_auc = roc_auc_score(y_test_t.numpy(), test_pred) if len(set(y_test_t.numpy())) > 1 else 0.5
    test_acc = accuracy_score(y_test_t.numpy(), (test_pred > 0.5).astype(int))

    print("=" * 70)
    print("FINAL RESULTS")
    print("=" * 70)
    print(f"Test AUC: {test_auc:.4f}")
    print(f"Test Accuracy: {test_acc:.4f}")
    print(f"Baseline (random): AUC=0.5, Acc=0.5")
    print()
    if test_auc > 0.55:
        print("[VERDICT] 真 alpha — 值得继续设计实盘部署")
    elif test_auc > 0.50:
        print("[VERDICT] 边缘信号 — 可加更多特征或更长 lookback 试")
    else:
        print("[VERDICT] 无 alpha — 短周期市场 ML 路径终止")


if __name__ == '__main__':
    main()
