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

    对外契约（合作方技术看的就是这个）：
    - **project_id 必填** —— 唯一的项目标识，后台按它在项目列表里定位项目。
    - **apk_url 必填** —— 表里没有 APK 下载地址列，只能由调用方给。
    - **package_name 建议传** —— 对方实际打出来的包名，后台拿它跟项目登记的包名做
      一致性校验（不一致 → 不发客户群、不改状态、只告警管理员群，仍回 200）。
      不传就无从校验（照旧发送，响应里 package_check=skipped）；消息里的包名
      始终取后台表里的值，不作为匹配依据。
    - 广告信息 **不需要对方传** —— 后台按 project_id 自己从项目列表取，
      对方就算传了也不作为消息里的取值来源。
    - machine_configured 表里没有这一列，只能由调用方给（不传显示"未知"）。
    """

    project_id: Optional[str] = Field(
        default=None, description="项目编号，如 WW-001（必填，唯一标识）"
    )
    package_name: Optional[str] = Field(
        default=None,
        description=(
            "对方实际打出来的包名（建议传，用于包名一致性校验；"
            "与后台登记的包名不一致时不发客户群、不改状态，仍回 200）"
        ),
    )
    apk_url: str = Field(description="APK 下载地址（必填）")
    ad_info: Optional[str] = Field(
        default=None,
        description="广告信息（兼容字段，不需要传；消息里的 AD 一律取后台表里的值）",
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
    """匹配项目 → 校验包名 → 渲染消息 → 发到该项目的客户群。

    状态码：
    - 200 发送成功（或因重复被跳过，仍返回 200 + deduped=true）；
      包名与后台登记不一致时也回 200，但 sent=0、package_check=mismatch，
      消息不会发到客户群、状态也不会写成「对方验收中」
    - 400 apk_url 缺失 / project_id 缺失
    - 401 KEY 缺失或不匹配
    - 404 项目不存在 / 项目没有关联客户群
    - 409 匹配到多个项目，或两个标识指向不同项目
    - 502 Telegram 发送失败
    - 503 bot 未配置 / 项目缓存未就绪
    """
    return await dispatch_notify(request.app, body)
