"""
LSTM v2 训练 — 在 baseline AUC 0.54 基础上加特征与 lookback 改进

改动 (vs train_baseline_lstm.py):
  - 加 OBI (top-5 imbalance) — 短周期最强微结构特征
  - 加 spread_z (rolling 60s 的 z-score)
  - 加 cross_token (log_ret_a - log_ret_b 散度)
  - lookback 60 → 120（30s → 60s 窗口）
  - 输入维度 5 → 8

数据：3 天 OB DB（May05/06/07），350 markets/day
特征（全部 ADF 平稳或 z-score 后平稳）:
  baseline:  log_ret_1, log_ret_5, log_ret_20, mid_diff_1, vol_ratio
  new:       spread_z, obi_a, cross_log_ret
目标: 与 baseline 同（最后 30s mid > 0.7 → UP / < 0.3 → DOWN）
评估: AUC + accuracy（目标 AUC ≥ 0.58）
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

LOOKBACK = 120         # 60s @ 0.5s 采样（vs baseline 60 = 30s）
SAMPLE_AT_S = 90       # 开盘后 90s 抽（保证 lookback=60s 完全覆盖 t=30-90s）
WIN_THRESHOLD = 0.7
HIDDEN_SIZE = 48       # baseline 32 → 48（更多特征需更多容量）
NUM_LAYERS = 2
DROPOUT = 0.3
LR = 0.001
EPOCHS = 50
BATCH = 32
PATIENCE = 6
OBI_DEPTH = 5          # 用 top-5 levels 计算 OBI

torch.manual_seed(42)
np.random.seed(42)


def extract_market_samples(db_path: str):
    """从一个 DB 抽 (X, y) 样本。
    每个 5min market 一个样本，特征 = 8 维 × LOOKBACK 时步。"""
    conn = sqlite3.connect(db_path)
    market_ids = [r[0] for r in conn.execute(
        "SELECT market_id FROM ob_snapshots WHERE level=0 GROUP BY market_id HAVING COUNT(*) > 500"
    )]

    X_list, y_list = [], []
    skipped = {'no_data': 0, 'short': 0, 'unclear_label': 0, 'no_obi': 0}

    for mid in market_ids:
        # 拉所有 levels 的数据（用于 OBI 计算）
        rows = conn.execute(
            "SELECT timestamp_ms, token_id, side, level, price, size "
            "FROM ob_snapshots WHERE market_id=? AND level<? "
            "ORDER BY timestamp_ms",
            (mid, OBI_DEPTH)
        ).fetchall()
        if len(rows) < 1000:
            skipped['no_data'] += 1
            continue

        # 重建 (timestamp, a_bid, a_ask, b_bid, b_ask, a_obi, b_obi) 序列
        # 状态: {(tid, side, level): (price, size)}
        state = {}
        tokens = []
        # 按 timestamp 分组：同一 ts 的多条更新合并到一个 snapshot 行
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
            # 每个新 ts 输出一行 snapshot（前一 ts 的快照）
            if ts != last_ts:
                # 取上一时刻的快照
                if len(tokens) == 2:
                    ta, tb = tokens
                    a_bid_l0 = state.get((ta, 'bid', 0), (0.0, 0.0))
                    a_ask_l0 = state.get((ta, 'ask', 0), (1.0, 0.0))
                    b_bid_l0 = state.get((tb, 'bid', 0), (0.0, 0.0))
                    b_ask_l0 = state.get((tb, 'ask', 0), (1.0, 0.0))
                    # OBI top-N: token_a
                    a_bid_size = sum(state.get((ta, 'bid', l), (0, 0))[1] for l in range(OBI_DEPTH))
                    a_ask_size = sum(state.get((ta, 'ask', l), (0, 0))[1] for l in range(OBI_DEPTH))
                    a_total = a_bid_size + a_ask_size
                    a_obi = (a_bid_size - a_ask_size) / a_total if a_total > 0 else 0.0
                    samples.append((
                        last_ts,
                        a_bid_l0[0], a_ask_l0[0],
                        b_bid_l0[0], b_ask_l0[0],
                        a_obi,
                    ))
                last_ts = ts
        if len(samples) < 200:
            skipped['short'] += 1
            continue

        df = pd.DataFrame(samples, columns=['ts', 'a_bid', 'a_ask', 'b_bid', 'b_ask', 'obi_a'])
        df['rel_s'] = (df['ts'] - df['ts'].iloc[0]) / 1000.0
        df['mid_a'] = (df['a_bid'] + df['a_ask']) / 2
        df['mid_b'] = (df['b_bid'] + df['b_ask']) / 2

        # === Baseline 5 特征 ===
        df['log_ret_1'] = np.log(df['mid_a'] / df['mid_a'].shift(1)).replace([np.inf, -np.inf], 0).fillna(0)
        df['log_ret_5'] = np.log(df['mid_a'] / df['mid_a'].shift(10)).replace([np.inf, -np.inf], 0).fillna(0)
        df['log_ret_20'] = np.log(df['mid_a'] / df['mid_a'].shift(40)).replace([np.inf, -np.inf], 0).fillna(0)
        df['mid_diff_1'] = df['mid_a'].diff().fillna(0)
        vol_5 = df['log_ret_1'].rolling(10).std().fillna(0)
        vol_30 = df['log_ret_1'].rolling(60).std().fillna(0)
        df['vol_ratio'] = (vol_5 / vol_30.replace(0, 1e-8)).clip(-10, 10).fillna(0)

        # === V2 新增 3 特征 ===
        # spread z-score（rolling 120 ≈ 60s window）
        df['spread'] = df['a_ask'] - df['a_bid']
        spread_mean = df['spread'].rolling(120, min_periods=20).mean()
        spread_std = df['spread'].rolling(120, min_periods=20).std()
        df['spread_z'] = ((df['spread'] - spread_mean) / spread_std.replace(0, 1e-8)).clip(-5, 5).fillna(0)

        # OBI 已经在 samples 提取时算好（obi_a 列）
        # 简单平滑（防瞬时跳跃）：5-tick 移动平均
        df['obi_a'] = df['obi_a'].rolling(5, min_periods=1).mean().fillna(0)

        # cross-token log_ret 散度
        log_ret_b = np.log(df['mid_b'] / df['mid_b'].shift(1)).replace([np.inf, -np.inf], 0).fillna(0)
        df['cross_log_ret'] = (df['log_ret_1'] - log_ret_b).fillna(0)

        # === 抽样 ===
        idx_sample = df['rel_s'].searchsorted(SAMPLE_AT_S)
        if idx_sample < LOOKBACK:
            skipped['short'] += 1
            continue
        feat_cols = [
            'log_ret_1', 'log_ret_5', 'log_ret_20', 'mid_diff_1', 'vol_ratio',
            'spread_z', 'obi_a', 'cross_log_ret',
        ]
        feat_window = df.iloc[idx_sample - LOOKBACK:idx_sample][feat_cols].values
        if feat_window.shape != (LOOKBACK, len(feat_cols)):
            skipped['short'] += 1
            continue

        # 标签同 baseline
        last_30s_idx = df['rel_s'].searchsorted(df['rel_s'].iloc[-1] - 30)
        last_mids = df['mid_a'].iloc[last_30s_idx:].mean()
        if last_mids > WIN_THRESHOLD:
            label = 1
        elif last_mids < (1 - WIN_THRESHOLD):
            label = 0
        else:
            skipped['unclear_label'] += 1
            continue

        X_list.append(feat_window)
        y_list.append(label)

    conn.close()
    print(f"  {db_path[-30:]}: {len(X_list)} 样本（跳过 {skipped})")
    return np.array(X_list, dtype=np.float32), np.array(y_list)


class TradingLSTMv2(nn.Module):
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
    print("LSTM v2 训练 — baseline + OBI + spread_z + cross-token + lookback 120")
    print("=" * 70)

    print("\n[1/4] 抽取数据...")
    X_train, y_train = extract_market_samples(DB_TRAIN)
    X_val, y_val = extract_market_samples(DB_VAL)
    X_test, y_test = extract_market_samples(DB_TEST)

    print(f"\nTrain: {len(X_train)} 样本 | UP/DOWN: {sum(y_train==1)}/{sum(y_train==0)}")
    print(f"Val:   {len(X_val)} 样本 | UP/DOWN: {sum(y_val==1)}/{sum(y_val==0)}")
    print(f"Test:  {len(X_test)} 样本 | UP/DOWN: {sum(y_test==1)}/{sum(y_test==0)}")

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

    print(f"\n[3/4] 训练 LSTM v2 (input=8, hidden={HIDDEN_SIZE}, layers={NUM_LAYERS}, lookback={LOOKBACK})...")
    model = TradingLSTMv2(input_size=X_train.shape[-1])
    model, best_val_auc = train(model, train_loader, val_loader)

    print(f"\n[4/4] 测试集评估 (best val AUC {best_val_auc:.4f})...")
    model.eval()
    with torch.no_grad():
        test_pred = model(X_test_t).numpy()
    test_auc = roc_auc_score(y_test_t.numpy(), test_pred) if len(set(y_test_t.numpy())) > 1 else 0.5
    test_acc = accuracy_score(y_test_t.numpy(), (test_pred > 0.5).astype(int))

    # 保存模型 + scaler
    import pickle, json
    torch.save(model.state_dict(), 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_weights.pt')
    with open('D:/cc_workspace/Quant_Poly/ml/lstm_v2_scaler.pkl', 'wb') as f:
        pickle.dump(scaler, f)
    with open('D:/cc_workspace/Quant_Poly/ml/lstm_v2_meta.json', 'w') as f:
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
            'baseline_test_auc': 0.5407,
        }, f, indent=2)

    print("=" * 70)
    print("V2 FINAL RESULTS")
    print("=" * 70)
    print(f"Test AUC:      {test_auc:.4f}  (baseline 0.5407)")
    print(f"Test Accuracy: {test_acc:.4f}")
    print(f"Baseline (random): AUC=0.5, Acc=0.5")
    print()
    if test_auc >= 0.58:
        print("[VERDICT v2] 达标 — AUC ≥ 0.58 可考虑权重低 (0.2-0.3) 加入 fusion")
    elif test_auc > 0.55:
        print("[VERDICT v2] 接近 — 0.55-0.58 边缘，需多决策点 / 跨周期数据再提升")
    elif test_auc > 0.5407:
        print("[VERDICT v2] 改善 — 高于 baseline 但未达 0.58 门槛")
    else:
        print("[VERDICT v2] 未改善 — 加特征反而下降，建议 (a) 检查 spread_z/OBI 数据 (b) 减层数防过拟合")


if __name__ == '__main__':
    main()
