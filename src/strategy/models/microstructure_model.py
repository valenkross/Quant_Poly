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

        # 获取 OBI
        obi_raw = 0.0
        if orderbook:
            up_id = market.token_id_up
            dn_id = market.token_id_dn
            ob_up = orderbook.get_book(up_id)
            ob_dn = orderbook.get_book(dn_id)
            if ob_up and ob_dn:
                obi_raw = self.obi_signal.compute(ob_up, ob_dn)

        # 微结构引擎计算
        result = self.engine.compute(
            btc_feed=btc_feed,
            start_price=market.start_price,
            market_mid_up=market.mid_up if hasattr(market, "mid_up") else 0.5,
            obi_raw=obi_raw,
        )
        if result is None:
            return self.none_signal("engine returned None")

        p_up, edge, direction, features = result

        if direction == "NONE":
            return self.none_signal(f"consensus={features.consensus}")

        return ModelSignal(
            model_name=self.name,
            direction=direction,
            edge=abs(edge),
            confidence=features.consensus / 6.0,  # 6个特征归一化
            fair_value_up=p_up,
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
