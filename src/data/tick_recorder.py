"""
BTC Tick 历史录制器（WhalePrint Phase 1, 8-05）

目的：把 BtcFeed 收到的每笔现货 tick（价/量/taker方向）落盘 SQLite，供未来：
1. WhalePrint 大单信号完整回测（Phase 2/3）
2. Lag Sniper 触发时机的 tick 级重放（Breakout 复盘遗留需求）

设计原则（完全仿照 ob_recorder.py）：
- BtcFeed 通过 tick sink 回调推流（不重新订阅 WS，零额外网络成本）
- 内存 buffer + N 秒 batch flush（不阻塞主交易循环）
- WAL 模式 SQLite，append-only，按 UTC 日期分文件

存储估算：
- Binance ~13 tick/s → ~1.1M 行/天 → ~60-120 MB/天（可 gzip 归档）
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path("logs/btc_ticks.sqlite")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS btc_ticks (
    timestamp_ms INTEGER NOT NULL,   -- 交易所事件时间
    price        REAL    NOT NULL,
    volume       REAL    NOT NULL,
    side         TEXT    NOT NULL    -- 'buy' | 'sell' (taker 方向)
);
CREATE INDEX IF NOT EXISTS idx_ticks_time ON btc_ticks (timestamp_ms);
"""


class BtcTickRecorder:
    """异步 BTC tick 录制器。

    用法：
        recorder = BtcTickRecorder(btc_feed)   # 构造时自动注册 tick sink
        await recorder.start()
        # ... main loop ...
        await recorder.stop()
    """

    def __init__(
        self,
        btc_feed,
        flush_interval_s: float = 5.0,
        db_path: Optional[Path | str] = None,
    ) -> None:
        self.btc_feed = btc_feed
        self.flush_interval_s = float(flush_interval_s)
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self._current_date: Optional[str] = None
        self._buffer: list[tuple] = []
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._conn: Optional[sqlite3.Connection] = None
        self._last_flush_at = 0.0
        self.rows_written = 0
        # 注册为 BtcFeed 的 tick sink：每笔 tick 只做一次 tuple append，O(1)
        btc_feed.register_tick_sink(self._on_tick)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def _current_db_path(self) -> Path:
        """按 UTC 日期生成数据库路径：logs/btc_ticks_2026-08-05.sqlite"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        base = self.db_path
        return base.with_name(f"{base.stem}_{today}{base.suffix}")

    def _ensure_db(self) -> None:
        # 跨日检测：切换新日期文件
        if self._conn is not None:
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if self._current_date != today:
                try:
                    self._conn.commit()
                    self._conn.close()
                except Exception as e:
                    logger.warning(f"[TickRecorder] 跨日关闭旧 DB 异常: {e}")
                self._conn = None
                logger.info(f"[TickRecorder] 跨日切换 {self._current_date} → {today}")
            self._current_date = today

        if self._conn is not None:
            return

        target_path = self._current_db_path()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(target_path), check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.commit()
        logger.info(f"[TickRecorder] 打开 DB: {target_path}")

    async def start(self) -> None:
        if self._running:
            return
        self._ensure_db()
        self._running = True
        self._last_flush_at = time.time()
        self._task = asyncio.create_task(self._run(), name="btc_tick_recorder")
        logger.info(
            f"[TickRecorder] 启动: flush 每 {self.flush_interval_s}s, DB={self.db_path}"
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
            logger.warning(f"[TickRecorder] 停止时 flush 失败: {e}")
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        logger.info(f"[TickRecorder] 停止: 累计 {self.rows_written} rows 写入")

    # ------------------------------------------------------------------
    # 数据流
    # ------------------------------------------------------------------

    def _on_tick(self, ts: float, price: float, volume: float, side: str) -> None:
        """BtcFeed 每笔 tick 回调（同步、O(1)）。未运行时直接丢弃。"""
        if not self._running:
            return
        self._buffer.append((int(ts * 1000), price, volume, side))

    async def _run(self) -> None:
        while self._running:
            now = time.time()
            if now - self._last_flush_at >= self.flush_interval_s:
                try:
                    await self._flush()
                except Exception as e:
                    logger.warning(f"[TickRecorder] flush 异常: {e}")
            await asyncio.sleep(1.0)

    async def _flush(self) -> None:
        if not self._buffer:
            self._last_flush_at = time.time()
            return
        try:
            self._ensure_db()
        except Exception as e:
            logger.warning(f"[TickRecorder] _ensure_db 失败: {e}")
        rows = self._buffer
        self._buffer = []
        try:
            await asyncio.to_thread(self._write_rows, rows)
            self.rows_written += len(rows)
        except Exception as e:
            logger.error(f"[TickRecorder] DB 写入失败 ({len(rows)} rows): {e}")
            # 失败不放回 buffer：避免无限累积 OOM；下个周期已是新数据
        self._last_flush_at = time.time()

    def _write_rows(self, rows: list[tuple]) -> None:
        if self._conn is None:
            return
        self._conn.executemany(
            "INSERT INTO btc_ticks (timestamp_ms, price, volume, side) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------

    def status(self) -> dict:
        return {
            "running": self._running,
            "rows_written": self.rows_written,
            "buffered_rows": len(self._buffer),
            "db_path": str(self.db_path),
        }
