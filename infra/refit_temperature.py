"""Walk-forward Temperature 拟合 (Tier 1 Day 1, 2026-05-24)

用最近 24h SHADOW 实战数据（含 Gamma 结算结果）重新拟合 T，
覆盖 retrain 用 val set 拟合的 T。原因：val_auc 0.76-0.79 但实战 conf>=0.75
WR 50-60% — val/live gap 暗示 T 在 val 上拟合不能反映实战校准。

流程：
  1. 读 last 24h logs/system.log 抓 [LSTM_SHADOW] 事件
  2. dedupe (market, dir) 取首笔
  3. 查 Gamma 拿 outcome
  4. LBFGS 在 (p_up, outcome) 对子上拟合 T 最小化 NLL
  5. 写回 ml/lstm_latest_meta.json 的 temperature 字段
  6. 下次 restart (cron 00:55) 自动加载新 T

兜底：样本不足 (< MIN_SAMPLES) 时不动 meta，记日志并退出。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOG = PROJECT_ROOT / "logs" / "system.log"
META = PROJECT_ROOT / "ml" / "lstm_latest_meta.json"
INFRA_LOG = PROJECT_ROOT / "logs" / "infra.log"

LOOKBACK_HOURS = 24
MIN_SAMPLES = 30  # 少于这个不更新
T_MIN, T_MAX = 0.3, 3.0  # 拟合 T_fit 的安全边界（防止 LBFGS 跑飞）
# May29: T_effective 收紧 clamp 到历史最佳表现范围
# 第一版 [0.85, 1.15] 实测: T=1.15 仍让 max conf 卡在 0.751 (打不到 0.80)
# 收紧到 [0.85, 1.05] - 5-24 T=1.065 那天表现最佳 (conf>=0.80 WR 90.9%)
# T<=1.05 才能让 raw logit 1.5+ 信号突破 conf 0.80
T_EFF_MIN, T_EFF_MAX = 0.85, 1.05

SHADOW_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ \[\w+\] .*'
    r'\[LSTM_SHADOW\] (UP|DOWN) 市场=(\d+) p_up=([\d.]+) lstm_conf=([\d.]+)'
)


def log(msg: str) -> None:
    """May25 修：不再 print + 写文件双写（cron `>> infra.log 2>&1` 会导致双写）。"""
    line = f"{datetime.now(timezone.utc).isoformat()} [refit_temperature] {msg}"
    print(line, flush=True)


def fetch_outcome(market_id: str) -> str:
    """返回 'UP' / 'DOWN' / 'UNSETTLED' / 'ERROR'"""
    try:
        r = requests.get(f"https://gamma-api.polymarket.com/markets/{market_id}", timeout=8)
        if r.status_code != 200:
            return "ERROR"
        m = r.json()
        if not m.get("closed", False):
            return "UNSETTLED"
        prices = m.get("outcomePrices")
        if isinstance(prices, str):
            prices = json.loads(prices)
        if not prices:
            return "UNCLEAR"
        if prices[0] in ("1", 1, "1.0", 1.0):
            return "UP"
        if prices[1] in ("1", 1, "1.0", 1.0):
            return "DOWN"
        return "UNCLEAR"
    except Exception:
        return "ERROR"


def fit_temperature(pairs: list) -> float:
    """LBFGS 在 (p_up, y) 上拟合 T 最小化 NLL。
    pairs: [(p_up, y), ...] 其中 y ∈ {0,1}, 1=UP-wins
    返回 clamp 到 [T_MIN, T_MAX] 的 T。
    """
    import torch
    import torch.nn as nn

    p = torch.tensor([x[0] for x in pairs], dtype=torch.float32)
    y = torch.tensor([x[1] for x in pairs], dtype=torch.float32)
    p_clip = torch.clamp(p, 1e-6, 1 - 1e-6)
    # 反求 logit
    logits = torch.log(p_clip / (1 - p_clip))

    T_param = nn.Parameter(torch.ones(1))
    opt = torch.optim.LBFGS([T_param], lr=0.01, max_iter=100)

    def closure():
        opt.zero_grad()
        T_safe = T_param.clamp(min=T_MIN, max=T_MAX)
        scaled = torch.sigmoid(logits / T_safe)
        loss = nn.functional.binary_cross_entropy(scaled, y)
        loss.backward()
        return loss

    opt.step(closure)
    T = float(T_param.clamp(min=T_MIN, max=T_MAX).item())
    return T


def main() -> int:
    if not META.exists():
        log("❌ meta.json 不存在，退出")
        return 1
    if not LOG.exists():
        log("❌ system.log 不存在，退出")
        return 1

    # 1. 抽 SHADOW 事件
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=LOOKBACK_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    events = []
    with open(LOG, encoding="utf-8", errors="ignore") as f:
        for line in f:
            m = SHADOW_RE.search(line)
            if not m:
                continue
            ts, direction, market, p_up, _conf = m.groups()
            if ts < cutoff:
                continue
            events.append({"ts": ts, "dir": direction, "market": market, "p_up": float(p_up)})

    log(f"窗口 {cutoff} 起，原始 SHADOW 事件: {len(events)}")

    # 2. dedupe by (market, dir)
    seen = {}
    for ev in events:
        key = (ev["market"], ev["dir"])
        if key not in seen or ev["ts"] < seen[key]["ts"]:
            seen[key] = ev
    unique = list(seen.values())
    log(f"dedupe (market, dir): {len(unique)}")

    # 3. 查 Gamma
    resolved_pairs = []  # (p_up, y) where y=1 if UP wins
    n_settled = 0
    n_unsettled = 0
    n_error = 0
    for ev in unique:
        outcome = fetch_outcome(ev["market"])
        if outcome == "UP":
            resolved_pairs.append((ev["p_up"], 1.0))
            n_settled += 1
        elif outcome == "DOWN":
            resolved_pairs.append((ev["p_up"], 0.0))
            n_settled += 1
        elif outcome == "UNSETTLED":
            n_unsettled += 1
        else:
            n_error += 1
    log(f"已结算={n_settled}, 未结算={n_unsettled}, 错误={n_error}")

    if len(resolved_pairs) < MIN_SAMPLES:
        log(f"⚠️ 样本不足 ({len(resolved_pairs)} < {MIN_SAMPLES})，不更新 T")
        return 0

    # 4. 拟合（注意：拟合的是对已经过 T_current 缩放后的 p_up，需补偿）
    T_fit = fit_temperature(resolved_pairs)
    log(f"原始拟合 T_fit = {T_fit:.4f} (基于 {len(resolved_pairs)} 实战样本)")

    # 5. 读旧 meta + 计算 T_effective
    # SHADOW 日志记录的 p_up = sigmoid(z / T_current)
    # 拟合时 logit(p_up) = z / T_current，再 sigmoid(logit/T_fit) = sigmoid(z/(T_current * T_fit))
    # 所以应用到 raw logit z 的等效 T_effective = T_current × T_fit
    with open(META, encoding="utf-8") as f:
        meta = json.load(f)
    T_current = float(meta.get("temperature", 1.0))
    T_val_fit = float(meta.get("temperature_val_fit", T_current))  # 保存原 val-fit T
    T_effective_raw = T_current * T_fit
    # May29: 收紧 clamp 到 [T_EFF_MIN, T_EFF_MAX] = [0.85, 1.15]
    # 防止 walk-forward 把 T 推到 1.3+ 区间（卡死高 conf 段, HTS 零触发）
    T_effective = max(T_EFF_MIN, min(T_EFF_MAX, T_effective_raw))
    _clamped = (abs(T_effective - T_effective_raw) > 1e-6)
    log(f"T_current={T_current:.4f} × T_fit={T_fit:.4f} = T_raw={T_effective_raw:.4f}")
    if _clamped:
        log(f"⚠️ T_raw={T_effective_raw:.4f} clamp 到 [{T_EFF_MIN},{T_EFF_MAX}] → T_effective={T_effective:.4f}")
    else:
        log(f"T_effective={T_effective:.4f} (在 clamp 范围内)")
    log(f"对比: val-fit={T_val_fit:.4f}, 当前 inference T={T_current:.4f}, 新 T={T_effective:.4f}")

    # 6. 写回 meta（保留 val-fit 字段便于审计）
    meta["temperature"] = T_effective
    meta["temperature_val_fit"] = T_val_fit
    meta["temperature_live_fit"] = T_effective
    meta["temperature_live_fit_raw"] = T_fit  # 未补偿的拟合值，便于诊断
    meta["temperature_live_fit_raw_eff"] = T_effective_raw  # May29: 未 clamp 的 T_eff
    meta["temperature_live_fit_samples"] = len(resolved_pairs)
    meta["temperature_live_fit_at"] = datetime.now(timezone.utc).isoformat()

    # atomic write via tmp file
    tmp_path = str(META) + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    os.replace(tmp_path, str(META))
    log(f"✅ meta.json 更新成功，下次 restart 后 inference 用 T={T_effective:.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
