"""
持仓管理器：追踪已持有的 token 仓位，计算 P&L。

持仓持久化：
  - 每次仓位变动后自动写入 logs/positions.json
  - 进程重启时自动恢复未结算的仓位
  - 避免重启导致仓位丢失（链上 token 仍在但系统不知道）
"""

import csv
import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class Position:
    market_id: str
    token_id: str
    direction: str      # "UP" or "DOWN"
    shares: float       # 持有份额数量
    avg_price: float    # 平均买入价
    current_price: float = 0.0  # 最新市场价
    settled: bool = False
    settlement_price: float = 0.0  # 结算价（0 or 1）
    entry_ts: float = 0.0         # 入场时间戳（time.time()）
    slug: str = ""                # 市场 slug
    entry_side: str = "BUY"      # "BUY"=买DN入场，"SELL"=卖UP空头入场
    # Homerun 风格止盈状态（May04 移植）
    peak_price: float = 0.0       # 持仓期间 sell-side 最高价（trailing TP 基准）
    dynamic_tp_pct: float = 0.0   # 0=用配置默认；>0=被 Bayesian EV enhance 改写
    dynamic_sl_pct: float = 0.0   # 0=用配置默认；>0=被 Bayesian EV enhance 改写为 breakeven
    is_partially_closed: bool = False  # tier1 阶梯 TP 是否已触发过
    tp_last_action_ts: float = 0.0     # 上次 TP 动作时间（cooldown 用）
    # Hold-to-Settle 实验标记（May16 方案 A）
    # True → 跳过所有止损（HARD_SL/MEDIUM/SPIKE/entropy/check_stop_loss）赌结算
    hold_to_settlement: bool = False
    # 信号源（May26 LSTM fallback entry）
    signal_source: str = "microstructure"
    # 模型版本/温度 (May26 C: trades.csv 跨模型 EV 分析)
    model_version: str = ""
    model_temperature: float = 1.0
    # 6-19: 买入端累计 taker 手续费(maker=0), 卖出/结算时摊销扣除
    entry_fee: float = 0.0

    @property
    def cost(self) -> float:
        return self.shares * self.avg_price

    @property
    def market_value(self) -> float:
        if self.settled:
            return self.shares * self.settlement_price
        return self.shares * self.current_price

    @property
    def unrealized_pnl(self) -> float:
        return self.market_value - self.cost

    @property
    def unrealized_pnl_pct(self) -> float:
        if self.cost == 0:
            return 0.0
        return self.unrealized_pnl / self.cost


@dataclass
class TradeRecord:
    timestamp: str
    market_id: str
    direction: str
    action: str         # "BUY" / "SELL" / "SETTLE"
    shares: float
    price: float
    amount_usdc: float
    pnl: float = 0.0
    outcome: str = ""   # "WIN" / "LOSS" / ""
    slug: str = ""      # 市场 slug，如 "btc-updown-5m-1776064800"
    signal_source: str = "microstructure"  # May26 LSTM fallback entry tag
    model_version: str = ""  # May26 C: 模型版本 (如 "2026-05-26")
    model_temperature: float = 1.0  # May26 C: 当前 T 值


@dataclass
class CompletedTrade:
    """一个完整的 BUY→SELL/SETTLE 交易周期。"""
    slug: str
    direction: str
    buy_time: str           # ISO 时间戳
    buy_shares: float
    buy_price: float
    buy_amount: float       # shares × price
    sell_time: str = ""     # SELL/SETTLE 时间戳
    sell_action: str = ""   # "SELL" / "SETTLE"
    sell_shares: float = 0.0
    sell_price: float = 0.0
    sell_amount: float = 0.0
    pnl: float = 0.0
    outcome: str = ""       # "WIN" / "LOSS" / ""


class PositionManager:
    """追踪持仓状态，记录交易日志，计算累计 P&L。"""

    def __init__(self, config: dict):
        self.trade_log_path = config["logging"].get("trade_log", "logs/trades.csv")
        self._positions: dict[str, Position] = {}  # market_id → Position
        self._settled_ids: set[str] = set()  # 已结算的市场 ID（防重复结算，永久阻止）
        self._sell_cooldown: dict[str, float] = {}  # market_id → 卖出时间戳（冷却期后允许重入）
        self._sell_cooldown_s: float = config["execution"].get("sell_cooldown_s", 15.0)
        self._total_pnl: float = 0.0
        # 6-19: Polymarket 真实手续费 — 只收 taker, crypto(BTC) 7%, 公式 shares×rate×p×(1-p)。
        # maker 免费(官方: Makers are never charged fees)。pnl 写入即已扣 taker 费(净值)。
        self.taker_fee_rate: float = config["execution"].get("taker_fee_rate", 0.07)
        self._total_fees: float = 0.0
        # 6-19: 每笔完成交易推 Discord(非阻塞)。webhook 从 .env DISCORD_WEBHOOK_URL(main已load_dotenv)。
        self.discord_trade_alerts: bool = config["execution"].get("discord_trade_alerts", False)
        self._discord_webhook: str = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        # 实例标识(区分实盘/dry-run的Discord推送), config驱动; 空=不加前缀
        self._discord_label: str = str(config["execution"].get("discord_label", "")).strip()
        self._balance_provider = None  # 6-20: engine 注入 lambda: self._balance(缓存,30s刷新), 推送显示交易后余额
        self._trade_count: int = 0
        self._win_count: int = 0
        self._trade_history: list[TradeRecord] = []
        # 持仓持久化文件路径
        log_dir = os.path.dirname(self.trade_log_path)
        self._positions_path = os.path.join(log_dir, "positions.json")
        # 8-10: 待对账队列 — CL价格推断兜底结算(非权威)的市场, 等Gamma closed后用
        # outcome纠错。8-09实证CL兜底6笔判反2笔(虚增P&L ~$40), 推断值不可作记账依据。
        self._pending_reconcile: dict[str, dict] = {}
        self._pending_reconcile_path = os.path.join(log_dir, "pending_reconcile.json")
        os.makedirs(log_dir, exist_ok=True)
        self._init_log()
        self._load_positions()
        self._load_trade_history()
        self._load_pending_reconcile()

    LOG_FIELDS = ["timestamp", "market_id", "slug", "direction", "action",
                   "shares", "price", "amount_usdc", "pnl", "outcome",
                   "signal_source",  # May26: 区分 microstructure vs lstm_fallback
                   "model_version", "model_temperature"]  # May26 C: 跨模型 EV 分析

    def _init_log(self) -> None:
        if not os.path.exists(self.trade_log_path):
            with open(self.trade_log_path, "w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=self.LOG_FIELDS)
                writer.writeheader()

    # ====== 持仓持久化 ======

    def _save_positions(self) -> None:
        """将当前持仓写入 JSON 文件，每次仓位变动后调用。"""
        try:
            data = {}
            for mid, pos in self._positions.items():
                data[mid] = {
                    "market_id": pos.market_id,
                    "token_id": pos.token_id,
                    "direction": pos.direction,
                    "shares": pos.shares,
                    "avg_price": pos.avg_price,
                    "current_price": pos.current_price,
                    "slug": pos.slug,
                    # Homerun 状态持久化（May04，重启后追踪 TP 不丢失）
                    "peak_price": pos.peak_price,
                    "dynamic_tp_pct": pos.dynamic_tp_pct,
                    "dynamic_sl_pct": pos.dynamic_sl_pct,
                    "is_partially_closed": pos.is_partially_closed,
                    "tp_last_action_ts": pos.tp_last_action_ts,
                    "hold_to_settlement": pos.hold_to_settlement,
                }
            with open(self._positions_path, "w") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.warning(f"持仓持久化写入失败: {e}")

    def reconcile_with_chain(self, poly_client, ob_manager=None) -> int:
        """启动后对账：链上 token balance vs positions.json shares（task #15）。

        防"重启后 stale state"场景（今天手动清 positions.json 3 次的根因）：
        前次会话 GTC 真成交但 record_sell 被 fake-fill 拦截 → positions.json
        说有 7.04 share 但链上只有 0.0067 → 重启后系统继续按 7.04 操作出错。

        逻辑：
        - 对每个 _positions 条目查 chain.get_token_balance()
        - drift = local_shares - chain_balance
        - drift > 0.5 → 链上少了，强制 record_sell 用 REST bid 或 avg_price 估价
        - drift < -0.5 → 链上多了（罕见），warning 不自动修正

        Args:
            poly_client: PolymarketClient（需 get_token_balance 方法）
            ob_manager: OrderbookManager（用于取 bid 作 fallback price，可选）

        Returns:
            触发对账修正的仓位数量
        """
        if not self._positions:
            return 0
        if not hasattr(poly_client, "get_token_balance"):
            logger.warning("[STARTUP_RECON] poly_client 无 get_token_balance，跳过对账")
            return 0

        corrected = 0
        for mid, pos in list(self._positions.items()):
            try:
                chain_bal = poly_client.get_token_balance(pos.token_id)
            except Exception as e:
                logger.warning(
                    f"[STARTUP_RECON] 链上余额查询失败 市场={mid[:20]}: {e}"
                )
                continue
            if chain_bal < 0:
                # 查询失败标记，跳过
                continue

            drift = pos.shares - chain_bal
            if drift > 0.5:
                # 链上少了，前次 SELL 真成交但漏记
                fallback_price = self._reconcile_fallback_price(pos, ob_manager)
                logger.error(
                    f"⚖️ STARTUP_RECON: 市场={mid[:20]} local={pos.shares:.2f} "
                    f"chain={chain_bal:.4f} drift={drift:+.2f}份 → 强制 record_sell "
                    f"@{fallback_price:.3f} (bid 或 avg_price fallback)"
                )
                try:
                    self.record_sell(
                        mid, fallback_price,
                        exit_reason="startup_chain_reconcile",
                        sold_shares=drift,
                    )
                    corrected += 1
                except Exception as e:
                    logger.error(f"[STARTUP_RECON] record_sell 失败 市场={mid[:20]}: {e}")
            elif chain_bal - pos.shares > 0.5:
                # 链上多了：极罕见，可能是外部交易或 unauthorized fill
                # 不自动修正（防误删真实仓位），仅 loud warning
                logger.warning(
                    f"⚖️ STARTUP_RECON: 市场={mid[:20]} local={pos.shares:.2f} "
                    f"chain={chain_bal:.4f} 链上比本地多 {chain_bal - pos.shares:+.2f}份，"
                    f"可能是外部成交，需人工核查"
                )

        if corrected > 0:
            logger.warning(
                f"[STARTUP_RECON] 完成：{corrected} 个仓位被链上对账修正，"
                f"trades.csv 已补 SELL 记录"
            )
        else:
            logger.info(
                f"[STARTUP_RECON] {len(self._positions)} 个仓位与链上一致，无需修正"
            )
        return corrected

    @staticmethod
    def _reconcile_fallback_price(pos, ob_manager) -> float:
        """对账时的 fallback 卖价估计（优先级 REST bid → avg_price × 0.95 → 0.5）。"""
        # 1. 尝试 REST bid（OrderBookManager 有缓存）
        try:
            if ob_manager is not None:
                book = ob_manager.get_book(pos.token_id) if hasattr(ob_manager, "get_book") else None
                if book is not None:
                    bid = getattr(book, "best_bid", None)
                    if bid is not None and bid > 0:
                        return float(bid)
        except Exception:
            pass
        # 2. 用 avg_price 的 95%（保守估计，假设有损失）
        if pos.avg_price > 0:
            return round(pos.avg_price * 0.95, 4)
        # 3. 兜底 0.5（binary 中位）
        return 0.5

    def _load_positions(self) -> None:
        """启动时从 JSON 文件恢复持仓。"""
        if not os.path.exists(self._positions_path):
            return
        try:
            with open(self._positions_path, "r") as f:
                data = json.load(f)
            if not data:
                return
            count = 0
            now_ts = __import__("time").time()
            # 8-28防幽灵仓: 扫CSV已结算市场集合——3710307事故: 修C只continue不持久化,
            # 且零交易日无任何其他仓位变动触发_save_positions, 幽灵仓永远留在文件里,
            # 每次重启重新入队补写一条重复SETTLE(9天虚亏$45.95)。CSV已有SETTLE行=账已记, 直接跳过。
            csv_settled: set[str] = set()
            try:
                with open(self.trade_log_path, "r", newline="") as f:
                    for row in csv.DictReader(f):
                        if row.get("action") == "SETTLE" and row.get("market_id"):
                            csv_settled.add(row["market_id"])
            except Exception:
                pass
            dropped_any = False
            for mid, info in data.items():
                shares = info["shares"]
                if shares < 0.05:
                    logger.warning(f"启动时跳过尘埃仓位: {mid[:20]} shares={shares:.4f} < 0.05")
                    dropped_any = True
                    continue
                if mid in csv_settled:
                    logger.warning(
                        f"启动时跳过已结算市场残余仓位: {mid[:20]} shares={shares:.4f} "
                        f"(trades.csv已有SETTLE行, 不再载入/不再补写) [8-28防幽灵仓]"
                    )
                    dropped_any = True
                    continue
                # 从 slug 解析实际结算时间戳（窗口开始+间隔）。过期市场不载入持仓，
                # 但入待对账队列——结算对账循环查 Gamma 权威结果后补写 SETTLE 行
                # (8-17修C: 3620537事故——每日计划重启斩断结算写入, 启动直接丢弃致赢单丢账)
                slug = info.get("slug", "")
                if slug:
                    resolution_ts = self._slug_resolution_ts(slug)
                    if resolution_ts > 0 and now_ts > resolution_ts + 300:  # 过期超过5min
                        _cost = shares * info["avg_price"]
                        _fee = shares * self.taker_fee_rate * info["avg_price"] * (1.0 - info["avg_price"])
                        self._pending_reconcile[mid] = {
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "direction": info["direction"],
                            "shares": shares,
                            "cost": _cost,
                            "fee": _fee,
                            "missing_settle": True,
                        }
                        self._save_pending_reconcile()
                        logger.warning(
                            f"启动时发现过期市场残余仓位: {mid[:20]} slug={slug} "
                            f"shares={shares:.4f} (结算时间已过{int((now_ts - resolution_ts)/60)}min) "
                            f"→ 入待对账队列, 查Gamma后补写SETTLE行"
                        )
                        self._settled_ids.add(mid)
                        dropped_any = True
                        continue
                self._positions[mid] = Position(
                    market_id=info["market_id"],
                    token_id=info["token_id"],
                    direction=info["direction"],
                    shares=shares,
                    avg_price=info["avg_price"],
                    current_price=info.get("current_price", 0.0),
                    slug=info.get("slug", ""),
                    # 恢复 Homerun 状态（May04）
                    peak_price=info.get("peak_price", 0.0),
                    dynamic_tp_pct=info.get("dynamic_tp_pct", 0.0),
                    dynamic_sl_pct=info.get("dynamic_sl_pct", 0.0),
                    is_partially_closed=info.get("is_partially_closed", False),
                    tp_last_action_ts=info.get("tp_last_action_ts", 0.0),
                    hold_to_settlement=info.get("hold_to_settlement", False),
                )
                count += 1
            # 8-28防幽灵仓: 剔除后立即持久化, 否则文件里的残余仓位下次启动又被发现,
            # 形成 重启→入队→补写重复SETTLE→再发现 的死循环(3710307事故根因)
            if dropped_any:
                self._save_positions()
            if count > 0:
                logger.warning(
                    f"从磁盘恢复 {count} 个持仓: "
                    + ", ".join(
                        f"{p.direction} {p.shares:.2f}份@{p.avg_price:.3f} 市场={p.market_id[:16]}"
                        for p in self._positions.values()
                    )
                )
        except Exception as e:
            logger.warning(f"持仓恢复失败: {e}")

    def _load_trade_history(self) -> None:
        """启动时从 trades.csv 重放历史交易到内存，供 TUI 交易记录面板显示。"""
        if not os.path.exists(self.trade_log_path):
            return
        try:
            with open(self.trade_log_path, "r", newline="") as f:
                reader = csv.DictReader(f)
                rows = list(reader)
            if not rows:
                return
            for row in rows:
                rec = TradeRecord(
                    timestamp=row.get("timestamp", ""),
                    market_id=row.get("market_id", ""),
                    slug=row.get("slug", ""),
                    direction=row.get("direction", ""),
                    action=row.get("action", ""),
                    shares=float(row.get("shares", 0)),
                    price=float(row.get("price", 0)),
                    amount_usdc=float(row.get("amount_usdc", 0)),
                    pnl=float(row.get("pnl", 0)),
                    outcome=row.get("outcome", ""),
                    # May26: 新增字段（旧 CSV 行缺这些列时用默认值）
                    signal_source=row.get("signal_source", "") or "microstructure",
                    model_version=row.get("model_version", "") or "",
                    model_temperature=float(row.get("model_temperature") or 1.0),
                )
                self._trade_history.append(rec)
                # 同步统计数据
                if rec.action in ("SELL", "SETTLE") and rec.outcome:
                    self._trade_count += 1
                    self._total_pnl += rec.pnl
                    if rec.outcome == "WIN":
                        self._win_count += 1
            logger.info(f"从 trades.csv 恢复 {len(rows)} 条历史交易记录")
        except Exception as e:
            logger.warning(f"交易历史恢复失败: {e}")

    def is_settled(self, market_id: str) -> bool:
        """该市场是否已结算（结算后永久阻止，卖出后冷却期内阻止）。"""
        if market_id in self._settled_ids:
            return True
        # 卖出冷却期检查：防止卖出后立即重买（振荡交易）
        if market_id in self._sell_cooldown:
            import time
            elapsed = time.time() - self._sell_cooldown[market_id]
            if elapsed < self._sell_cooldown_s:
                return True  # 冷却期内，视同已结算
            else:
                del self._sell_cooldown[market_id]  # 冷却完毕，允许重入
        return False

    @staticmethod
    def _slug_resolution_ts(slug: str) -> int:
        """从 slug 解析实际结算时间戳（窗口开始 + 间隔秒数）。
        格式：btc-updown-{N}m-{TIMESTAMP}，TIMESTAMP 是窗口开始，非结算时间。
        例：btc-updown-15m-1777636800 → 1777636800 + 900 = 1777637700
        """
        ts_parts = slug.rsplit("-", 1)
        if len(ts_parts) != 2 or not ts_parts[1].isdigit():
            return 0
        window_start = int(ts_parts[1])
        for token in slug.split("-"):
            if token.endswith("m") and token[:-1].isdigit():
                return window_start + int(token[:-1]) * 60
        return window_start + 300  # fallback: 5min

    def get_expired_position_ids(self, now_ts: float, grace_s: float = 300.0) -> list[str]:
        """返回持仓中 slug 时间戳已过期的市场 ID（供扫描循环做会话内结算补偿）。"""
        expired = []
        for mid, pos in self._positions.items():
            if self.is_settled(mid):
                continue
            res_ts = self._slug_resolution_ts(pos.slug)
            if res_ts > 0 and now_ts > res_ts + grace_s:
                expired.append(mid)
        return expired

    def _taker_fee(self, shares: float, price: float) -> float:
        """Polymarket taker 费: shares × rate × p × (1-p)。p=0.5 最高, 向两端递减。
        maker 免费 → 调用方 is_taker=False 时不调用本函数。price≤0 或≥1 无费。"""
        if price <= 0 or price >= 1 or shares <= 0:
            return 0.0
        return shares * self.taker_fee_rate * price * (1.0 - price)

    def set_balance_provider(self, fn) -> None:
        """engine 注入余额读取回调(返回 float 或 None), 供 Discord 推送显示交易后余额。"""
        self._balance_provider = fn

    def _today_stats(self) -> tuple[float, int, int]:
        """当日(UTC)统计: (净P&L, 真实出场WIN数, 真实出场总数)。
        净=当日所有 record.pnl 之和。胜负计数:
          - SETTLE(hold到结算): 赢结算价1.0/输0.0, 不能套price>0(否则漏掉输单→WR虚100%)。
          - SELL(主动出场): price>0 排dust行(dust SELL price=0恒LOSS)。
        history 倒序遇非今日即停。(6-24修: 原SETTLE也套price>0→输单结算价0被排除→WR永远100%)"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        net = 0.0; w = 0; n = 0
        for r in reversed(self._trade_history):
            if not r.timestamp.startswith(today):
                break
            net += r.pnl
            if r.outcome in ("WIN", "LOSS") and (
                r.action == "SETTLE" or (r.action == "SELL" and r.price > 0)
            ):
                n += 1
                if r.outcome == "WIN":
                    w += 1
        return net, w, n

    def _push_trade_discord(self, direction: str, entry: float, exitp: float,
                            shares: float, pnl: float, outcome: str, kind: str = "SELL",
                            slug: str = "") -> None:
        """每笔完成交易推 Discord(非阻塞 fire-and-forget; 失败静默, 绝不拖慢/阻断交易)。"""
        if not self.discord_trade_alerts or not self._discord_webhook:
            return
        # 交易窗口ID: slug=btc-updown-5m-<unix窗口起点> → 解析为UTC窗口时间(便于后续对照Gamma/网页)
        win = ""
        if slug:
            try:
                _ts = int(slug.rsplit("-", 1)[-1])
                win = f" 🕐{datetime.fromtimestamp(_ts, timezone.utc).strftime('%m-%d %H:%M')}"
            except Exception:
                win = f" 🕐{slug[-12:]}"
        d_net, d_w, d_n = self._today_stats()
        wr = (d_w / d_n * 100) if d_n else 0.0
        emoji = "🟢" if pnl > 0 else "🔴"
        bal_str = ""
        if self._balance_provider is not None:
            try:
                b = self._balance_provider()
                if b is not None:
                    bal_str = f" | 余额 ${b:.2f}"
            except Exception:
                pass
        _pfx = f"{self._discord_label} " if self._discord_label else ""
        msg = (f"{_pfx}{emoji} {kind} {direction} {shares:.1f}@{entry:.2f}→{exitp:.2f}  "
               f"{pnl:+.2f} {outcome}{win} | 当日 {d_net:+.2f} "
               f"({d_w}/{d_n} {wr:.0f}%){bal_str}")
        webhook = self._discord_webhook

        def _send():
            try:
                import urllib.request as _u
                data = json.dumps({"content": msg[:1900]}).encode("utf-8")
                req = _u.Request(webhook, data=data, headers={
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Quant_Poly)",
                })
                _u.urlopen(req, timeout=5)
            except Exception:
                pass

        threading.Thread(target=_send, daemon=True).start()

    def record_fill(
        self,
        market_id: str,
        token_id: str,
        direction: str,
        shares: float,
        fill_price: float,
        slug: str = "",
        entry_side: str = "BUY",
        hold_to_settlement: bool = False,
        signal_source: str = "microstructure",
        model_version: str = "",
        model_temperature: float = 1.0,
        is_taker: bool = True,
    ) -> None:
        """记录成交，更新持仓。

        hold_to_settlement=True 时该仓位会被打上 HTS 实验标记，跳过所有早退止损。
        signal_source 区分入场来源 (microstructure / lstm_fallback) 供后续 EV 分析。
        model_version/temperature 标记入场时 LSTM 模型版本/温度 (May26 C)。"""
        if market_id in self._settled_ids:
            logger.warning(f"市场 {market_id[:20]} 已结算，拒绝记录新成交")
            return
        amount = shares * fill_price
        if market_id in self._positions:
            pos = self._positions[market_id]
            # ★ Bug 2 fix（May05 #2154087）：direction 不一致 → 拒绝合并
            # 老 bug：ARB_UP_LEG + ARB 合并成 ARB_UP_LEG 15 share，DOWN 5 share 漏算
            # 现在：拒绝合并，记 error log；调用方应保证守卫 A 拦截了重入场
            if pos.direction != direction:
                logger.error(
                    f"🚨 record_fill direction 冲突: 已有 {pos.direction} {pos.shares:.0f}份 "
                    f"vs 新 {direction} {shares:.0f}份 @ {fill_price:.3f} "
                    f"市场={market_id[:20]} → 拒绝合并 "
                    f"(检查守卫 A 是否漏拦截重入场，或人工核对链上余额)"
                )
                return
            total_cost = pos.cost + amount
            pos.shares += shares
            pos.avg_price = total_cost / pos.shares if pos.shares > 0 else fill_price
            if slug and not pos.slug:
                pos.slug = slug
        else:
            import time as _time
            self._positions[market_id] = Position(
                market_id=market_id,
                token_id=token_id,
                direction=direction,
                shares=shares,
                avg_price=fill_price,
                entry_ts=_time.time(),
                slug=slug,
                entry_side=entry_side,
                hold_to_settlement=hold_to_settlement,
                signal_source=signal_source,
                model_version=model_version,
                model_temperature=model_temperature,
            )
            if hold_to_settlement:
                logger.warning(
                    f"[HOLD_TO_SETTLE] 仓位创建 {direction} {shares:.2f}份@{fill_price:.3f} "
                    f"市场={market_id[:20]} → 关闭所有早退止损，仅自然结算"
                )

        # 6-19: 累计买入端 taker 费到仓位(maker 则 0), 卖出/结算时摊销扣除
        if is_taker:
            self._positions[market_id].entry_fee += self._taker_fee(shares, fill_price)

        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            market_id=market_id,
            direction=direction,
            action="BUY",
            shares=shares,
            price=fill_price,
            amount_usdc=amount,
            slug=slug,
            signal_source=signal_source,
            model_version=model_version,
            model_temperature=model_temperature,
        )
        self._trade_history.append(record)
        self._append_log(record)
        self._save_positions()
        logger.info(f"成交记录: {direction} {shares:.2f}份 @{fill_price:.3f} 市场={market_id[:20]}")

    def record_sell(
        self,
        market_id: str,
        sell_price: float,
        exit_reason: str = "",
        sold_shares: Optional[float] = None,
        is_taker: bool = True,
    ) -> Optional[float]:
        """
        记录主动卖出（提前退出），计算已实现 P&L。
        sold_shares: 实际成交份额（None=全部）。FAK 部分成交时传入 result.size_matched，
                     剩余份额保留在持仓等待结算，避免虚假全量卖出记账。
        返回 P&L (USDC)，如果无持仓返回 None。
        """
        pos = self._positions.get(market_id)
        if pos is None:
            return None

        # 判断是否部分成交（sold_shares 有效且明显小于持仓）
        is_partial = (
            sold_shares is not None
            and sold_shares > 0
            and sold_shares < pos.shares * 0.99
        )
        actual_shares = sold_shares if is_partial else pos.shares

        # 6-19: pnl 扣真实手续费 = 毛P&L − 卖出端taker费 − 摊销的买入端taker费
        gross_pnl = (sell_price - pos.avg_price) * actual_shares
        sell_fee = self._taker_fee(actual_shares, sell_price) if is_taker else 0.0
        entry_fee_charged = 0.0
        if pos.shares > 0 and pos.entry_fee > 0:
            portion = min(1.0, actual_shares / pos.shares)
            entry_fee_charged = pos.entry_fee * portion
            pos.entry_fee -= entry_fee_charged
        fee = sell_fee + entry_fee_charged
        pnl = gross_pnl - fee
        self._total_pnl += pnl
        self._total_fees += fee
        # 部分退出不计入胜负统计，等结算时随剩余份额一并计
        if not is_partial:
            self._trade_count += 1
            if pnl > 0:
                self._win_count += 1

        outcome = "WIN" if pnl > 0 else "LOSS"
        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            market_id=market_id,
            direction=pos.direction,
            action="SELL",
            shares=actual_shares,
            price=sell_price,
            amount_usdc=sell_price * actual_shares,
            pnl=pnl,
            outcome=outcome,
            slug=pos.slug,
            signal_source=pos.signal_source,
            model_version=pos.model_version,
            model_temperature=pos.model_temperature,
        )
        self._trade_history.append(record)
        self._append_log(record)

        # 6-19: 真实出场推 Discord(跳过 dust price=0; 非阻塞)
        if sell_price > 0:
            self._push_trade_discord(pos.direction, pos.avg_price, sell_price,
                                     actual_shares, pnl, outcome, kind="SELL", slug=pos.slug)

        if is_partial:
            # 部分退出：减少持仓份额，保留仓位等待结算
            pos.shares -= actual_shares
            # 浮点尘埃清理：剩余份额 < 0.05 视为完全退出，防止残余阻塞新入场
            if pos.shares < 0.05:
                import time
                self._sell_cooldown[market_id] = time.time()
                del self._positions[market_id]
                self._save_positions()
                logger.info(
                    f"部分退出(尘埃清理): {outcome} {pos.direction} {actual_shares:.2f}份 "
                    f"(剩余{pos.shares + actual_shares - actual_shares:.4f}份<0.05视为清零) "
                    f"buy@{pos.avg_price:.3f} sell@{sell_price:.3f} "
                    f"P&L={pnl:+.2f} 原因={exit_reason} "
                    f"市场={market_id[:20]} 累计={self._total_pnl:+.2f}"
                )
            else:
                self._save_positions()
                logger.info(
                    f"部分退出: {outcome} {pos.direction} {actual_shares:.2f}份 "
                    f"(剩余 {pos.shares:.2f}份待结算) "
                    f"buy@{pos.avg_price:.3f} sell@{sell_price:.3f} "
                    f"P&L={pnl:+.2f} 原因={exit_reason} "
                    f"市场={market_id[:20]} 累计={self._total_pnl:+.2f}"
                )
        else:
            # 全量退出：进入冷却期，删除持仓
            import time
            self._sell_cooldown[market_id] = time.time()
            del self._positions[market_id]
            self._save_positions()
            logger.info(
                f"卖出退出: {outcome} {pos.direction} {actual_shares:.2f}份 "
                f"buy@{pos.avg_price:.3f} sell@{sell_price:.3f} "
                f"P&L={pnl:+.2f} 原因={exit_reason} "
                f"市场={market_id[:20]} 累计={self._total_pnl:+.2f}"
            )
        return pnl

    def record_settlement(
        self,
        market_id: str,
        won: bool,
        actual_pnl_override: Optional[float] = None,
        actual_recovered_override: Optional[float] = None,
        source: str = "",
    ) -> None:
        """记录市场结算结果，计算 P&L。

        May05 #2154087 fix（Bug 3）：增加链上权威 P&L 覆盖参数。
        - actual_pnl_override: 链上 token balance 计算的真实 P&L（覆盖 won 推断）
        - actual_recovered_override: 链上实际兑现的 USDC 金额（amount_usdc 用此值）
        合成持仓（如 ARB_UP_LEG 中含未记账 token）market_value 公式只算单 direction，
        会漏算其他 token 的兑现，必须用链上 token balance 双向仲裁。

        source（8-10）: 结算来源标记。"estimated"=CL价格推断兜底（非权威），
        记入待对账队列，后续用 Gamma outcome 纠错；""/"gamma"/"chain"=权威。
        """
        if market_id in self._settled_ids:
            logger.debug(f"市场 {market_id[:20]} 已结算过，跳过重复结算")
            return
        pos = self._positions.get(market_id)
        if pos is None:
            return

        # 8-10: 持仓删除前先捕获对账所需字段（cost=shares×avg_price）
        _rec_shares = pos.shares
        _rec_cost = pos.cost
        _rec_fee = pos.entry_fee
        _rec_direction = pos.direction
        _rec_slug = pos.slug

        settlement_price = 1.0 if won else 0.0
        pos.settled = True
        pos.settlement_price = settlement_price

        # 优先用链上权威 P&L（Bug 3 fix）
        if actual_pnl_override is not None:
            pnl = actual_pnl_override
            recovered = (
                actual_recovered_override
                if actual_recovered_override is not None
                else (pos.cost + pnl)
            )
        else:
            pnl = pos.market_value - pos.cost
            recovered = pos.market_value
            # 6-19: 结算无交易费, 但入场 taker 费已付 → 扣未摊销的买入端费
            if pos.entry_fee > 0:
                pnl -= pos.entry_fee
                self._total_fees += pos.entry_fee
                pos.entry_fee = 0.0

        self._total_pnl += pnl
        self._trade_count += 1
        # 改用 P&L 真实正负判定 WIN/LOSS（防 won=False 但实际 +P&L 的合成持仓场景）
        if pnl > 0:
            self._win_count += 1
            outcome = "WIN"
        else:
            outcome = "LOSS"

        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            market_id=market_id,
            direction=pos.direction,
            action="SETTLE",
            shares=pos.shares,
            price=settlement_price,
            amount_usdc=recovered,
            pnl=pnl,
            outcome=outcome,
            slug=pos.slug,
            signal_source=pos.signal_source,
            model_version=pos.model_version,
            model_temperature=pos.model_temperature,
        )
        self._trade_history.append(record)
        self._append_log(record)
        # 6-19: 结算也推 Discord(非阻塞)
        self._push_trade_discord(pos.direction, pos.avg_price, settlement_price,
                                 pos.shares, pnl, outcome, kind="SETTLE", slug=pos.slug)
        logger.info(
            f"结算: {outcome} 市场={market_id[:20]} "
            f"P&L={pnl:+.2f} USDC 累计={self._total_pnl:+.2f}"
            + (" [chain]" if actual_pnl_override is not None else "")
        )

        # 8-10: 非权威结算(estimated)入待对账队列，等 Gamma outcome 纠错
        if source == "estimated":
            self._pending_reconcile[market_id] = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "direction": _rec_direction,
                "shares": _rec_shares,
                "cost": _rec_cost,
                "fee": _rec_fee,
                "won": won,
                "pnl": pnl,
                "slug": _rec_slug,
            }
            self._save_pending_reconcile()
            logger.info(f"[结算对账] 市场={market_id[:20]} 已入待对账队列(CL推断, 非权威)")

        self._settled_ids.add(market_id)
        del self._positions[market_id]
        self._save_positions()

    # ------------------------------------------------------------------
    # 8-10: 结算对账纠错（CL兜底结算 vs Gamma 权威 outcome）
    # ------------------------------------------------------------------

    def _load_pending_reconcile(self) -> None:
        try:
            if os.path.exists(self._pending_reconcile_path):
                with open(self._pending_reconcile_path, "r") as f:
                    self._pending_reconcile = json.load(f)
                if self._pending_reconcile:
                    logger.info(f"恢复 {len(self._pending_reconcile)} 个待对账结算")
        except Exception as e:
            logger.warning(f"待对账队列恢复失败: {e}")

    def _save_pending_reconcile(self) -> None:
        try:
            with open(self._pending_reconcile_path, "w") as f:
                json.dump(self._pending_reconcile, f, indent=2)
        except Exception as e:
            logger.warning(f"待对账队列写入失败: {e}")

    def pending_reconcile_items(self) -> dict:
        """返回待对账队列副本（market_id → 结算快照）。"""
        return dict(self._pending_reconcile)

    def drop_pending_reconcile(self, market_id: str) -> None:
        """放弃对账（Gamma 长期未 closed 等），仅移出队列不改账。"""
        if self._pending_reconcile.pop(market_id, None) is not None:
            self._save_pending_reconcile()

    def correct_settlement(self, market_id: str, correct_won: bool) -> Optional[float]:
        """用 Gamma 权威 outcome 纠错 CL 兜底结算。返回 P&L 修正量（无需修正返回 None）。

        操作：调整累计 P&L 与胜负计数 → 改写 trades.csv 原 SETTLE 行 → 同步内存历史。
        """
        item = self._pending_reconcile.get(market_id)
        if item is None:
            return None
        shares = float(item["shares"])
        cost = float(item["cost"])
        fee = float(item.get("fee", 0.0))
        old_won = bool(item["won"])
        old_pnl = float(item["pnl"])
        correct_recovered = shares if correct_won else 0.0
        correct_pnl = correct_recovered - cost - fee

        if old_won == correct_won and abs(correct_pnl - old_pnl) < 0.005:
            # 推断碰巧正确 — 仅移出队列
            self._pending_reconcile.pop(market_id, None)
            self._save_pending_reconcile()
            return 0.0

        delta = correct_pnl - old_pnl
        self._total_pnl += delta
        if old_pnl > 0 and correct_pnl <= 0:
            self._win_count = max(0, self._win_count - 1)
        elif old_pnl <= 0 and correct_pnl > 0:
            self._win_count += 1
        new_outcome = "WIN" if correct_pnl > 0 else "LOSS"

        # 同步内存历史（TUI 面板）
        for rec in self._trade_history:
            if rec.market_id == market_id and rec.action == "SETTLE":
                rec.price = 1.0 if correct_won else 0.0
                rec.amount_usdc = correct_recovered
                rec.pnl = correct_pnl
                rec.outcome = new_outcome
                break
        # 改写 CSV 原 SETTLE 行（下游统计按 action==SETTLE 汇总，保持单行权威）
        self._rewrite_settle_row(market_id, 1.0 if correct_won else 0.0,
                                 correct_recovered, correct_pnl, new_outcome)

        self._pending_reconcile.pop(market_id, None)
        self._save_pending_reconcile()
        logger.warning(
            f"[结算纠错] 市场={market_id[:20]} {item.get('direction','?')} "
            f"{'WIN' if old_won else 'LOSS'}→{'WIN' if correct_won else 'LOSS'} "
            f"P&L {old_pnl:+.2f}→{correct_pnl:+.2f} (Δ{delta:+.2f}) "
            f"累计={self._total_pnl:+.2f} [Gamma权威]"
        )
        return delta

    def write_missing_settlement(self, market_id: str, correct_won: bool) -> Optional[float]:
        """8-17修C: 补写丢失的 SETTLE 行（启动时残余仓位入队的项目）。

        与 correct_settlement 不同：原 CSV 无 SETTLE 行，这里新增一行并计入累计。
        链上 redeem 若已完成则钱已入账，本方法只修账本；未完成则仅记 LOSS 账，
        token 留在链上由链上对账流程处理。
        """
        item = self._pending_reconcile.get(market_id)
        if item is None or not item.get("missing_settle"):
            return None
        # 8-28防幽灵仓: 补写前查CSV是否已有该市场SETTLE行——有则账已记, 只出队不重记,
        # 避免任何路径重复入账(3710307事故: 9天重复9条虚亏$45.95)
        try:
            with open(self.trade_log_path, "r", newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("market_id") == market_id and row.get("action") == "SETTLE":
                        logger.warning(
                            f"[补写SETTLE] 跳过: 市场={market_id[:20]} CSV已有SETTLE行, "
                            f"仅移出待对账队列不重复记账"
                        )
                        self._pending_reconcile.pop(market_id, None)
                        self._save_pending_reconcile()
                        return None
        except Exception:
            pass
        shares = float(item["shares"])
        cost = float(item["cost"])
        fee = float(item.get("fee", 0.0))
        recovered = shares if correct_won else 0.0
        pnl = recovered - cost - fee
        self._total_pnl += pnl
        self._trade_count += 1
        if pnl > 0:
            self._win_count += 1
            outcome = "WIN"
        else:
            outcome = "LOSS"

        # 从 CSV 的 BUY 行取 signal_source/model 字段，保持统计口径一致
        sig_src, mdl_ver, mdl_temp = "microstructure", "", 1.0
        try:
            with open(self.trade_log_path, "r", newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("market_id") == market_id and row.get("action") == "BUY":
                        sig_src = row.get("signal_source") or "microstructure"
                        mdl_ver = row.get("model_version", "")
                        try:
                            mdl_temp = float(row.get("model_temperature") or 1.0)
                        except (TypeError, ValueError):
                            mdl_temp = 1.0
                        break
        except Exception:
            pass

        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            market_id=market_id,
            direction=item.get("direction", ""),
            action="SETTLE",
            shares=shares,
            price=1.0 if correct_won else 0.0,
            amount_usdc=recovered,
            pnl=pnl,
            outcome=outcome,
            signal_source=sig_src,
            model_version=mdl_ver,
            model_temperature=mdl_temp,
        )
        self._trade_history.append(record)
        self._append_log(record)
        self._pending_reconcile.pop(market_id, None)
        self._save_pending_reconcile()
        logger.warning(
            f"[补写SETTLE] 市场={market_id[:20]} {item.get('direction','?')} "
            f"shares={shares:.2f} {'WIN' if correct_won else 'LOSS'} P&L={pnl:+.2f} "
            f"累计={self._total_pnl:+.2f} [Gamma权威补记]"
        )
        return pnl

    def _rewrite_settle_row(self, market_id: str, price: float, amount: float,
                            pnl: float, outcome: str) -> None:
        """改写 trades.csv 中指定市场最后一行 SETTLE 记录（原子写：临时文件+替换）。"""
        try:
            with open(self.trade_log_path, "r", newline="") as f:
                reader = csv.DictReader(f)
                fieldnames = reader.fieldnames or self.LOG_FIELDS
                rows = list(reader)
            target = None
            for row in rows:
                if row.get("market_id") == market_id and row.get("action") == "SETTLE":
                    target = row
            if target is None:
                logger.warning(f"[结算纠错] 未找到 SETTLE 行: {market_id[:20]}")
                return
            target["price"] = f"{price:.4f}"
            target["amount_usdc"] = f"{amount:.4f}"
            target["pnl"] = f"{pnl:.4f}"
            target["outcome"] = outcome
            tmp_path = self.trade_log_path + ".tmp"
            with open(tmp_path, "w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
            os.replace(tmp_path, self.trade_log_path)
        except Exception as e:
            logger.warning(f"[结算纠错] CSV 改写失败: {e}")

    def update_prices(self, token_id: str, current_price: float) -> None:
        """更新持仓的当前市价（用于未实现盈亏显示）。"""
        for pos in self._positions.values():
            if pos.token_id == token_id:
                pos.current_price = current_price

    def get_position(self, market_id: str) -> Optional[Position]:
        return self._positions.get(market_id)

    def total_exposure(self) -> float:
        """所有持仓的总成本（USDC）。"""
        return sum(p.cost for p in self._positions.values())

    def market_exposure(self, market_id: str) -> float:
        pos = self._positions.get(market_id)
        return pos.cost if pos else 0.0

    @property
    def total_pnl(self) -> float:
        return self._total_pnl

    @property
    def win_rate(self) -> float:
        if self._trade_count == 0:
            return 0.0
        return self._win_count / self._trade_count

    @property
    def trade_count(self) -> int:
        return self._trade_count

    def all_positions(self) -> list[Position]:
        return list(self._positions.values())

    def recent_trades(self, n: int = 5) -> list[TradeRecord]:
        return self._trade_history[-n:]

    def sharpe_stats(self, recent_hours: float = 24.0) -> dict:
        """计算 Sharpe Ratio（May08 P1.2 — Dipper_pol Information Theory）。

        每笔完成交易（SELL/SETTLE）的 log return:
            r = ln(1 + pnl / cost)
        其中 cost = BUY 时的 amount_usdc。无对应 BUY 时跳过。

        Returns dict with:
            - session_sr: 全部交易 SR（mean/std，单位 per-trade）
            - recent_sr: 最近 recent_hours 小时 SR
            - n_total / n_recent: 交易笔数
            - mean_r / std_r / mean_r_recent / std_r_recent
            - last_pnl_24h: 最近 24h 累计 P&L (USDC)

        SR per-trade 含义:
            > 1.0  edge 显著大于单笔波动
            0.5-1  边缘可接受
            < 0.5  应暂停（噪声主导）
            < 0    系统亏损
        """
        import math
        from datetime import datetime as _dt, timezone as _tz, timedelta as _td

        # 配对 BUY → SELL/SETTLE 计算 log return
        buys: dict[str, TradeRecord] = {}
        # (timestamp_dt, log_return, pnl) 列表
        returns: list[tuple] = []
        for rec in self._trade_history:
            if rec.action == "BUY":
                buys[rec.market_id] = rec
            elif rec.action in ("SELL", "SETTLE"):
                buy_rec = buys.pop(rec.market_id, None)
                if buy_rec is None or buy_rec.amount_usdc <= 0:
                    continue
                cost = buy_rec.amount_usdc
                ratio = 1.0 + (rec.pnl / cost)
                if ratio <= 0:  # > 100% 损失（不应发生于多头）
                    ratio = 0.01
                r = math.log(ratio)
                # 解析 timestamp（ISO 格式）
                try:
                    ts_dt = _dt.fromisoformat(rec.timestamp.replace("Z", "+00:00"))
                    if ts_dt.tzinfo is None:
                        ts_dt = ts_dt.replace(tzinfo=_tz.utc)
                except Exception:
                    ts_dt = _dt.now(_tz.utc)
                returns.append((ts_dt, r, rec.pnl))

        def _sr(rs: list[float]) -> float:
            n = len(rs)
            if n < 2:
                return 0.0
            mu = sum(rs) / n
            var = sum((x - mu) ** 2 for x in rs) / (n - 1)
            sd = math.sqrt(var)
            if sd < 1e-9:
                return 0.0
            return mu / sd

        all_r = [r for _, r, _ in returns]
        n_total = len(all_r)
        mean_r = sum(all_r) / n_total if n_total else 0.0
        std_r = (sum((x - mean_r) ** 2 for x in all_r) / max(n_total - 1, 1)) ** 0.5 if n_total > 1 else 0.0
        session_sr = _sr(all_r)

        # 最近窗口
        cutoff = _dt.now(_tz.utc) - _td(hours=recent_hours)
        recent = [(ts, r, p) for ts, r, p in returns if ts >= cutoff]
        recent_r = [r for _, r, _ in recent]
        n_recent = len(recent_r)
        mean_r_recent = sum(recent_r) / n_recent if n_recent else 0.0
        std_r_recent = (sum((x - mean_r_recent) ** 2 for x in recent_r) / max(n_recent - 1, 1)) ** 0.5 if n_recent > 1 else 0.0
        recent_sr = _sr(recent_r)
        last_pnl_recent = sum(p for _, _, p in recent)

        return {
            "session_sr": session_sr,
            "recent_sr": recent_sr,
            "n_total": n_total,
            "n_recent": n_recent,
            "mean_r": mean_r,
            "std_r": std_r,
            "mean_r_recent": mean_r_recent,
            "std_r_recent": std_r_recent,
            "last_pnl_24h": last_pnl_recent,
            "recent_hours": recent_hours,
        }

    def completed_trades(self, n: int = 8) -> list[CompletedTrade]:
        """
        将 BUY + SELL/SETTLE 配对为完整交易记录。
        返回最近 n 笔完整交易（最新在前）。
        """
        # 按 market_id 收集 BUY 和对应的 SELL/SETTLE
        buys: dict[str, TradeRecord] = {}  # market_id → 最近的 BUY
        completed: list[CompletedTrade] = []

        for rec in self._trade_history:
            if rec.action == "BUY":
                buys[rec.market_id] = rec
            elif rec.action in ("SELL", "SETTLE"):
                buy_rec = buys.pop(rec.market_id, None)
                if buy_rec:
                    slug = rec.slug or buy_rec.slug or rec.market_id[:10]
                    ct = CompletedTrade(
                        slug=slug,
                        direction=buy_rec.direction,
                        buy_time=buy_rec.timestamp,
                        buy_shares=buy_rec.shares,
                        buy_price=buy_rec.price,
                        buy_amount=buy_rec.amount_usdc,
                        sell_time=rec.timestamp,
                        sell_action=rec.action,
                        sell_shares=rec.shares,
                        sell_price=rec.price,
                        sell_amount=rec.amount_usdc,
                        pnl=rec.pnl,
                        outcome=rec.outcome,
                    )
                    completed.append(ct)

        # 加上还未平仓的 BUY（无 SELL/SETTLE）— 仅限内存中仍有活跃持仓的市场
        # 若 _positions 中无记录（外部成交/结算但系统未捕获），跳过，不显示为"持仓中"
        for mid, buy_rec in buys.items():
            pos = self._positions.get(mid)
            if pos is None:
                continue  # 孤立BUY：token已在外部处置，避免TUI残留显示
            slug = buy_rec.slug or (pos.slug if pos else "") or mid[:10]
            ct = CompletedTrade(
                slug=slug,
                direction=buy_rec.direction,
                buy_time=buy_rec.timestamp,
                buy_shares=buy_rec.shares,
                buy_price=buy_rec.price,
                buy_amount=buy_rec.amount_usdc,
            )
            completed.append(ct)

        return list(reversed(completed))[:n]

    def update_buy_price(self, market_id: str, vwap: float) -> None:
        """
        VWAP 确认后回写买入价到内存 trade_history 并重写 CSV。
        修复 GTC 挂单价（limit price）与实际 VWAP 成交价不一致问题。
        """
        for rec in reversed(self._trade_history):
            if rec.market_id == market_id and rec.action == "BUY":
                old_price = rec.price
                rec.price = vwap
                rec.amount_usdc = vwap * rec.shares
                logger.info(
                    f"买入价回写: 市场={market_id[:20]} "
                    f"limit={old_price:.3f} → VWAP={vwap:.3f}"
                )
                self._rewrite_csv()
                return

    def _rewrite_csv(self) -> None:
        """从内存 trade_history 完整重写 CSV（用于 VWAP 回写后修正历史记录）。"""
        try:
            with open(self.trade_log_path, "w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=self.LOG_FIELDS)
                writer.writeheader()
                for rec in self._trade_history:
                    writer.writerow({
                        "timestamp": rec.timestamp,
                        "market_id": rec.market_id,
                        "slug": rec.slug,
                        "direction": rec.direction,
                        "action": rec.action,
                        "shares": f"{rec.shares:.4f}",
                        "price": f"{rec.price:.4f}",
                        "amount_usdc": f"{rec.amount_usdc:.4f}",
                        "pnl": f"{rec.pnl:.4f}",
                        "outcome": rec.outcome,
                        # May26: 新增字段
                        "signal_source": rec.signal_source,
                        "model_version": rec.model_version,
                        "model_temperature": f"{rec.model_temperature:.4f}",
                    })
        except Exception as e:
            logger.warning(f"重写交易日志失败: {e}")

    def _append_log(self, record: TradeRecord) -> None:
        try:
            with open(self.trade_log_path, "a", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=self.LOG_FIELDS)
                writer.writerow({
                    "timestamp": record.timestamp,
                    "market_id": record.market_id,
                    "slug": record.slug,
                    "direction": record.direction,
                    "action": record.action,
                    "shares": f"{record.shares:.4f}",
                    "price": f"{record.price:.4f}",
                    "amount_usdc": f"{record.amount_usdc:.4f}",
                    "pnl": f"{record.pnl:.4f}",
                    "outcome": record.outcome,
                    # May26: 新增字段（之前漏了导致 CSV 写空）
                    "signal_source": record.signal_source,
                    "model_version": record.model_version,
                    "model_temperature": f"{record.model_temperature:.4f}",
                })
        except Exception as e:
            logger.warning(f"写入交易日志失败: {e}")
