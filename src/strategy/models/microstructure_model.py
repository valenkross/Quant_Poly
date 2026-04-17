"""
M0: 微结构模型包装器

将现有 MicrostructureModel 包装为 BaseSignalModel 接口，
保持原有逻辑不变，使其可被 ModelRegistry 统一调用。
"""

import logging

from src.strategy.base_model import BaseSignalModel, ModelSignal
from src.strategy.microstructure import MicrostructureModel as _MicrostructureEngine
from src.strategy.obi import OBISignal

logger = logging.getLogger(__name__)


class MicrostructureModel(BaseSignalModel):
    """微结构信号模型（包装现有引擎）"""

    name = "microstructure"

    def __init__(self, config: dict):
        strat = config["strategy"]
        micro_cfg = strat.get("microstructure", {})
        self.enabled = micro_cfg.get("enabled", True)
        self.engine = _MicrostructureEngine(config)
        self.obi_signal = OBISignal(depth=5)
        self.obi_weight = micro_cfg.get("obi_weight", 0.20)
        self.micro_weight = micro_cfg.get("micro_weight", 0.80)

    def is_ready(self, market, btc_feed, orderbook) -> bool:
        return self.enabled and btc_feed is not None

    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        if not self.is_ready(market, btc_feed, orderbook):
            return self.none_signal("disabled or no btc_feed")

        current_price = btc_feed.get_price()
        if not current_price:
            return self.none_signal("no btc price")

        mid_up = getattr(market, "mid_up", 0.5)
        time_remaining = getattr(market, "time_remaining_s", getattr(market, "seconds_remaining", 60))

        # 微结构引擎计算，返回 (fair_value_up, edge, features)
        fv_up, edge, features = self.engine.compute_signal(
            current_price=current_price,
            start_price=market.start_price,
            time_remaining_s=time_remaining,
            btc_feed=btc_feed,
            market_mid_up=mid_up,
        )

        # edge=0 表示数据不足或特征不一致
        if abs(edge) < 1e-6:
            return self.none_signal(f"consensus={features.consensus}")

        direction = "UP" if edge > 0 else "DOWN"

        # OBI 辅助权重调整（不改变方向，只影响 edge 幅度）
        obi_raw = 0.0
        if orderbook:
            up_id = getattr(market, "token_id_up", None)
            dn_id = getattr(market, "token_id_dn", getattr(market, "token_id_down", None))
            if up_id and dn_id:
                obi_raw = self.obi_signal.compute(up_id, dn_id, orderbook)
        obi_aligned = obi_raw if direction == "UP" else -obi_raw
        combined_edge = abs(edge) * self.micro_weight + abs(obi_aligned) * 0.1 * self.obi_weight

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=combined_edge,
            confidence=min(features.consensus / 6.0, 1.0),
            fair_value_up=fv_up,
            metadata={
                "momentum": features.momentum,
                "vol_ratio": features.vol_ratio,
                "tick_imbalance": features.tick_imbalance,
                "displacement_z": features.displacement_z,
                "lag_signal": features.lag_signal,
                "regime": features.regime,
                "consensus": features.consensus,
                "obi": obi_raw,
            },
        )
