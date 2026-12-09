"""群指令「测试通过」触发的 AAB 构建记录（按构建键存，不挂在提审任务上）。

提审任务那条链路的构建记录在 ``src/store/review_build.py``（按 task_id 存，由
``BuildFlow`` 消费）。群指令没有提审任务，所以单独一张表：

- ``build_key`` = ``bot:<project_id>:<状态变更时间 ISO>`` —— 幂等键：同一次状态变更
  只会有一条记录，重复触发（重发指令、进程崩了再跑）不会重复向对方发起构建。
- ``callback_token_hash`` —— 回调令牌只存 SHA256（明文只在 callback_url 里）。
- ``result_received`` / ``consumed`` —— 回调或轮询落库后由消费方处置一次。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


@dataclass
class BotBuild:
    build_key: str
    project_id: str
    appid: str
    callback_token_hash: str
    requested_at: datetime
    build_id: Optional[int] = None
    status: str = "requested"
    version_code: Optional[int] = None
    adopted: bool = False
    result_received: bool = False
    consumed: bool = False
    error: Optional[str] = None
    updated_at: Optional[datetime] = None


class BotBuildStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS bot_build (
                    build_key            TEXT PRIMARY KEY,
                    project_id           TEXT NOT NULL,
                    appid                TEXT NOT NULL,
                    build_id             INTEGER,
                    status               TEXT,
                    version_code         INTEGER,
                    callback_token_hash  TEXT NOT NULL,
                    adopted              INTEGER NOT NULL DEFAULT 0,
                    result_received      INTEGER NOT NULL DEFAULT 0,
                    consumed             INTEGER NOT NULL DEFAULT 0,
                    error                TEXT,
                    requested_at         TEXT NOT NULL,
                    updated_at           TEXT NOT NULL
                )"""
            )
            conn.commit()

    @staticmethod
    def _row_to_build(row: sqlite3.Row) -> BotBuild:
        return BotBuild(
            build_key=row["build_key"],
            project_id=row["project_id"],
            appid=row["appid"],
            callback_token_hash=row["callback_token_hash"],
            requested_at=datetime.fromisoformat(row["requested_at"]),
            build_id=row["build_id"],
            status=row["status"] or "",
            version_code=row["version_code"],
            adopted=bool(row["adopted"]),
            result_received=bool(row["result_received"]),
            consumed=bool(row["consumed"]),
            error=row["error"],
            updated_at=datetime.fromisoformat(row["updated_at"]) if row["updated_at"] else None,
        )

    def get(self, build_key: str) -> Optional[BotBuild]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM bot_build WHERE build_key = ?", (build_key,)
            ).fetchone()
        return self._row_to_build(row) if row else None

    def save(self, build: BotBuild) -> BotBuild:
        build.updated_at = datetime.now(timezone.utc)
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO bot_build
                   (build_key, project_id, appid, build_id, status, version_code,
                    callback_token_hash, adopted, result_received, consumed, error,
                    requested_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    build.build_key, build.project_id, build.appid, build.build_id,
                    build.status, build.version_code, build.callback_token_hash,
                    int(build.adopted), int(build.result_received), int(build.consumed),
                    build.error, build.requested_at.isoformat(),
                    build.updated_at.isoformat(),
                ),
            )
            conn.commit()
        return build

    def list_for_project(self, project_id: str) -> list[BotBuild]:
        """某个项目的全部构建记录（按发起时间升序）。

        用来判断「本次验收周期里已经试过几次」——请求失败后用户可以重发指令，
        每次重发是一条新的记录（构建键带 ``~N`` 后缀），不会覆盖旧记录。
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_build WHERE project_id = ? ORDER BY requested_at", (project_id,)
            ).fetchall()
        return [self._row_to_build(r) for r in rows]

    def list_open(self, limit: int = 10) -> list[BotBuild]:
        """还没处置完的记录（回调没到、或到了还没消费）。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_build WHERE consumed = 0 ORDER BY requested_at LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._row_to_build(r) for r in rows]
