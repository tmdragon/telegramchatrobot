# 项目状态跟着流程自动改（2026-12-08）

> 本轮只做本机实现与验证，**未部署生产、未推送远端、未改服务器任何配置**。

## 1. 两条自动改状态的路径

| 触发 | 写成 | 代码位置 |
|---|---|---|
| 通知接口把项目信息消息**发到客户群之后** | `对方验收中` | `src/web/notify_service.py`（`dispatch_notify` 尾部 → `_mark_client_review`） |
| 提审 worker **领取任务**（= 开始提审） | `复审中` | `src/review/worker.py`（`run_once` 领取后 → `_mark_review_started`），接线在 `src/main.py` |

写入统一走 `src/web/status_writer.py:set_project_status()`。

## 2. 状态实际存在哪里、怎么写

- **位置**：Google Sheets 项目列表里的「状态」列。列由 `HeaderDetector` 按表头识别
  （候选：`状态` / `当前状态` / `项目状态` / `Status` / `status`，见 `src/sheets/parser.py`），
  快照里该单元格的 `recognized_as == "status"`，带 `row_index` / `column_index`。
  后台页面读的是内存缓存 `ProjectCache`（由 `BackgroundRefresher` 从表格拉取），
  改状态时也是写回同一张表 —— **表格是唯一真相源**，SQLite 只存历史与快照。
- **写入方式**：`SheetRepo.update_cell(spreadsheet_id, worksheet_name, row, col, value)`
  —— gspread 写一格后**重读校验**，不一致抛 `WriteVerificationError`；调用必须包在
  `asyncio.to_thread` 里（同步阻塞 IO）。这跟后台内联编辑
  （`PUT /api/projects/{id}/fields/{field_id}`）是同一条路径。
- **取值**：13 个，以 Google Sheets 状态下拉为准 —— 对方下单 / 我方制作中 / 对方验收中 /
  返工中 / 等待AAB包 / 等待提审 / 提审中 / 一审通过 / 一审打回 / 复审中 / 我方重做中 /
  已发布 / 已下架。写入必须用下拉里的原文（表上有数据验证），它们各自归一到
  `src/models/status.py` 的 13 个 `StatusCode`（有单测锁住）。
- **多表**：一个项目可能跨多张表；优先写第一个配置的（master）表——跟商店监测写
  「已上架」是同一张表；找不到就退到第一张带状态列的表。

## 3. 写完之后还做了什么

1. `cache.update_field_value(...)` 同步内存视图；
2. `store.record_status(project_id, code, now)` 记 `status_history`；
3. 就地更新 `project.status` / `status_raw` / `status_changed_at`（`PUBLISHED` 时补 `published_at`）。

**不触发播报**：不调 `refresher.note_status_change()`、也不进待播队列。通知接口本来就
已经给客户群发过消息了，再播一条状态变更只是噪音；而状态是就地改 cache 里那个 Project
对象同步的，`BackgroundRefresher._previous` 持有的是同一个对象，所以下一次 refresh 不会
把这次变化再当成「新变化」播出去。

> 如果你希望状态改动**也**播报到客户群，说一声——在 `set_project_status` 成功后加一次
> `refresher.note_status_change(project)` 即可（代价是客户群会多收到一条状态变更消息）。

## 4. 失败时的降级行为

写状态是**附加动作**，任何失败都不能连累主流程：

| 失败 | 通知接口 | 提审 worker |
|---|---|---|
| 表格写失败 / 写后校验不一致 / 找不到状态列 / 项目不在快照 / sheet_repo 没配 | 仍回 `200`，客户群消息已发出；`status_updated=false` | 任务照常推进 |
| 告警通道本身失败 | 仍回 `200`（只记日志） | 任务照常推进 |

失败一律：记 warning 日志 + 走现有告警通道发管理员群
（`src/web/notify_alerts.py:alert_status_write_failed`，管理群优先、回退管理员私聊、
带去重；文案 `src/bot/notify_templates.py:render_status_write_alert`）。

**已经是目标状态时直接跳过**，不写表格（省一次写配额，Google Sheets 每分钟 60 次写）。

## 5. 异常路径不改状态

匹配不到项目（404）、项目没有关联群（404）、AD 信息冲突（409）、Telegram 发送失败（502）、
去重命中（`deduped=true`，这轮没发消息）——这些路径本来就不发客户群消息，所以**不改状态**。
一个项目关联多个群时，状态也**只写一次**（在全部群发完之后）。

## 6. 「开始提审」选的是哪一步

代码里**没有任何地方写「提审中」**，所以这不是「把已有的一步改掉」，而是新增一个触发点。
候选有三个，选了第三个：

| 候选 | 为什么没选 / 为什么选 |
|---|---|
| `POST /api/review/tasks` → `ReviewWorkflow.start_task()`（`src/web/review_workflow.py:55`） | 任务建好后状态是 `waiting_human`「等待人工」——**登记 ≠ 开始**（2026-12-08 起创建后由 worker 自动领取，但排队期间还没开始跑） |
| bot `/review_prepare`（`src/bot/commands.py:329`） | 同上，只是另一个入口 |
| **worker 领取任务**（`ReviewWorker.run_once()` → `_pick_task()`，`src/review/worker.py`） | **选它**：这是自动化真正开始跑提审流程的时刻，且是 web / telegram 两种来源的唯一汇合点；串行、每个任务只触发一次（领过的任务有步骤，不会被再领） |

钩子放在 `plan_steps` **之前**：万一进程在写状态之后崩了，任务还没有步骤，下一轮会被重新
领取，状态也就补上了（已是对应状态时跳过，不会重复写）。

## 6.1 创建后自动领取（2026-12-08 追加）

页面「启动提审准备任务」原来写着「把项目编号或任务 ID 发给 Agent，Agent 认领后执行」。
按用户要求改成**不需要 AI 介入**：点「创建任务」后由后台 worker 自动领取执行。

原来的领取规则是「`waiting_human` 且零步骤，且**同项目没有别的任务已经开过工**」——
后半个条件会把一个项目**永久**挡住：只要该项目有任何一条带步骤的任务（哪怕早已跑完、
停在人工上传，或者失败了），之后在这个页面为同一项目创建的任务永远不会被领取。
改成：

- `REVIEW_TASK_IN_FLIGHT_STATUSES = {preparing, running, awaiting_build, awaiting_approval}`
  —— 只有「正在跑」的任务才挡路；历史任务（`waiting_human` 带步骤 / `failed` / `cancelled`）不挡。
- 创建侧幂等：同项目已有「排队中」（零步骤 + `waiting_human`）的任务时，`start_task` 直接
  复用它，不再堆一串重复任务（页面重复点「创建任务」也只会有一条）。
- 创建侧拒绝并发：同项目已有任务在跑时，`start_task` 回 `409 project already has a review task in progress`
  —— 不把同一台 VPS 排两遍。

页面文案同步改成「后台自动领取并按步骤执行，不需要把项目编号或任务 ID 发给任何人」，
并如实写明仍然要人做的只有 Play Console 上传与提交审核；远程桌面的分享链接与访问密码由
后台从项目表「VPS虚拟机信息」列读取（`src/web/vps_info.py:parse_vps_info`），**不需要人工输入**。

## 7. 测试

- `tests/unit/test_status_writer.py`：写入 / 跳过 / 各种失败不抛 / 优先 master 表 / 下拉取值与枚举对齐。
- `tests/integration/test_notify_status_write.py`：通知成功写一次（多群也一次）、写失败仍 200
  且告警、告警失败仍 200、匹配不到 / AD 冲突 / 发送失败 / 去重 / 无群都不改状态。
- `tests/unit/test_review_worker.py`：开始提审只触发一次、写失败不连累任务、没任务不触发；
  创建幂等、在跑时拒绝、历史任务不挡路。
- `tests/integration/test_review_page_task_autoclaim.py`：从页面表单创建的任务被 worker 自动领取
  并推进到 `upload_to_play_console = blocked_human`（stub，不连真实 VPS、不发真实消息）。
- `tests/integration/test_review_workflow_page.py`：页面文案不再出现「发给 Agent」。
