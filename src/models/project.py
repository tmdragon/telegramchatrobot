"""业务数据模型：Project / Field / SheetView / Mapping。完整定义见 spec §3.1。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Optional

from src.models.status import StatusCode

if TYPE_CHECKING:
    from src.models.payment import PaymentStatus


@dataclass
class Field:
    """sheet 中一个单元格。"""
    name: str               # 列名原文
    value: Any              # 当前值
    column_index: int       # 在原 sheet 中的列号（1-indexed，用于回写）
    row_index: int          # 在原 sheet 中的行号（1-indexed）
    recognized_as: Optional[str] = None  # 若被识别为"已知字段"，记录哪个


@dataclass
class SheetView:
    """一次拉取的一个 sheet 视图。"""
    spreadsheet_id: str
    sheet_name: str
    fields: list[Field]
    fetched_at: datetime


@dataclass
class Project:
    """业务上的一个项目，可能跨多张 sheet。"""
    project_id: str
    project_name: Optional[str] = None
    package_name: Optional[str] = None  # sheet "包名/参数" 列原文
    # === WW 项目基础字段（对外 API /api/v1 会暴露这几项）===
    open_service_url: Optional[str] = None  # sheet "开关服地址" 列原文（激活 URL）
    adjust_key: Optional[str] = None        # sheet "ADJUST KEY" 列原文（广告/统计 key）
    b_entry_name: Optional[str] = None      # sheet "B 入口名称" 列原文
    a_package: Optional[str] = None         # sheet "A包" 列原文（包版本名）
    store_url: Optional[str] = None  # sheet "商店地址/开关服地址" 列原文（GP/App Store URL）
    launch_region: Optional[str] = None  # sheet "上架地区" 列原文（项目计划上架的国家/地区）
    launch_region_code: Optional[str] = None  # 归一化后的 ISO 3166-1 alpha-2 code（如 US/JP）
    status: Optional[StatusCode] = None
    status_raw: Optional[str] = None  # sheet 状态列的原文本（normalize 之前的字符串）
    status_changed_at: Optional[datetime] = None
    # 支付状态（独立字段，与生产流程解耦）
    payment_status: Optional["PaymentStatus"] = None
    payment_raw: Optional[str] = None  # sheet "回款/支付" 列原文
    payment_changed_at: Optional[datetime] = None
    status_history: list[tuple[StatusCode, datetime]] = field(default_factory=list)
    sheets: list[SheetView] = field(default_factory=list)
    # 商店监测（Phase 3 SECOND_REVIEW 自动上架检测）
    next_store_check_at: Optional[datetime] = None
    last_store_check_at: Optional[datetime] = None
    last_store_check_result: Optional[str] = None  # 'published' | 'not_found' | 'pending' | 'error'
    # 上线时间:状态变为 PUBLISHED 时的 UTC 时间;便于管理界面展示"何时上架"
    published_at: Optional[datetime] = None
    # === 在架监控(PUBLISHED 之后周期性探测是否被下架)===
    check_mode: str = "direct"  # 'direct' (直连) | 'proxy' (代理池)
    proxy_country: Optional[str] = None  # 代理国家/地区代码(US/JP/IN...);仅 proxy 模式用
    last_online_check_at: Optional[datetime] = None
    last_online_check_result: Optional[str] = None  # 'online' | 'offline_pending' | 'offline_confirmed' | 'unknown'
    offline_pending_since: Optional[datetime] = None  # 首次检测到疑似下架的时间
    offline_pending_attempts: int = 0  # 连续失败次数,达上限才认定下架
    # === 平台派生(project_id → gp / ios)===
    platform: Literal["gp", "ios"] = "gp"

    def __post_init__(self) -> None:
        # platform 唯一真相源是 project_id(大小写敏感子串 "IOS" → ios)
        self.platform = "ios" if "IOS" in self.project_id else "gp"

    def rename_to(self, new_id: str) -> None:
        """就地改成新编号,并按新编号重算 platform。

        platform 由 project_id 派生,改了编号必须一起重算,否则 iOS 项目
        会被当成 GP 项目去做商店监测。
        """
        self.project_id = new_id
        self.platform = "ios" if "IOS" in new_id else "gp"


@dataclass
class Mapping:
    """项目 ↔ Telegram 群 映射。"""
    project_id: str
    chat_id: str
    note: str = ""
    enabled: bool = True
    last_broadcast_at: Optional[datetime] = None
    last_broadcast_status: Optional[str] = None
    last_error: Optional[str] = None