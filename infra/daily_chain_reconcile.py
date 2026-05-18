"""基建 #4: 每日链上对账 — Polymarket Data API + trades.csv

完全隔离设计：
  - 不 import src/*
  - 读 logs/trades.csv + logs/positions.json
  - 调 Polymarket Data API（不需要 Polygon RPC，更稳定）
  - 写 reports/chain_drift_{YYYY-MM-DD}.csv
  - drift > THRESHOLD 触发 [ALERT]

每日 UTC 01:15 触发。
"""
from __future__ import annotations

import csv
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import requests
except ImportError:
    print("requests missing", file=sys.stderr)
    sys.exit(2)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TRADES_CSV = PROJECT_ROOT / "logs" / "trades.csv"
POSITIONS_JSON = PROJECT_ROOT / "logs" / "positions.json"
INFRA_LOG = PROJECT_ROOT / "logs" / "infra.log"
REPORTS = PROJECT_ROOT / "reports"
DRIFT_CSV = REPORTS / "chain_drift_history.csv"

# Proxy wallet 地址 — 从环境变量或硬编码（部署时确认）
PROXY_WALLET = os.getenv(
    "POLYMARKET_PROXY_WALLET",
    "0x4cc0097f214a25fd802e3ff016ade0e0e985fada"  # 当前账户
)

DATA_API = "https://data-api.polymarket.com"
DRIFT_THRESHOLD_USD = 5.0   # drift > $5 触发 alert


def log(msg: str) -> None:
    line = f"{datetime.now(timezone.utc).isoformat()} [chain_reconcile] {msg}"
    print(line)
    INFRA_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(INFRA_LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def fetch_chain_state() -> dict | None:
    """从 Data API 获取当前账户状态。"""
    try:
        # 1. 所有持仓 + 当前价值
        r = requests.get(f"{DATA_API}/positions?user={PROXY_WALLET}", timeout=15)
        if r.status_code != 200:
            log(f"positions API status {r.status_code}")
            return None
        positions = r.json()

        # 2. 账户总价值（含未 redeem）
        r2 = requests.get(f"{DATA_API}/value?user={PROXY_WALLET}", timeout=15)
        portfolio_value = 0.0
        if r2.status_code == 200:
            v = r2.json()
            if isinstance(v, list) and v:
                portfolio_value = float(v[0].get("value", 0))

        # 3. 持仓汇总
        open_value = sum(
            float(p.get("size", 0)) * float(p.get("curPrice", 0))
            for p in positions
        )
        redeemable_count = sum(1 for p in positions if p.get("redeemable"))
        total_size = sum(float(p.get("size", 0)) for p in positions)

        return {
            "positions_count": len(positions),
            "redeemable_count": redeemable_count,
            "total_shares": total_size,
            "open_position_value": open_value,
            "portfolio_value_api": portfolio_value,
        }
    except Exception as e:
        log(f"Data API failed: {e}")
        return None


def compute_trades_aggregate() -> dict:
    """从 trades.csv 计算累计 P&L 和成本。"""
    if not TRADES_CSV.exists():
        return {"n_trades": 0, "total_buy_cost": 0.0, "total_sell_proceeds": 0.0, "realized_pnl": 0.0}
    try:
        with open(TRADES_CSV, encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except Exception as e:
        log(f"read trades.csv failed: {e}")
        return {"n_trades": 0, "total_buy_cost": 0.0, "total_sell_proceeds": 0.0, "realized_pnl": 0.0}

    buy_cost = sum(float(r.get("amount_usdc", 0)) for r in rows if r.get("action") == "BUY")
    sell_proc = sum(float(r.get("amount_usdc", 0)) for r in rows if r.get("action") in ("SELL", "SETTLE"))
    realized = sum(float(r.get("pnl", 0)) for r in rows if r.get("pnl"))
    return {
        "n_trades": len(rows),
        "total_buy_cost": buy_cost,
        "total_sell_proceeds": sell_proc,
        "realized_pnl": realized,
    }


def read_local_positions() -> dict:
    """读 positions.json 本地状态。"""
    if not POSITIONS_JSON.exists():
        return {"n_local_positions": 0, "local_total_shares": 0.0, "local_cost_basis": 0.0}
    try:
        data = json.load(open(POSITIONS_JSON))
        n = len(data)
        shares = sum(float(p.get("shares", 0)) for p in data.values())
        cost = sum(float(p.get("shares", 0)) * float(p.get("avg_price", 0)) for p in data.values())
        return {"n_local_positions": n, "local_total_shares": shares, "local_cost_basis": cost}
    except Exception as e:
        log(f"positions.json parse failed: {e}")
        return {"n_local_positions": 0, "local_total_shares": 0.0, "local_cost_basis": 0.0}


def main() -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    log(f"reconciling {PROXY_WALLET[:10]}...{PROXY_WALLET[-6:]}")

    chain = fetch_chain_state()
    if not chain:
        log("FAIL — Data API unavailable")
        return 1
    trades = compute_trades_aggregate()
    local = read_local_positions()

    log(f"chain:  {chain['positions_count']} positions, ${chain['open_position_value']:.2f} open value, "
        f"${chain['portfolio_value_api']:.2f} portfolio_api")
    log(f"trades: {trades['n_trades']} rows, BUY ${trades['total_buy_cost']:.2f}, "
        f"SELL ${trades['total_sell_proceeds']:.2f}, realized_pnl ${trades['realized_pnl']:+.2f}")
    log(f"local:  {local['n_local_positions']} positions, {local['local_total_shares']:.2f} shares, "
        f"cost ${local['local_cost_basis']:.2f}")

    # Drift checks
    # 1. 本地 positions 数 vs 链上未结算持仓数（非 redeemable, cur>0）
    chain_open_positions = chain["positions_count"] - chain["redeemable_count"]
    drift_pos_count = local["n_local_positions"] - chain_open_positions
    # 2. 本地 cost basis vs 链上 open value（如果都开着，应该接近）
    drift_open_value = abs(local["local_cost_basis"] - chain["open_position_value"])

    alerts = []
    if abs(drift_pos_count) >= 2:
        alerts.append(f"positions count drift {drift_pos_count:+d} (local={local['n_local_positions']} chain_open={chain_open_positions})")
    if drift_open_value > DRIFT_THRESHOLD_USD and local["n_local_positions"] > 0:
        alerts.append(f"open value drift ${drift_open_value:.2f} > ${DRIFT_THRESHOLD_USD}")

    # Append history
    REPORTS.mkdir(parents=True, exist_ok=True)
    is_new = not DRIFT_CSV.exists()
    with open(DRIFT_CSV, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if is_new:
            w.writerow(["date", "chain_positions", "redeemable", "open_value",
                        "portfolio_api", "trades_rows", "buy_cost", "realized_pnl",
                        "local_positions", "local_cost", "drift_pos_count",
                        "drift_open_value", "alert"])
        w.writerow([
            today, chain["positions_count"], chain["redeemable_count"],
            f"{chain['open_position_value']:.2f}", f"{chain['portfolio_value_api']:.2f}",
            trades["n_trades"], f"{trades['total_buy_cost']:.2f}",
            f"{trades['realized_pnl']:+.2f}", local["n_local_positions"],
            f"{local['local_cost_basis']:.2f}", f"{drift_pos_count:+d}",
            f"{drift_open_value:.2f}", "; ".join(alerts) if alerts else "",
        ])
    log(f"appended {DRIFT_CSV.name}")

    if alerts:
        for a in alerts:
            log(f"[ALERT] {a}")
    else:
        log("OK — no drift")
    return 0


if __name__ == "__main__":
    sys.exit(main())
