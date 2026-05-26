"""基建 #1: 每日 rolling 10 天 LSTM 重训 + atomic symlink 切换

完全隔离设计：
  - 不 import src/* （但复用 train_lstm_v7 的提取逻辑：直接 import ml.train_lstm_v7 的函数）
  - 写 ml/lstm_v_{YYYY-MM-DD}_*.{pt,pkl,json}
  - 原子更新 ml/lstm_latest_* symlinks
  - append ml/retrain_log.csv
  - 失败时不动 symlinks（主进程继续用昨日 model）

UTC 00:15 触发：sqlite 已 rollover，可读完整昨日数据。
日期范围:
  Train: 10 天 ago → 2 天 ago (10 天)
  Val:   1 天 ago (yesterday)

部署后 main 需要重启才会加载新 model（除非 inference 实现 mtime auto-reload）。
"""
from __future__ import annotations

import csv
import gzip
import json
import os
import pickle
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 复用 train_lstm_v7 的特征提取（独立 import，避免重写）
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import warnings
warnings.filterwarnings('ignore')

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, TensorDataset
from sklearn.metrics import roc_auc_score, accuracy_score, brier_score_loss
from sklearn.preprocessing import StandardScaler

OB_ARCHIVE = PROJECT_ROOT / "logs"  # 服务器上 sqlite 在 logs/
ML_DIR = PROJECT_ROOT / "ml"
INFRA_LOG = PROJECT_ROOT / "logs" / "infra.log"
RETRAIN_LOG_CSV = ML_DIR / "retrain_log.csv"
TMP_TRAIN = Path("/home/ubuntu/tmp_train")  # /tmp 太小（953MB），用 /home/ubuntu 下（30G 可用）

# 超参（与 v7 完全一致）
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

# 部署门槛
MIN_VAL_AUC = 0.55  # val_auc 低于此值不部署
MIN_TRAIN_SAMPLES = 1500  # 训练样本不足不部署

torch.manual_seed(42)
np.random.seed(42)


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} [rolling_retrain] {msg}"
    print(line)
    INFRA_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(INFRA_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


class TradingLSTM(nn.Module):
    def __init__(self, input_size=8, hidden_size=HIDDEN_SIZE, num_layers=NUM_LAYERS, dropout=DROPOUT):
        super().__init__()
        self.lstm = nn.LSTM(input_size, hidden_size, num_layers, dropout=dropout, batch_first=True)
        self.dropout = nn.Dropout(dropout)
        self.fc = nn.Linear(hidden_size, 1)

    def forward(self, x):
        out, _ = self.lstm(x)
        return torch.sigmoid(self.fc(self.dropout(out[:, -1, :]))).squeeze(-1)


def sqlite_available(date_str: str) -> bool:
    """检查指定日期 sqlite 是否可用（.sqlite 或 .sqlite.gz），不解压。"""
    raw = OB_ARCHIVE / f"ob_history_{date_str}.sqlite"
    gz = OB_ARCHIVE / f"ob_history_{date_str}.sqlite.gz"
    return raw.exists() or gz.exists()


def resolve_sqlite(date_str: str) -> tuple[Path | None, bool]:
    """返回 (sqlite_path_for_read, is_temp_decompressed)。
    若是 .gz 则解压到 TMP_TRAIN 并返回 temp 路径 + True（调用方必须 cleanup 释放磁盘）。
    """
    raw = OB_ARCHIVE / f"ob_history_{date_str}.sqlite"
    gz = OB_ARCHIVE / f"ob_history_{date_str}.sqlite.gz"
    if raw.exists():
        return raw, False
    if gz.exists():
        TMP_TRAIN.mkdir(parents=True, exist_ok=True)
        tmp_path = TMP_TRAIN / f"ob_history_{date_str}.sqlite"
        if not tmp_path.exists():
            log(f"  decompressing {gz.name} -> {tmp_path}")
            with gzip.open(gz, 'rb') as f_in, open(tmp_path, 'wb') as f_out:
                shutil.copyfileobj(f_in, f_out)
        return tmp_path, True
    return None, False


def cleanup_tmp_train() -> None:
    """删除 TMP_TRAIN 下所有 ob_history_*.sqlite。"""
    if not TMP_TRAIN.exists():
        return
    for f in TMP_TRAIN.glob("ob_history_*.sqlite"):
        try:
            f.unlink()
        except Exception as e:
            log(f"cleanup failed {f.name}: {e}")


def extract_with_timestamps(db_path: Path):
    """与 train_lstm_v7.py 同款提取（独立 import 太重，直接 inline）。

    May25 EV pivot: 额外返回每样本在决策时刻 (idx-1) 的 a_ask / b_ask，用于 val EV 计算。
    """
    if not db_path.exists():
        return None, None, None, None, None, None
    conn = sqlite3.connect(str(db_path))
    market_ids = [r[0] for r in conn.execute(
        "SELECT market_id FROM ob_snapshots WHERE level=0 GROUP BY market_id HAVING COUNT(*) > 500"
    )]
    X_list, y_list, ts_list, mids_list = [], [], [], []
    ask_a_list, ask_b_list = [], []  # May25: 决策时刻 ask 价（用于 val EV）
    for mid in market_ids:
        rows = conn.execute(
            "SELECT timestamp_ms, token_id, side, level, price, size "
            "FROM ob_snapshots WHERE market_id=? AND level<? ORDER BY timestamp_ms",
            (mid, OBI_DEPTH)
        ).fetchall()
        if len(rows) < 1000:
            continue
        state = {}; tokens = []; samples = []; last_ts = None
        for ts, tid, side, level, price, size in rows:
            if tid not in tokens and len(tokens) < 2:
                tokens.append(tid)
            if tid not in tokens:
                continue
            state[(tid, side, level)] = (price, size)
            if last_ts is None:
                last_ts = ts; continue
            if ts != last_ts:
                if len(tokens) == 2:
                    ta, tb = tokens
                    a_bid = state.get((ta, 'bid', 0), (0.0, 0.0))[0]
                    a_ask = state.get((ta, 'ask', 0), (1.0, 0.0))[0]
                    b_bid = state.get((tb, 'bid', 0), (0.0, 0.0))[0]
                    b_ask = state.get((tb, 'ask', 0), (1.0, 0.0))[0]
                    a_bs = sum(state.get((ta, 'bid', l), (0, 0))[1] for l in range(OBI_DEPTH))
                    a_as = sum(state.get((ta, 'ask', l), (0, 0))[1] for l in range(OBI_DEPTH))
                    tot = a_bs + a_as
                    obi = (a_bs - a_as) / tot if tot > 0 else 0.0
                    samples.append((last_ts, a_bid, a_ask, b_bid, b_ask, obi))
                last_ts = ts
        if len(samples) < 200: continue
        df = pd.DataFrame(samples, columns=['ts', 'a_bid', 'a_ask', 'b_bid', 'b_ask', 'obi_a'])
        df['rel_s'] = (df['ts'] - df['ts'].iloc[0]) / 1000.0
        df['mid_a'] = (df['a_bid'] + df['a_ask']) / 2
        df['mid_b'] = (df['b_bid'] + df['b_ask']) / 2
        df['log_ret_1'] = np.log(df['mid_a'] / df['mid_a'].shift(1)).replace([np.inf, -np.inf], 0).fillna(0)
        df['log_ret_5'] = np.log(df['mid_a'] / df['mid_a'].shift(10)).replace([np.inf, -np.inf], 0).fillna(0)
        df['log_ret_20'] = np.log(df['mid_a'] / df['mid_a'].shift(40)).replace([np.inf, -np.inf], 0).fillna(0)
        df['mid_diff_1'] = df['mid_a'].diff().fillna(0)
        v5 = df['log_ret_1'].rolling(10).std().fillna(0); v30 = df['log_ret_1'].rolling(60).std().fillna(0)
        df['vol_ratio'] = (v5 / v30.replace(0, 1e-8)).clip(-10, 10).fillna(0)
        df['spread'] = df['a_ask'] - df['a_bid']
        sm = df['spread'].rolling(120, min_periods=20).mean(); sd = df['spread'].rolling(120, min_periods=20).std()
        df['spread_z'] = ((df['spread'] - sm) / sd.replace(0, 1e-8)).clip(-5, 5).fillna(0)
        df['obi_a'] = df['obi_a'].rolling(5, min_periods=1).mean().fillna(0)
        lrb = np.log(df['mid_b'] / df['mid_b'].shift(1)).replace([np.inf, -np.inf], 0).fillna(0)
        df['cross_log_ret'] = (df['log_ret_1'] - lrb).fillna(0)
        idx = df['rel_s'].searchsorted(SAMPLE_AT_S)
        if idx < LOOKBACK: continue
        cols = ['log_ret_1', 'log_ret_5', 'log_ret_20', 'mid_diff_1', 'vol_ratio', 'spread_z', 'obi_a', 'cross_log_ret']
        feat = df.iloc[idx - LOOKBACK:idx][cols].values
        if feat.shape != (LOOKBACK, 8): continue
        last_idx = df['rel_s'].searchsorted(df['rel_s'].iloc[-1] - 30)
        last_mids = df['mid_a'].iloc[last_idx:].mean()
        if last_mids > WIN_THRESHOLD: lbl = 1
        elif last_mids < (1 - WIN_THRESHOLD): lbl = 0
        else: continue
        X_list.append(feat); y_list.append(lbl)
        ts_list.append(int(df['ts'].iloc[idx - 1])); mids_list.append(mid)
        # 决策时刻 ask（idx-1 是 feature window 最后一格，即"现在"）
        ask_a_list.append(float(df['a_ask'].iloc[idx - 1]))
        ask_b_list.append(float(df['b_ask'].iloc[idx - 1]))
    conn.close()
    if not X_list:
        return None, None, None, None, None, None
    return (np.array(X_list, dtype=np.float32), np.array(y_list),
            np.array(ts_list, dtype=np.int64), np.array(mids_list),
            np.array(ask_a_list, dtype=np.float32), np.array(ask_b_list, dtype=np.float32))


def train(model, train_loader, val_loader):
    optimizer = torch.optim.Adam(model.parameters(), lr=LR)
    criterion = nn.BCELoss()
    best_val_auc = 0.0
    best_weights = None
    patience_counter = 0
    for epoch in range(EPOCHS):
        model.train()
        for X, y in train_loader:
            optimizer.zero_grad()
            pred = model(X); loss = criterion(pred, y); loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
        model.eval()
        all_pred, all_y = [], []
        with torch.no_grad():
            for X, y in val_loader:
                all_pred.extend(model(X).numpy()); all_y.extend(y.numpy())
        val_auc = roc_auc_score(all_y, all_pred) if len(set(all_y)) > 1 else 0.5
        if val_auc > best_val_auc:
            best_val_auc = val_auc
            best_weights = {k: v.clone() for k, v in model.state_dict().items()}
            patience_counter = 0
        else:
            patience_counter += 1
            if patience_counter >= PATIENCE:
                log(f"early stop at epoch {epoch+1}, best val_auc={best_val_auc:.4f}")
                break
    model.load_state_dict(best_weights)
    return model, best_val_auc


def atomic_symlink(target: Path, link_name: Path) -> None:
    """原子更新 symlink。"""
    tmp = link_name.with_suffix(link_name.suffix + ".new")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    tmp.symlink_to(target.name)  # 相对路径，便于 ml/ 目录移植
    os.replace(tmp, link_name)


def append_retrain_log(date: str, status: str, val_auc: float | None, train_size: int, msg: str = "") -> None:
    """append ml/retrain_log.csv。"""
    is_new = not RETRAIN_LOG_CSV.exists()
    with open(RETRAIN_LOG_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(["run_at_utc", "target_date", "status", "val_auc", "train_size", "msg"])
        w.writerow([
            datetime.now(timezone.utc).isoformat(), date, status,
            f"{val_auc:.4f}" if val_auc is not None else "", train_size, msg,
        ])


def main() -> int:
    today = datetime.now(timezone.utc).date()
    val_date = today - timedelta(days=1)
    train_dates = [today - timedelta(days=d) for d in range(2, 12)]  # 10 天
    log(f"target: train {train_dates[-1]}~{train_dates[0]}, val {val_date}")

    # 1. 检查数据完整性（不解压，只 stat）
    missing = []
    for d in train_dates:
        if not sqlite_available(d.isoformat()):
            missing.append(f"ob_history_{d.isoformat()}.sqlite[.gz]")
    if not sqlite_available(val_date.isoformat()):
        missing.append(f"ob_history_{val_date.isoformat()}.sqlite[.gz]")
    if missing:
        msg = f"missing sqlites: {missing}"
        log(f"SKIP — {msg}")
        append_retrain_log(today.isoformat(), "SKIP_MISSING_DATA", None, 0, msg)
        return 0

    # 2. 抽取数据 — 流式：解压 1 个 → extract → 立刻删除 → 下一个
    # 避免一次性解压 10 个 sqlite (~30GB) 撑爆磁盘
    log("extracting train data (streaming decompress)...")
    train_parts = []
    for d in train_dates:
        date_str = d.isoformat()
        path, is_temp = resolve_sqlite(date_str)
        if path is None:
            log(f"  {date_str}: resolve failed")
            continue
        try:
            X, y, ts, mids, ask_a, ask_b = extract_with_timestamps(path)
        finally:
            # 关键：抽完立刻释放 ~3GB
            if is_temp and path.exists():
                path.unlink()
        if X is None:
            log(f"  {date_str}: 0 samples")
            continue
        log(f"  {date_str}: {len(X)} samples")
        train_parts.append((X, y, ts, mids, ask_a, ask_b))
    if not train_parts:
        msg = "no train data extracted"
        log(f"SKIP — {msg}")
        append_retrain_log(today.isoformat(), "SKIP_NO_DATA", None, 0, msg)
        return 0
    X_train = np.concatenate([p[0] for p in train_parts])
    y_train = np.concatenate([p[1] for p in train_parts])
    ts_train = np.concatenate([p[2] for p in train_parts])
    mids_train = np.concatenate([p[3] for p in train_parts])
    # train ask 暂不用（仅 val EV 用），但保留供未来使用
    # ask_a_train = np.concatenate([p[4] for p in train_parts])
    # ask_b_train = np.concatenate([p[5] for p in train_parts])

    log("extracting val data...")
    val_path, val_is_temp = resolve_sqlite(val_date.isoformat())
    try:
        X_val, y_val, ts_val, mids_val, ask_a_val, ask_b_val = extract_with_timestamps(val_path)
    finally:
        if val_is_temp and val_path and val_path.exists():
            val_path.unlink()
    if X_val is None or len(X_val) < 50:
        msg = f"val data insufficient ({len(X_val) if X_val is not None else 0})"
        log(f"SKIP — {msg}")
        append_retrain_log(today.isoformat(), "SKIP_NO_VAL", None, len(X_train), msg)
        cleanup_tmp_train()
        return 0

    log(f"train: {len(X_train)} | val: {len(X_val)}")
    if len(X_train) < MIN_TRAIN_SAMPLES:
        msg = f"train samples {len(X_train)} < {MIN_TRAIN_SAMPLES}"
        log(f"SKIP — {msg}")
        append_retrain_log(today.isoformat(), "SKIP_TRAIN_SMALL", None, len(X_train), msg)
        return 0

    # 3. assert no future leak
    assert ts_train.max() < ts_val.min(), "FUTURE LEAK detected: train.max >= val.min"
    train_set = set(mids_train.tolist()); val_set = set(mids_val.tolist())
    overlap = train_set & val_set
    assert not overlap, f"market overlap train/val: {overlap}"
    log("future-leak asserts passed")

    # 4. 标准化 + 训练
    scaler = StandardScaler()
    scaler.fit(X_train.reshape(-1, X_train.shape[-1]))
    X_train_s = scaler.transform(X_train.reshape(-1, X_train.shape[-1])).reshape(X_train.shape).astype(np.float32)
    X_val_s = scaler.transform(X_val.reshape(-1, X_val.shape[-1])).reshape(X_val.shape).astype(np.float32)

    train_loader = DataLoader(TensorDataset(torch.FloatTensor(X_train_s),
                                            torch.FloatTensor(y_train.astype(np.float32))),
                              batch_size=BATCH, shuffle=True)
    val_loader = DataLoader(TensorDataset(torch.FloatTensor(X_val_s),
                                          torch.FloatTensor(y_val.astype(np.float32))),
                            batch_size=BATCH)

    log("training...")
    model = TradingLSTM(input_size=X_train.shape[-1])
    model, val_auc = train(model, train_loader, val_loader)

    # val acc
    model.eval()
    with torch.no_grad():
        val_pred = model(torch.FloatTensor(X_val_s)).numpy()
    val_acc = accuracy_score(y_val, (val_pred > 0.5).astype(int))
    val_brier = brier_score_loss(y_val, val_pred)
    log(f"val_auc={val_auc:.4f} val_acc={val_acc:.4f} val_brier={val_brier:.4f}")

    # Temperature scaling (May 21): LBFGS 在 val set 最小化 NLL 拟合 T
    val_probs_clipped = np.clip(val_pred, 1e-6, 1 - 1e-6)
    val_logits = np.log(val_probs_clipped / (1.0 - val_probs_clipped))
    val_logits_t = torch.FloatTensor(val_logits)
    val_y_t = torch.FloatTensor(y_val.astype(np.float32))
    T_param = torch.nn.Parameter(torch.ones(1))
    T_opt = torch.optim.LBFGS([T_param], lr=0.01, max_iter=50)

    def _t_closure() -> torch.Tensor:
        T_opt.zero_grad()
        scaled = torch.sigmoid(val_logits_t / T_param.clamp(min=0.1))
        loss = nn.functional.binary_cross_entropy(scaled, val_y_t)
        loss.backward()
        return loss

    T_opt.step(_t_closure)
    temperature = float(T_param.clamp(min=0.1).item())
    log(f"temperature fit: T={temperature:.4f} (val NLL minimized)")

    # === May25 EV pivot: val EV 计算 ===
    # 模型预测 P(token_a wins) = p。决策：p>0.5 买 a，else 买 b。
    # 与 live system 一致：用 T-scaled 概率作为 conf。
    FEE = 0.02
    p_cal = 1.0 / (1.0 + np.exp(-val_logits / max(temperature, 0.1)))  # T-calibrated prob of a winning

    def _compute_ev(mask: np.ndarray, p: np.ndarray, y: np.ndarray,
                    ask_a: np.ndarray, ask_b: np.ndarray) -> tuple[int, float, float, float]:
        """返回 (n, wr, avg_ask, ev_per_share)"""
        if not mask.any():
            return 0, 0.0, 0.0, 0.0
        # 方向：p>0.5 买 a, 否则买 b
        buy_a = p > 0.5
        # ask 价
        ask = np.where(buy_a, ask_a, ask_b)
        # 命中：买 a 且 a 赢 (y=1), 或 买 b 且 b 赢 (y=0)
        won = np.where(buy_a, y == 1, y == 0)
        # EV per share
        ev_per_share = np.where(won, 1 - ask - FEE, -ask - FEE)
        sub_mask = mask
        sub_ask = ask[sub_mask]
        sub_won = won[sub_mask]
        sub_ev = ev_per_share[sub_mask]
        return (int(sub_mask.sum()), float(sub_won.mean()),
                float(sub_ask.mean()), float(sub_ev.mean()))

    # conf = max(p, 1-p) = 信号对自己预测的把握度
    conf_cal = np.maximum(p_cal, 1 - p_cal)
    # 全样本 EV (任意 conf)
    n_all, wr_all, ask_all, ev_all = _compute_ev(
        np.ones_like(conf_cal, dtype=bool), p_cal, y_val.astype(int), ask_a_val, ask_b_val)
    # conf>=0.65 / 0.70 / 0.75 / 0.80 (live 触发段)
    ev_buckets = {}
    for thr in (0.65, 0.70, 0.75, 0.80):
        mask = conf_cal >= thr
        n, wr, ask, ev = _compute_ev(mask, p_cal, y_val.astype(int), ask_a_val, ask_b_val)
        ev_buckets[f"conf>={thr:.2f}"] = {"n": n, "wr": round(wr, 3),
                                           "avg_ask": round(ask, 3),
                                           "ev_per_share": round(ev, 4)}
    log(f"val EV (all): n={n_all} WR={wr_all*100:.1f}% avg_ask={ask_all:.3f} EV/sh={ev_all:+.4f}$")
    for thr in (0.75, 0.80):
        b = ev_buckets[f"conf>={thr:.2f}"]
        log(f"val EV (conf>={thr}): n={b['n']} WR={b['wr']*100:.1f}% avg_ask={b['avg_ask']:.3f} EV/sh={b['ev_per_share']:+.4f}$")

    # 5. 部署门槛
    if val_auc < MIN_VAL_AUC:
        msg = f"val_auc {val_auc:.4f} < {MIN_VAL_AUC} 不部署"
        log(msg)
        append_retrain_log(today.isoformat(), "REJECT_LOW_AUC", val_auc, len(X_train), msg)
        return 0

    # May26 D: val_ev 部署 gate — 拦截 -EV 模型 (避免污染 LFE SHADOW 数据)
    # 检查 conf>=0.75 桶 (n 一般 ~50-80，统计稳定段)
    MIN_VAL_EV_075 = -0.02  # 容忍微弱 -EV (n=67 噪音)，但不让 -$0.05+ 上线
    val_ev_075 = ev_buckets.get("conf>=0.75", {}).get("ev_per_share", 0.0)
    n_075 = ev_buckets.get("conf>=0.75", {}).get("n", 0)
    if n_075 >= 20 and val_ev_075 < MIN_VAL_EV_075:
        msg = (f"val_ev (conf>=0.75) {val_ev_075:+.4f}$ < {MIN_VAL_EV_075}$ (n={n_075})"
               f" 不部署 (保留昨日模型)")
        log(msg)
        append_retrain_log(today.isoformat(), "REJECT_LOW_VAL_EV", val_auc, len(X_train), msg)
        return 0

    # 6. 保存 + atomic symlink
    today_str = today.isoformat()
    w_path = ML_DIR / f"lstm_v_{today_str}_weights.pt"
    s_path = ML_DIR / f"lstm_v_{today_str}_scaler.pkl"
    m_path = ML_DIR / f"lstm_v_{today_str}_meta.json"
    torch.save(model.state_dict(), w_path)
    with open(s_path, "wb") as f: pickle.dump(scaler, f)
    with open(m_path, "w", encoding="utf-8") as f:
        json.dump({
            "lookback": LOOKBACK, "sample_at_s": SAMPLE_AT_S,
            "input_size": 8, "hidden_size": HIDDEN_SIZE, "num_layers": NUM_LAYERS,
            "features": ['log_ret_1', 'log_ret_5', 'log_ret_20', 'mid_diff_1', 'vol_ratio',
                         'spread_z', 'obi_a', 'cross_log_ret'],
            "val_auc": float(val_auc), "val_acc": float(val_acc), "val_brier": float(val_brier),
            "test_auc": float(val_auc),  # 兼容字段：rolling retrain 无独立 test set，回退 val_auc
            "test_acc": float(val_acc),
            "test_brier": float(val_brier),
            "temperature": temperature,  # May 21 校准修复，inference 用
            # May25 EV pivot: 真正衡量"模型能否赚钱"的指标
            "val_ev_all_per_share": round(ev_all, 4),
            "val_ev_buckets": ev_buckets,  # conf>=0.65/0.70/0.75/0.80 各桶 EV
            "train_size": len(X_train), "val_size": len(X_val),
            "trained_at_utc": datetime.now(timezone.utc).isoformat(),
            "train_dates": [d.isoformat() for d in train_dates],
            "val_date": val_date.isoformat(),
        }, f, indent=2)
    log(f"saved {w_path.name}")

    # atomic symlink 更新
    atomic_symlink(w_path, ML_DIR / "lstm_latest_weights.pt")
    atomic_symlink(s_path, ML_DIR / "lstm_latest_scaler.pkl")
    atomic_symlink(m_path, ML_DIR / "lstm_latest_meta.json")
    log("symlinks updated → lstm_latest_*")

    # 7. 清理 30 天前旧版本（保留最近 30 + symlinks）
    cutoff = today - timedelta(days=30)
    for f in ML_DIR.glob("lstm_v_*"):
        try:
            date_part = f.name.split("lstm_v_")[1].split("_")[0]
            file_date = datetime.fromisoformat(date_part).date()
            if file_date < cutoff:
                f.unlink()
                log(f"cleaned old: {f.name}")
        except Exception:
            continue

    append_retrain_log(today.isoformat(), "DEPLOYED", val_auc, len(X_train),
                       f"val_acc={val_acc:.3f}")
    cleanup_tmp_train()
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
