"""项目通知接口（/api/v1/notify/project）。

外部服务器（打包机 / 发布流水线）在包构建完成后调用本接口，传入能标识项目的
信息 + APK 下载地址；后台在项目列表里匹配到项目，把 APK 下载地址和基础信息
（包名 / 项目名 / AD 信息 / 机器是否配置完成）发到该项目的客户群。

设计与 /api/v1/projects/{id} 的区别：
- 那个是只读查询（public_api_key）；这个有副作用（往客户群发消息），用独立的
  notify_api_key，且没配就不注册路由。

业务流程在 src/web/notify_service.py，这里只做鉴权和 HTTP 语义。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from src.web.auth import require_key
from src.web.notify_service import dispatch_notify

router = APIRouter(prefix="/api/v1/notify", tags=["notify"])


class NotifyBody(BaseModel):
    """通知请求体。

    标识字段（project_id / package_name）至少给一个；
    apk_url 必填 —— 表里没有 APK 下载地址列，只能由调用方给。
    """

    project_id: Optional[str] = Field(
        default=None, description="项目编号，如 WW-001；可省略"
    )
    package_name: Optional[str] = Field(
        default=None, description="包名，如 com.gggame.towerup；可省略"
    )
    apk_url: str = Field(description="APK 下载地址（必填）")
    ad_info: Optional[str] = Field(
        default=None, description="广告信息；不传则取表里的 ADJUST KEY"
    )
    machine_configured: Optional[bool] = Field(
        default=None, description="机器是否配置完成；不传显示未知"
    )
    notify_id: Optional[str] = Field(
        default=None, description="调用方幂等键；重复投递时用它去重"
    )
    note: Optional[str] = Field(default=None, description="附言（可选）")


def require_notify_key(request: Request) -> None:
    """校验通知接口的 KEY。"""
    expected = getattr(request.app.state, "notify_api_key", "")
    require_key(request, expected)


@router.post("/project", dependencies=[Depends(require_notify_key)])
async def notify_project(request: Request, body: NotifyBody):
    """匹配项目 → 渲染消息 → 发到该项目的客户群。

    状态码：
    - 200 发送成功（或因重复被跳过，仍返回 200 + deduped=true）
    - 400 apk_url 缺失 / 没有任何标识字段
    - 401 KEY 缺失或不匹配
    - 404 项目不存在 / 项目没有关联客户群
    - 409 匹配到多个项目，或两个标识指向不同项目
    - 502 Telegram 发送失败
    - 503 bot 未配置 / 项目缓存未就绪
    """
    return await dispatch_notify(request.app, body)
