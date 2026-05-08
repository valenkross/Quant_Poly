"""LSTM v2 inference latency 基准测试 — 实盘必须 < 100ms（每个 market 每次决策）"""
import time
import json
import pickle
import torch
import numpy as np
from train_lstm_v2 import TradingLSTMv2

WEIGHTS = 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_weights.pt'
SCALER = 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_scaler.pkl'
META = 'D:/cc_workspace/Quant_Poly/ml/lstm_v2_meta.json'


def main():
    print("=" * 70)
    print("LSTM v2 Inference Latency 基准")
    print("=" * 70)

    meta = json.load(open(META))
    scaler = pickle.load(open(SCALER, 'rb'))
    model = TradingLSTMv2(
        input_size=meta['input_size'],
        hidden_size=meta['hidden_size'],
        num_layers=meta['num_layers'],
    )
    model.load_state_dict(torch.load(WEIGHTS, map_location='cpu'))
    model.eval()
    torch.set_num_threads(1)  # 实盘单线程公平测

    # 单次推理（实盘最常见场景）
    print("\n[场景 1] 单 market 推理（batch=1）")
    x_single = np.random.randn(1, meta['lookback'], meta['input_size']).astype(np.float32)
    x_scaled = scaler.transform(x_single.reshape(-1, meta['input_size'])).reshape(x_single.shape)
    x_t = torch.FloatTensor(x_scaled)

    # Warmup
    with torch.no_grad():
        for _ in range(10):
            _ = model(x_t)

    times = []
    with torch.no_grad():
        for _ in range(100):
            t0 = time.perf_counter()
            _ = model(x_t)
            times.append((time.perf_counter() - t0) * 1000)
    times.sort()
    print(f"  min:  {times[0]:.2f}ms")
    print(f"  p50:  {times[50]:.2f}ms")
    print(f"  p95:  {times[95]:.2f}ms")
    print(f"  p99:  {times[99]:.2f}ms")
    print(f"  max:  {times[-1]:.2f}ms")
    print(f"  mean: {sum(times)/len(times):.2f}ms")

    # 批量推理（多 market 同时决策的场景）
    print("\n[场景 2] 批量推理 batch=10（多 market 同时决策）")
    x_batch = np.random.randn(10, meta['lookback'], meta['input_size']).astype(np.float32)
    x_batch_scaled = scaler.transform(x_batch.reshape(-1, meta['input_size'])).reshape(x_batch.shape)
    x_batch_t = torch.FloatTensor(x_batch_scaled)
    with torch.no_grad():
        for _ in range(5):
            _ = model(x_batch_t)
    btimes = []
    with torch.no_grad():
        for _ in range(50):
            t0 = time.perf_counter()
            _ = model(x_batch_t)
            btimes.append((time.perf_counter() - t0) * 1000)
    btimes.sort()
    print(f"  p50: {btimes[25]:.2f}ms ({btimes[25]/10:.2f}ms/sample)")
    print(f"  p95: {btimes[int(50*0.95)]:.2f}ms")

    # 含特征预处理的端到端时延（实盘真实 critical path）
    print("\n[场景 3] 端到端：scaler.transform + model（实盘 critical path）")
    # 模拟原始未标准化输入
    x_raw = np.random.randn(1, meta['lookback'], meta['input_size']).astype(np.float32)
    etimes = []
    with torch.no_grad():
        for _ in range(100):
            t0 = time.perf_counter()
            x_s = scaler.transform(x_raw.reshape(-1, meta['input_size'])).reshape(x_raw.shape).astype(np.float32)
            _ = model(torch.FloatTensor(x_s))
            etimes.append((time.perf_counter() - t0) * 1000)
    etimes.sort()
    print(f"  min:  {etimes[0]:.2f}ms")
    print(f"  p50:  {etimes[50]:.2f}ms")
    print(f"  p95:  {etimes[95]:.2f}ms")
    print(f"  p99:  {etimes[99]:.2f}ms")
    print(f"  max:  {etimes[-1]:.2f}ms")

    p95_e2e = etimes[95]
    print("\n" + "=" * 70)
    print("VERDICT")
    print("=" * 70)
    if p95_e2e < 50:
        print(f"[OK ] e2e p95 = {p95_e2e:.1f}ms < 50ms — 远低于实盘门槛，零顾虑")
    elif p95_e2e < 100:
        print(f"[OK ] e2e p95 = {p95_e2e:.1f}ms < 100ms — 满足实盘门槛")
    elif p95_e2e < 200:
        print(f"[WARN] e2e p95 = {p95_e2e:.1f}ms — 接近门槛，需考虑减层/减 hidden")
    else:
        print(f"[FAIL] e2e p95 = {p95_e2e:.1f}ms 过慢 — 实盘不可用，必须优化")


if __name__ == '__main__':
    main()
