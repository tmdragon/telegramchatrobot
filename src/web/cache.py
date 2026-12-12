"""ProjectCache：内存中的项目视图缓存。

BackgroundRefresher 拉数据后调用 replace() 覆盖；UI 路由从 list_summaries() 读。
冷启动时由 overview 路由从 Store.load_latest_snapshot hydrate。

线程安全：uvicorn 单线程；BackgroundRefresher 也跑在 asyncio loop 内（同线程），
故所有访问均在单线程上，不必加锁。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

from src.models.project import Project, SheetView
from src.models.status import StatusCode

if TYPE_CHECKING:
    from src.models.payment import PaymentStatus


# spec §5.3：唯一不可编辑字段 = project_id（在子表中）；status 与 project_name 可改
# 2026-12-08：vps_info 也锁掉了——机器表（/vps）成为唯一来源，表格这一列退化为只读展示。
LOCKED_RECOGNIZED_AS: frozenset[str] = frozenset({"project_id", "vps_info"})
# 装的是远程访问凭据的列：值不渲染、不进接口响应；可编辑，但编辑时按需取原值。
SECRET_RECOGNIZED_AS: frozenset[str] = frozenset({"vps_info"})


@dataclass
class ProjectSummary:
    project_id: str
    project_name: Optional[str]
    status: Optional[StatusCode]
    status_changed_at: Optional[datetime]
    dwell_seconds: int
    sheets: list[SheetView]
    editable_fields: int
    locked_field_names: list[str]
    status_raw: Optional[str] = None  # sheet 状态列原文本
    package_name: Optional[str] = None  # sheet 包名/参数 列原文
    payment_status: Optional["PaymentStatus"] = None  # 独立支付状态
    payment_raw: Optional[str] = None  # sheet 回款/支付 列原文
    # 商店监测（Phase 3 SECOND_REVIEW 自动上架检测）
    launch_region: Optional[str] = None  # sheet 原文本
    launch_region_code: Optional[str] = None  # ISO code
    store_url: Optional[str] = None
    next_store_check_at: Optional[datetime] = None
    last_store_check_at: Optional[datetime] = None
    last_store_check_result: Optional[str] = None
    # 上线时间:PUBLISHED 时的 UTC 时间(管理界面展示)
    published_at: Optional[datetime] = None
    # 平台派生:gp(Google Play) | ios(iOS App Store),由 project_id 推断
    platform: str = "gp"
    # 软删除标记（只在 include_deleted=True 时才会出现在列表里）
    deleted: bool = False


class ProjectCache:
    def __init__(self) -> None:
        self._projects: dict[str, Project] = {}
        self._last_refresh: Optional[datetime] = None
        self._error_count: int = 0
        # 软删除标记（project_id）。数据仍然留在 _projects 里，恢复时不用重新拉表。
        self._deleted: set[str] = set()

    def replace(self, projects: list[Project]) -> None:
        self._projects = {p.project_id: p for p in projects}
        self._last_refresh = datetime.now(timezone.utc)
        # 成功刷新视为无错误；错误计数由 refresher 单独写入
        self._error_count = 0

    # ---------- 软删除标记 ----------

    def set_deleted(self, project_ids) -> None:
        """整表替换已删除标记（刷新 / 启动时从库里同步）。"""
        self._deleted = {pid for pid in (project_ids or set())}

    def is_deleted(self, project_id: str) -> bool:
        return project_id in self._deleted

    def mark_deleted(self, project_id: str) -> None:
        self._deleted.add(project_id)

    def unmark_deleted(self, project_id: str) -> None:
        self._deleted.discard(project_id)

    def deleted_ids(self) -> set[str]:
        return set(self._deleted)

    def set_error_count(self, n: int) -> None:
        self._error_count = n

    def get(self, project_id: str, *, include_deleted: bool = False) -> Optional[Project]:
        """默认看不到已删除项目：详情页、接口、下拉、定时任务都按「不存在」处理。"""
        if project_id in self._deleted and not include_deleted:
            return None
        return self._projects.get(project_id)

    def list_projects(self, *, include_deleted: bool = False) -> list[Project]:
        if include_deleted:
            return list(self._projects.values())
        return [p for pid, p in self._projects.items() if pid not in self._deleted]

    def last_refresh_at(self) -> Optional[datetime]:
        return self._last_refresh

    def error_count(self) -> int:
        return self._error_count

    def empty(self) -> bool:
        return len(self._projects) == 0

    def rename_key(self, old_id: str, new_id: str) -> bool:
        """把项目从 old_id 挪到 new_id（就地改编号 + platform）。

        编号是 cache 的 key,不同步的话改完号这个项目就从 cache 里消失了。
        返回是否真的挪动了（old_id 不存在时返回 False）。
        """
        p = self._projects.pop(old_id, None)
        if p is None:
            return False
        p.rename_to(new_id)
        self._projects[new_id] = p
        return True

    def update_field_value(
        self,
        project_id: str,
        spreadsheet_name: str,
        sheet_name: str,
        row: int,
        col: int,
        new_value: str,
    ) -> str | None:
        """更新 cache 中对应字段值；返回被替换的原值；若字段不存在返回 None。

        注：调用方负责把 new_value 持久化（SheetRepo.update_cell + Store.record_status）。
        这里仅同步内存视图。
        """
        p = self._projects.get(project_id)
        if p is None:
            return None
        original = None
        for sv in p.sheets:
            if sv.sheet_name != sheet_name:
                continue
            for f in sv.fields:
                if f.row_index == row and f.column_index == col:
                    original = f.value
                    f.value = new_value
        return original

    def list_summaries(
        self, now: Optional[datetime] = None, *, include_deleted: bool = False
    ) -> list[ProjectSummary]:
        now = now or datetime.now(timezone.utc)
        out: list[ProjectSummary] = []
        for p in self._projects.values():
            deleted = p.project_id in self._deleted
            if deleted and not include_deleted:
                continue
            editable = 0
            locked: list[str] = []
            for sv in p.sheets:
                for f in sv.fields:
                    if f.recognized_as in LOCKED_RECOGNIZED_AS:
                        locked.append(f.name)
                    else:
                        editable += 1
            dwell = 0
            if p.status_changed_at:
                dwell = max(0, int((now - p.status_changed_at).total_seconds()))
            out.append(ProjectSummary(
                project_id=p.project_id,
                project_name=p.project_name,
                status=p.status,
                status_raw=p.status_raw,
                status_changed_at=p.status_changed_at,
                dwell_seconds=dwell,
                sheets=p.sheets,
                editable_fields=editable,
                locked_field_names=locked,
                package_name=p.package_name,
                payment_status=p.payment_status,
                payment_raw=p.payment_raw,
                launch_region=p.launch_region,
                launch_region_code=p.launch_region_code,
                store_url=p.store_url,
                next_store_check_at=p.next_store_check_at,
                last_store_check_at=p.last_store_check_at,
                last_store_check_result=p.last_store_check_result,
                published_at=p.published_at,
                platform=p.platform,
                deleted=deleted,
            ))
        return out
