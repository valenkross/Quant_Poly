"""
无套利检测器：检测并执行 YES+NO < $1.00 的无风险套利。

原理：
  Polymarket 二元市场中，Up token 和 Down token 的结算必然有一个 = $1.00，另一个 = $0.00。
  因此 price_up + price_down 应 = $1.00（无套利条件）。
  当 best_ask_up + best_ask_down < 1.00 - fee 时，同时买入双方即可锁定无风险利润。

来源：
  - RohOnChain: 2024年有 41% 的市场出现过此类错价
  - Jayden: 巨鲸 Combined Avg < $1.00 = 已锁定无风险利润
  - RohOnChain Arbitrage Bible: 利润空间至少 $0.05 才能覆盖执行风险
"""

import logging
from dataclasses import dataclass
from typing import Optional

from src.data.orderbook import OrderBook, OrderbookManager
from src.discovery.market_scanner import Market

logger = logging.getLogger(__name__)

# Polymarket 手续费：赢方收取 ~2%（实际根据 fee tier 不同）
# 保守估计 2% 的获胜侧手续费
DEFAULT_FEE_RATE = 0.02

# 最小利润阈值（$），低于此值不执行（覆盖单腿失败风险 + 滑点）
DEFAULT_MIN_PROFIT_USDC = 0.05


@dataclass
class ArbitrageOpportunity:
    """一个套利机会的完整描述。"""
    market_id: str
    question: str
    ask_up: float           # Up token 最优卖价（我们的买入价）
    ask_down: float         # Down token 最优卖价
    total_cost: float       # 双边买入总成本
    gross_profit: float     # 毛利 = 1.00 - total_cost
    fee_cost: float         # 预估手续费
    net_profit: float       # 净利 = gross_profit - fee
    net_profit_pct: float   # 净利率 = net_profit / total_cost
    size_up: float          # Up 侧可用深度（USDC）
    size_down: float        # Down 侧可用深度（USDC）
    max_executable: float   # 可执行的最大金额（取两侧最小深度）


class ArbitrageDetector:
    """
    扫描活跃市场，检测无套利条件违背。

    检测逻辑：
      1. 获取 Up/Down 两个 token 的 best_ask
      2. 计算 total_cost = ask_up + ask_down
      3. 若 total_cost < 1.00 - fee_rate → 存在套利
      4. 计算可执行深度（取两侧 ask 的最小可用量）
    """

    def __init__(self, config: dict):
        arb_cfg = config.get("arbitrage", {})
        self.fee_rate = arb_cfg.get("fee_rate", DEFAULT_FEE_RATE)
        self.min_profit_usdc = arb_cfg.get("min_profit_usdc", DEFAULT_MIN_PROFIT_USDC)
        self.min_profit_pct = arb_cfg.get("min_profit_pct", 0.005)  # 0.5%
        self.max_order_usdc = arb_cfg.get("max_order_usdc", 50.0)
        self.enabled = arb_cfg.get("enabled", True)
        # 距结算时间下限（秒）：太临近结算时一腿成交另一腿失败 → 单边持仓 → 50% 概率全亏
        # 历史复盘：30s 阈值在快到期市场亏过钱，安全值至少 120s
        self.min_seconds_remaining = arb_cfg.get("min_seconds_remaining", 120)
        # May05: 仅 15min 市场启用 ARB（5min 流动性薄 + 时窗短，单腿裸位频繁；15min 时窗长足够 GTC 等成交）
        # market.interval_minutes == 15
        self.only_15min_markets = arb_cfg.get("only_15min_markets", False)

    def scan(
        self,
        markets: list[Market],
        ob_manager: OrderbookManager,
    ) -> list[ArbitrageOpportunity]:
        """
        扫描所有活跃市场，返回发现的套利机会列表（按净利率降序）。
        """
        if not self.enabled:
            return []

        opportunities = []
        for market in markets:
            if market.seconds_remaining <= self.min_seconds_remaining:
                continue  # 太临近结算，执行风险高（单腿失败 + 结算归零）
            # May05: 仅 15min 市场（时窗长 + 流动性厚 + GTC 等成交时间充裕）
            if self.only_15min_markets and getattr(market, "interval_minutes", 5) != 15:
                continue

            opp = self._check_market(market, ob_manager)
            if opp is not None:
                opportunities.append(opp)

        # 按净利率降序
        opportunities.sort(key=lambda o: o.net_profit_pct, reverse=True)
        return opportunities

    def _check_market(
        self,
        market: Market,
        ob_manager: OrderbookManager,
    ) -> Optional[ArbitrageOpportunity]:
        """检查单个市场是否存在套利机会。"""
        book_up = ob_manager.get_book(market.token_id_up)
        book_down = ob_manager.get_book(market.token_id_down)

        if book_up is None or book_down is None:
            return None

        ask_up = book_up.best_ask
        ask_down = book_down.best_ask

        if ask_up is None or ask_down is None:
            return None

        # 核心检查：双方最优卖价之和 < $1.00?
        total_cost = ask_up + ask_down
        gross_profit = 1.00 - total_cost

        if gross_profit <= 0:
            return None  # 无套利空间

        # 手续费：只有赢方被收费，但我们不知道哪方会赢
        # 保守估计：fee = fee_rate × 1.00（赢方结算额）
        fee_cost = self.fee_rate * 1.00
        net_profit = gross_profit - fee_cost

        if net_profit < self.min_profit_usdc:
            return None  # 利润不够覆盖费用

        net_profit_pct = net_profit / total_cost
        if net_profit_pct < self.min_profit_pct:
            return None  # 利润率太低

        # 计算可执行深度
        size_up = self._ask_depth_usdc(book_up)
        size_down = self._ask_depth_usdc(book_down)
        max_executable = min(size_up, size_down, self.max_order_usdc)

        if max_executable < 5.0:
            return None  # Polymarket 最小下单量

        return ArbitrageOpportunity(
            market_id=market.market_id,
            question=market.question[:60],
            ask_up=ask_up,
            ask_down=ask_down,
            total_cost=total_cost,
            gross_profit=gross_profit,
            fee_cost=fee_cost,
            net_profit=net_profit,
            net_profit_pct=net_profit_pct,
            size_up=size_up,
            size_down=size_down,
            max_executable=max_executable,
        )

    @staticmethod
    def _ask_depth_usdc(book: OrderBook, levels: int = 3) -> float:
        """计算 ask 侧前 N 档的可用深度（以 USDC 计）。"""
        total = 0.0
        for lvl in book.asks[:levels]:
            total += lvl.price * lvl.size  # size 是 token 数量，cost = price × size
        return total
