"""
BaseSignalModel — 所有信号模型的公共接口

每个模型实现此接口，可被 ModelRegistry 独立调用、测试和评分。
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ModelSignal:
    """单个模型的输出信号"""
    model_name: str
    direction: str          # "UP" / "DOWN" / "NONE"
    edge: float             # 预期 edge ∈ [0, 1]
    confidence: float       # 模型内部置信度 ∈ [0, ∞)
    fair_value_up: float    # 模型估算的 P(Up) ∈ [0, 1]
    metadata: dict = field(default_factory=dict)  # 模型特定诊断数据

    @property
    def is_active(self) -> bool:
        return self.direction != "NONE" and self.edge > 0


class BaseSignalModel(ABC):
    """所有信号模型的抽象基类"""

    name: str = "base"
    enabled: bool = True

    @abstractmethod
    def is_ready(self, market, btc_feed, orderbook) -> bool:
        """模型是否有足够数据运行（数据不足时跳过，不报错）"""

    @abstractmethod
    def compute(self, market, btc_feed, orderbook) -> ModelSignal:
        """核心信号计算，返回 ModelSignal"""

    def none_signal(self, reason: str = "") -> ModelSignal:
        """便捷方法：返回无信号"""
        return ModelSignal(
            model_name=self.name,
            direction="NONE",
            edge=0.0,
            confidence=0.0,
            fair_value_up=0.5,
            metadata={"reason": reason},
        )
