"""SQLite 持久化。完整 schema 见 spec §7.1。

Phase 1 实现 4 张表的核心 CRUD。
时间戳：统一 ISO8601 with timezone，存储为 TEXT。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.models.project import Mapping
from src.models.review import (
    REVIEW_APPROVAL_DECISIONS,
    REVIEW_TASK_STATUSES,
    ReviewApproval,
    ReviewAudit,
    ReviewSession,
    ReviewStep,
    ReviewTask,
    ReviewVps,
    validate_step_transition,
    validate_task_transition,
)


SCHEMA = """
CREATE TABLE IF NOT EXISTS sheet_snapshots (
  spreadsheet_id  TEXT,
  sheet_name      TEXT,
  fetched_at      TEXT,
  rows_json       TEXT,
  parse_errors    TEXT,
  PRIMARY KEY (spreadsheet_id, sheet_name)
);

CREATE TABLE IF NOT EXISTS mapping_snapshot (
  project_id              TEXT PRIMARY KEY,
  chat_id                 TEXT,
  note                    TEXT,
  enabled                 INTEGER,
  last_broadcast_at       TEXT,
  last_broadcast_status   TEXT,
  last_error              TEXT
);

CREATE TABLE IF NOT EXISTS broadcast_log (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id      TEXT,
  chat_id         TEXT,
  status_code     TEXT,
  message_text    TEXT,
  sent_at         TEXT,
  success         INTEGER,
  error           TEXT
);

CREATE TABLE IF NOT EXISTS status_history (
  project_id      TEXT,
  status_code     TEXT,
  detected_at     TEXT,
  PRIMARY KEY (project_id, status_code, detected_at)
);

CREATE TABLE IF NOT EXISTS payment_info (
  chat_id           TEXT PRIMARY KEY,
  qr_file_id        TEXT,
  wallet_address    TEXT,
  updated_at        TEXT
);

CREATE TABLE IF NOT EXISTS project_state (
  project_id          TEXT PRIMARY KEY,
  status_code         TEXT,
  status_changed_at   TEXT,
  payment_code        TEXT,
  payment_changed_at  TEXT
);

CREATE TABLE IF NOT EXISTS gp_packer_hash (
  project_id          TEXT PRIMARY KEY,
  appid_canonical     TEXT,
  jks_sha256          TEXT,
  jks_size            INTEGER,
  main_activity       TEXT,
  hash_key            TEXT,
  fetched_at          TEXT,
  last_error          TEXT
);

CREATE TABLE IF NOT EXISTS review_vps (
  vps_id      TEXT PRIMARY KEY,
  label       TEXT NOT NULL,
  host        TEXT NOT NULL,
  project_id  TEXT NOT NULL,
  enabled     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS review_task (
  task_id     TEXT PRIMARY KEY,
  project_id  TEXT NOT NULL,
  vps_id      TEXT NOT NULL,
  status      TEXT NOT NULL,
  source      TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  error       TEXT
);

CREATE TABLE IF NOT EXISTS review_step (
  step_id      TEXT PRIMARY KEY,
  task_id      TEXT NOT NULL,
  step_key     TEXT NOT NULL,
  seq          INTEGER NOT NULL,
  status       TEXT NOT NULL,
  attempt      INTEGER NOT NULL DEFAULT 0,
  payload_hash TEXT,
  started_at   TEXT,
  finished_at  TEXT,
  error        TEXT,
  updated_at   TEXT
);

CREATE TABLE IF NOT EXISTS review_approval (
  approval_id          TEXT PRIMARY KEY,
  task_id              TEXT NOT NULL,
  step_key             TEXT NOT NULL,
  action               TEXT NOT NULL,
  target               TEXT NOT NULL,
  artifact_sha256      TEXT,
  request_payload_hash TEXT NOT NULL,
  requested_at         TEXT NOT NULL,
  requested_by         TEXT NOT NULL,
  decided_at           TEXT,
  decided_by           TEXT,
  decision             TEXT NOT NULL,
  note                 TEXT
);

CREATE TABLE IF NOT EXISTS review_audit (
  audit_id   TEXT PRIMARY KEY,
  task_id    TEXT NOT NULL,
  step_key   TEXT,
  actor      TEXT NOT NULL,
  actor_id   TEXT,
  action     TEXT NOT NULL,
  at         TEXT NOT NULL,
  before     TEXT,
  after      TEXT,
  request_id TEXT,
  error      TEXT
);

CREATE TABLE IF NOT EXISTS review_session (
  session_id TEXT PRIMARY KEY,
  actor      TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  revoked    INTEGER NOT NULL DEFAULT 0
);

-- 项目软删除标记：只打标记，不动 Google 表格里的行，也不清任何关联记录。
-- 标记在这里而不是表格里，所以定时刷新 / 同步不会把它冲掉。
CREATE TABLE IF NOT EXISTS project_deleted (
  project_id  TEXT PRIMARY KEY,
  deleted_at  TEXT NOT NULL,
  deleted_by  TEXT,
  source_page TEXT
);
"""


class Store:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            # 兼容老库：补齐缺失列（CREATE TABLE IF NOT EXISTS 不会加列）
            self._ensure_column(conn, "project_state", "payment_code", "TEXT")
            self._ensure_column(conn, "project_state", "payment_changed_at", "TEXT")
            self._ensure_column(conn, "gp_packer_hash", "hash_key", "TEXT")
            # 发布流扩展列：老库补齐，旧 prepare 任务留 NULL。
            for col, decl in (
                ("idempotency_key", "TEXT"),
                ("package_name", "TEXT"),
                ("version_code", "INTEGER"),
                ("target_track", "TEXT"),
                ("artifact_sha256", "TEXT"),
            ):
                self._ensure_column(conn, "review_task", col, decl)
            conn.commit()

    def _ensure_column(self, conn, table: str, col: str, decl: str) -> None:
        """如果表缺这一列就 ALTER TABLE 加上。"""
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        existing = {r["name"] for r in rows}
        if col not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")

    def save_review_vps(self, vps: ReviewVps) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO review_vps
                   (vps_id, label, host, project_id, enabled) VALUES (?, ?, ?, ?, ?)""",
                (vps.vps_id, vps.label, vps.host, vps.project_id, int(vps.enabled)),
            )
            conn.commit()

    def list_review_vps(self, project_id: str | None = None) -> list[ReviewVps]:
        query = "SELECT vps_id, label, host, project_id, enabled FROM review_vps"
        params = ()
        if project_id is not None:
            query += " WHERE project_id = ?"
            params = (project_id,)
        query += " ORDER BY vps_id"
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [ReviewVps(row["vps_id"], row["label"], row["host"], row["project_id"], bool(row["enabled"])) for row in rows]

    def create_review_task(self, task: ReviewTask) -> None:
        if task.status not in REVIEW_TASK_STATUSES:
            raise ValueError(f"invalid review task status: {task.status}")
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO review_task
                   (task_id, project_id, vps_id, status, source, created_at, updated_at, error,
                    idempotency_key, package_name, version_code, target_track, artifact_sha256)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (task.task_id, task.project_id, task.vps_id, task.status, task.source,
                 task.created_at.isoformat(), task.updated_at.isoformat(), task.error,
                 task.idempotency_key, task.package_name, task.version_code,
                 task.target_track, task.artifact_sha256),
            )
            conn.commit()

    @staticmethod
    def _review_task_from_row(row: sqlite3.Row) -> ReviewTask:
        keys = set(row.keys())

        def opt(name: str):
            return row[name] if name in keys else None

        return ReviewTask(
            task_id=row["task_id"], project_id=row["project_id"], vps_id=row["vps_id"],
            status=row["status"], source=row["source"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]), error=row["error"],
            idempotency_key=opt("idempotency_key"), package_name=opt("package_name"),
            version_code=opt("version_code"), target_track=opt("target_track"),
            artifact_sha256=opt("artifact_sha256"),
        )

    def get_review_task(self, task_id: str) -> ReviewTask | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM review_task WHERE task_id = ?", (task_id,)).fetchone()
        return self._review_task_from_row(row) if row else None

    def get_review_task_by_idempotency_key(self, key: str) -> ReviewTask | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM review_task WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return self._review_task_from_row(row) if row else None

    def list_review_tasks(self, project_id: str | None = None) -> list[ReviewTask]:
        query = "SELECT * FROM review_task"
        params = ()
        if project_id is not None:
            query += " WHERE project_id = ?"
            params = (project_id,)
        query += " ORDER BY created_at, task_id"
        with self._conn() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._review_task_from_row(row) for row in rows]

    def update_review_task(self, task: ReviewTask) -> None:
        """更新任务；状态变化必须符合转移矩阵，状态不变时只更新其余字段。"""
        current = self.get_review_task(task.task_id)
        if current is None:
            raise ValueError(f"unknown review task: {task.task_id}")
        if task.status != current.status:
            validate_task_transition(current.status, task.status)
        with self._conn() as conn:
            conn.execute(
                """UPDATE review_task
                   SET status = ?, updated_at = ?, error = ?, package_name = ?, version_code = ?,
                       target_track = ?, artifact_sha256 = ?
                   WHERE task_id = ?""",
                (task.status, task.updated_at.isoformat(), task.error, task.package_name,
                 task.version_code, task.target_track, task.artifact_sha256, task.task_id),
            )
            conn.commit()

    # ---------- 步骤 ----------

    def create_review_step(self, step: ReviewStep) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO review_step
                   (step_id, task_id, step_key, seq, status, attempt, payload_hash,
                    started_at, finished_at, error, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (step.step_id, step.task_id, step.step_key, step.seq, step.status, step.attempt,
                 step.payload_hash,
                 step.started_at.isoformat() if step.started_at else None,
                 step.finished_at.isoformat() if step.finished_at else None,
                 step.error,
                 step.updated_at.isoformat() if step.updated_at else None),
            )
            conn.commit()

    @staticmethod
    def _review_step_from_row(row: sqlite3.Row) -> ReviewStep:
        def dt(value):
            return datetime.fromisoformat(value) if value else None

        return ReviewStep(
            step_id=row["step_id"], task_id=row["task_id"], step_key=row["step_key"],
            seq=row["seq"], status=row["status"], attempt=row["attempt"],
            payload_hash=row["payload_hash"], started_at=dt(row["started_at"]),
            finished_at=dt(row["finished_at"]), error=row["error"],
            updated_at=dt(row["updated_at"]),
        )

    def get_review_step(self, step_id: str) -> ReviewStep | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM review_step WHERE step_id = ?", (step_id,)).fetchone()
        return self._review_step_from_row(row) if row else None

    def list_review_steps(self, task_id: str) -> list[ReviewStep]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM review_step WHERE task_id = ? ORDER BY seq, step_id", (task_id,)
            ).fetchall()
        return [self._review_step_from_row(row) for row in rows]

    def update_review_step(self, step: ReviewStep) -> None:
        current = self.get_review_step(step.step_id)
        if current is None:
            raise ValueError(f"unknown review step: {step.step_id}")
        if step.status != current.status:
            validate_step_transition(current.status, step.status)
        with self._conn() as conn:
            conn.execute(
                """UPDATE review_step
                   SET status = ?, attempt = ?, payload_hash = ?, started_at = ?, finished_at = ?,
                       error = ?, updated_at = ?
                   WHERE step_id = ?""",
                (step.status, step.attempt, step.payload_hash,
                 step.started_at.isoformat() if step.started_at else None,
                 step.finished_at.isoformat() if step.finished_at else None,
                 step.error,
                 step.updated_at.isoformat() if step.updated_at else None,
                 step.step_id),
            )
            conn.commit()

    # ---------- 彻底删除一条提审任务 ----------

    def delete_failed_review_task(self, task_id: str) -> dict | None:
        """彻底删除一条**仍是 failed** 的提审任务：任务、步骤、审批记录一起删。

        - 审计表（review_audit）不动：留痕不删，「谁删的」也记在里面。
        - 重试请求、构建记录在各自的 store 里，由调用方清。
        - 任务不存在或状态不是 failed → 什么都不删，返回 None。判定与删除在同一个事务里，
          避免「查的时候是 failed、删的时候 worker 已经把它领走」。

        Returns: ``{"steps": n, "approvals": n}``；没删成返回 None。
        """
        with self._conn() as conn:
            row = conn.execute(
                "SELECT status FROM review_task WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None or row["status"] != "failed":
                return None
            steps = conn.execute(
                "SELECT COUNT(*) AS n FROM review_step WHERE task_id = ?", (task_id,)
            ).fetchone()["n"]
            approvals = conn.execute(
                "SELECT COUNT(*) AS n FROM review_approval WHERE task_id = ?", (task_id,)
            ).fetchone()["n"]
            conn.execute("DELETE FROM review_step WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM review_approval WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM review_task WHERE task_id = ?", (task_id,))
            conn.commit()
        return {"steps": steps, "approvals": approvals}

    # ---------- 审批 ----------

    def create_review_approval(self, approval: ReviewApproval) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO review_approval
                   (approval_id, task_id, step_key, action, target, artifact_sha256,
                    request_payload_hash, requested_at, requested_by, decided_at, decided_by,
                    decision, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (approval.approval_id, approval.task_id, approval.step_key, approval.action,
                 approval.target, approval.artifact_sha256, approval.request_payload_hash,
                 approval.requested_at.isoformat(), approval.requested_by,
                 approval.decided_at.isoformat() if approval.decided_at else None,
                 approval.decided_by, approval.decision, approval.note),
            )
            conn.commit()

    @staticmethod
    def _review_approval_from_row(row: sqlite3.Row) -> ReviewApproval:
        return ReviewApproval(
            approval_id=row["approval_id"], task_id=row["task_id"], step_key=row["step_key"],
            action=row["action"], target=row["target"],
            artifact_sha256=row["artifact_sha256"],
            request_payload_hash=row["request_payload_hash"],
            requested_at=datetime.fromisoformat(row["requested_at"]),
            requested_by=row["requested_by"],
            decided_at=datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None,
            decided_by=row["decided_by"], decision=row["decision"], note=row["note"],
        )

    def get_review_approval(self, approval_id: str) -> ReviewApproval | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM review_approval WHERE approval_id = ?", (approval_id,)
            ).fetchone()
        return self._review_approval_from_row(row) if row else None

    def list_review_approvals(self, task_id: str) -> list[ReviewApproval]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM review_approval WHERE task_id = ? ORDER BY requested_at, approval_id",
                (task_id,),
            ).fetchall()
        return [self._review_approval_from_row(row) for row in rows]

    def get_pending_review_approval(self, task_id: str, step_key: str) -> ReviewApproval | None:
        with self._conn() as conn:
            row = conn.execute(
                """SELECT * FROM review_approval
                   WHERE task_id = ? AND step_key = ? AND decision = 'pending'
                   ORDER BY requested_at DESC LIMIT 1""",
                (task_id, step_key),
            ).fetchone()
        return self._review_approval_from_row(row) if row else None

    def decide_review_approval(
        self,
        approval_id: str,
        decided_by: str,
        decision: str,
        decided_at: datetime,
        note: str | None = None,
    ) -> ReviewApproval:
        """一次性裁决：pending 之外的状态不允许再改。"""
        if decision not in REVIEW_APPROVAL_DECISIONS or decision == "pending":
            raise ValueError(f"invalid review approval decision: {decision}")
        current = self.get_review_approval(approval_id)
        if current is None:
            raise ValueError(f"unknown review approval: {approval_id}")
        if current.decision != "pending":
            raise ValueError(f"review approval already decided: {current.decision}")
        with self._conn() as conn:
            conn.execute(
                """UPDATE review_approval
                   SET decision = ?, decided_by = ?, decided_at = ?, note = ?
                   WHERE approval_id = ?""",
                (decision, decided_by, decided_at.isoformat(), note, approval_id),
            )
            conn.commit()
        return self.get_review_approval(approval_id)

    # ---------- 审计（只追加） ----------

    def append_review_audit(self, entry: ReviewAudit) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO review_audit
                   (audit_id, task_id, step_key, actor, actor_id, action, at, before, after,
                    request_id, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (entry.audit_id, entry.task_id, entry.step_key, entry.actor, entry.actor_id,
                 entry.action, entry.at.isoformat(), entry.before, entry.after,
                 entry.request_id, entry.error),
            )
            conn.commit()

    @staticmethod
    def _review_audit_from_row(row: sqlite3.Row) -> ReviewAudit:
        return ReviewAudit(
            audit_id=row["audit_id"], task_id=row["task_id"], step_key=row["step_key"],
            actor=row["actor"], actor_id=row["actor_id"], action=row["action"],
            at=datetime.fromisoformat(row["at"]), before=row["before"], after=row["after"],
            request_id=row["request_id"], error=row["error"],
        )

    def list_review_audit(self, task_id: str, limit: int = 200) -> list[ReviewAudit]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM review_audit WHERE task_id = ? ORDER BY at, audit_id LIMIT ?",
                (task_id, limit),
            ).fetchall()
        return [self._review_audit_from_row(row) for row in rows]

    # ---------- 会话 ----------

    def create_review_session(self, session: ReviewSession) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO review_session (session_id, actor, created_at, expires_at, revoked)
                   VALUES (?, ?, ?, ?, ?)""",
                (session.session_id, session.actor, session.created_at.isoformat(),
                 session.expires_at.isoformat(), int(session.revoked)),
            )
            conn.commit()

    @staticmethod
    def _review_session_from_row(row: sqlite3.Row) -> ReviewSession:
        return ReviewSession(
            session_id=row["session_id"], actor=row["actor"],
            created_at=datetime.fromisoformat(row["created_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            revoked=bool(row["revoked"]),
        )

    def get_review_session(self, session_id: str) -> ReviewSession | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM review_session WHERE session_id = ?", (session_id,)
            ).fetchone()
        return self._review_session_from_row(row) if row else None

    def revoke_review_session(self, session_id: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE review_session SET revoked = 1 WHERE session_id = ?", (session_id,)
            )
            conn.commit()

    # ---------- 项目软删除标记 ----------
    # 只在这里打标记：Google 表格里的行不动，映射 / 提审任务 / 播报记录 / hash 缓存都保留。
    # 标记存在库里而不是表格里，所以定时刷新与同步不会把它冲掉。

    def mark_project_deleted(
        self,
        project_id: str,
        deleted_at: datetime,
        deleted_by: str = "",
        source_page: str = "",
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO project_deleted
                   (project_id, deleted_at, deleted_by, source_page) VALUES (?, ?, ?, ?)""",
                (project_id, deleted_at.isoformat(), deleted_by or None, source_page or None),
            )
            conn.commit()

    def unmark_project_deleted(self, project_id: str) -> bool:
        """恢复：摘掉标记。返回之前是否真的处于已删除状态。"""
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM project_deleted WHERE project_id = ?", (project_id,)
            )
            conn.commit()
        return cur.rowcount > 0

    def is_project_deleted(self, project_id: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM project_deleted WHERE project_id = ?", (project_id,)
            ).fetchone()
        return row is not None

    def list_deleted_project_ids(self) -> set[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT project_id FROM project_deleted").fetchall()
        return {row["project_id"] for row in rows}

    def save_sheet_snapshot(
        self,
        spreadsheet_id: str,
        sheet_name: str,
        fetched_at: datetime,
        rows_json: str,
        parse_errors: Optional[str],
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO sheet_snapshots
                   (spreadsheet_id, sheet_name, fetched_at, rows_json, parse_errors)
                   VALUES (?, ?, ?, ?, ?)""",
                (spreadsheet_id, sheet_name, fetched_at.isoformat(), rows_json, parse_errors),
            )
            conn.commit()

    def load_latest_snapshot(
        self, spreadsheet_id: str, sheet_name: str
    ) -> Optional[tuple[datetime, str, Optional[str]]]:
        with self._conn() as conn:
            row = conn.execute(
                """SELECT fetched_at, rows_json, parse_errors
                   FROM sheet_snapshots
                   WHERE spreadsheet_id = ? AND sheet_name = ?""",
                (spreadsheet_id, sheet_name),
            ).fetchone()
        if row is None:
            return None
        return (
            datetime.fromisoformat(row["fetched_at"]),
            row["rows_json"],
            row["parse_errors"],
        )

    def save_mapping_snapshot(self, mapping: Mapping) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO mapping_snapshot
                   (project_id, chat_id, note, enabled,
                    last_broadcast_at, last_broadcast_status, last_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    mapping.project_id,
                    mapping.chat_id,
                    mapping.note,
                    1 if mapping.enabled else 0,
                    mapping.last_broadcast_at.isoformat() if mapping.last_broadcast_at else None,
                    mapping.last_broadcast_status,
                    mapping.last_error,
                ),
            )
            conn.commit()

    def load_mapping_snapshots(self) -> list[Mapping]:
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT project_id, chat_id, note, enabled,
                          last_broadcast_at, last_broadcast_status, last_error
                   FROM mapping_snapshot"""
            ).fetchall()
        result = []
        for row in rows:
            lba = row["last_broadcast_at"]
            result.append(Mapping(
                project_id=row["project_id"],
                chat_id=row["chat_id"] or "",
                note=row["note"] or "",
                enabled=bool(row["enabled"]),
                last_broadcast_at=datetime.fromisoformat(lba) if lba else None,
                last_broadcast_status=row["last_broadcast_status"],
                last_error=row["last_error"],
            ))
        return result

    def log_broadcast(
        self,
        project_id: str,
        chat_id: str,
        status_code: str,
        message_text: str,
        sent_at: datetime,
        success: bool,
        error: Optional[str],
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO broadcast_log
                   (project_id, chat_id, status_code, message_text, sent_at, success, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (project_id, chat_id, status_code, message_text, sent_at.isoformat(),
                 1 if success else 0, error),
            )
            conn.commit()

    def latest_successful_broadcast(
        self, project_id: str, chat_id: str
    ) -> Optional[tuple[str, str, str]]:
        """返回 (status_code, status_changed_at_iso, message_text)。

        Phase 3 BroadcastSvc 的 skip_if_no_change 判定需要 status_changed_at；
        通过 JOIN status_history 取最近一次匹配 status_code 的 detected_at。
        若 status_history 中无记录（理论上不会发生），detected_at 为空字符串。
        """
        with self._conn() as conn:
            row = conn.execute(
                """SELECT bl.status_code, bl.message_text, sh.detected_at
                   FROM broadcast_log bl
                   LEFT JOIN status_history sh
                     ON sh.project_id = bl.project_id
                    AND sh.status_code = bl.status_code
                   WHERE bl.project_id = ? AND bl.chat_id = ? AND bl.success = 1
                   ORDER BY bl.sent_at DESC LIMIT 1""",
                (project_id, chat_id),
            ).fetchone()
        if row is None:
            return None
        return (row["status_code"], row["detected_at"] or "", row["message_text"])

    def record_status(self, project_id: str, status_code: str, detected_at: datetime) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO status_history
                   (project_id, status_code, detected_at)
                   VALUES (?, ?, ?)""",
                (project_id, status_code, detected_at.isoformat()),
            )
            conn.commit()

    # === 结算信息(/结算 指令用,按 chat_id 存) ===

    def save_payment_info(
        self,
        chat_id: str,
        qr_file_id: str,
        wallet_address: str,
    ) -> None:
        """upsert 该 chat_id 的结算信息(QR file_id + 钱包地址)。"""
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO payment_info (chat_id, qr_file_id, wallet_address, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET
                     qr_file_id = excluded.qr_file_id,
                     wallet_address = excluded.wallet_address,
                     updated_at = excluded.updated_at""",
                (chat_id, qr_file_id, wallet_address, now),
            )
            conn.commit()

    def get_payment_info(self, chat_id: str) -> Optional[dict]:
        """返回 {qr_file_id, wallet_address, updated_at};无记录返回 None。"""
        with self._conn() as conn:
            row = conn.execute(
                """SELECT qr_file_id, wallet_address, updated_at FROM payment_info
                   WHERE chat_id = ?""",
                (chat_id,),
            ).fetchone()
        if not row:
            return None
        return {"qr_file_id": row[0], "wallet_address": row[1], "updated_at": row[2]}

    def delete_payment_info(self, chat_id: str) -> None:
        """删除该 chat_id 的结算信息(无记录时静默 noop)。"""
        with self._conn() as conn:
            conn.execute("DELETE FROM payment_info WHERE chat_id = ?", (chat_id,))
            conn.commit()

    def get_latest_status_at(
        self, project_id: str, status_code: str
    ) -> Optional[datetime]:
        """返回该项目最近一次记录为该 status_code 的时间(从 status_history 表查)。

        用于在 published_at 字段未持久化时回填 — 比如老项目 published_at 一直是 None,
        但 status_history 表里其实有"何时变成 PUBLISHED"的记录。
        """
        from datetime import datetime
        with self._conn() as conn:
            row = conn.execute(
                """SELECT MAX(detected_at) FROM status_history
                   WHERE project_id = ? AND status_code = ?""",
                (project_id, status_code),
            ).fetchone()
        if not row or not row[0]:
            return None
        try:
            return datetime.fromisoformat(row[0])
        except (ValueError, TypeError):
            return None

    def get_project_state(
        self, project_id: str
    ) -> Optional[tuple[str, datetime, Optional[str], Optional[datetime]]]:
        """返回 (status_code, status_changed_at, payment_code, payment_changed_at)。

        Phase 3：BackgroundRefresher 用它来跨 refresh / 跨重启持久化
        status_changed_at 和 payment_changed_at，避免 SheetRepo 每次重建 dict
        时重写为 fetched_at。
        """
        with self._conn() as conn:
            row = conn.execute(
                """SELECT status_code, status_changed_at, payment_code, payment_changed_at
                   FROM project_state WHERE project_id = ?""",
                (project_id,),
            ).fetchone()
        if row is None:
            return None
        sc_at = datetime.fromisoformat(row["status_changed_at"]) if row["status_changed_at"] else None
        pc_at = (
            datetime.fromisoformat(row["payment_changed_at"])
            if row["payment_changed_at"] else None
        )
        return (row["status_code"], sc_at, row["payment_code"], pc_at)

    def find_unbroadcast_projects(self, limit: int = 200) -> list[dict]:
        """**只读**：找出「状态变了但没有对应成功播报」的项目。

        判据：`project_state` 里记录的当前状态，在 `broadcast_log` 里找不到
        「同项目 + 同状态 + 成功」的记录。2026-12-09 的 AAW-0385/0386 就是这种
        欠账（新建项目不播报 + 重启后第一次 refresh 吞变化）。

        两边的状态码都先过一遍 :func:`src.models.status.normalize`：历史上
        `broadcast_log.status_code` 有存枚举值（CLIENT_REVIEW）的，也有存中文
        展示名（对方验收中）的，不归一化会把播过的项目误判成欠账。

        只读查询，不改任何数据。
        """
        from src.models.status import normalize

        def _code(value: str | None) -> str | None:
            if not value:
                return None
            code = normalize(value)
            return getattr(code, "value", code)

        with self._conn() as conn:
            states = conn.execute(
                "SELECT project_id, status_code, status_changed_at FROM project_state"
            ).fetchall()
            sent = conn.execute(
                "SELECT project_id, status_code FROM broadcast_log WHERE success = 1"
            ).fetchall()

        covered: dict[str, set[str | None]] = {}
        for row in sent:
            covered.setdefault(row["project_id"], set()).add(_code(row["status_code"]))

        out: list[dict] = []
        for row in states:
            code = _code(row["status_code"])
            if code is None:
                continue                      # 状态识别不出来的不算欠账
            if code in covered.get(row["project_id"], set()):
                continue
            out.append({
                "project_id": row["project_id"],
                "status_code": row["status_code"],
                "status_changed_at": row["status_changed_at"],
            })
        out.sort(key=lambda item: item["status_changed_at"] or "", reverse=True)
        return out[: int(limit)]

    def upsert_project_state(
        self,
        project_id: str,
        status_code: str,
        status_changed_at: datetime,
        payment_code: Optional[str] = None,
        payment_changed_at: Optional[datetime] = None,
    ) -> None:
        """写入或覆盖 (project_id, status_code, status_changed_at, payment_code, payment_changed_at)。"""
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO project_state
                   (project_id, status_code, status_changed_at, payment_code, payment_changed_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    project_id,
                    status_code,
                    status_changed_at.isoformat(),
                    payment_code,
                    payment_changed_at.isoformat() if payment_changed_at else None,
                ),
            )
            conn.commit()

    def hydrate_project_state(self, projects) -> None:
        """根据 project_state 表覆盖 Project.status_changed_at / payment_changed_at。

        SheetRepo.fetch_all 每次 rebuild dict 都把 status_changed_at 重写为
        fetched_at("首次见到"启发式),导致跨重启丢失原始时间。

        规则(对每个 project):
        - 项目无 DB 记录 → 用 fetch_all 给的时间,并写入 DB
        - 状态码未变 → 用库里记录的 status_changed_at(关键：重启后 dwell 不归零)
        - 状态码变了 → 用 fetch_all 给的新时间,并更新 DB
        payment 维度同逻辑。

        Args:
            projects: SheetRepo.fetch_all() 返回的 Project 列表。会被就地修改。
        """
        from src.models.project import Project  # 避免循环 import

        for p in projects:
            prev = self.get_project_state(p.project_id)

            # status 维度
            if p.status is not None:
                if prev is None:
                    self.upsert_project_state(
                        p.project_id, p.status.value, p.status_changed_at
                    )
                elif prev[0] != p.status.value:
                    self.upsert_project_state(
                        p.project_id, p.status.value, p.status_changed_at
                    )
                else:
                    # 状态码未变 → 用 DB 里持久的时间戳
                    p.status_changed_at = prev[1]

            # payment 维度(独立于 status)
            if p.payment_status is not None:
                prev_pay_code = prev[2] if prev else None
                prev_pay_at = prev[3] if prev else None
                if prev is None:
                    self.upsert_project_state(
                        p.project_id,
                        status_code=(prev[0] if prev else ""),
                        status_changed_at=(prev[1] if prev else p.status_changed_at or p.payment_changed_at),
                        payment_code=p.payment_status.value,
                        payment_changed_at=p.payment_changed_at,
                    )
                elif prev_pay_code != p.payment_status.value:
                    self.upsert_project_state(
                        p.project_id,
                        status_code=prev[0],
                        status_changed_at=prev[1] or p.status_changed_at,
                        payment_code=p.payment_status.value,
                        payment_changed_at=p.payment_changed_at,
                    )
                else:
                    p.payment_changed_at = prev_pay_at

    # ---------- gp-packer-server hash 缓存 ----------

    def upsert_gp_packer_hash(
        self,
        project_id: str,
        *,
        appid_canonical: Optional[str] = None,
        jks_sha256: Optional[str] = None,
        jks_size: Optional[int] = None,
        main_activity: Optional[str] = None,
        hash_key: Optional[str] = None,
        fetched_at: Optional[datetime] = None,
        last_error: Optional[str] = None,
    ) -> None:
        """写一行 gp_packer_hash 记录。成功/错误互斥:成功传 jks_sha256+hash_key,失败传 last_error。

        多次调用同 project_id 会覆盖。fetched_at 默认当前 UTC。
        """
        if fetched_at is None:
            fetched_at = datetime.now(timezone.utc)
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO gp_packer_hash
                   (project_id, appid_canonical, jks_sha256, jks_size,
                    main_activity, hash_key, fetched_at, last_error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    project_id,
                    appid_canonical,
                    jks_sha256,
                    jks_size,
                    main_activity,
                    hash_key,
                    fetched_at.isoformat(),
                    last_error,
                ),
            )
            conn.commit()

    def get_gp_packer_hash(self, project_id: str) -> Optional[dict]:
        """读一行,失败返回 None。"""
        with self._conn() as conn:
            row = conn.execute(
                """SELECT project_id, appid_canonical, jks_sha256, jks_size,
                          main_activity, hash_key, fetched_at, last_error
                   FROM gp_packer_hash WHERE project_id = ?""",
                (project_id,),
            ).fetchone()
        if row is None:
            return None
        return dict(row)