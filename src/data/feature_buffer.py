"""LSTM v4 feature time-series buffer per market.

push(market_id, ob_manager) pulls one OB snapshot per call (throttled to sample_interval_s).
get_feature_window(market_id) returns shape=(120, 8) feature matrix identical to
ml/train_lstm_v4.py extract_market_samples output.

Feature order: log_ret_1, log_ret_5, log_ret_20, mid_diff_1, vol_ratio, spread_z, obi_a, cross_log_ret
"""
from __future__ import annotations

import logging
import time
from collections import deque
from typing import Optional

import numpy as np

logger = logging.getLogger(__name__)

OBI_DEPTH = 5
DEFAULT_SAMPLE_INTERVAL_S = 0.5
DEFAULT_LOOKBACK = 120


class FeatureBuffer:
    def __init__(self, lookback: int = DEFAULT_LOOKBACK,
                 sample_interval_s: float = DEFAULT_SAMPLE_INTERVAL_S):
        self.lookback = lookback
        self.sample_interval_s = sample_interval_s
        self._buffers: dict[str, deque] = {}
        self._last_push_ts: dict[str, float] = {}

    def push(self, market_id: str, ob_manager, token_id_up: str, token_id_down: str,
             now_ts: Optional[float] = None) -> None:
        if now_ts is None:
            now_ts = time.time()
        last = self._last_push_ts.get(market_id, 0.0)
        if now_ts - last < self.sample_interval_s:
            return

        book_a = ob_manager.get_book(token_id_up)
        book_b = ob_manager.get_book(token_id_down)
        if book_a is None or book_b is None:
            return

        a_bid = book_a.best_bid if book_a.best_bid is not None else 0.0
        a_ask = book_a.best_ask if book_a.best_ask is not None else 1.0
        b_bid = book_b.best_bid if book_b.best_bid is not None else 0.0
        b_ask = book_b.best_ask if book_b.best_ask is not None else 1.0

        a_bid_size = sum(_safe_size(book_a, "bid", lvl) for lvl in range(OBI_DEPTH))
        a_ask_size = sum(_safe_size(book_a, "ask", lvl) for lvl in range(OBI_DEPTH))
        a_total = a_bid_size + a_ask_size
        obi_a = (a_bid_size - a_ask_size) / a_total if a_total > 0 else 0.0

        buf = self._buffers.setdefault(
            market_id, deque(maxlen=self.lookback + 80)
        )
        buf.append((now_ts, a_bid, a_ask, b_bid, b_ask, obi_a))
        self._last_push_ts[market_id] = now_ts

    def get_feature_window(self, market_id: str) -> Optional[np.ndarray]:
        buf = self._buffers.get(market_id)
        if buf is None or len(buf) < self.lookback + 40:
            return None

        arr = np.array(buf, dtype=np.float64)
        a_bid = arr[:, 1]
        a_ask = arr[:, 2]
        b_bid = arr[:, 3]
        b_ask = arr[:, 4]
        obi_a_raw = arr[:, 5]

        mid_a = (a_bid + a_ask) / 2.0
        mid_b = (b_bid + b_ask) / 2.0
        spread = a_ask - a_bid

        log_ret_1 = _safe_log_ret(mid_a, 1)
        log_ret_5 = _safe_log_ret(mid_a, 10)
        log_ret_20 = _safe_log_ret(mid_a, 40)
        log_ret_b = _safe_log_ret(mid_b, 1)
        cross_log_ret = log_ret_1 - log_ret_b

        mid_diff_1 = np.diff(mid_a, prepend=mid_a[0])

        vol_5 = _rolling_std(log_ret_1, 10, min_periods=10)
        vol_30 = _rolling_std(log_ret_1, 60, min_periods=60)
        vol_30_safe = np.where(vol_30 == 0, 1e-8, vol_30)
        vol_ratio = vol_5 / vol_30_safe
        vol_ratio = np.clip(vol_ratio, -10, 10)
        vol_ratio = np.nan_to_num(vol_ratio, nan=0.0, posinf=10.0, neginf=-10.0)

        spread_mean = _rolling_mean(spread, 120, min_periods=20)
        spread_std = _rolling_std(spread, 120, min_periods=20)
        spread_std_safe = np.where(spread_std == 0, 1e-8, spread_std)
        spread_z = (spread - spread_mean) / spread_std_safe
        spread_z = np.clip(spread_z, -5, 5)
        spread_z = np.nan_to_num(spread_z, nan=0.0)

        obi_a_smooth = _rolling_mean(obi_a_raw, 5, min_periods=1)
        obi_a_smooth = np.nan_to_num(obi_a_smooth, nan=0.0)

        feat = np.stack([
            log_ret_1[-self.lookback:],
            log_ret_5[-self.lookback:],
            log_ret_20[-self.lookback:],
            mid_diff_1[-self.lookback:],
            vol_ratio[-self.lookback:],
            spread_z[-self.lookback:],
            obi_a_smooth[-self.lookback:],
            cross_log_ret[-self.lookback:],
        ], axis=-1).astype(np.float32)

        if feat.shape != (self.lookback, 8):
            return None
        return feat

    def cleanup(self, active_market_ids: set) -> None:
        stale = set(self._buffers.keys()) - active_market_ids
        for mid in stale:
            del self._buffers[mid]
            self._last_push_ts.pop(mid, None)


def _safe_size(book, side: str, level: int) -> float:
    try:
        lst = book.bids if side == "bid" else book.asks
        if level < len(lst):
            return float(lst[level].size)
    except Exception:
        pass
    return 0.0


def _safe_log_ret(s: np.ndarray, shift: int) -> np.ndarray:
    shifted = np.roll(s, shift)
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = s / shifted
        lr = np.log(ratio)
    lr[:shift] = 0.0
    lr[~np.isfinite(lr)] = 0.0
    return lr


def _rolling_mean(arr: np.ndarray, window: int, min_periods: int = 1) -> np.ndarray:
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    cumsum = np.cumsum(arr)
    for i in range(n):
        start = max(0, i - window + 1)
        count = i - start + 1
        if count >= min_periods:
            s = cumsum[i] - (cumsum[start - 1] if start > 0 else 0.0)
            out[i] = s / count
    return out


def _rolling_std(arr: np.ndarray, window: int, min_periods: int = 1) -> np.ndarray:
    n = len(arr)
    out = np.zeros(n, dtype=np.float64)
    for i in range(n):
        start = max(0, i - window + 1)
        sub = arr[start: i + 1]
        count = len(sub)
        if count >= max(min_periods, 2):
            out[i] = sub.std(ddof=1)
    return out
