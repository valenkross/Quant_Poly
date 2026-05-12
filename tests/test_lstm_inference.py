"""LSTMSignalFilter 加载 + 推理 + fallback 测试。
依赖真实 ml/lstm_v4_* 文件（commit ce51ae4 训练产物）。"""
import numpy as np
import pytest

from src.ml.lstm_inference import LSTMSignalFilter


WEIGHTS = "ml/lstm_v4_weights.pt"
SCALER = "ml/lstm_v4_scaler.pkl"
META = "ml/lstm_v4_meta.json"


@pytest.fixture(scope="module")
def lstm_filter():
    return LSTMSignalFilter(WEIGHTS, SCALER, META)


def test_load_real_v4_artifacts(lstm_filter):
    assert lstm_filter.ready is True
    assert lstm_filter.expected_shape == (120, 8)


def test_predict_returns_probability(lstm_filter):
    np.random.seed(0)
    feat = np.random.randn(120, 8).astype(np.float32) * 0.1
    p = lstm_filter.predict(feat)
    assert p is not None
    assert 0.0 <= p <= 1.0


def test_predict_shape_mismatch_fallback(lstm_filter):
    # 错误 lookback
    bad = np.random.randn(100, 8).astype(np.float32)
    assert lstm_filter.predict(bad) is None
    # 错误特征数
    bad2 = np.random.randn(120, 5).astype(np.float32)
    assert lstm_filter.predict(bad2) is None


def test_predict_none_input_fallback(lstm_filter):
    assert lstm_filter.predict(None) is None


def test_load_missing_files_disabled():
    flt = LSTMSignalFilter("nope.pt", "missing.pkl", "missing.json")
    assert flt.ready is False
    assert flt.expected_shape is None
    feat = np.random.randn(120, 8).astype(np.float32)
    assert flt.predict(feat) is None


def test_predict_deterministic(lstm_filter):
    """同输入必返同输出（model.eval + no grad）。"""
    np.random.seed(123)
    feat = np.random.randn(120, 8).astype(np.float32) * 0.05
    p1 = lstm_filter.predict(feat)
    p2 = lstm_filter.predict(feat)
    assert p1 == p2
