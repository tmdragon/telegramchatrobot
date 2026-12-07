"""gp-packer-server 通知发送记录表(SQLite)。

跟通知接口的 notify_log 分开:那张表记的是"往 Telegram 客户群发消息"，
这张表记的是"往 gp-packer-server 发 App ID 变更通知",字段和生命周期都不一样。

单独成模块(跟 src/store/notify_log.py 同一个理由):db.py 已经够大,
这张表跟主数据无关。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS gp_notify_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  TEXT,
    appid       TEXT,
    type        TEXT,
    payload     TEXT,
    success     INTEGER,
    http_status INTEGER,
    error       TEXT,
    sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_gp_notify_log_time ON gp_notify_log(sent_at);
"""


class GpNotifyLog:
    """gp-packer 通知发送记录。"""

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

    def record(
        self,
        *,
        project_id: str,
        appid: str,
        type: str,
        payload: dict,
        success: bool,
        http_status: Optional[int] = None,
        error: Optional[str] = None,
        sent_at: Optional[datetime] = None,
    ) -> None:
        """写一条记录(成功和失败都写,便于排查"为什么没通知到")。"""
        sent_at = sent_at or datetime.now(timezone.utc)
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO gp_notify_log
                   (project_id, appid, type, payload, success, http_status, error, sent_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    project_id,
                    appid,
                    type,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    1 if success else 0,
                    http_status,
                    error,
                    sent_at.isoformat(),
                ),
            )
            conn.commit()

    def recent(self, limit: int = 20) -> list[dict]:
        """最近若干条记录(调试用)。"""
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT id, project_id, appid, type, payload, success,
                          http_status, error, sent_at
                   FROM gp_notify_log ORDER BY id DESC LIMIT ?""",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with self._conn() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM gp_notify_log").fetchone()[0])
