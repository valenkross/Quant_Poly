"""调查 LSTM live vs offline 40pp gap。

方法：
  1. 从 system.log 解析 [LSTM_SHADOW] 事件，提取每次 (timestamp, market_id, direction, live_p_up)
  2. 用同 timestamp + market_id 离线重建特征 → 用同 LSTM model 推理 → offline_p_up
  3. 对比 live_p_up vs offline_p_up
  4. 如果偏差 ≫ 浮点误差（>0.05） → 实盘 feature 计算有 bug
"""
import re
import sqlite3
import json
import pickle
import sys
import datetime as dt
import math

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import warnings
warnings.filterwarnings('ignore')


SYSTEM_LOG = sys.argv[1] if len(sys.argv) > 1 else "data/system_may14.log"  # 本地副本路径
SQLITE_GLOB = sys.argv[2] if len(sys.argv) > 2 else "data/ob_archive/ob_history_2026-05-14.sqlite"
MODEL_VERSION = sys.argv[3] if len(sys.argv) > 3 else "v5"  # v5 or v6
ML_ROOT = sys.argv[4] if len(sys.argv) > 4 else "D:/cc_workspace/Quant_Poly/ml"
WEIGHTS = f"{ML_ROOT}/lstm_{MODEL_VERSION}_weights.pt"
SCALER = f"{ML_ROOT}/lstm_{MODEL_VERSION}_scaler.pkl"
META = f"{ML_ROOT}/lstm_{MODEL_VERSION}_meta.json"

LOG_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
    r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+) '
    r'would_block=(True|False)'
)
# 也匹配 BLOCK_ENTRY（live active 模式日志）
BLOCK_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
    r'\[LSTM_BLOCK_ENTRY\] (UP|DOWN) .*p_up=([\d.]+) → conf=([\d.]+) < ([\d.]+) '
    r'市场=(\w+)'
)

LOOKBACK = 120
OBI_DEPTH = 5


class _TradingLSTM(nn.Module):
    def __init__(self, input_size=8, hidden_size=48, num_layers=2, dropout=0.3):
        super().__init__()
        self.lstm = nn.LSTM(input_size, hidden_size, num_layers, dropout=dropout, batch_first=True)
        self.dropout = nn.Dropout(dropout)
        self.fc = nn.Linear(hidden_size, 1)

    def forward(self, x):
        out, _ = self.lstm(x)
        return torch.sigmoid(self.fc(self.dropout(out[:, -1, :]))).squeeze(-1)


def parse_log(path: str):
    """从 system.log 提取 LSTM live 决策。"""
    events = []
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                m = LOG_RE.search(line)
                if m:
                    ts, direction, market, p_up, conf, would_block = m.groups()
                    events.append({
                        "ts_str": ts,
                        "direction": direction,
                        "market": market,
                        "live_p_up": float(p_up),
                        "live_conf": float(conf),
                        "would_block": would_block == "True",
                        "kind": "SHADOW",
                    })
                    continue
                m = BLOCK_RE.search(line)
                if m:
                    ts, direction, p_up, conf, _min, market = m.groups()
                    events.append({
                        "ts_str": ts,
                        "direction": direction,
                        "market": market,
                        "live_p_up": float(p_up),
                        "live_conf": float(conf),
                        "would_block": True,
                        "kind": "BLOCK",
                    })
    except FileNotFoundError:
        print(f"日志文件不存在: {path}")
    return events


def reconstruct_features_at(conn, market_id: str, sample_ts_ms: int):
    """同 v6 训练脚本特征计算，在 sample_ts_ms 时刻取窗口。"""
    rows = conn.execute(
        "SELECT timestamp_ms, token_id, side, level, price, size "
        "FROM ob_snapshots WHERE market_id=? AND level<? "
        "AND timestamp_ms <= ? ORDER BY timestamp_ms",
        (market_id, OBI_DEPTH, sample_ts_ms)
    ).fetchall()
    if len(rows) < 1000:
        return None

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
        return None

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
    feat = df.iloc[-LOOKBACK:][feat_cols].values.astype(np.float32)
    if feat.shape != (LOOKBACK, 8):
        return None
    return feat


def main():
    print(f"Model: {MODEL_VERSION}")
    print(f"Log:   {SYSTEM_LOG}")
    print(f"DB:    {SQLITE_GLOB}")

    events = parse_log(SYSTEM_LOG)
    print(f"\n解析 LSTM 事件: {len(events)}")
    if not events:
        print("⚠ 无 LSTM 事件可对比。需服务器跑一段后再做。")
        return

    # 加载模型
    meta = json.load(open(META))
    scaler = pickle.load(open(SCALER, "rb"))
    model = _TradingLSTM(input_size=meta["input_size"], hidden_size=meta["hidden_size"],
                          num_layers=meta["num_layers"])
    model.load_state_dict(torch.load(WEIGHTS, map_location="cpu", weights_only=True))
    model.eval()
    print(f"模型 {MODEL_VERSION} loaded, test_auc={meta['test_auc']:.4f}")

    conn = sqlite3.connect(SQLITE_GLOB)

    # 对每个 live 事件做离线回测
    results = []
    for ev in events:
        # ts_str → unix ms
        ts_dt = dt.datetime.fromisoformat(ev["ts_str"]).replace(tzinfo=dt.timezone.utc)
        sample_ts_ms = int(ts_dt.timestamp() * 1000)
        feat = reconstruct_features_at(conn, ev["market"], sample_ts_ms)
        if feat is None:
            results.append({**ev, "offline_p_up": None, "diff": None, "status": "NO_DATA"})
            continue
        x = scaler.transform(feat.reshape(-1, 8)).reshape(feat.shape).astype(np.float32)
        with torch.no_grad():
            p_up_off = float(model(torch.FloatTensor(x).unsqueeze(0)).item())
        diff = p_up_off - ev["live_p_up"]
        status = "MATCH" if abs(diff) < 0.05 else "MISMATCH"
        results.append({**ev, "offline_p_up": p_up_off, "diff": diff, "status": status})

    conn.close()

    # 统计
    n = len(results)
    n_no_data = sum(1 for r in results if r["status"] == "NO_DATA")
    n_match = sum(1 for r in results if r["status"] == "MATCH")
    n_mismatch = sum(1 for r in results if r["status"] == "MISMATCH")
    print(f"\n样本: 总 {n} | MATCH {n_match} | MISMATCH {n_mismatch} | NO_DATA {n_no_data}")

    decided = [r for r in results if r["status"] in ("MATCH", "MISMATCH")]
    if decided:
        diffs = np.array([r["diff"] for r in decided])
        print(f"|diff| mean={np.abs(diffs).mean():.4f}  p50={np.median(np.abs(diffs)):.4f}  "
              f"p95={np.percentile(np.abs(diffs), 95):.4f}  max={np.abs(diffs).max():.4f}")

    # Show 10 worst mismatches
    mismatches = [r for r in results if r["status"] == "MISMATCH"]
    mismatches.sort(key=lambda x: abs(x["diff"]), reverse=True)
    print(f"\nTop 10 mismatch:")
    print(f"{'时间':<20} {'市场':<10} {'dir':<4} {'live p':<8} {'offline p':<10} {'diff':<8}")
    for r in mismatches[:10]:
        print(f"{r['ts_str']:<20} {r['market'][:10]:<10} {r['direction']:<4} "
              f"{r['live_p_up']:<8.3f} {r['offline_p_up']:<10.3f} {r['diff']:+.3f}")

    # 判定
    print("\n" + "=" * 70)
    if n_mismatch > n_match:
        print("[BUG] live-vs-offline 大量不一致 → 实盘特征计算与训练不对齐")
    elif n_mismatch > 0.1 * decided.__len__():
        print("[警告] 部分不一致 → 检查 throttle / 滞后样本对齐")
    else:
        print("[OK] live ≈ offline → 实盘特征对齐，gap 来自其他因素（drift / 实际 market 区别）")


if __name__ == "__main__":
    main()
