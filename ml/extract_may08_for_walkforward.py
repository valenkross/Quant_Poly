"""服务器端运行：从 ob_history_2026-05-08.sqlite 抽 v2 features，保存为 .npz。
本地下载后做 walk-forward AUC 评估。"""
import sqlite3, sys, os
import numpy as np
import pandas as pd
import warnings
warnings.filterwarnings('ignore')

DB = '/home/ubuntu/Quant_Poly/logs/ob_history_2026-05-08.sqlite'
OUT = '/home/ubuntu/Quant_Poly/_staging/may08_v2_features.npz'

LOOKBACK = 120
SAMPLE_AT_S = 90
WIN_THRESHOLD = 0.7
OBI_DEPTH = 5

def extract(db_path):
    conn = sqlite3.connect(db_path)
    market_ids = [r[0] for r in conn.execute(
        "SELECT market_id FROM ob_snapshots WHERE level=0 GROUP BY market_id HAVING COUNT(*) > 500"
    )]
    print(f"  Markets with >500 rows: {len(market_ids)}")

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
    print(f"  Extracted {len(X_list)} samples, skipped {skipped}")
    return np.array(X_list, dtype=np.float32), np.array(y_list)

if __name__ == '__main__':
    print(f"Extracting from {DB}...")
    X, y = extract(DB)
    np.savez_compressed(OUT, X=X, y=y)
    print(f"Saved to {OUT}: {X.shape} | UP={int(y.sum())}/DOWN={int((y==0).sum())}")
