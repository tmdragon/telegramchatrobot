"""提审任务「从失败步骤重试」的请求记录（SQLite）。

跟 review 主表分开（理由同 src/store/review_build.py）：这张表只记「谁在什么时候点了重试」，
任务本身的状态仍由 review_task / review_step 表达。

为什么需要一张表：worker 的领取规则是「``waiting_human`` 且零步骤」，失败任务带着步骤，
不能靠状态被认出来；而「用户点了重试」这件事必须**持久化**——进程重启、worker 正在忙别的
任务时，这个请求都不能丢。**只有用户点了才重试**，worker 不会自动重试失败任务。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_retry (
    task_id      TEXT PRIMARY KEY,
    requested_at TEXT NOT NULL,
    requested_by TEXT
);
"""


class ReviewRetryStore:
    """重试请求的读写。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    def request(self, task_id: str, requested_by: str | None = None) -> None:
        """登记一次重试请求（同一任务重复点只保留一行，刷新时间）。"""
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO review_retry (task_id, requested_at, requested_by) "
                "VALUES (?, ?, ?)",
                (task_id, datetime.now(timezone.utc).isoformat(), requested_by),
            )
            conn.commit()

    def get(self, task_id: str) -> dict | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT task_id, requested_at, requested_by FROM review_retry WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return dict(row) if row else None

    def clear(self, task_id: str) -> None:
        """worker 领取后清掉，避免同一个请求被重复执行。"""
        with self._conn() as conn:
            conn.execute("DELETE FROM review_retry WHERE task_id = ?", (task_id,))
            conn.commit()

    def list_pending(self) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT task_id FROM review_retry ORDER BY requested_at, task_id"
            ).fetchall()
        return [row["task_id"] for row in rows]
