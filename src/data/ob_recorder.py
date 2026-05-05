"""
L2 订单簿历史录制器（Sprint 1 S1.2）

目的：每 0.5s snapshot top N levels OB 写入 SQLite，供未来：
1. Backtest 框架（Sprint 2）
2. Cox PH fill 概率模型训练（Sprint 3）
3. Walk-forward 参数验证

设计原则（clean-room 自写，灵感来自 Homerun MarketMicrostructureSnapshot 但无 AGPL 代码依赖）：
- 复用现有 OrderbookManager._books（不重新订阅 WS，零额外网络成本）
- 内存 buffer + N 秒 batch flush（不阻塞主交易循环）
- WAL 模式 SQLite，append-only 写入
- 单文件 DB（默认 logs/ob_history.sqlite）

存储估算：
- 默认 10 levels × 双侧 = 20 行/snapshot/token
- 5 个 active token × 2 snapshots/sec = 200 行/sec = 17M 行/天
- SQLite 大小 ~1.5 GB/天（可按 30 天滚动清理）
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path("logs/ob_history.sqlite")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ob_snapshots (
    timestamp_ms INTEGER NOT NULL,
    market_id    TEXT    NOT NULL,
    token_id     TEXT    NOT NULL,
    side         TEXT    NOT NULL,    -- 'bid' or 'ask'
    level        INTEGER NOT NULL,    -- 0 = top of book
    price        REAL    NOT NULL,
    size         REAL    NOT NULL,
    from_rest    INTEGER NOT NULL     -- 1 if WS not active (REST 补偿快照)
);
CREATE INDEX IF NOT EXISTS idx_ob_token_time ON ob_snapshots (token_id, timestamp_ms);
CREATE INDEX IF NOT EXISTS idx_ob_market_time ON ob_snapshots (market_id, timestamp_ms);
"""


class OrderBookRecorder:
    """异步 L2 OB 录制器。

    用法：
        recorder = OrderBookRecorder(ob_manager, market_resolver=market_scanner.token_to_market_id)
        await recorder.start()
        # ... main loop ...
        await recorder.stop()
    """

    def __init__(
        self,
        ob_manager,
        market_resolver: Optional[Callable[[str], Optional[str]]] = None,
        sample_interval_s: float = 0.5,
        n_levels: int = 10,
        flush_interval_s: float = 5.0,
        db_path: Optional[Path | str] = None,
        daily_split: bool = True,
    ) -> None:
        self.ob_manager = ob_manager
        self.market_resolver = market_resolver
        self.sample_interval_s = float(sample_interval_s)
        self.n_levels = int(n_levels)
        self.flush_interval_s = float(flush_interval_s)
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        # 按 UTC 日期分割文件（May05）：避免单文件无限增长
        # 启用时 db_path 作为前缀模板：logs/ob_history.sqlite → logs/ob_history_2026-05-05.sqlite
        self.daily_split = bool(daily_split)
        self._current_date: Optional[str] = None  # 'YYYY-MM-DD'，用于检测跨日
        self._buffer: list[tuple] = []
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._conn: Optional[sqlite3.Connection] = None
        self._last_flush_at = 0.0
        self.snapshots_taken = 0
        self.rows_written = 0

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def _current_db_path(self) -> Path:
        """按 UTC 日期生成数据库路径。daily_split=False 时返回原路径。"""
        if not self.daily_split:
            return self.db_path
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        base = self.db_path
        # logs/ob_history.sqlite → logs/ob_history_2026-05-05.sqlite
        return base.with_name(f"{base.stem}_{today}{base.suffix}")

    def _ensure_db(self) -> None:
        # 按日切换：检查是否跨日，跨日则关闭旧连接，打开新文件
        if self.daily_split:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if self._conn is not None and self._current_date != today:
                # 跨日切换：commit + close 旧 DB，下面重新打开新日期文件
                try:
                    self._conn.commit()
                    self._conn.close()
                except Exception as e:
                    logger.warning(f"[OBRecorder] 跨日关闭旧 DB 异常: {e}")
                self._conn = None
                logger.info(f"[OBRecorder] 跨日切换 {self._current_date} → {today}")
            self._current_date = today

        if self._conn is not None:
            return

        target_path = self._current_db_path()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: 允许 connection 在 asyncio.to_thread worker 中使用
        # 安全前提：所有写入通过 _flush 串行 await，无并发写
        self._conn = sqlite3.connect(str(target_path), check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        # WAL 提高并发，降低锁竞争
        self._conn.execute("PRAGMA journal_mode=WAL")
        # 异步刷盘（崩溃可能丢最近 1s 数据，可接受）
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.commit()
        logger.info(f"[OBRecorder] 打开 DB: {target_path}")

    async def start(self) -> None:
        if self._running:
            return
        self._ensure_db()
        self._running = True
        self._last_flush_at = time.time()
        self._task = asyncio.create_task(self._run(), name="ob_recorder")
        logger.info(
            f"[OBRecorder] 启动: {self.sample_interval_s}s 采样 × {self.n_levels} levels "
            f"× 双侧, flush 每 {self.flush_interval_s}s, DB={self.db_path}"
        )

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        try:
            await self._flush()
        except Exception as e:
            logger.warning(f"[OBRecorder] 停止时 flush 失败: {e}")
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        logger.info(
            f"[OBRecorder] 停止: 累计 {self.snapshots_taken} snapshots / "
            f"{self.rows_written} rows 写入"
        )

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    async def _run(self) -> None:
        while self._running:
            try:
                self._snapshot_to_buffer()
            except Exception as e:
                logger.warning(f"[OBRecorder] snapshot 异常: {e}")

            now = time.time()
            if now - self._last_flush_at >= self.flush_interval_s:
                try:
                    await self._flush()
                except Exception as e:
                    logger.warning(f"[OBRecorder] flush 异常: {e}")

            await asyncio.sleep(self.sample_interval_s)

    def _snapshot_to_buffer(self) -> None:
        """从 OrderbookManager._books 取 snapshot 加入缓冲区。"""
        ts_ms = int(time.time() * 1000)
        # 浅拷贝 dict 引用，防迭代过程中其他 coroutine 修改 _books
        books = dict(getattr(self.ob_manager, "_books", {}) or {})
        if not books:
            return
        snapped = 0
        for token_id, book in books.items():
            market_id = ""
            if self.market_resolver is not None:
                try:
                    market_id = self.market_resolver(token_id) or ""
                except Exception:
                    market_id = ""
            from_rest = 1 if getattr(book, "from_rest", False) else 0
            bids = getattr(book, "bids", []) or []
            asks = getattr(book, "asks", []) or []
            for i, lvl in enumerate(bids[: self.n_levels]):
                self._buffer.append(
                    (ts_ms, market_id, token_id, "bid", i, float(lvl.price), float(lvl.size), from_rest)
                )
            for i, lvl in enumerate(asks[: self.n_levels]):
                self._buffer.append(
                    (ts_ms, market_id, token_id, "ask", i, float(lvl.price), float(lvl.size), from_rest)
                )
            snapped += 1
        self.snapshots_taken += snapped

    async def _flush(self) -> None:
        if not self._buffer:
            self._last_flush_at = time.time()
            return
        # 跨日检测 + 自动切换文件（May05 daily_split）
        try:
            self._ensure_db()
        except Exception as e:
            logger.warning(f"[OBRecorder] _ensure_db 失败: {e}")
        rows = self._buffer
        self._buffer = []
        try:
            await asyncio.to_thread(self._write_rows, rows)
            self.rows_written += len(rows)
        except Exception as e:
            logger.error(f"[OBRecorder] DB 写入失败 ({len(rows)} rows): {e}")
            # 失败不重新放回 buffer：避免无限累积导致 OOM；
            # 5 秒后再次写时已是新数据
        self._last_flush_at = time.time()

    def _write_rows(self, rows: list[tuple]) -> None:
        if self._conn is None:
            return
        self._conn.executemany(
            "INSERT INTO ob_snapshots "
            "(timestamp_ms, market_id, token_id, side, level, price, size, from_rest) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # 状态查询（供 TUI / health check 用）
    # ------------------------------------------------------------------

    def status(self) -> dict:
        return {
            "running": self._running,
            "snapshots_taken": self.snapshots_taken,
            "rows_written": self.rows_written,
            "buffered_rows": len(self._buffer),
            "db_path": str(self.db_path),
        }
