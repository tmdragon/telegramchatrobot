"""gp-packer 构建记录表（SQLite）。

跟 review 主表分开（理由同 src/store/notify_log.py）：db.py 已经够大，而这张表的
生命周期只跟「一次 AAB 构建」绑定——发起、终态结果、worker 是否已处置。

安全约束：回调令牌**只存 SHA256 哈希**，明文只在发起构建时拼进 callback_url。
下载链接（带签名、等同凭据）**不落库**：续跑时重新向 gp-packer 取权威值。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from src.models.review import ReviewBuild

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_build (
    task_id             TEXT PRIMARY KEY,
    appid               TEXT NOT NULL,
    build_type          TEXT NOT NULL,
    build_id            INTEGER,
    callback_token_hash TEXT NOT NULL,
    status              TEXT NOT NULL,
    version_code        INTEGER,
    artifacts           TEXT,
    error               TEXT,
    result_received     INTEGER NOT NULL DEFAULT 0,
    adopted             INTEGER NOT NULL DEFAULT 0,
    consumed            INTEGER NOT NULL DEFAULT 0,
    requested_at        TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_build_open ON review_build(consumed);
"""

_COLUMNS = (
    "task_id, appid, build_type, build_id, callback_token_hash, status, version_code, "
    "artifacts, error, result_received, adopted, consumed, requested_at, updated_at"
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class ReviewBuildStore:
    """构建记录的读写。"""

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

    @staticmethod
    def _from_row(row: sqlite3.Row) -> ReviewBuild:
        return ReviewBuild(
            task_id=row["task_id"],
            appid=row["appid"],
            build_type=row["build_type"],
            build_id=row["build_id"],
            callback_token_hash=row["callback_token_hash"],
            status=row["status"],
            version_code=row["version_code"],
            artifacts=row["artifacts"],
            error=row["error"],
            result_received=bool(row["result_received"]),
            adopted=bool(row["adopted"]),
            consumed=bool(row["consumed"]),
            requested_at=datetime.fromisoformat(row["requested_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    def get(self, task_id: str) -> ReviewBuild | None:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM review_build WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._from_row(row) if row else None

    def list_open(self, limit: int = 10) -> list[ReviewBuild]:
        """还没被 worker 处置过的构建（按发起时间从旧到新）。"""
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM review_build WHERE consumed = 0 "
                "ORDER BY requested_at, task_id LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._from_row(row) for row in rows]

    def save(self, build: ReviewBuild) -> ReviewBuild:
        """整行覆盖写。requested_at / updated_at 缺省时补当前时间。"""
        build.requested_at = build.requested_at or _now()
        build.updated_at = build.updated_at or _now()
        with self._conn() as conn:
            conn.execute(
                f"INSERT OR REPLACE INTO review_build ({_COLUMNS}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    build.task_id,
                    build.appid,
                    build.build_type,
                    build.build_id,
                    build.callback_token_hash,
                    build.status,
                    build.version_code,
                    build.artifacts,
                    build.error,
                    1 if build.result_received else 0,
                    1 if build.adopted else 0,
                    1 if build.consumed else 0,
                    _iso(build.requested_at),
                    _iso(build.updated_at),
                ),
            )
            conn.commit()
        return build

    def touch(self, build: ReviewBuild) -> ReviewBuild:
        """只更新状态与时间戳（轮询到非终态时用，避免整行重写）。"""
        build.updated_at = _now()
        with self._conn() as conn:
            conn.execute(
                "UPDATE review_build SET status = ?, updated_at = ? WHERE task_id = ?",
                (build.status, _iso(build.updated_at), build.task_id),
            )
            conn.commit()
        return build

    def delete(self, task_id: str) -> None:
        """丢掉一条构建记录（用户点「重试」时用：下一次要重新向对方发起构建）。"""
        with self._conn() as conn:
            conn.execute("DELETE FROM review_build WHERE task_id = ?", (task_id,))
            conn.commit()
