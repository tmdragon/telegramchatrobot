"""VPS 机器表（SQLite）：机器的唯一来源。

一台机器一行，字段：系统编号（VPS-001…）、来源、对方平台编号、分享链接、访问密码、
备注、启用、删除标记；机器与项目是**多对多**（vps_machine_project）。
另外带这台机器对应的谷歌开发者账号企业信息（邮箱 / 公司名字 / 地址，三列都可留空，
见 src/store/vps_dev_account.py）。

跟 review 主表分开（理由同 src/store/review_build.py）：db.py 已经够大。
凭据（分享链接、访问密码）落在这里——这是「机器表做唯一来源」方案的一部分，
表格里的 VPS 列随之退化为只读展示。
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src.store.vps_dev_account import DEV_ACCOUNT_COLUMNS, ensure_dev_account_columns

SCHEMA = """
CREATE TABLE IF NOT EXISTS vps_machine (
    machine_id   TEXT PRIMARY KEY,
    provider     TEXT NOT NULL,
    external_no  TEXT,
    share_url    TEXT NOT NULL,
    password     TEXT NOT NULL,
    note         TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    deleted      INTEGER NOT NULL DEFAULT 0,
    expires_at   TEXT,
    dev_email    TEXT,
    dev_company  TEXT,
    dev_address  TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vps_machine_project (
    machine_id  TEXT NOT NULL,
    project_id  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (machine_id, project_id)
);
"""

_MACHINE_ID_RE = re.compile(r"^VPS-(\d{3,})$")

COLUMNS = (
    "machine_id", "provider", "external_no", "share_url", "password", "note",
    "enabled", "deleted", "expires_at", *DEV_ACCOUNT_COLUMNS,
    "created_at", "updated_at",
)
_COLUMNS_SQL = ", ".join(COLUMNS)
_PLACEHOLDERS_SQL = ", ".join("?" * len(COLUMNS))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row(row: sqlite3.Row) -> dict:
    data = {key: row[key] for key in COLUMNS}
    data["enabled"] = bool(data["enabled"])
    data["deleted"] = bool(data["deleted"])
    return data


class VpsMachineStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        # 老库没有开发者账号三列时在这里补上（幂等）：不补也不会因为缺列报错。
        ensure_dev_account_columns(conn)
        return conn

    def init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            # 老库补列（第 ① 步建表时还没有 expires_at；开发者账号三列由 _conn() 补）。
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(vps_machine)")}
            if "expires_at" not in cols:
                conn.execute("ALTER TABLE vps_machine ADD COLUMN expires_at TEXT")
            conn.commit()

    # ---------- 机器 ----------

    def next_machine_id(self) -> str:
        """下一个系统编号：VPS-001、VPS-002…（已删除的编号不复用）。"""
        with self._conn() as conn:
            rows = conn.execute("SELECT machine_id FROM vps_machine").fetchall()
        numbers = [int(m.group(1)) for r in rows if (m := _MACHINE_ID_RE.match(r["machine_id"]))]
        return f"VPS-{(max(numbers) + 1) if numbers else 1:03d}"

    def create(
        self,
        *,
        provider: str,
        share_url: str,
        password: str,
        external_no: Optional[str] = None,
        note: Optional[str] = None,
        enabled: bool = True,
        expires_at: Optional[str] = None,
        dev_email: Optional[str] = None,
        dev_company: Optional[str] = None,
        dev_address: Optional[str] = None,
    ) -> dict:
        machine_id = self.next_machine_id()
        now = _now()
        with self._conn() as conn:
            conn.execute(
                f"INSERT INTO vps_machine ({_COLUMNS_SQL}) VALUES ({_PLACEHOLDERS_SQL})",
                (machine_id, provider, external_no, share_url, password, note,
                 1 if enabled else 0, 0, expires_at,
                 dev_email, dev_company, dev_address, now, now),
            )
            conn.commit()
        return self.get(machine_id)

    def get(self, machine_id: str) -> Optional[dict]:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS_SQL} FROM vps_machine WHERE machine_id = ?", (machine_id,)
            ).fetchone()
        return _row(row) if row else None

    def list_machines(self, *, include_deleted: bool = False) -> list[dict]:
        query = f"SELECT {_COLUMNS_SQL} FROM vps_machine"
        if not include_deleted:
            query += " WHERE deleted = 0"
        query += " ORDER BY machine_id"
        with self._conn() as conn:
            rows = conn.execute(query).fetchall()
        return [_row(row) for row in rows]

    def soft_delete(self, machine_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE vps_machine SET deleted = 1, enabled = 0, updated_at = ? WHERE machine_id = ?",
                (_now(), machine_id),
            )
            conn.commit()

    def update(self, machine_id: str, **fields: Any) -> Optional[dict]:
        allowed = {
            "provider", "external_no", "share_url", "password", "note", "enabled",
            "expires_at", *DEV_ACCOUNT_COLUMNS,
        }
        changes = {k: v for k, v in fields.items() if k in allowed}
        if not changes:
            return self.get(machine_id)
        assignments = ", ".join(f"{key} = ?" for key in changes)
        values = [int(v) if key == "enabled" else v for key, v in changes.items()]
        with self._conn() as conn:
            conn.execute(
                f"UPDATE vps_machine SET {assignments}, updated_at = ? WHERE machine_id = ?",
                (*values, _now(), machine_id),
            )
            conn.commit()
        return self.get(machine_id)

    # ---------- 机器 ↔ 项目 ----------

    def bind(self, machine_id: str, project_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO vps_machine_project (machine_id, project_id, created_at) "
                "VALUES (?, ?, ?)",
                (machine_id, project_id, _now()),
            )
            conn.commit()

    def unbind(self, machine_id: str, project_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM vps_machine_project WHERE machine_id = ? AND project_id = ?",
                (machine_id, project_id),
            )
            conn.commit()

    def projects_of(self, machine_id: str) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT project_id FROM vps_machine_project WHERE machine_id = ? ORDER BY project_id",
                (machine_id,),
            ).fetchall()
        return [row["project_id"] for row in rows]

    def all_bindings(self) -> dict[str, list[str]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT machine_id, project_id FROM vps_machine_project ORDER BY machine_id, project_id"
            ).fetchall()
        out: dict[str, list[str]] = {}
        for row in rows:
            out.setdefault(row["machine_id"], []).append(row["project_id"])
        return out

    def machines_of_project(self, project_id: str) -> list[dict]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT m.machine_id FROM vps_machine m "
                "JOIN vps_machine_project b ON b.machine_id = m.machine_id "
                "WHERE b.project_id = ? AND m.deleted = 0 ORDER BY m.machine_id",
                (project_id,),
            ).fetchall()
        return [self.get(row["machine_id"]) for row in rows]
