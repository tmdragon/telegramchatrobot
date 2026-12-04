# 提审任务后台闭环 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有后台为项目维护固定提审 VPS，并通过后台和授权 Telegram 群启动与查询提审准备任务，暂不包含 Chrome 插件或 Play Console DOM 自动化。

**Architecture:** 新增 SQLite 持久化的 VPS 清单和提审任务记录，采用简单状态字段而非通用工作流引擎。FastAPI 提供内部配置和任务 API、后台页面显示/启动任务；Telegram 命令受管理员或当前项目群映射约束，仅能启动 prepare 任务和查询状态。

**Tech Stack:** Python、FastAPI、Jinja2、SQLite、python-telegram-bot、pytest。

**Spec:** `C:\Users\aa\.claude\plans\vps-api-velvety-music.md`（推荐架构；本计划按用户后续确认缩小为后台闭环）

## Global Constraints

- VPS 清单只记录固定已有机器，不创建/修改 VPS，也不向客户群输出主机地址、用户凭据或连接凭据。
- 首期任务只表示“提审准备中/待人工处理/完成/失败”等后台流程状态，不模拟登录、不访问 Google Play、不自动上传或提交。
- Telegram 群只能操作 MappingRepo 中绑定到该群的项目；管理员私聊和配置的内部管理群沿用现有全项目权限规则。
- 新增测试使用 pytest 临时 SQLite 数据库；不读取或写入运行时 `data/` 数据库或凭据。
- 不增加外部依赖，不引入多用户认证系统或通用工作流引擎。

---

## 文件结构

- 修改 `src/store/db.py`：新增 `review_vps` 和 `review_task` 表及 CRUD 方法，沿用 Store 的 SQLite/ISO8601 风格。
- 新增 `src/models/review.py`：VPS 与提审任务数据结构、允许状态常量。
- 新增 `src/web/review_workflow.py`：验证项目/VPS输入并创建、查询任务的薄服务函数。
- 修改 `src/web/app.py`：注入 `review_service` 状态，并注册新路由。
- 新增 `src/web/routes/review.py`：内部 API：列出/保存 VPS 映射、创建任务、列表和查询任务。
- 新增 `src/web/routes/review_pages.py` 与 `src/web/templates/review_workflow.html`：后台任务页和固定 VPS 映射维护表单。
- 修改 `src/bot/commands.py`：增加 `/review_prepare <项目编号>`、`/review_status <任务ID>`；执行权限与现有项目群映射规则一致。
- 修改 `src/web/app.py` bot handler 注册处：注入 review_service。
- 新增单元/集成测试：覆盖 DB CRUD、API 输入检查/任务创建、页面响应、机器人权限和状态查询。

## Task 1: 提审 VPS 与任务持久化

**Files:**
- Create: `src/models/review.py`
- Modify: `src/store/db.py`
- Test: `tests/unit/test_review_store.py`

**Interfaces:**
- `ReviewVps(vps_id: str, label: str, host: str, project_id: str, enabled: bool = True)`
- `ReviewTask(task_id: str, project_id: str, vps_id: str, status: str, source: str, created_at: datetime, updated_at: datetime, error: str | None = None)`
- `Store.save_review_vps(vps: ReviewVps) -> None`
- `Store.list_review_vps(project_id: str | None = None) -> list[ReviewVps]`
- `Store.create_review_task(task: ReviewTask) -> None`
- `Store.get_review_task(task_id: str) -> ReviewTask | None`
- `Store.list_review_tasks(project_id: str | None = None) -> list[ReviewTask]`

- [ ] 写测试：`init_schema` 后能保存并按项目读取 VPS；保存/查询任务能完整往返时区时间、来源和状态；新数据库多次初始化兼容。
- [ ] 运行 `python -m pytest tests/unit/test_review_store.py -q`，确认失败原因是新模型/方法缺失。
- [ ] 新增轻量 dataclass 模型和 SQLite 表/CRUD；任务状态值限定为 `preparing`、`waiting_human`、`completed`、`failed`。
- [ ] 重跑上述测试并运行现有 Store 相关单测。
- [ ] 提交：`feat: persist review vps and tasks`。

## Task 2: 后台任务服务、API 和页面

**Files:**
- Create: `src/web/review_workflow.py`
- Create: `src/web/routes/review.py`
- Create: `src/web/routes/review_pages.py`
- Create: `src/web/templates/review_workflow.html`
- Modify: `src/web/app.py`
- Test: `tests/integration/test_review_workflow_api.py`
- Test: `tests/integration/test_review_workflow_page.py`

**Interfaces:**
- `ReviewWorkflow(store: Store, cache: ProjectCache)`；`configure_vps(project_id: str, label: str, host: str, enabled: bool = True) -> ReviewVps`；`start_task(project_id: str, source: str) -> ReviewTask`；`get_task(task_id: str) -> ReviewTask | None`。
- `POST /api/review/vps` JSON `{project_id,label,host,enabled}`；`GET /api/review/vps?project_id=`。
- `POST /api/review/tasks` JSON `{project_id,source}`；必须该项目存在且有唯一启用 VPS，否则 404/409；创建任务初始状态 `waiting_human`，不执行远程操作。
- `GET /api/review/tasks?project_id=` 与 `GET /api/review/tasks/{task_id}`。
- 页面 `GET /review`：展示项目、VPS 映射、最近任务；表单维护 VPS 并启动准备任务。

- [ ] 写 API 测试：保存固定 VPS 后能创建任务；项目不存在返回 404；缺 VPS/多个启用 VPS 返回 409；请求不能覆盖服务端生成的 task_id/status/timestamp。
- [ ] 写页面测试：`/review` 返回 200 并含提审工作台标题及 VPS/任务表单元素。
- [ ] 运行两测试文件并确认失败因路由/服务不存在。
- [ ] 实现 `ReviewWorkflow` 校验和 API；生成 UUID task_id，记录 UTC 时间；主机值限制为主机名或 IP 格式，不允许 URL scheme、路径或凭据。
- [ ] 实现页面并注册 API/page router；扩充 `create_app` 的依赖状态与模板路由。
- [ ] 重跑新测试及现有 app factory/API 页面测试。
- [ ] 提交：`feat: add review workflow dashboard`。

## Task 3: Telegram 授权启动与查询

**Files:**
- Modify: `src/bot/commands.py`
- Modify: `src/web/app.py`
- Test: `tests/integration/test_review_commands.py`

**Interfaces:**
- handlers 从 `context.bot_data["review_workflow"]` 调用 `start_task(project_id, source="telegram")` 与 `get_task(task_id)`。
- `/review_prepare <project_id>`：管理员私聊/内部管理群可用于任意项目；客户群必须该项目映射到当前群。成功回复任务 ID 和后台状态，不回显 VPS host。
- `/review_status <task_id>`：管理员/内部管理群可查任意任务；客户群只能查属于当前群已映射项目的任务。无参数或无权限返回安全用法/拒绝信息。

- [ ] 写测试覆盖映射项目可启动、未映射项目拒绝、管理员可启动、缺少参数、成功回复不含 VPS host、群用户不能查询别的项目任务。
- [ ] 运行测试确认失败于 handlers/依赖注入缺失。
- [ ] 增加 handlers 与注册；不改变现有 help/status 权限行为。
- [ ] 重跑新测试及现有 `tests/integration/test_info_command.py`、bot command tests。
- [ ] 提交：`feat: add telegram review task commands`。

## Task 4: 端到端检查与文档

**Files:**
- Modify: `README.md`
- Test: 覆盖上述提审功能的测试文件

- [ ] 文档说明 `/review` 页面、内部 API、固定 VPS 录入格式、Telegram 命令及状态含义，明确本阶段不会登录 Play Console 或执行上传/送审。
- [ ] 运行 `python -m pytest -q`。
- [ ] 手动用 TestClient 验证 VPS 配置→后台启动→机器人启动/状态查询共用持久化记录。
- [ ] 检查 `git diff --check`、`git status --short`，确认没有运行时数据或凭据进入变更集。
- [ ] 提交：`docs: document review workflow operations`。
