"""项目 → 机器 的**批量**视图（项目总览「机器」列用）。

总览有两百多个项目，**不能每行查一次**机器表。这里整表读两遍
（机器表一次、绑定表一次），在内存里拼成 ``project_id → 机器视图``，
一次请求只多两次 SQLite 查询，与行数无关。

口径与项目详情页（``src/web/routes/pages.py::project_detail``）保持一致：

- 只认**未删除**的机器（详情页的 ``machines_of_project`` 也是 ``deleted = 0``）；
- 访问链接直接给（默认口径：链接直接显示），密码只给「有没有」，**明文不往外带**；
  要明文请走 ``GET /api/vps/machines/{id}/password``（那里写审计）。
- 一个项目绑了多台机器时（绑定接口保证一项目一机器，但老数据可能有），
  取**编号最小**的那台作为「当前生效」的那台，并把台数一起给出去，页面好提示。
"""
from __future__ import annotations

from typing import Any, Optional


def project_machine_map(store: Optional[Any]) -> dict[str, dict]:
    """返回 ``{project_id: {machine_id, share_url, has_password, machine_count}}``。

    ``store`` 为 ``None``（机器表没配好）时返回空字典——页面统一显示「未分配」。
    返回值里**没有密码明文**，可以直接进模板上下文和 JSON 响应。
    """
    if store is None:
        return {}

    machines = {
        m["machine_id"]: m
        for m in store.list_machines()
        # list_machines() 默认就过滤了已删除的机器；这里再挡一道，
        # 免得以后有人用 include_deleted=True 调进来把已删机器显示成「已分配」。
        if not m.get("deleted")
    }
    by_project: dict[str, list[str]] = {}
    for machine_id, project_ids in store.all_bindings().items():
        if machine_id not in machines:  # 已删除的机器不算「已分配」
            continue
        for project_id in project_ids:
            by_project.setdefault(project_id, []).append(machine_id)

    out: dict[str, dict] = {}
    for project_id, machine_ids in by_project.items():
        machine_ids.sort()
        machine = machines[machine_ids[0]]
        out[project_id] = {
            "machine_id": machine["machine_id"],
            "share_url": machine["share_url"] or "",
            "has_password": bool(machine["password"]),
            "machine_count": len(machine_ids),
        }
    return out
