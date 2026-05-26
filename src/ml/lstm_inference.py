"""LSTM v4 inference wrapper (singleton). 启动时加载模型 + scaler + meta。
推理失败一律返回 None，调用方按 fallback 处理（设计 docs/lstm_fusion_design.md §3.1, §5 fallback_on_error）。
"""
import json
import logging
import math
import pickle
from typing import Optional, List, Dict

import numpy as np
import torch
import torch.nn as nn

logger = logging.getLogger(__name__)


class _TradingLSTM(nn.Module):
    """V4 架构，与 ml/train_lstm_v4.py TradingLSTMv4 完全一致。"""

    def __init__(self, input_size: int = 8, hidden_size: int = 48,
                 num_layers: int = 2, dropout: float = 0.3):
        super().__init__()
        self.lstm = nn.LSTM(input_size, hidden_size, num_layers,
                            dropout=dropout, batch_first=True)
        self.dropout = nn.Dropout(dropout)
        self.fc = nn.Linear(hidden_size, 1)

    def forward(self, x):
        out, _ = self.lstm(x)
        out = self.dropout(out[:, -1, :])
        return torch.sigmoid(self.fc(out)).squeeze(-1)


class LSTMSignalFilter:
    """Singleton inference wrapper. 一次性加载，多次推理。

    ready=True 即可用。失败时所有 predict() 返回 None（fallback 让规则信号原路通过）。
    """

    def __init__(self, model_path: str, scaler_path: str, meta_path: str):
        self.ready: bool = False
        self._model: Optional[_TradingLSTM] = None
        self._scaler = None
        self._meta: Optional[dict] = None
        # May26 C: 记录 model_version 供 trades.csv 标签（trained_at 的日期 or symlink 解析）
        self._version: str = "unknown"
        try:
            import os
            try:
                # 优先从 symlink realpath 解析（如 lstm_latest_meta.json -> lstm_v_2026-05-26_meta.json）
                _real = os.path.realpath(meta_path)
                _name = os.path.basename(_real)  # "lstm_v_2026-05-26_meta.json"
                if "lstm_v_" in _name:
                    self._version = _name.split("lstm_v_")[1].split("_")[0]  # "2026-05-26"
            except Exception:
                pass
            with open(meta_path, "r", encoding="utf-8") as f:
                self._meta = json.load(f)
            # fallback: trained_at_utc 的日期部分
            if self._version == "unknown":
                _ts = self._meta.get("trained_at_utc", "")
                if _ts:
                    self._version = _ts[:10]
            with open(scaler_path, "rb") as f:
                self._scaler = pickle.load(f)
            self._model = _TradingLSTM(
                input_size=self._meta["input_size"],
                hidden_size=self._meta["hidden_size"],
                num_layers=self._meta["num_layers"],
            )
            # weights_only=True: PyTorch ≥2.6 默认强制；显式声明避免 deprecation 噪音
            state = torch.load(model_path, map_location="cpu", weights_only=True)
            self._model.load_state_dict(state)
            self._model.eval()
            torch.set_num_threads(1)  # 单线程公平 latency（已在 ml/latency_test.py 验证 p95=1.33ms）
            # 温度缩放：retrain 用 LBFGS 在 val set 拟合 T 写入 meta；老 meta 无该字段时回退 1.0（无缩放）
            # 历史教训 (May 21): 曾把 fallback 设为 1.5（基于 v_2026-05-19 5-20 归因），但 v_2026-05-22
            # retrain 实际拟合出 T=0.95 → 不同模型/不同 val set 最优 T 差异很大。固定 fallback 会
            # 让没拟合 T 的旧模型沉默或失真。退回 1.0 保证 retrain 故障时不破坏模型原生行为。
            self._temperature: float = float(self._meta.get("temperature", 1.0))
            self.ready = True
            _auc = self._meta.get('test_auc', self._meta.get('val_auc', 0.0))
            logger.info(
                f"[LSTM] 加载完成: input={self._meta['input_size']} "
                f"hidden={self._meta['hidden_size']} layers={self._meta['num_layers']} "
                f"lookback={self._meta['lookback']} auc={_auc:.4f} T={self._temperature:.3f}"
            )
        except Exception as e:
            logger.warning(f"[LSTM] 加载失败，filter 不可用: {e}")
            self.ready = False

    @property
    def expected_shape(self) -> Optional[tuple]:
        if not self.ready or self._meta is None:
            return None
        return (self._meta["lookback"], self._meta["input_size"])

    @property
    def version(self) -> str:
        """May26 C: 模型版本标识 (如 '2026-05-26')，供 trades.csv 标签"""
        return self._version

    @property
    def temperature(self) -> float:
        """May26 C: 当前模型 T，供 trades.csv 标签"""
        return self._temperature if self.ready else 1.0

    def predict(self, feature_window: Optional[np.ndarray]) -> Optional[float]:
        """输入 shape=(lookback, input_size) 未标准化特征矩阵。
        返回 p_up ∈ [0,1]；失败一律返回 None（fallback 让规则信号通过）。"""
        if not self.ready or feature_window is None:
            return None
        expected = self.expected_shape
        if feature_window.shape != expected:
            logger.debug(f"[LSTM] shape mismatch: {feature_window.shape} != {expected}")
            return None
        try:
            x_2d = feature_window.reshape(-1, feature_window.shape[-1])
            x_scaled = self._scaler.transform(x_2d).reshape(feature_window.shape).astype(np.float32)
            with torch.no_grad():
                pred = self._model(torch.FloatTensor(x_scaled).unsqueeze(0))
            prob = float(pred.item())
            # 温度缩放：T>1 软化高 conf（高度自信被压回更合理的概率）
            if self._temperature != 1.0 and 0.0 < prob < 1.0:
                logit = math.log(prob / (1.0 - prob))
                prob = 1.0 / (1.0 + math.exp(-logit / self._temperature))
            return prob
        except Exception as e:
            logger.debug(f"[LSTM] 推理异常: {e}")
            return None


class LSTMEnsembleFilter:
    """Secondary 模型 ensemble，用于 consensus check（May 22 D1 方案）。

    阶段 0.5 验证：top-3 模型 (5-20, 5-21, 5-22) 在 val set 上 3/3 一致样本 acc 72.8%
    vs 全部样本 acc 68.9% (+4.0pp)。conf 0.55-0.70 区间提升 +1.5~3.1pp。

    用法：调用方先用 primary LSTMSignalFilter.predict() 拿 p_up，再用本类
    predict_directions() 拿 secondary 们的方向，计算同向数。
    """

    def __init__(self, model_specs: List[Dict[str, str]]):
        """
        model_specs: [{"weights": p, "scaler": p, "meta": p}, ...]
        """
        self.models = []  # [(_TradingLSTM, scaler, T, version_tag), ...]
        for spec in model_specs:
            try:
                w_path = spec["weights"]
                s_path = spec["scaler"]
                m_path = spec["meta"]
                with open(m_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                with open(s_path, "rb") as f:
                    scaler = pickle.load(f)
                model = _TradingLSTM(
                    input_size=meta["input_size"],
                    hidden_size=meta["hidden_size"],
                    num_layers=meta["num_layers"],
                )
                state = torch.load(w_path, map_location="cpu", weights_only=True)
                model.load_state_dict(state)
                model.eval()
                T = float(meta.get("temperature", 1.0))
                # 版本标签从 weights 路径推断（如 lstm_v_2026-05-20_weights.pt → 2026-05-20）
                tag = w_path.split("lstm_v_")[-1].split("_weights")[0] if "lstm_v_" in w_path else w_path
                self.models.append((model, scaler, T, tag))
                logger.info(
                    f"[Ensemble] 加载 secondary: {tag} "
                    f"auc={meta.get('val_auc', 0):.4f} T={T:.3f}"
                )
            except Exception as e:
                logger.warning(f"[Ensemble] 加载 {spec.get('weights')} 失败: {e}")
        self.n_models = len(self.models)
        self.ready = self.n_models > 0
        if self.ready:
            logger.info(f"[Ensemble] 就绪，N={self.n_models} secondary 模型")
        else:
            logger.warning("[Ensemble] 无可用 secondary 模型，consensus 检查将跳过")

    def predict_directions(self, feature_window: Optional[np.ndarray]) -> Optional[List[int]]:
        """返回每个 secondary 模型的方向：1=UP, 0=DOWN。
        feature_window 应与 primary 模型形状一致。失败一律返回 None。"""
        if not self.ready or feature_window is None:
            return None
        try:
            x_2d = feature_window.reshape(-1, feature_window.shape[-1])
            dirs = []
            for model, scaler, T, _tag in self.models:
                x_scaled = scaler.transform(x_2d).reshape(feature_window.shape).astype(np.float32)
                with torch.no_grad():
                    p = float(model(torch.FloatTensor(x_scaled).unsqueeze(0)).item())
                if T != 1.0 and 0.0 < p < 1.0:
                    logit = math.log(p / (1.0 - p))
                    p = 1.0 / (1.0 + math.exp(-logit / T))
                dirs.append(1 if p > 0.5 else 0)
            return dirs
        except Exception as e:
            logger.debug(f"[Ensemble] 推理异常: {e}")
            return None
