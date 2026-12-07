# Google Play 提审发布：项目 VPS 远程桌面自动化 — 分阶段实施计划

> **2026-12-08 方向变更**：官方 Play Developer API 路线已被用户否决（多账号关联风险更高），改为在项目 VPS 的远程桌面里做浏览器自动化。
> 文件名里的 `api-first` 是历史遗留，不重命名（避免打断引用）；当前方向以 §8 为准。
> 属已否决 API 路线的章节（§1.4 的 `edits.*` 步骤表、§1.5 的 edit 生命周期条款、§3、§4 阶段 1/2、§5 的 `src/play_api/` 与 `google-api-python-client`）**保留原文仅作记录，不再实施**。

- 日期：2026-12-05
- 适用分支：`feature/play-review-helper`（工作树 `D:\soft\checkGPRobot\.worktrees\play-review-helper`）
- 上游设计：`C:\Users\aa\.claude\plans\vps-api-velvety-music.md`
- 已完成的前置阶段：`docs/superpowers/plans/2026-12-04-play-review-workflow.md`（后台闭环：VPS 登记、任务记录、`/review` 页面、Telegram 命令）

## 0. 目标与边界

目标：把"提审发布"做成后台编排的任务流；高风险动作必须人工审批并留痕。能自动化的部分由自动化负责，范围以 §8 的方向变更为准：2026-12-08 起，远程桌面内的下载校验与 Play Console 上传在项目 VPS 的浏览器里驱动，不再走官方 API。

2026-12-08 定下的实施范围：自动化**到 AAB 下载 + SHA256 校验为止**；Play Console 上传与提交审核保持人工（上传步骤置 `blocked_human`，任务回 `waiting_human`）。官方 API 路线否决的理由：多账号关联风险更高，且 Google API Usage Instructions 禁止用 API 做"替别人上传发布"的服务。

明确不做：

- 不自动填写 Google 账号、密码、MFA。
- 不导入、不保存、不转发已登录浏览器的 cookie。
- 不驱动已登录的 Google 页面，唯一例外是项目 VPS 浏览器内的 Play Console 上传（2026-12-08 方向变更，见 §8）。
- 不调用 Play Console 的私有 RPC。
- 不自动接受协议、声明等具有法律意义的文本。
- 不用代理或指纹隔离去规避 Google 的账号关联判定；账号关系在 Play Console 的 Associated developer accounts 里如实申报。

依据：Google APIs 服务条款第 2.c 条（只能按该 API 文档描述的方式访问 API，不得伪装或掩盖身份）——这条约束的是官方 API 路线，而该路线因多账号关联风险已被否决（见 §8）。对 Play Console 做浏览器自动化，官方没有公开页面明确允许或禁止，**属于不确定而非明确违规**；因此保留「提交审核前人工审批」这一层闸门。

---

## 1. 状态机

### 1.1 现状与约束

- 现有 `review_task.status` 取值只有 `preparing` / `waiting_human` / `completed` / `failed`，在 `src/models/review.py:8-13` 与 `src/store/db.py:148-150` 两处校验。
- Store 只有 create / get / list，没有更新方法，所以任务创建后永远停在 `waiting_human`。
- 现有测试断言创建后 `status == "waiting_human"`（`tests/integration/test_review_workflow_api.py:135`、`:172`，`tests/integration/test_review_commands.py:56`、`:168`）。
- 结论：**扩展状态集合，不替换**。旧的 prepare 入口继续创建 `waiting_human` 任务，创建后状态为 `waiting_human` 的断言全部保持不变。
- 唯一必须改的既有断言：`tests/unit/test_review_store.py::test_review_task_rejects_unknown_status` 原本用 `running` 作为"未知状态"的样本，而 `running` 现在是合法状态；样本改为 `done`，断言语义不变。

### 1.2 任务级状态

| 状态 | 含义 | 进入方式 |
|---|---|---|
| `preparing` | 已创建、已排队，尚未执行 | 新发布流创建时 |
| `waiting_human` | 需要人在 Play Console 完成 API 覆盖不到的操作 | 步骤进入 `blocked_human`；或旧 prepare 入口直接创建 |
| `awaiting_approval` | 存在待审批的高风险步骤 | 到达高风险步骤 |
| `running` | 至少一个步骤在执行 | worker 领取任务、审批通过、人工回填后恢复 |
| `completed` | 全部步骤成功 | 终态 |
| `failed` | 有步骤失败且未恢复 | 可重试 |
| `cancelled` | 人为取消或审批被拒 | 终态 |

合法转移（其余一律拒绝并返回错误）：

- `preparing` → `running` / `awaiting_approval` / `waiting_human` / `cancelled`
- `running` → `awaiting_approval` / `waiting_human` / `completed` / `failed` / `cancelled`
- `awaiting_approval` → `running`（审批通过）/ `cancelled`（拒绝或撤回）
- `waiting_human` → `running`（人工完成并回填）/ `failed` / `cancelled`
- `failed` → `preparing`（整单重试）/ `running`（单步重试）
- `completed`、`cancelled` 为终态，不再转移

审批过期不算通过：超时后回到 `awaiting_approval` 或直接 `cancelled`，由审批记录决定，系统不自动放行。

### 1.3 步骤级状态

`pending` → `ready` → `running` → `succeeded` / `failed` / `blocked_human` / `awaiting_approval` / `cancelled`；条件不适用时用 `skipped`（例如无需更新商店信息）。

### 1.4 发布任务的步骤序列

| # | step_key | 动作 | 接口 | 高风险 |
|---|---|---|---|---|
| 1 | `resolve_inputs` | 校验项目、包名、versionCode、元数据完整性 | 本地 | 否 |
| 2 | `fetch_artifact` | 从 gp-packer 取 AAB，计算 sha256 | `src/gp_packer.py` | 否 |
| 3 | `edits_insert` | 创建 edit | `edits.insert` | 否 |
| 4 | `bundles_upload` | 上传 AAB | `edits.bundles.upload` | 否 |
| 5 | `listings_update` | 商店文本与图片 | `edits.listings` / `edits.images` | 否 |
| 6 | `details_update` | 应用详情 | `edits.details` | 否 |
| 7 | `data_safety` | 安全标签声明 | `applications.dataSafety` | 是 |
| 8 | `tracks_update` | 设置 track 与 release 状态 | `edits.tracks.update` | 目标是 production 时是 |
| 9 | `commit` | 提交 edit（是否送审） | `edits.commit` | 是 |
| 10 | `human_console` | API 覆盖不到的操作：创建应用、政策表单、身份/支付/税务 | 人工 | 是 |

> 上表是**已否决的官方 API 路线**（`edits.*` 全部不再实施），保留仅作记录。

当前实际步骤序列（2026-12-08 已实现，见 `src/review/worker.py`）：

| # | step_key | 动作 | 执行方 |
|---|---|---|---|
| 1 | `resolve_inputs` | 校验回调配置，取 `vps_info` 原值与 gp-packer 带签名下载链接 | worker 自动 |
| 2 | `open_remote_desktop` | Playwright 打开分享页、填访问密码、进远程桌面、等画布就绪 | worker 自动 |
| 3 | `download_aab_on_vps` | canary 自检 → 在 VPS 的 PowerShell 里 `curl.exe` 下载 AAB → 回传 size/sha256 | worker 自动 |
| 4 | `verify_sha256` | 比对回执里的 size 与 SHA256 与后台权威值 | worker 自动 |
| 5 | `upload_to_play_console` | Play Console 上传 | **人工**（`ready → blocked_human`） |
| 6 | `submit_for_review` | 提交审核 | **人工** |

### 1.5 幂等与重放

- 任务幂等键：`(project_id, package_name, version_code, artifact_sha256, target_track)`；同键重复创建返回已有任务，不再新建（现状是每次调用都新建 UUID 任务）。
- 可重放：`bundles_upload`、`listings_update`、`details_update`、`tracks_update`，在同一 edit 生命周期内。
- 不可自动重放：`commit`。网络结果不确定时转 `waiting_human`，由人确认后再提交。
- 未 commit 的 edit 会过期；并发 edit 冲突按官方并发说明处理：https://developers.google.com/android-publisher/concurrency-considerations
- 上面关于 edit 生命周期与 `commit` 重放的条款属已否决的 API 路线。当前实现：worker 失败落 `failed` 且**不自动重试**，要重来得人工新建任务。

---

## 2. 审批与审计

### 2.1 审批记录 `review_approval`

字段：`approval_id`、`task_id`、`step_key`、`action`、`target`（package_name / version_code / track）、`artifact_sha256`、`request_payload_hash`、`requested_at`、`decided_at`、`decided_by`、`decision`（approved / rejected）、`note`。

规则：

- 一次性，且绑定产物：审批只对绑定的 `artifact_sha256` + `request_payload_hash` 生效；任一变化即失效，任务回到 `awaiting_approval`。
- 不可自动通过：超时、系统重试、机器人默认行为都不能产生 `approved`。
- 高风险动作清单（来自上游设计）：创建应用、上传发布包、提交审核、修改/创建 VPS、生产启动、公开回复评论、发布隐私协议。
- 机器人审批只允许管理员私聊与内部管理群；客户群只能启动与查询，不能审批。

### 2.2 审计 `review_audit`

字段：`audit_id`、`task_id`、`step_key`、`actor`（web / telegram / worker / system）、`actor_id`、`action`、`at`、`before`、`after`、`request_id`、`error`。

规则：只追加，不更新、不删除，也没有更新删除接口；每次状态转移、每次 API 调用、每次审批决定各写一行；`error` 保留 Google 返回的一行 message，但不记录令牌、密钥或 cookie。

### 2.3 身份（当前最大缺口）

现状：`/api/review` 与 `/review` 共用一把静态 `review_api_key`；登录成功后 cookie 里存的就是这把密钥本身（`src/web/routes/review_pages.py:42-48`）；没有会话轮换、没有操作人身份、登录没有失败限流。

要求：审批的 `decided_by` 必须来自会话身份，不能是"持有 key 的人"。因此阶段 0 必须先把网页端改成会话（cookie 只存 session id，身份与过期在服务端），静态 key 只保留给非浏览器客户端，登录加失败限流。

---

## 3. API 接入前置条件（官方 API 路线，已否决，不实施）

> 本节整节属已否决的官方 API 路线，保留仅作记录。不要按本节去建 Cloud 项目或服务账号。

### 3.1 账号与权限

- [ ] 每个 Play 开发者账号一个独立 Google Cloud 项目 + 一个独立服务账号（这是设计选择，不是 Google 的硬性要求）。
- [ ] 在 Cloud Console 启用 Google Play Developer API。
- [ ] 在 Play Console → Users and permissions 邀请服务账号邮箱，按最小权限授予应用级权限。
- [ ] 若要使用结算类接口，额外授予 *View financial data, orders, and cancellation survey responses* 与 *Manage orders and subscriptions*（官方 Getting Started 明确要求）。
- [ ] 目标应用已存在：API 没有创建应用的接口，所有 edits 都以已存在的包名为入口。
- [ ] 账号已完成身份验证、支付与税务资料（人工，API 覆盖不到）。
- [ ] Play App Signing 方案已定（启用后上传 bundle，签名由 Google 管理）。
- [ ] versionCode 未被使用过。
- [ ] 在 Play Console 的 Associated developer accounts 如实申报账号关系。

### 3.2 凭据与配置

- [ ] 服务账号 JSON key 只放后端（服务器或密钥库），不进 git、不进前端、不进插件。
- [ ] 新增配置沿用 `src/config.py:110-162` 的"环境变量优先、YAML 兜底"模式；不要重写 `config/secrets.yaml.example` 的现有内容（其中注释已乱码），只追加字段。
- [ ] 依赖：`requirements.txt` 增加 `google-api-python-client`；`google-auth` 已有；如需代表用户操作再加 `google-auth-oauthlib`。全部锁定版本区间。
- [ ] OAuth scope：`https://www.googleapis.com/auth/androidpublisher`。
- [ ] 确认配额：https://developers.google.com/android-publisher/quotas
- [ ] 后台所在机器能出网访问 googleapis.com；大包上传设置超时与重试策略。

### 3.3 验证前置

- [ ] 用测试账号或沙箱应用跑通一次只读调用，确认权限足够。
- [ ] 再跑通一次完整 edits 流程：`edits.insert` → `edits.bundles.upload` → `edits.tracks.update` → `edits.commit`。
- [ ] 记录并归类典型错误：401/403 "The caller does not have permission"（服务账号权限不足）、包名不存在（404）、versionCode 重复（400）。

---

## 4. 分阶段实施

### 阶段 0：地基（不碰 Google）

目标：让任务能被推进、能被审批、能被追溯。

改动：

- `src/models/review.py`：扩展 `REVIEW_TASK_STATUSES`（新增 `awaiting_approval` / `running` / `cancelled`）；新增 `ReviewStep`、`ReviewApproval`、`ReviewAudit`、`ReviewSession`；新增任务级与步骤级转移矩阵及 `validate_task_transition` / `validate_step_transition`。
- `src/store/db.py`：新增 `review_step`、`review_approval`、`review_audit`、`review_session` 四张表；给 `review_task` 补列（`idempotency_key`、`package_name`、`version_code`、`target_track`、`artifact_sha256`）；新增 `update_review_task`（状态变化走转移矩阵）、步骤 CRUD、审批 CRUD（一次性裁决）、审计追加（无更新/删除方法）、会话 CRUD；迁移沿用现有 `_ensure_column` 模式。
- `src/web/review_workflow.py`：状态转移守卫（非法转移抛错并写审计）、幂等键、审批校验（哈希绑定）。
- `src/web/routes/review.py`、`src/web/routes/review_pages.py`：步骤、审批、审计端点与页面；会话鉴权替换静态 key 登录。
- `src/web/review_auth.py`（新增）：会话创建/解析/吊销、登录失败限流、操作人标识清洗。
- 测试：新增 `tests/unit/test_review_state_machine.py`、`tests/unit/test_review_publish_service.py`、`tests/integration/test_review_publish_api.py`；扩展 `tests/integration/test_review_workflow_api.py`（会话鉴权）。除 `test_review_store.py` 里"未知状态"样本由 `running` 改为 `done` 外，旧断言全部保持不变。

阶段 0 实施中追加的收紧（超出原计划，已实现并有测试）：

- 审批请求先校验任务能否进入 `awaiting_approval`，失败时不留下孤儿审批行。
- 任务进入终态（`completed` / `cancelled`）后不再接受任何审批裁决。
- 步骤 `attempt` 只在真正进入 `running` 时递增，同状态重复上报不计数。
- 审计 `request_id` 由 HTTP 层填充（沿用 `X-Request-ID`，否则生成），不再是恒为 NULL 的列。

### 阶段 0.5：VPS 来源改为项目数据（2026-12-06）

阶段 0 推送后重做的一项改动：VPS 不再手工录入，改为读取项目表里的 VPS 列。

- `src/sheets/parser.py`、`src/sheets/repo.py`：新增 `VPS_INFO_CANDIDATES`（`VPS虚拟机信息` / `VPS信息` / `vps_info` 等），识别为 `recognized_as="vps_info"`。
- `src/web/routes/pages.py`：冷启动 `_hydrate_from_store` 同样识别 `vps_info`。**这是必须的一步**：屏蔽和锁定都挂在 `recognized_as` 上，冷启动不认就会让凭据在重启后明文出现在页面和接口里（已用探针复现，并补了回归测试）。
- `src/web/cache.py`：`SECRET_RECOGNIZED_AS = {"vps_info"}`，该列的值不渲染、不进接口响应；**可编辑**（不在 `LOCKED_RECOGNIZED_AS` 里，锁定集合只挡 `project_id`）。
- `src/web/routes/api.py`、`src/web/templates/partials/_field_row.html`：该列的值只回"已配置 / 未配置"，原值不进接口响应、不进 DOM 属性（`data-original` 留空）。
- `src/web/routes/api.py`：新增 `GET /api/projects/{id}/fields/{field_id}/raw`——只对敏感字段返回原值，供页面"显示/编辑"按需取用；写入路径（200 与 409）的响应同样屏蔽。
- `src/web/static/js/inline-edit.js`：敏感单元格点开时先调上面的接口取原值，存进 textarea；保存成功或失败后显示都回到"已配置 / 未配置"，原值不留在 DOM 里。
- `src/web/review_workflow.py`：`configure_vps` 抛 410；`start_task` 要求项目恰好有一个已配置的 `vps_info` 字段，`vps_id` 由 `项目:列名:列号` 派生（不含行号，避免表内插行让历史任务引用失效）；写入 `review_vps` 的记录 `host` 留空，凭据不复制进该表。
- `src/web/routes/review.py`：`POST /api/review/vps` 返回 410；`_vps_json` 不再返回 `host`。
- `src/web/templates/review_workflow.html`：删除 VPS 表单，只显示是否已配置。
- 测试：新增 `tests/unit/test_vps_info_redaction.py`（识别、冷启动、接口、页面、写入锁定）；更新提审 API/页面测试与 prepare 服务测试。

运维影响（部署前必须确认）：创建提审准备任务现在要求项目表里存在已填写的 VPS 列，否则返回 409 `project must have exactly one configured VPS`；网页端与 Telegram `/review_prepare` 都受影响。

验收：

- 非法转移全部被拒绝（转移矩阵全覆盖单测）。
- 同幂等键重复创建返回同一任务。
- 审批后改动 `artifact_sha256` 或 `request_payload_hash` → 审批失效，任务保持 `awaiting_approval`。
- 审计只追加（没有更新/删除接口，测试断言行数只增）。
- 现有 review 测试与全量回归通过。

阶段 0 结果（2026-12-05）：提审相关 104 项通过；全量 6 failed / 652 passed，与基线（同一分支提交 `35a75ed`，6 failed / 590 passed）失败项完全相同，净增 62 项通过，无新增失败。

### 阶段 1：只读 API 接入（已否决，不实施）

> 属已否决的官方 API 路线，保留仅作记录。

目标：确认凭据与权限正确，不产生任何写操作。

改动：

- 新增 `src/play_api/`：服务账号凭据加载、scope、超时、错误映射（401/403/404/429/5xx）。
- `src/config.py` 与 `config/secrets.yaml.example`：新增 Play 账号配置（account_id、developer_id、服务账号 JSON 路径、包名映射）。
- 只读能力：账号下应用列表、track 状态、现有版本；页面展示"Play 侧现状 vs 本地项目"对照。

验收：mock 契约测试通过；测试账号完成一次真实只读调用；错误映射单测覆盖 401/403/404。

### 阶段 2：写入 API + 审批闸门（已否决，不实施）

> 属已否决的官方 API 路线，保留仅作记录。审批闸门本身仍然有效：提交审核前的人工审批不变。

目标：API 完成上传与提交，高风险步骤先审批。

改动：

- edits 流程适配器（insert / bundles.upload / listings / images / details / tracks.update / commit）。
- 步骤执行器（worker）：按 1.4 的顺序推进，遇高风险步骤转 `awaiting_approval`。
- 审批闸门：审批通过且哈希未变才继续；`commit` 不自动重放。
- 每次调用写审计。

验收：

- mock 契约测试 + 测试账号端到端一次完整发布。
- 失败注入：超时、403、versionCode 重复、edit 过期，任务都能落到明确状态并留审计。
- `commit` 在网络不确定时转 `waiting_human`，不重复提交。

### 阶段 3：人工兜底入口

目标：自动化覆盖不到的操作变成"待办 + 人工回填"。创建应用、政策表单、身份/支付/税务、特殊声明仍然完全人工，不做浏览器驱动。

改动：

- `human_console` 步骤生成待办清单：创建应用、政策表单、身份/支付/税务、特殊声明。
- 后台提供回填入口，记录人工完成的证据（备注或人工上传的截图路径）。
- 除项目 VPS 浏览器内的 Play Console 上传外，不写任何 CDP / WebDriver / DOM 驱动代码；不导入 cookie；不自动接受协议。

验收：待办生成与回填链路单测；人工回填后任务能继续推进；浏览器自动化实现只出现在提审自动化模块里，且不导入 cookie、不自动接受协议。

### 阶段 4：机器人命令扩展

目标：机器人可发起、可查询、可受限审批。

改动：

- `src/bot/commands.py`：新增 `/review_approve <task_id> <step>`、`/review_cancel <task_id>`；保留 `/review_prepare`、`/review_status`。
- 审批仅限管理员私聊与内部管理群；回复不含凭据、不含 VPS host。
- 审计记录 Telegram user id。

验收：权限单测（客户群不能审批、不能查询别的项目的任务）；审批与取消都写审计。

### 阶段 5：文档与运维

目标：可运维、可交接。

改动：

- README：前置条件、状态含义、审批流程、故障处理。
- `config/secrets.yaml.example` 追加字段（不重写现有内容）。
- `deploy/scripts/setup.sh` 与 `deploy/scripts/backup.sh`：纳入新表与新配置。
- 迁移说明：老库如何补列、如何回滚。

验收：按文档能从零跑通一次测试账号发布。

---

## 5. 文件级改造清单

| 文件 | 改动 |
|---|---|
| `src/models/review.py` | 扩展状态集合；新增步骤、审批、审计模型 |
| `src/store/db.py` | 新增三张表与 `review_task` 补列；新增更新、步骤、审批、审计方法 |
| `src/web/review_workflow.py` | 状态转移守卫、幂等键、审批校验 |
| `src/web/routes/review.py` | 步骤 / 审批 / 审计端点 |
| `src/web/routes/review_pages.py` | 会话鉴权；审批与审计页面 |
| `src/bot/commands.py` | `/review_approve`、`/review_cancel` |
| `src/config.py` | Play 账号配置（env 优先） |
| `src/play_api/`（新增） | 服务账号客户端、错误映射、edits 适配器（**已否决，不实施**） |
| `requirements.txt` | `google-api-python-client`（必要时 `google-auth-oauthlib`）（**已否决，不实施**） |
| `tests/unit/test_review_store.py` 等 | 状态机、审批、审计、幂等的单测与集成测试 |

当前实现（2026-12-08，**未提交、未推送**）：

| 文件 | 作用 |
|---|---|
| `src/review/vps_report.py` | 一次性 HMAC 令牌（TTL 1800s，时钟偏差容忍 120s）+ 进程内回执登记处 |
| `src/review/remote_desktop.py` | Playwright 驱动 kuniaovps 远程桌面：开桌面、按像素判断控制台、逐字符敲命令 |
| `src/review/worker.py` | 串行领取任务、6 步推进、canary 自检、校验、失败落 `failed` |
| `src/web/routes/review_vps_report.py` | `POST /api/review/vps-canary/{task_id}`、`POST /api/review/vps-report/{task_id}` |
| `src/config.py` | `review_worker_enabled`（默认 false）、`review_callback_base_url`、`review_vps_report_secret` |
| `src/scheduler/jobs.py` | `add_review_worker_job`（每 60 秒，`max_instances=1`） |
| `requirements.txt` | `playwright`、`Pillow` |
| `deploy/nginx/*.conf` | `location /api/review/vps-` 段 `auth_basic off`（**部署时需手动同步到服务器**） |

---

## 6. 风险

- **政策不确定**：Play Console 浏览器自动化没有官方明确许可或禁止的条文。2026-12-08 起浏览器自动化已采用，但范围严格限定：只驱动项目 VPS 的远程桌面与其中的 PowerShell；Play Console 上传仍为人工；不碰 Google 账号、密码、MFA、cookie。提交审核前的人工审批闸门保留。
- **账号关联**：如实申报账号关系；每个账号各自合规；不共用签名密钥、支付资料、身份验证文件。不要把"脚本跑在 VPS 上"当成规避关联的手段。
- **重复提交**：`commit` 不自动重放；网络不确定时转人工确认。（`commit` 属已否决的 API 路线；当前实现是失败落 `failed` 不自动重试。）
- **凭据泄漏**：服务账号 key 只在后端；审计与日志不记录令牌、密钥、cookie。（当前实现里对应的是回执令牌密钥 `review_vps_report_secret`，同样只放后端。）
- **测试基线**：已实测确认。分支提交 `35a75ed`（阶段 0 改动前）为 6 failed / 590 passed；阶段 0 改动后为 6 failed / 652 passed。6 项失败（`tests/test_bot_service.py` 2 项、`tests/test_refresher_diff.py` 4 项）在两侧完全相同，与提审模块无关，属于既有问题。`final-fix-report.md` 里的 583 passed 是更早的数字。

---

## 7. 总验收清单

- [ ] 状态机：非法转移全部被拒绝；任务可被推进到终态。
- [ ] 幂等：同键重复创建不产生新任务；`commit` 不自动重放。
- [ ] 审批：高风险动作无审批不执行；产物或请求体变化后审批失效；`decided_by` 可追溯到具体操作人。
- [ ] 审计：状态转移、API 调用、审批决定都有记录，且只追加。
- [ ] 凭据：服务账号 key 不出现在代码库、前端、日志、审计中。（当前对应回执令牌密钥。）
- [ ] API：测试账号完成一次完整 edits 流程；失败场景都有明确状态与审计。**（官方 API 路线，已否决，不实施）**
- [ ] 人工兜底：待办清单与回填可用；代码库内的浏览器自动化只出现在 `src/review/`（远程桌面 + PowerShell 下载校验），不导入 cookie、不自动接受协议；Play Console 上传自动化**尚未实现**。
- [ ] 机器人：客户群不能审批、不能跨项目查询；审批与取消写审计。
- [ ] 文档与运维：按 README 能从零跑通；备份脚本覆盖新表。

---

## 8. 方向变更（2026-12-07，用户明确决定）

用户推翻"不碰浏览器自动化"的约束，需求改为：**自动打开浏览器访问项目 VPS 的远程桌面，并在远程桌面内的浏览器里下载该项目的 AAB**。

已告知用户、用户明确接受后继续的风险：

- 自动化操作远程桌面服务商（kuniaovps 分享链接）的页面及其中的浏览器，可能违反其服务条款；涉及 Play Console 的自动化另有政策不确定性。
- 远程桌面里的浏览器是嵌套浏览器，只能靠注入鼠标键盘驱动，稳定性差。VPS 若有 SSH，直接在 VPS 上下载会稳得多。**（实测结论见 §8.1：SSH 不可行，但在 VPS 内用 PowerShell + curl 下载同样稳，且不需要嵌套浏览器。）**
- 分享链接带 key 与访问密码且会过期；自动访问意味着自动填写访问密码。
- **2026-12-08 明确的边界**：允许在项目 VPS 的浏览器内驱动 Play Console 上传；其余「明确不做」原样保留（不填 Google 账号密码与 MFA、不导入转发 cookie、不调私有 RPC、不自动接受协议、不用代理或指纹隔离规避关联判定、账号关系如实申报）。Play Console 上传自动化**尚未实现**，当前上传仍为人工；已验证的只有远程桌面 + PowerShell 下载校验这条链路。
- 产物下载地址用户选择"完全公开"：未上架的包体可被任何人下载。

阻塞项：下载地址目前拿不到。`POST /api/projects/{id}/refresh-hash` 只返回 `appid_canonical` / `hash_key` / `jks_sha256` / `jks_size` / `main_activity`（`src/web/routes/api.py:428-435`），`properties` 只取 `keyhash` / `hashKey`（`api.py:376-377`）。需要 gp-packer-server 增加返回下载地址的接口；在此之前可用项目表的 `artifact_url` 列（已实现识别）手工填写。**（已解除，见 §8.1。）**

已实现但当前无用的部分：`src/web/artifact_staging.py` 与 `src/config.py` 里 7 个 `artifact_*` 字段——它们假设 VPS 上有可调用的 HTTP 文件服务，而该服务不存在。**2026-12-07 已清理**（连同 `tests/unit/test_artifact_staging.py`）。`requirements.txt` 的 `httpx` **保留**：它被 `src/gp_packer.py`、`src/store_checker.py`、`src/store_checker_ios.py` 直接 import，是真依赖，不是这条死代码的一部分。

### 8.1 实测结论（2026-12-07 晚）

在远程桌面里直接实测，机器是当时打开的那台（分享链接 `remote/3028`，`151.240.126.254`）：

- **SSH 不可行**：VPS 是 Windows 10，没有 `sshd` 服务（只有 `ssh-agent` 客户端组件和 `ssh.exe`），22 端口未监听；实际监听 `135,139,445,3389,5040,5357,5985,47001,49664–49676`。从本机连 22 / 3389 / 5985 全部不通，`vps_info` 里也只有分享链接和访问密码，没有 Windows 登录密码。
- **远程执行命令可行**：先点一下远程画布拿焦点，再 `Win+R` → `powershell` → 回车，就是**管理员权限**的 PowerShell，敲命令执行稳定。（此前 `Ctrl+L` 两次失败是焦点没落到画布上，不是注入不工作。）
- **VPS 内直接下载已跑通**：`curl.exe` 把 AAB 下到 `C:\Users\Administrator\Downloads\kl-1090-release(5).aab`，退出码 0，62,888,446 字节，与服务器 `Content-Length` 一致，约 1–2 分钟。出网走代理（`gp.theluckypatti.com` 解析到 `198.18.0.237` fake-ip）。
- **因此流程简化**：不再需要"文件中转站 + 本机下载 + 上传 + 画布坐标点击"，也不需要在嵌套浏览器里下载。新流程：本机脚本取 `vps_info` 与 AAB 链接 → 打开分享链接（访问密码由人输入）→ 注入按键开管理员 PowerShell → `curl` 下载到本地目录 → 人工在 Play Console 上传，提交审核留给人。
- **`vps_info` 解析器与有效期徽章已推到发布分支**（`a8f931d`、`5ed5e4e`；后者是否已部署以服务器 `git log` 为准）：`src/web/vps_info.py` 按已知标签切分，`链接有效期至` 按北京时间（+08:00）解析并比较绝对时刻（服务跑 UTC 也不会把过期链接当成有效）；详情页徽章只回状态与文案，链接、`key`、密码、到期时刻都不进 DOM。

尚未验证（下一步要做的）：

- AAB 的 SHA256 未与权威值比对；清单里的包名 `com.gnvqquest.questgame` 与 Play Console 应用的对应关系由人工在控制台确认；`remote/3028` 是否就是 kl-1090 的 VPS 也没法从本地数据核对。

已验证（2026-12-07 晚，用户实测）：

- **Play Console 文件对话框可以直接选 VPS 上的本地路径**：`C:\Users\Administrator\Downloads\kl-1090-release(5).aab`，上传后解析成功。原先"要靠文件中转站把包搬进 VPS"的整套方案可以彻底放弃。

待定项：

- 本机自动化脚本还没写，需要部署站点地址与鉴权方式。

已定并实现（2026-12-07 晚，用户拍板）：

- **分享链接已过期时，建提审准备任务直接 409**（`src/web/review_workflow.py`）。只拦"明确已过期"；没写有效期（未知）和单元格不完整都不拦，由详情页徽章提示。异常信息不回显单元格内容。
- **静态资源 `Cache-Control: no-cache, must-revalidate`**（`src/web/app.py` 的 `NoCacheStaticFiles`）：新增或改名的 JS 模块不再被旧缓存挡住。
- **清理死代码**：`src/web/artifact_staging.py`、`src/config.py` 的 7 个 `artifact_*` 字段、`tests/unit/test_artifact_staging.py`（`httpx` 保留，见上）。
- **修掉 6 项长期失败的基线测试**：`tests/test_bot_service.py` 两项与 `tests/test_refresher_diff.py` 四项都是**测试过时**——前者还在断言 PTB 自带的 `updater.start_polling()`（早已改成自有 polling 循环），后者还在断言 refresher 内联的 hydrate 逻辑（早已迁到 `Store.hydrate_project_state`）。测试已改成断言当前设计，其中 hydrate 几项改用真 Store，避免"转发一次就把断言绕过去"。

### 8.2 方向再变更与实现（2026-12-08，用户明确决定）

**官方 Play Developer API 路线被否决**，理由是多账号关联风险更高，且 Google API Usage Instructions 禁止用 API 做"替别人上传发布"的服务。改为 VPS + 浏览器自动化。

用户拍板的四个选择：

1. Play Console 上传**先留人工**，自动化到校验为止。
2. worker **串行**，一次只跑一个任务。
3. 用户**自己去 Play Console 的 Associated developer accounts 如实申报账号关系**（只能人工做）。
4. 结果用 **VPS 上的 `curl` POST 回后台**，不读屏、不 OCR。

配套边界：自动化**永不碰 Google 登录**（不填账号密码与 MFA、不导 cookie）；VPS 浏览器保持长期登录（频繁重登更像异常）。

探针结论（v1–v7，全部跑完）：headless Chromium 能驱动 kuniaovps 网页远程桌面，地基成立。

- 画布 1600×1024，是 **2D 上下文**（不是 WebGL）→ 不需要 GPU 参数、不需要 Xvfb。**仅在 Windows 本机验证，Ubuntu 服务器未实测。**
- 操作必须发生在**第二个标签页**：输完访问密码落到控制面板页，点「进入远程」新开标签页，画布在那儿；守在控制面板页等画布会 60 秒超时。
- 可靠配方：填访问密码 → 点「进入远程」抓新标签页 → 等画布且页面文字不再有「唤醒中/正在连接」→ 截图按像素找 PowerShell 深蓝底 `#012456` 判断控制台在不在 → 不在才点任务栏图标（桌面矩形相对坐标 `(0.0775, 0.9795)`）→ 点深蓝像素质心拿焦点 → `Ctrl+Space` 关输入法 → 逐字符敲（`delay=120`）→ 回车。
- 五个坑（全部实测）：① VPS 上微软拼音在中文模式会吃掉带 Shift 字符之后的字母，回车也被吞，`Ctrl+Space` 能关且跨会话保持；② `Ctrl+Space` 是**双向开关**，不能盲按；③ 剪贴板粘贴不可用（客户端不桥接浏览器剪贴板，两次 `Ctrl+V` 都贴不进去）；④ 控制台已开着且是活动窗口时点它的任务栏图标 = **最小化**；⑤ 桌面几何会变（出现过黑边缩放），坐标必须每次从截图重新量。
- 控制台检测阈值：深蓝像素占比 `< 0.05` 视为没开（实测开着约 0.14–0.76，最小化 0.00；阈值设 0.15 会误判）。
- VPS 能直连后台域名（返回 401，是 nginx Basic Auth，不是应用）。
- 远程页与控制面板页全程有 401/404/403 console 报错，未挡住任何一步，判定非致命但**未逐个查证**。

canary 自检（解决 `Ctrl+Space` 双向开关）：先敲一条只带令牌的 curl，收到回执才继续；收不到就按一次 `Ctrl+Space` 再试，三次尝试覆盖输入法开/关两种状态。

领取规则：任务 `waiting_human` 且**零步骤**，且同项目没有别的任务已经开过工（防重复任务把同一台 VPS 跑好几遍）；按创建时间从旧到新；失败落 `failed` 不自动重试。

回传接口：一次性 HMAC 令牌（`<issued_at>.<base64url(HMAC-SHA256(secret, "task_id|kind|issued_at"))>`，TTL 1800s，时钟偏差容忍 120s），令牌只在 `X-Vps-Report-Token` 请求头里读；令牌无效、已用过、任务不存在回**同一句** `invalid vps report token`；响应体只有 `{"ok": true}`；令牌不进日志、审计、响应体。

配置项（`config/secrets.yaml` 或同名环境变量）：`review_worker_enabled`（**默认 false**）、`review_callback_base_url`、`review_vps_report_secret`。缺密钥或回调地址时 worker 不启动。

部署前置（Agent 无法部署，需人工执行）：

- `deploy/scripts/deploy.sh` **不同步** `deploy/nginx/*.conf` 模板：`location /api/review/vps-` 的 `auth_basic off` 段要**手动**加到 `/etc/nginx/sites-available/checkgprobot`，否则 VPS 的 curl 被 Basic Auth 挡在门外，canary 永远回不来。
- `deploy.sh` 会在 `/root/.cache/ms-playwright` 不存在时 `playwright install --with-deps chromium`。
- 启用前先在 `/review` 清掉不想跑的积压任务：worker 会按创建时间从旧到新逐个跑掉 `waiting_human` 零步骤任务。

未完成 / 未验证：

- **Ubuntu 服务器上的 headless 未实测**（只在 Windows 本机验证过）。
- **Play Console 上传自动化尚未实现**，当前上传仍为人工。
- 本节所述代码**未提交、未推送**；服务器仍跑旧版本，worker 默认关闭。
