"""基建 #2: 监控最近 N 笔 WR，低于阈值 → kill tmux + 写 kill_switch.json

完全隔离设计：
  - 不 import src/*
  - 读 logs/trades.csv（只读）
  - 写 data/kill_switch.json 和 logs/infra.log
  - 用 subprocess 执行 tmux kill-session（不入侵主进程代码）

退出码:
  0 = 正常（数据足够 OR WR 健康 OR 已 kill）
  1 = trades.csv 缺失或读失败
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# === 配置 ===
PROJECT_ROOT = Path(__file__).resolve().parent.parent
TRADES_CSV = PROJECT_ROOT / "logs" / "trades.csv"
KILL_SWITCH = PROJECT_ROOT / "data" / "kill_switch.json"
INFRA_LOG = PROJECT_ROOT / "logs" / "infra.log"
BASELINE_FILE = PROJECT_ROOT / "data" / "monitor_baseline.json"  # 监控基线时间戳

ROLLING_N = 100                   # 最近 N 笔（在 baseline 之后）
MIN_DECIDED = 50                  # 至少这么多 decided 才出判断
WR_THRESHOLD = 0.65               # WR 低于此值触发（保留作 fallback）
# May25 EV pivot: 真正应该看的是单笔平均 P&L，WR 高但 P&L 负 = 在赔钱
EV_THRESHOLD = -0.15              # 7-07: -0.05→-0.15(用户决策C, 放宽)。旧-0.05在07:00杀了系统(avg=-0.064)。
                                  # 目的: 给 entry_pct 0.70 新配置一个足够长的数据采集窗, 不被旧配置累积亏损立即再杀。
                                  # 代价: -$0.15×滚动100≈最多-$15回撤才熔断(旧-$5)。观察够样本后应调回 -0.05。
                                  # 前身: 6-26 0.0→-0.05(噪音容忍, σ(avg/100)≈$0.20)。
TMUX_SESSION = "trading"          # 要停的 tmux session
KILL_SWITCH_MAX_AGE_SECONDS = 3600  # 7-07(用户决策B): kill_switch 超1h → 自动清理+reset baseline+watchdog复活。
                                    # 熔断从"停机需人工复活"改为"停1h自动重试"(数据采集期最大化uptime)。
                                    # 注意: 负EV策略下=按1h节流的持续失血, 无每日次数上限; 靠 EV_THRESHOLD=-0.15 兜底。
                                    # cron每30min → 实际恢复约 1~1.5h。前身=KILL_SWITCH_MAX_AGE_DAYS=3(防5-21 stale静默5天)。
CONFIG_YAML = PROJECT_ROOT / "config" / "config.yaml"
try:
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=PROJECT_ROOT / ".env")
except Exception:
    pass


def send_discord_alert(msg: str) -> None:
    """kill/事件推送 Discord(Incoming Webhook)。URL 从 .env DISCORD_WEBHOOK_URL 读,未配则跳过。"""
    import urllib.request as _u
    url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not url:
        log("[ALERT] 未配 DISCORD_WEBHOOK_URL — 跳过推送")
        return
    try:
        data = json.dumps({"content": msg[:1900]}).encode("utf-8")
        req = _u.Request(url, data=data, headers={
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Quant_Poly alert)",  # Discord/Cloudflare 拦默认 urllib UA → 403
        })
        _u.urlopen(req, timeout=10)
        log("[ALERT] Discord 推送成功")
    except Exception as e:
        log(f"[ALERT] Discord 推送失败: {e}")


def trading_is_live() -> bool:
    """仅当 config execution.dry_run 明确为 False(实盘)时返回 True。
    6-16 决定: dry-run 阶段禁用 kill(kill 中断数据收集, 而 dry-run 重在收数据),
    上线实盘(dry_run=false)自动恢复 kill。读不到 config 时保守返回 False
    (=非实盘=不 kill, 避免读失败误杀打断数据)。上线前需重新设计 kill 策略
    (WR门在+EV时仍杀的缺陷, 见 project_rolling_wr_falsekill_jun14)。"""
    try:
        import yaml
        with open(CONFIG_YAML, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
        return cfg.get("execution", {}).get("dry_run", True) is False
    except Exception as e:
        log(f"[live检测] 读 config 失败 ({e}) — 视为非实盘, 跳过 kill")
        return False


def log(msg: str) -> None:
    """统一日志。May25 修：不再 print + 写文件双写（cron `>> infra.log 2>&1` 会导致同行写两次）。
    cron 调用时：stdout 重定向到 infra.log（写一次）
    交互调用时：stdout 直接显示（写一次）
    """
    line = f"{datetime.now(timezone.utc).isoformat()} [check_rolling_wr] {msg}"
    print(line, flush=True)


def read_baseline_ts() -> str | None:
    """读取监控基线时间戳。返回 ISO 字符串或 None。"""
    if not BASELINE_FILE.exists():
        return None
    try:
        return json.load(open(BASELINE_FILE)).get("baseline_ts")
    except Exception:
        return None


def write_baseline_ts(ts: str | None = None) -> None:
    """写入基线时间戳。"""
    ts = ts or datetime.now(timezone.utc).isoformat()
    BASELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(BASELINE_FILE, "w", encoding="utf-8") as f:
        json.dump({"baseline_ts": ts, "set_at": datetime.now(timezone.utc).isoformat()}, f, indent=2)
    log(f"baseline reset to {ts}")


def read_trades() -> list[dict]:
    """读 trades.csv，返回 list[dict]。Baseline 后的行才被纳入。"""
    if not TRADES_CSV.exists():
        log(f"trades.csv missing: {TRADES_CSV}")
        return []
    try:
        with open(TRADES_CSV, encoding="utf-8") as f:
            all_rows = list(csv.DictReader(f))
    except Exception as e:
        log(f"read trades.csv failed: {e}")
        return []
    baseline = read_baseline_ts()
    if baseline:
        all_rows = [t for t in all_rows if t.get("timestamp", "") >= baseline]
    return all_rows


def compute_rolling_wr(trades: list[dict], n: int = ROLLING_N) -> tuple[int, int, float]:
    """返回 (n_decided, n_wins, wr) — 仅看最近 n 个真实平仓(price>0)。

    6-15 修(6-14 误杀事故): 每个仓位产生 1 主 SELL(WIN/LOSS) + 1 dust SELL
    (price=0.0000、恒 LOSS)。旧逻辑把 dust 行也计入 → 真实 ~70% WR 被压成 ~30%,
    误触发 WR<65% kill(6-14 15:00 杀掉交易+级联 tmux server 死)。排除 price=0 的
    dust 行, WR 反映真实方向胜率。EV(compute_rolling_ev)仍含 dust(其阈值看 total 符号, 不受影响)。

    6-24 修: hold-to-resolution 走 SETTLE 行, 输单结算价=0.0(赢=1.0)。旧 price>0 过滤会把
    SETTLE 输单当 dust 排除 → WR 虚高(只数赢单)。SETTLE 按 outcome 计(不套price), SELL 仍排 dust。
    注: kill 是 EV 驱动(compute_rolling_ev), 此处仅影响 WR 显示 + MIN_DECIDED 门。
    """
    def _is_real_exit(t) -> bool:
        if t.get("outcome") not in ("WIN", "LOSS"):
            return False
        if t.get("action") == "SETTLE":   # hold结算: 输单price=0不能当dust排除
            return True
        try:                              # SELL主动出场: 排dust(price=0)
            return float(t.get("price") or 0) > 0
        except (ValueError, TypeError):
            return False
    decided = [t for t in trades if _is_real_exit(t)]
    recent = decided[-n:]
    wins = sum(1 for t in recent if t.get("outcome") == "WIN")
    wr = wins / len(recent) if recent else 0.0
    return len(recent), wins, wr


def compute_rolling_ev(trades: list[dict], n: int = ROLLING_N) -> tuple[int, float, float]:
    """返回 (n_decided, total_pnl, avg_pnl_per_trade) — 最近 n 笔 decided 的累计盈亏。

    May25 pivot: EV/笔 才是真正的"是否赚钱"指标。WR 高不等于赚钱（高 conf 通常买价也高）。
    pnl 列已是 fees-净化的实现 P&L。
    """
    decided = [t for t in trades if t.get("outcome") in ("WIN", "LOSS")]
    recent = decided[-n:]
    pnls = []
    for t in recent:
        try:
            pnls.append(float(t.get("pnl", 0)))
        except (ValueError, TypeError):
            pass
    total = sum(pnls)
    avg = total / len(pnls) if pnls else 0.0
    return len(pnls), total, avg


def is_killed() -> bool:
    """检查是否已触发 kill_switch（避免重复触发）。"""
    return KILL_SWITCH.exists()


def auto_clear_stale_kill_switch() -> bool:
    """如果 kill_switch.json 存在且超过 KILL_SWITCH_MAX_AGE_SECONDS 秒(1h)，自动清理 + reset baseline。

    返回 True 如果做了清理。7-07 决策B: 熔断改为 1h 自动复活(cron每30min → 实际约1~1.5h)。
    reset baseline 到 now 确保复活后滚动窗干净, 不被旧亏损单立即再杀。
    """
    if not KILL_SWITCH.exists():
        return False
    try:
        ks = json.load(open(KILL_SWITCH))
        ts_str = ks.get("ts", "")
        ts_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        age = datetime.now(timezone.utc) - ts_dt
        if age.total_seconds() < KILL_SWITCH_MAX_AGE_SECONDS:
            return False
        log(f"[AUTO_CLEAR] kill_switch.json 已存在 {age.total_seconds()/60:.0f} 分钟 "
            f"(> {KILL_SWITCH_MAX_AGE_SECONDS/60:.0f}min) 原因 '{ks.get('reason','?')}' "
            f"— 自动清理 + reset baseline (watchdog 将自动复活)")
        KILL_SWITCH.unlink()
        write_baseline_ts()  # baseline 重置到 now，避免旧数据污染新监测
        return True
    except Exception as e:
        log(f"[AUTO_CLEAR] 解析 kill_switch 失败: {e} — 跳过自动清理")
        return False


def trigger_kill(n_decided: int, wins: int, wr: float, reason: str,
                 total_pnl: float = 0.0, avg_pnl: float = 0.0) -> None:
    """触发：写 kill_switch + 停 tmux。"""
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "n_decided": n_decided,
        "n_wins": wins,
        "wr": wr,
        "total_pnl_usdc": round(total_pnl, 4),
        "avg_pnl_per_trade_usdc": round(avg_pnl, 4),
        "threshold_wr": WR_THRESHOLD,
        "threshold_ev": EV_THRESHOLD,
        "rolling_window": ROLLING_N,
    }
    KILL_SWITCH.parent.mkdir(parents=True, exist_ok=True)
    # 原子写：先写 .tmp 再 rename
    tmp = KILL_SWITCH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, KILL_SWITCH)
    log(f"[KILL_SWITCH] TRIGGERED: {payload['reason']}")

    # 停 tmux session（执行交易的进程会自然退出）
    try:
        result = subprocess.run(
            ["tmux", "kill-session", "-t", TMUX_SESSION],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0:
            log(f"tmux kill-session OK: {TMUX_SESSION}")
        else:
            log(f"tmux kill-session failed (rc={result.returncode}): {result.stderr.strip()}")
    except FileNotFoundError:
        log("tmux not installed — skipping kill-session (kill_switch.json 仍然写入)")
    except Exception as e:
        log(f"tmux kill-session 异常: {e}")

    # 推送 Discord 告警(告警即停不复活, 必须通知人工)
    send_discord_alert(
        f"🚨 **Quant_Poly KILL** — 交易已停摆\n"
        f"原因: {reason}\n"
        f"WR={wr:.1%} ({wins}/{n_decided}) | avg_pnl=${avg_pnl:+.4f}/笔 | total=${total_pnl:+.2f}\n"
        f"⏱ 1h 后自动复活 (7-07 决策B; baseline 重置)。如需立即人工介入删 `data/kill_switch.json`"
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印判断，不写 kill_switch 也不停 tmux")
    ap.add_argument("--reset-baseline", action="store_true",
                    help="重置监控基线为 now（部署或恢复时调用）")
    ap.add_argument("--test-alert", action="store_true",
                    help="发一条 Discord 测试告警, 验证 webhook 连通")
    args = ap.parse_args()

    if args.test_alert:
        send_discord_alert("✅ Quant_Poly 告警测试 — Discord webhook 连通正常")
        return 0

    if args.reset_baseline:
        write_baseline_ts()
        return 0

    # May25: 入口先检查 stale kill_switch，>3d 自动清理（防 5-21 那样静默罢工）
    auto_clear_stale_kill_switch()

    trades = read_trades()
    if not trades:
        log("no trades available")
        return 1

    if is_killed() and not args.dry_run:
        ks = json.load(open(KILL_SWITCH))
        log(f"kill_switch 已激活 ({ks.get('reason', 'unknown')}) — 跳过检查")
        return 0

    n_decided, wins, wr = compute_rolling_wr(trades, ROLLING_N)
    n_ev, total_pnl, avg_pnl = compute_rolling_ev(trades, ROLLING_N)
    log(f"rolling check: {wins}W/{n_decided} WR={wr:.1%} | total_pnl=${total_pnl:+.2f} avg_pnl=${avg_pnl:+.4f}/trade")

    if not trading_is_live():
        log("dry_run 模式 — kill 已禁用(数据收集优先), 上线实盘(dry_run=false)自动恢复")
        return 0

    if n_decided < MIN_DECIDED:
        log(f"样本不足 ({n_decided} < {MIN_DECIDED}) — skip")
        return 0

    # 6-18 改造: EV 驱动 kill (根治 6-16 误杀: WR门在+EV时仍杀的缺陷)。
    #   - 唯一 kill 条件: avg_pnl <= EV_THRESHOLD (0.0) = 近 N 笔真在亏钱。
    #   - WR < WR_THRESHOLD 但仍 +EV: 仅告警不杀(WR本就63-79%波动, 赚钱就不该停)。
    # 理由: EV pivot — 赚不赚钱看 EV/笔, 不看 WR; 高 WR 也可能-EV(高买价), 低 WR 也可能+EV。
    if avg_pnl <= EV_THRESHOLD:
        reason = (f"rolling EV亏 avg_pnl=${avg_pnl:+.4f}/trade total=${total_pnl:+.2f} "
                  f"({wins}W/{n_decided} WR={wr:.1%}, last {ROLLING_N})")
        if args.dry_run:
            log(f"[DRY_RUN] would KILL: {reason}")
        else:
            trigger_kill(n_decided, wins, wr, reason, total_pnl, avg_pnl)
    elif wr < WR_THRESHOLD:
        # +EV 但 WR 偏低 — 只告警, 不杀(6-16 教训: 此处误杀停摆23h)
        log(f"⚠️ [仅告警] WR {wr:.1%} < {WR_THRESHOLD:.0%} 但 avg_pnl ${avg_pnl:+.4f} 仍 +EV "
            f"— 不 kill(EV驱动); 持续偏低可人工复查 fee/价格")
    else:
        log(f"WR {wr:.1%} ≥ {WR_THRESHOLD:.0%} 且 avg_pnl ${avg_pnl:+.4f} > {EV_THRESHOLD} — 健康")
    return 0


if __name__ == "__main__":
    sys.exit(main())
