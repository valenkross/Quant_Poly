"""May 14 4 笔 SPIKE 屠杀微结构分析。

针对每笔被 SPIKE 击穿的 BUY：
  1. 重建入场前 60s 的 OB 时间序列
  2. 用 v5 算 8 特征 → 跑 LSTM 推理 → 看 v5 给了什么 p_up
  3. 看入场后 mid 实际怎么走（暴露 SPIKE 时机）
  4. 跨 4 笔找共性
"""
import sqlite3
import math
import json
import pickle
import numpy as np
import pandas as pd
from collections import deque
import datetime as dt
import warnings
warnings.filterwarnings('ignore')

DB = 'D:/cc_workspace/Quant_Poly/data/ob_archive/ob_history_2026-05-14.sqlite'
META = 'D:/cc_workspace/Quant_Poly/ml/lstm_v5_meta.json'
WEIGHTS = 'D:/cc_workspace/Quant_Poly/ml/lstm_v5_weights.pt'
SCALER = 'D:/cc_workspace/Quant_Poly/ml/lstm_v5_scaler.pkl'

# 4 笔 SPIKE 屠杀（从 trades.csv 复盘）
SPIKE_TRADES = [
    # (entry_iso, market_id, direction, buy_price, sell_price, pnl)
    ('2026-05-14T02:02:28Z', '2246650', 'DOWN', 0.43, 0.33, -1.16),
    ('2026-05-14T04:15:22Z', '2247771', 'UP',   0.50, 0.39, -1.09),
    ('2026-05-14T09:02:23Z', '2249081', 'DOWN', 0.41, 0.24, -2.08),
    ('2026-05-14T11:16:27Z', '2249552', 'UP',   0.42, 0.33, -1.12),
]

LOOKBACK = 120
OBI_DEPTH = 5


def iso_to_unix(s: str) -> float:
    return dt.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


def reconstruct_features(conn, market_id: str, end_ts: float):
    """重建 market 在 end_ts 时刻的 (120, 8) v5 特征矩阵。"""
    start_ms = int((end_ts - 180) * 1000)  # 多取 60s 滞后预热
    end_ms = int(end_ts * 1000)
    rows = conn.execute(
        "SELECT timestamp_ms, token_id, side, level, price, size "
        "FROM ob_snapshots WHERE market_id=? AND level<? "
        "AND timestamp_ms <= ? ORDER BY timestamp_ms",
        (market_id, OBI_DEPTH, end_ms)
    ).fetchall()
    if not rows:
        return None, None, None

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
    if len(samples) < 160:  # 需要 lookback + 40 滞后
        return None, None, None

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

    feat_cols = ['log_ret_1', 'log_ret_5', 'log_ret_20', 'mid_diff_1', 'vol_ratio',
                 'spread_z', 'obi_a', 'cross_log_ret']
    # 取最后 LOOKBACK 个
    feat = df.iloc[-LOOKBACK:][feat_cols].values.astype(np.float32)
    if feat.shape != (LOOKBACK, 8):
        return None, None, None

    return feat, df, samples


def get_post_entry_mid(conn, market_id: str, entry_ts: float, window_s: float = 60):
    """看入场后 N 秒内 mid_up 走势（spike 时机）。"""
    start_ms = int(entry_ts * 1000)
    end_ms = int((entry_ts + window_s) * 1000)
    rows = conn.execute(
        "SELECT timestamp_ms, token_id, side, price FROM ob_snapshots "
        "WHERE market_id=? AND level=0 AND timestamp_ms >= ? AND timestamp_ms <= ? "
        "ORDER BY timestamp_ms",
        (market_id, start_ms, end_ms)
    ).fetchall()
    if not rows:
        return []
    state = {}
    tokens = []
    mids = []
    for ts, tid, side, price in rows:
        if tid not in tokens and len(tokens) < 2:
            tokens.append(tid)
        state[(tid, side)] = price
        if len(tokens) >= 1 and (tokens[0], 'bid') in state and (tokens[0], 'ask') in state:
            mid = (state[(tokens[0], 'bid')] + state[(tokens[0], 'ask')]) / 2
            rel_s = (ts - start_ms) / 1000.0
            mids.append((rel_s, mid))
    return mids


def main():
    print("=" * 78)
    print("May 14 4 笔 SPIKE 屠杀微结构分析")
    print("=" * 78)

    # 加载 v5
    import torch
    import torch.nn as nn

    class _LSTM(nn.Module):
        def __init__(self):
            super().__init__()
            self.lstm = nn.LSTM(8, 48, 2, dropout=0.3, batch_first=True)
            self.dropout = nn.Dropout(0.3)
            self.fc = nn.Linear(48, 1)
        def forward(self, x):
            out, _ = self.lstm(x)
            return torch.sigmoid(self.fc(self.dropout(out[:, -1, :]))).squeeze(-1)

    meta = json.load(open(META))
    scaler = pickle.load(open(SCALER, 'rb'))
    model = _LSTM()
    model.load_state_dict(torch.load(WEIGHTS, map_location='cpu', weights_only=True))
    model.eval()
    print(f"V5 loaded, test_auc={meta['test_auc']:.4f}\n")

    conn = sqlite3.connect(DB)

    for i, (entry_iso, mid, direction, buy_px, sell_px, pnl) in enumerate(SPIKE_TRADES, 1):
        entry_ts = iso_to_unix(entry_iso)
        print(f"\n{'='*78}")
        print(f"笔 {i}: {entry_iso} 市场 {mid} {direction} @{buy_px:.2f} → {sell_px:.2f}  P&L=${pnl}")
        print('=' * 78)

        feat, df, samples = reconstruct_features(conn, mid, entry_ts)
        if feat is None:
            print(f"  [数据不足]")
            continue

        # 标准化 + LSTM 推理
        x_scaled = scaler.transform(feat.reshape(-1, 8)).reshape(feat.shape).astype(np.float32)
        with torch.no_grad():
            p_up = float(model(torch.FloatTensor(x_scaled).unsqueeze(0)).item())

        lstm_conf = p_up if direction == 'UP' else (1.0 - p_up)
        # min_conf 0.7 expected
        would_block = lstm_conf < 0.70

        print(f"  V5 LSTM: p_up={p_up:.3f}  lstm_conf={lstm_conf:.3f}  would_block={would_block}")
        if not would_block:
            print(f"    → V5 给了高置信度 → 放进入场（实际亏损 ${pnl}）")
        else:
            print(f"    → V5 应该拦截但没拦（min_conf=0.70 应阻止）— 检查实战逻辑")

        # 入场前微结构特征
        last_row = df.iloc[-1]
        print(f"\n  入场时 OB 状态:")
        print(f"    mid_a={last_row['mid_a']:.3f} spread={last_row['spread']:.3f} spread_z={last_row['spread_z']:.2f}")
        print(f"    log_ret_1={last_row['log_ret_1']:+.5f} log_ret_5={last_row['log_ret_5']:+.5f} log_ret_20={last_row['log_ret_20']:+.5f}")
        print(f"    vol_ratio={last_row['vol_ratio']:.2f} obi_a={last_row['obi_a']:+.3f} cross_log_ret={last_row['cross_log_ret']:+.5f}")

        # 入场前 60s mid 走势
        rel_60s = df.iloc[-60:]['mid_a'].values
        print(f"\n  入场前 60s mid_a:")
        print(f"    起点 {rel_60s[0]:.3f} → 终点 {rel_60s[-1]:.3f}  Δ={rel_60s[-1]-rel_60s[0]:+.3f}")
        print(f"    min={rel_60s.min():.3f} max={rel_60s.max():.3f} std={rel_60s.std():.4f}")

        # 入场后 mid 走势（看 SPIKE 时机）
        post = get_post_entry_mid(conn, mid, entry_ts, window_s=60)
        if post:
            print(f"\n  入场后 60s mid 走势:")
            samples_show = [(5, 10, 15, 20, 30, 45, 60)]
            for t_target in (5, 10, 15, 20, 30, 45, 60):
                closest = min(post, key=lambda x: abs(x[0] - t_target))
                if abs(closest[0] - t_target) < 5:
                    print(f"    t={t_target:3d}s  mid={closest[1]:.3f}  (rel={closest[0]:5.1f}s)")

    conn.close()

    print("\n" + "=" * 78)
    print("共性分析")
    print("=" * 78)
    print("\n看上面 4 笔的:")
    print("  1. V5 LSTM 给的 p_up — 是否高置信度？给方向对吗？")
    print("  2. 入场时特征：spread / vol_ratio / obi — 是否异常？")
    print("  3. 入场前 60s mid 走势 — 是横盘平静（informed 突袭）还是已经在波动？")
    print("  4. 入场后 SPIKE 时机 — 几秒后开始？")


if __name__ == '__main__':
    main()
