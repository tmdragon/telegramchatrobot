"""通知接口的去重日志表（SQLite）。

通知接口的"重复通知"判定需要落库：调用方重试、超时重发都可能让同一条
通知被触发两次。这个表按 dedup_key 记录成功发送记录，在时间窗内再次收到
同一个 dedup_key 就不重复发群。

dedup_key 的来源：
- 调用方显式给了 notify_id → 用 notify_id（调用方自己的幂等键，最可靠）
- 没给 → 用请求内容指纹 (project_id|apk_url|ad_key|machine_configured) 的 sha256

单独成模块而不是塞进 src/store/db.py：db.py 已经够大了，且通知日志的
表结构/生命周期跟主数据无关。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS notify_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key   TEXT,
    notify_id   TEXT,
    project_id  TEXT,
    chat_id     TEXT,
    success     INTEGER,
    error       TEXT,
    sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_notify_log_key ON notify_log(dedup_key, sent_at);
"""


class NotifyLog:
    """通知发送记录 + 去重查询。"""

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

    def is_duplicate(
        self,
        dedup_key: str,
        window_seconds: int,
        *,
        notify_id: Optional[str] = None,
    ) -> bool:
        """窗口内是否已经成功发过同一个 dedup_key。"""
        if not dedup_key:
            return False
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(0, window_seconds))
        with self._conn() as conn:
            if notify_id:
                row = conn.execute(
                    """SELECT 1 FROM notify_log
                       WHERE success = 1
                         AND (notify_id = ? OR dedup_key = ?)
                         AND sent_at > ?
                       LIMIT 1""",
                    (notify_id, dedup_key, cutoff.isoformat()),
                ).fetchone()
            else:
                row = conn.execute(
                    """SELECT 1 FROM notify_log
                       WHERE success = 1 AND dedup_key = ? AND sent_at > ?
                       LIMIT 1""",
                    (dedup_key, cutoff.isoformat()),
                ).fetchone()
        return row is not None

    def record(
        self,
        *,
        dedup_key: str,
        notify_id: Optional[str],
        project_id: str,
        chat_id: str,
        success: bool,
        error: Optional[str],
        sent_at: Optional[datetime] = None,
    ) -> None:
        """写一条发送记录（成功和失败都写，便于排查"为什么没发出去"）。"""
        sent_at = sent_at or datetime.now(timezone.utc)
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO notify_log
                   (dedup_key, notify_id, project_id, chat_id, success, error, sent_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    dedup_key,
                    notify_id,
                    project_id,
                    chat_id,
                    1 if success else 0,
                    error,
                    sent_at.isoformat(),
                ),
            )
            conn.commit()
