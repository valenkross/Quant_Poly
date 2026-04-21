"""
ModelRegistry — 信号模型注册中心与 Ensemble 合并器

职责：
  1. 加载所有 enabled 模型
  2. 并行调用每个模型的 compute()
  3. 按 config 权重加权合并，输出最终方向与 edge
  4. 记录每个模型的信号到日志（用于事后胜率统计）

Ensemble 策略：
  - 加权投票：∑(weight × confidence × direction_sign)
  - 方向一致要求：需要 ensemble_min_agree 个模型方向一致
  - 最终 edge = 各模型 edge 的加权平均
"""

import json
import logging
import os
import time
from dataclasses import asdict
from typing import Optional

from src.strategy.base_model import ModelSignal

logger = logging.getLogger(__name__)


class ModelRegistry:
    """信号模型注册中心"""

    def __init__(self, config: dict):
        self.config = config
        self.ensemble_cfg = config.get("signal_models", {})
        self.min_agree = self.ensemble_cfg.get("ensemble_min_agree", 1)
        self.models = {}
        self._perf_path = config.get("logging", {}).get(
            "model_performance", "logs/model_performance.json"
        )
        self._perf: dict = self._load_perf()
        # 去重：记录每个 (market_id, model_name) 最后记录时间，60s 内不重复写入
        self._last_recorded: dict = {}
        self._record_interval_s: float = 60.0
        # 动态权重：每5分钟从 model_performance.jsonl 历史胜率刷新
        self._dynamic_weights: dict = {}
        self._weights_last_updated: float = 0.0
        self._weights_update_interval_s: float = 300.0
        self._min_samples_for_dynamic: int = 15  # 至少15条已结算记录才启用动态权重
        self._load_models()

    def _load_models(self):
        """按配置加载所有模型"""
        from src.strategy.models.microstructure_model import MicrostructureModel
        from src.strategy.models.chainlink_model import ChainlinkModel
        from src.strategy.models.obi_model import OBIModel
        from src.strategy.models.vol_stat_model import VolStatModel
        from src.strategy.models.displacement_model import DisplacementModel
        from src.strategy.models.cross_market_model import CrossMarketModel
        from src.strategy.models.bayesian_model import BayesianModel

        candidates = {
            "microstructure": MicrostructureModel,
            "chainlink": ChainlinkModel,
            "obi": OBIModel,
            "vol_stat": VolStatModel,
            "displacement": DisplacementModel,
            "cross_market": CrossMarketModel,
            "bayesian": BayesianModel,
        }

        for name, cls in candidates.items():
            model_cfg = self.ensemble_cfg.get(name, {})
            # 微结构模型由顶层 microstructure.enabled 控制
            if name == "microstructure":
                enabled = self.config.get("strategy", {}).get(
                    "microstructure", {}
                ).get("enabled", True)
            else:
                enabled = model_cfg.get("enabled", False)

            if enabled:
                try:
                    self.models[name] = {
                        "model": cls(self.config),
                        "weight": model_cfg.get("weight", 1.0),
                    }
                    logger.info(f"[ModelRegistry] 加载模型: {name} weight={model_cfg.get('weight', 1.0)}")
                except Exception as e:
                    logger.error(f"[ModelRegistry] 加载模型 {name} 失败: {e}")

    def _compute_dynamic_weights(self) -> dict:
        """
        从 model_performance.jsonl 历史胜率计算动态权重。
        胜率50% → 权重不变；60% → ×1.4；70% → ×1.8；40% → ×0.6
        至少 _min_samples_for_dynamic 条已结算记录才启用，否则沿用配置权重。
        """
        perf_path = self._perf_path
        if not perf_path.endswith(".jsonl"):
            perf_path = perf_path.replace(".json", ".jsonl")
        if not os.path.exists(perf_path):
            return {}

        model_stats: dict = {}
        try:
            with open(perf_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if record.get("correct") is None:
                        continue
                    for part in record.get("model_name", "").split("+"):
                        part = part.strip()
                        if not part:
                            continue
                        stats = model_stats.setdefault(part, {"correct": 0, "total": 0})
                        stats["total"] += 1
                        if record["correct"]:
                            stats["correct"] += 1
        except Exception as e:
            logger.debug(f"[ModelRegistry] 动态权重读取失败: {e}")
            return {}

        dynamic = {}
        for name, stats in model_stats.items():
            if stats["total"] < self._min_samples_for_dynamic or name not in self.models:
                continue
            win_rate = stats["correct"] / stats["total"]
            base = self.models[name]["weight"]
            # scale: WR=0.5→1.0x, WR=0.6→1.4x, WR=0.7→1.8x, WR=0.4→0.6x
            scale = max(0.2, min(2.0, 1.0 + (win_rate - 0.5) * 4.0))
            dynamic[name] = round(base * scale, 3)
            logger.info(
                f"[ModelRegistry] 动态权重: {name} WR={win_rate:.1%} "
                f"({stats['total']}条) scale={scale:.2f} "
                f"base={base} → {dynamic[name]}"
            )
        return dynamic

    def _get_model_weight(self, name: str) -> float:
        """获取模型权重（优先动态权重，样本不足时用配置权重）。"""
        now = time.time()
        if now - self._weights_last_updated > self._weights_update_interval_s:
            self._dynamic_weights = self._compute_dynamic_weights()
            self._weights_last_updated = now
        return self._dynamic_weights.get(name, self.models[name]["weight"])

    def compute_all(self, market, btc_feed, orderbook) -> dict[str, ModelSignal]:
        """调用所有模型，返回 {model_name: ModelSignal}"""
        results = {}
        for name, entry in self.models.items():
            try:
                sig = entry["model"].compute(market, btc_feed, orderbook)
                results[name] = sig
                # 记录每个模型的信号（用于事后统计）
                if sig.is_active:
                    logger.debug(
                        f"[{name}] {sig.direction} edge={sig.edge:.4f} "
                        f"conf={sig.confidence:.2f} fv_up={sig.fair_value_up:.3f}"
                    )
            except Exception as e:
                logger.error(f"[ModelRegistry] 模型 {name} 计算异常: {e}")
        return results

    def ensemble(
        self,
        model_signals: dict[str, ModelSignal],
        fallback_signal: Optional[ModelSignal] = None,
    ) -> Optional[ModelSignal]:
        """
        合并多个模型信号，输出最终信号。

        策略：
          - 只考虑 is_active 的信号
          - 需要 min_agree 个模型方向一致
          - 最终信号取加权平均 edge 和 fair_value_up
        """
        active = {
            name: sig for name, sig in model_signals.items() if sig.is_active
        }

        if not active:
            return fallback_signal

        # 统计各方向票数（按 weight × confidence 加权）
        votes = {"UP": 0.0, "DOWN": 0.0}
        weighted_edge = {"UP": 0.0, "DOWN": 0.0}
        weighted_fv = {"UP": 0.0, "DOWN": 0.0}
        total_weight = {"UP": 0.0, "DOWN": 0.0}

        for name, sig in active.items():
            w = self._get_model_weight(name) * sig.confidence
            d = sig.direction
            votes[d] += 1
            weighted_edge[d] += w * sig.edge
            weighted_fv[d] += w * sig.fair_value_up
            total_weight[d] += w

        # 选择票数最多的方向
        if votes["UP"] >= votes["DOWN"]:
            direction = "UP"
        else:
            direction = "DOWN"

        # 方向一致性要求
        if votes[direction] < self.min_agree:
            return fallback_signal

        # 最终 edge 和 fv
        tw = total_weight[direction]
        if tw == 0:
            return fallback_signal

        final_edge = weighted_edge[direction] / tw
        final_fv = weighted_fv[direction] / tw
        # confidence = 各模型 confidence 的最大值（取最强信号）
        final_conf = max(sig.confidence for sig in active.values() if sig.direction == direction)

        # 参与模型列表
        contributors = [name for name, sig in active.items() if sig.direction == direction]

        return ModelSignal(
            model_name="+".join(contributors),
            direction=direction,
            edge=final_edge,
            confidence=final_conf,
            fair_value_up=final_fv,
            metadata={
                "votes": votes,
                "contributors": contributors,
                "all_signals": {
                    k: {"dir": v.direction, "edge": v.edge, "conf": v.confidence}
                    for k, v in active.items()
                },
            },
        )

    def record_signal(self, model_signal: ModelSignal, market_id: str):
        """记录信号到 model_performance.json（待结算后统计胜率）"""
        if not model_signal or not model_signal.is_active:
            return
        ts = time.time()
        # 去重：同一市场同一模型 60s 内只记录一次
        dedup_key = (market_id, model_signal.model_name)
        last_ts = self._last_recorded.get(dedup_key, 0)
        if ts - last_ts < self._record_interval_s:
            return
        self._last_recorded[dedup_key] = ts
        record = {
            "ts": ts,
            "market_id": market_id,
            "model_name": model_signal.model_name,
            "direction": model_signal.direction,
            "edge": model_signal.edge,
            "confidence": model_signal.confidence,
            "settled": None,       # 结算后填入 "UP" / "DOWN"
            "correct": None,       # 结算后填入 True / False
        }
        # 追加到 JSON Lines 格式
        try:
            os.makedirs(os.path.dirname(self._perf_path), exist_ok=True)
            perf_path = self._perf_path if self._perf_path.endswith(".jsonl") else self._perf_path.replace(".json", ".jsonl")
            with open(perf_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")
        except Exception as e:
            logger.debug(f"[ModelRegistry] 记录性能数据失败: {e}")

    def _load_perf(self) -> dict:
        path = self._perf_path
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def record_outcome(self, market_id: str, outcome: str) -> None:
        """
        结算后回填胜负结果到 model_performance.jsonl。

        每次市场结算时由主循环调用：
          self.model_registry.record_outcome(market_id, "UP" or "DOWN")

        Args:
            market_id: 市场 ID
            outcome:   "UP" / "DOWN"（真实结算方向）
        """
        perf_path = self._perf_path if self._perf_path.endswith(".jsonl") else self._perf_path.replace(".json", ".jsonl")
        if not os.path.exists(perf_path):
            return
        try:
            updated = []
            changed = 0
            with open(perf_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        updated.append(line)
                        continue
                    if record.get("market_id") == market_id and record.get("correct") is None:
                        record["settled"] = outcome
                        record["correct"] = record["direction"] == outcome
                        changed += 1
                    updated.append(json.dumps(record))

            if changed > 0:
                with open(perf_path, "w", encoding="utf-8") as f:
                    f.write("\n".join(updated) + "\n")
                logger.info(
                    f"[ModelRegistry] 结算回填: 市场={market_id[:20]} "
                    f"outcome={outcome} 更新={changed}条"
                )
        except Exception as e:
            logger.debug(f"[ModelRegistry] 结算回填失败: {e}")

    def set_chainlink_feed(self, feed) -> None:
        """向支持的模型注入 ChainlinkFeed（Chainlink + Displacement 均需要）"""
        for entry in self.models.values():
            model = entry["model"]
            if hasattr(model, "set_chainlink_feed"):
                model.set_chainlink_feed(feed)

    def get_model_names(self) -> list[str]:
        return list(self.models.keys())
