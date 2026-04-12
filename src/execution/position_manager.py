"""
持仓管理器：追踪已持有的 token 仓位，计算 P&L。
"""

import csv
import logging
import os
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
    action: str         # "BUY" or "SETTLE"
    shares: float
    price: float
    amount_usdc: float
    pnl: float = 0.0
    outcome: str = ""   # "WIN" / "LOSS" / ""


class PositionManager:
    """追踪持仓状态，记录交易日志，计算累计 P&L。"""

    def __init__(self, config: dict):
        self.trade_log_path = config["logging"].get("trade_log", "logs/trades.csv")
        self._positions: dict[str, Position] = {}  # market_id → Position
        self._settled_ids: set[str] = set()  # 已结算的市场 ID（防重复结算，永久阻止）
        self._sell_cooldown: dict[str, float] = {}  # market_id → 卖出时间戳（冷却期后允许重入）
        self._sell_cooldown_s: float = config["execution"].get("sell_cooldown_s", 15.0)
        self._total_pnl: float = 0.0
        self._trade_count: int = 0
        self._win_count: int = 0
        self._trade_history: list[TradeRecord] = []
        os.makedirs(os.path.dirname(self.trade_log_path), exist_ok=True)
        self._init_log()

    def _init_log(self) -> None:
        if not os.path.exists(self.trade_log_path):
            with open(self.trade_log_path, "w", newline="") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=["timestamp", "market_id", "direction", "action",
                                "shares", "price", "amount_usdc", "pnl", "outcome"],
                )
                writer.writeheader()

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

    def record_fill(
        self,
        market_id: str,
        token_id: str,
        direction: str,
        shares: float,
        fill_price: float,
    ) -> None:
        """记录成交，更新持仓。"""
        if market_id in self._settled_ids:
            logger.warning(f"市场 {market_id[:20]} 已结算，拒绝记录新成交")
            return
        amount = shares * fill_price
        if market_id in self._positions:
            pos = self._positions[market_id]
            total_cost = pos.cost + amount
            pos.shares += shares
            pos.avg_price = total_cost / pos.shares if pos.shares > 0 else fill_price
        else:
            self._positions[market_id] = Position(
                market_id=market_id,
                token_id=token_id,
                direction=direction,
                shares=shares,
                avg_price=fill_price,
            )

        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            market_id=market_id,
            direction=direction,
            action="BUY",
            shares=shares,
            price=fill_price,
            amount_usdc=amount,
        )
        self._trade_history.append(record)
        self._append_log(record)
        logger.info(f"成交记录: {direction} {shares:.2f}份 @{fill_price:.3f} 市场={market_id[:20]}")

    def record_sell(
        self,
        market_id: str,
        sell_price: float,
        exit_reason: str = "",
    ) -> Optional[float]:
        """
        记录主动卖出（提前退出），计算已实现 P&L。
        返回 P&L (USDC)，如果无持仓返回 None。
        """
        pos = self._positions.get(market_id)
        if pos is None:
            return None

        pnl = (sell_price - pos.avg_price) * pos.shares
        self._total_pnl += pnl
        self._trade_count += 1
        if pnl > 0:
            self._win_count += 1

        outcome = "WIN" if pnl > 0 else "LOSS"
        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            market_id=market_id,
            direction=pos.direction,
            action="SELL",
            shares=pos.shares,
            price=sell_price,
            amount_usdc=sell_price * pos.shares,
            pnl=pnl,
            outcome=outcome,
        )
        self._trade_history.append(record)
        self._append_log(record)
        logger.info(
            f"卖出退出: {outcome} {pos.direction} {pos.shares:.2f}份 "
            f"buy@{pos.avg_price:.3f} sell@{sell_price:.3f} "
            f"P&L={pnl:+.2f} 原因={exit_reason} "
            f"市场={market_id[:20]} 累计={self._total_pnl:+.2f}"
        )

        # 卖出后进入冷却期（非永久阻止），冷却后允许同市场重入
        import time
        self._sell_cooldown[market_id] = time.time()
        del self._positions[market_id]
        return pnl

    def record_settlement(self, market_id: str, won: bool) -> None:
        """记录市场结算结果，计算 P&L。"""
        if market_id in self._settled_ids:
            logger.debug(f"市场 {market_id[:20]} 已结算过，跳过重复结算")
            return
        pos = self._positions.get(market_id)
        if pos is None:
            return

        settlement_price = 1.0 if won else 0.0
        pos.settled = True
        pos.settlement_price = settlement_price

        pnl = pos.market_value - pos.cost
        self._total_pnl += pnl
        self._trade_count += 1
        if won:
            self._win_count += 1

        outcome = "WIN" if won else "LOSS"
        record = TradeRecord(
            timestamp=datetime.now(timezone.utc).isoformat(),
            market_id=market_id,
            direction=pos.direction,
            action="SETTLE",
            shares=pos.shares,
            price=settlement_price,
            amount_usdc=pos.market_value,
            pnl=pnl,
            outcome=outcome,
        )
        self._trade_history.append(record)
        self._append_log(record)
        logger.info(
            f"结算: {outcome} 市场={market_id[:20]} "
            f"P&L={pnl:+.2f} USDC 累计={self._total_pnl:+.2f}"
        )

        self._settled_ids.add(market_id)
        del self._positions[market_id]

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

    def _append_log(self, record: TradeRecord) -> None:
        try:
            with open(self.trade_log_path, "a", newline="") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=["timestamp", "market_id", "direction", "action",
                                "shares", "price", "amount_usdc", "pnl", "outcome"],
                )
                writer.writerow({
                    "timestamp": record.timestamp,
                    "market_id": record.market_id,
                    "direction": record.direction,
                    "action": record.action,
                    "shares": f"{record.shares:.4f}",
                    "price": f"{record.price:.4f}",
                    "amount_usdc": f"{record.amount_usdc:.4f}",
                    "pnl": f"{record.pnl:.4f}",
                    "outcome": record.outcome,
                })
        except Exception as e:
            logger.warning(f"写入交易日志失败: {e}")
