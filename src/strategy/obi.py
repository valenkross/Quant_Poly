"""
订单簿失衡（Order Book Imbalance）信号。

OBI = bid_vol / (bid_vol + ask_vol) ∈ [0, 1]
转换为方向性 edge_obi = (OBI - 0.5) * 2 ∈ [-1, 1]
正值 → 买方更强 → 倾向于 Up；负值 → 卖方更强 → 倾向于 Down
"""

from src.data.orderbook import OrderbookManager


class OBISignal:
    """
    计算 Up token 和 Down token 两侧的订单簿失衡，
    综合给出方向性信号。
    """

    def __init__(self, depth: int = 5):
        self.depth = depth

    def compute(
        self,
        token_id_up: str,
        token_id_down: str,
        ob_manager: OrderbookManager,
    ) -> float:
        """
        返回归一化 OBI 信号 ∈ [-1, 1]。
        正值 → 倾向 Up；负值 → 倾向 Down。

        逻辑：
          - Up token 的 OBI > 0.5 → 买方积极买入 Up → 利好 Up
          - Down token 的 OBI > 0.5 → 买方积极买入 Down → 利空 Up
        """
        obi_up = ob_manager.get_imbalance(token_id_up, self.depth)
        obi_down = ob_manager.get_imbalance(token_id_down, self.depth)

        signal_up = (obi_up - 0.5) * 2      # Up token 买压
        signal_down = (obi_down - 0.5) * 2  # Down token 买压

        # 综合信号：Up 买压强 → 正；Down 买压强 → 负
        return (signal_up - signal_down) / 2
