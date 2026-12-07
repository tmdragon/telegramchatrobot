# gp-packer-server App ID 变更通知

> 我们后台**创建项目成功**之后，自动给对方（gp-packer-server）发一条
> 「App ID 变更通知」，告诉对方这个 appid 在我们这边建好了。
> 对方只把通知记进审计日志（`receive_notification`），**不会**改 app，也不会向外发 webhook。

对方接口见《打包构建接口.md》§ `POST /api/v1/notifications`。

---

## 1. 触发点

**唯一入口**：Web 后台「新增项目」表单 → `POST /api/projects`
（`src/web/routes/api.py::post_project`）。

流程与成功判定点：

| 步 | 动作 | 失败怎么办 |
|---|---|---|
| 1 | 校验 project_id 唯一（cache + sheet 扫一遍） | `409`，不创建 |
| 2 | **在 master spreadsheet append 新行** | `502`，不创建 |
| **2.5** | **→ 在这里发通知**（sheet 写入已成功，项目已存在） | 只记录 + 告警，**不影响创建** |
| 3 | 可选：在 mapping sheet upsert 群映射 | 只记日志，不回滚 |
| 4 | 重新拉整张 sheet 刷新 cache | 只记日志，不回滚 |
| 5 | 返回新项目 id（含 `gp_notify` 字段） | — |

**成功判定点 = 第 2 步 sheet 写入成功**。项目创建成功是既成事实，
所以通知发不出去**不回滚、不阻塞、不改创建接口的返回码**。

通知在**后台任务**里跑（`asyncio.create_task`），HTTP 请求不等它。

> 没有别的建项目入口：机器人命令里没有、也没有 CLI 建项目的命令；
> `SheetRepo.append_row` 全仓库只有这一处调用。

## 2. 请求

```http
POST {gp_packer_base_url}/api/v1/notifications
Authorization: Bearer <gp_packer_token>
Content-Type: application/json
```

```json
{
  "appid": "MZ-M60007",
  "type": "created",
  "kvs": {
    "project_name": "Tower up up",
    "package_name": "com.gggame.towerupup.game1"
  },
  "message": "checkGPRobot 后台创建项目 MZ-M60007"
}
```

| 字段 | 我们的取值 |
|---|---|
| `appid` | **项目编号原样**（`项目编号` 列）。见 §3 |
| `type` | 固定 `created`（本次是创建项目；改/删项目对应 `modified` / `deleted`） |
| `kvs` | 按配置挑字段（默认 `project_name` + `package_name`，跳过空值；一个都没有就 `{}`） |
| `message` | 模板文本，`{project_id}` 会被替换；默认 `checkGPRobot 后台创建项目 {project_id}` |

对方响应：

| HTTP | 含义 | 我们的处理 |
|---|---|---|
| `204` | 已记进对方审计日志 | 记 `success=1`，结束 |
| `400` | 请求体不合法 | 不重试，记 `success=0` + 告警 |
| `401/403/410` | token 无效 / 被撤销 / **没有 notifications 授权** | 不重试，记 `success=0` + 告警 |
| `413` | 请求体超 64 KiB | 不重试（我们本地也会先拦一道） |
| `429` | 超过每 token 60 次/分钟 | **退避重试**：1s → 2s，共 3 次尝试 |

单次请求超时 10 秒。`429` / `5xx` / 网络错误会重试（最多 3 次尝试），
`4xx` 不重试（重试也不会变好）。

## 3. appid 映射

**我们的「项目编号」就是对方的 appid**，同一套命名空间
（对方示例 `MZ-M60007` / `BMW-730`，我们的是 `MZ-M60010` / `WW-001`）。

所以 `appid` 直接用项目编号原样，**不做转换**。

例外情况：gp-packer 上少数项目的 appid 带构建后缀
（`TTR-0680(6541B)`），而我们表里可能是 `TTR-0680(6514b)` —— 那是同一个项目的
不同构建后缀。归一化逻辑在 `src/gp_packer.py::resolve_canonical_appid`
（取哈希 / 拉构建时用）。**新建项目还没有构建后缀**，所以这里不归一化。

## 4. 失败处理（通知失败 ≠ 创建失败）

失败时做三件事，**绝不碰创建结果**：

1. 写 `gp_notify_log` 表（`src/store/gp_notify_log.py`）：
   `id / project_id / appid / type / payload / success / http_status / error / sent_at`
2. 告警管理员群（复用通知接口那套管理员群通道，`src/web/notify_alerts.py`）：
   「⚠️ gp-packer 通知发送失败」+ 项目编号 + 错误 + 排查提示
3. 打 error 日志

告警本身也走去重（10 分钟窗口），不会把管理群刷爆。

## 5. 配置

在 `config/secrets.yaml`（生产是 `/etc/checkgprobot/secrets.yaml`）：

```yaml
gp_packer_token: "<对方发的 Bearer token>"     # 复用取签名材料那把
gp_packer_base_url: "https://gp.theluckypatti.com"
gp_packer_notify_enabled: true
gp_packer_notify_kvs_fields:
  - project_name
  - package_name
gp_packer_notify_message: "checkGPRobot 后台创建项目 {project_id}"
```

环境变量：`CHECKGPROBOT_GP_PACKER_TOKEN`、`CHECKGPROBOT_GP_PACKER_BASE_URL`、
`CHECKGPROBOT_GP_PACKER_NOTIFY_ENABLED`、`CHECKGPROBOT_GP_PACKER_NOTIFY_MESSAGE`。

**token 从哪来**：对方（gp-packer-server 运营方）发放，64 位小写 hex，
服务端只存 sha256。生产服务器的 `/etc/checkgprobot/secrets.env` 里
**已经有一把** `CHECKGPROBOT_GP_PACKER_TOKEN`（取签名材料用的），
但**它有没有 `notifications` 授权需要跟对方确认** —— 没有的话对方会返回 403。

## 6. 本机验证（不碰生产）

```bash
cd D:\soft\checkGPRobot\.worktrees\notify-api
python scripts/verify_gp_notify.py            # 起本机 stub，跑完整链路
python scripts/verify_gp_notify.py --dry-run  # 只打印将要发送的请求体
```

脚本在本机起 stub HTTP server 当"对方"，把真实请求形状打出来
（path / 头 / 请求体），并演示"对方返回 403 时创建照样成功"。

自动化测试：`python -m pytest tests/test_gp_notify.py -v`（11 项）。

> ⚠️ **不要在验证时用真 token 打生产地址** —— 对方会把通知记进审计日志。
> 本机没有 `gp_packer_token`，通知默认会被跳过（记 info 日志）。
