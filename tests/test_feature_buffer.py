"""FeatureBuffer 节流 + 特征计算正确性测试。"""
from collections import deque
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.data.feature_buffer import FeatureBuffer


class _MockLvl:
    def __init__(self, size):
        self.size = size


class _MockBook:
    def __init__(self, best_bid, best_ask, bids=(), asks=()):
        self.best_bid = best_bid
        self.best_ask = best_ask
        self.bids = [_MockLvl(s) for s in bids]
        self.asks = [_MockLvl(s) for s in asks]


@pytest.fixture
def healthy_book():
    return _MockBook(0.45, 0.55, bids=[100, 50, 30, 20, 10], asks=[80, 40, 30, 20, 10])


def test_throttle_to_sample_interval(healthy_book):
    fb = FeatureBuffer(lookback=120, sample_interval_s=0.5)
    ob = MagicMock()
    ob.get_book.return_value = healthy_book
    fb.push("M1", ob, "TUP", "TDN", now_ts=100.0)
    fb.push("M1", ob, "TUP", "TDN", now_ts=100.2)  # 间隔 0.2s 应跳过
    fb.push("M1", ob, "TUP", "TDN", now_ts=100.6)  # 0.6s ≥ 0.5s 应记录
    assert len(fb._buffers["M1"]) == 2


def test_push_returns_when_book_missing():
    fb = FeatureBuffer(lookback=120, sample_interval_s=0.5)
    ob = MagicMock()
    ob.get_book.return_value = None
    fb.push("M1", ob, "TUP", "TDN", now_ts=100.0)
    assert "M1" not in fb._buffers


def test_get_feature_window_insufficient_returns_none():
    fb = FeatureBuffer(lookback=120)
    assert fb.get_feature_window("M1") is None  # buffer 不存在
    # 强行塞 50 个（< lookback + 40 = 160）
    buf = fb._buffers.setdefault("M1", deque(maxlen=200))
    for i in range(50):
        buf.append((float(i), 0.5, 0.55, 0.45, 0.5, 0.0))
    assert fb.get_feature_window("M1") is None


def test_get_feature_window_shape_and_dtype():
    fb = FeatureBuffer(lookback=120)
    buf = fb._buffers.setdefault("M1", deque(maxlen=200))
    rng = np.random.default_rng(42)
    for i in range(180):
        mid = 0.5 + 0.02 * rng.standard_normal()
        buf.append((
            float(i) * 0.5,
            mid - 0.01, mid + 0.01,
            1 - mid - 0.01, 1 - mid + 0.01,
            0.05 * rng.standard_normal(),
        ))
    feat = fb.get_feature_window("M1")
    assert feat is not None
    assert feat.shape == (120, 8)
    assert feat.dtype == np.float32
    assert not np.isnan(feat).any()
    assert not np.isinf(feat).any()


def test_cleanup_removes_stale_markets():
    fb = FeatureBuffer()
    fb._buffers["M1"] = deque(maxlen=10)
    fb._buffers["M2"] = deque(maxlen=10)
    fb._last_push_ts["M1"] = 100.0
    fb._last_push_ts["M2"] = 100.0
    fb.cleanup({"M1"})
    assert "M1" in fb._buffers
    assert "M2" not in fb._buffers
    assert "M1" in fb._last_push_ts
    assert "M2" not in fb._last_push_ts


def test_feature_buffer_to_lstm_end_to_end():
    """完整 chain: FeatureBuffer → LSTM v4 推理"""
    from src.ml.lstm_inference import LSTMSignalFilter
    flt = LSTMSignalFilter("ml/lstm_v4_weights.pt", "ml/lstm_v4_scaler.pkl", "ml/lstm_v4_meta.json")
    if not flt.ready:
        pytest.skip("LSTM v4 artifacts not loadable")
    fb = FeatureBuffer(lookback=120)
    buf = fb._buffers.setdefault("M1", deque(maxlen=200))
    rng = np.random.default_rng(42)
    for i in range(180):
        mid = 0.5 + 0.02 * rng.standard_normal()
        buf.append((
            float(i) * 0.5,
            mid - 0.01, mid + 0.01,
            1 - mid - 0.01, 1 - mid + 0.01,
            0.05 * rng.standard_normal(),
        ))
    feat = fb.get_feature_window("M1")
    p_up = flt.predict(feat)
    assert p_up is not None
    assert 0.0 <= p_up <= 1.0
