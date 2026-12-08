# 项目通知接口（/api/v1/notify/project）

> 给外部服务器用的写接口：外部服务器调用一次，后台在项目列表里匹配到项目，
> 把 APK 下载地址和基础信息发到该项目的客户群（Telegram）。

配套只读接口见 [public-api.md](public-api.md)。两者的区别：

| | `/api/v1/projects/{id}`（查询） | `/api/v1/notify/project`（通知） |
|---|---|---|
| 副作用 | 无，只读 | **有**：会往客户群发消息；成功后把项目状态写成「对方验收中」（2026-12-08 起） |
| KEY | `public_api_key` | `notify_api_key`（独立一把） |
| 配置项为空时 | 路由不注册，外部访问 404 | 路由不注册，外部访问 404 |

---

## 1. 接口地址与方法

```
POST /api/v1/notify/project
Content-Type: application/json
```

完整地址：`http://<你的域名>/api/v1/notify/project`（本机直连是 `http://127.0.0.1:<ui_port>/api/v1/notify/project`）。

## 2. 鉴权

所有请求都要带 **KEY**。三种带法任选其一（顺序即优先级）：

```http
Authorization: Bearer <KEY>     # 推荐
X-API-Key: <KEY>                # 等价写法
POST /api/v1/notify/project?key=<KEY>   # 兜底(简单脚本)
```

- 服务端用常量时间比较（`hmac.compare_digest`），不会因响应时间差异泄露 KEY。
- **KEY 是独立于查询接口的另一把**（`notify_api_key`），因为通知会真的往客户群发消息，权限级别比只读查询高。
- 服务端没配置 `notify_api_key` 时，**整套通知路由不注册**，外部访问一律 404 —— 不会出现"忘了配还对外开着"。

| 情况 | HTTP | `detail` |
|---|---|---|
| 没带 KEY | `401` | `missing api key` |
| KEY 不对 | `401` | `invalid api key` |

## 3. 请求字段

> **对外契约：对方只需要给「项目编号」**。包名和广告信息**不需要对方传** ——
> 后台按项目编号在项目列表里定位到项目后，包名 / AD 信息一律从后台表里取。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `project_id` | string | **是** | 项目编号，如 `WW-001`。trim + 忽略大小写。**唯一的项目标识** |
| `apk_url` | string | **是** | APK 下载地址。原样出现在群里。表里没有这一列，只能由调用方给 |
| `machine_configured` | bool | 否 | 机器是否配置完成。表里没有这一列，只能由调用方给；不传显示 `— 未知` |
| `notify_id` | string | 否 | 调用方幂等键。用于重复投递去重（见 §6） |
| `note` | string | 否 | 附言，追加到消息末尾 |
| `package_name` | string | 否 | **兼容字段，不需要传**。传了只做一致性校验（指向别的项目 → `409`），不作为匹配依据，消息里的包名取后台的 |
| `ad_info` | string | 否 | **兼容字段，不需要传**。消息里的 AD 一律取后台的 `ADJUST KEY`；传了且与后台不一致 → `409`（见 §5.2） |

- `project_id` **必填**。只传 `package_name` → `400 project_id is required`。
- `apk_url` 传空字符串或纯空格 → `400 apk_url is required`。
- `machine_configured` 只接受 JSON 布尔 `true` / `false`；传字符串 `"true"` 会被 pydantic 拒绝（`422`）。
- 消息里的**包名**来自后台 `包名` 列；**AD 信息**来自后台 `ADJUST KEY` 列（唯一权威值）。

### 请求示例

```json
{
  "project_id": "WW-001",
  "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
  "machine_configured": true,
  "notify_id": "build-2026-12-07-001",
  "note": "第三版包"
}
```

老客户端如果还带着 `package_name` / `ad_info`，接口照样接受（见 §3 的兼容字段说明），
但消息里的包名和 AD 仍以后台表为准。

## 4. 项目匹配规则

后台拿请求里的**项目编号**去项目列表（内存缓存，来源是 Google Sheets）里定位项目。
**包名不参与匹配**（对外契约：对方只给项目编号）。

| 优先级 | 规则 | 命中方式（`matched_by`） |
|---|---|---|
| 1 | `project_id` 完全相等（trim + 忽略大小写） | `project_id_exact` |
| 2 | `project_id` 子串包含（唯一命中才接受） | `project_id_fuzzy` |

补充规则：

- **`project_id` 缺失或只有空格** → `400 project_id is required`。
- **两个标识同时给（对方多传了 `package_name`）且精确命中不同项目** → `409`，不猜。响应带两个候选编号，说明表里数据不一致。
- **模糊命中多个项目** → `409`，返回候选编号列表，让调用方改用完整编号重发。绝不擅自挑一个。
- **模糊命中唯一一个** → 接受，响应里 `matched_by` 会标明是哪种模糊匹配。
- **项目列表为空（服务刚启动还没拉到数据）** → `503 cache not ready`，稍后重试。
- 响应的 `project_id` 始终返回**表里的原始写法**（表里写 `WW-001`，你传 `ww-001`，响应还是 `WW-001`）。

## 5. 发送目标

- 目标群来自「项目群映射」表里**该项目所有启用（enabled=TRUE）的映射行**。
- 一个项目关联多个客户群时，**每个群发一条**（`chat_ids` 数组里能看到全部）。
- 该项目没有任何启用的客户群 → `404 no enabled customer group mapped for project <编号>`。这时消息**不会**被发到任何地方。
- 消息用 Telegram MarkdownV2 发送（跟系统其它播报一致）。

### 5.1 管理员群告警
有两种情况**不发客户群**，改为往**管理员群**（`scheduler.yaml` 的 `admin_broadcast_chats` 内部管理群；没配时回退到管理员私聊 `admin_chat_id`）发一条告警：

| 情况 | HTTP | 告警内容 |
|---|---|---|
| **匹配不到项目** | `404` | 「通知未匹配到项目」+ 编号/包名/APK 地址，提示人工核对项目列表 |
| **AD 信息冲突** | `409` | 「通知 AD 信息冲突 — 未发送客户群」+ 后台 AD 值 + 调用方传的值，提示技术排查 |

告警本身也走去重（同一条通知反复重试不会把管理群刷屏）。告警发送失败不影响接口本身的错误码 —— 调用方仍然能从 404 / 409 得知消息没落地。

## 5.2 AD 信息冲突的判定与处理

> 对外契约已把 `ad_info` 降级为**兼容字段**（对方不需要传，消息里的 AD 一律取后台值）。
> 下面这条规则只在调用方（老客户端）多传了 `ad_info` 时才触发 —— 属于保护机制。

**判定**：调用方传了 `ad_info`，且它与后台项目表里的 `ADJUST KEY` **不一致**（两边都非空，忽略大小写比较）就是冲突。

- 表里没有 `ADJUST KEY`（值为空）→ 不算冲突，用调用方传的值。
- 调用方没传 `ad_info` → 不算冲突。
- 只有大小写不同（如 `TK_ABC` vs `tk_abc`）→ **不算冲突**，视为同一个 key。

**处理**（用户已拍板）：

1. **以后台为准** —— 后台表里的 `ADJUST KEY` 是唯一权威值，发给客户群的消息永远用后台的值。
2. **不发送客户群** —— 这条通知不会出现在任何客户群里。
3. **只发管理员群** —— 告知技术排查调用方为什么传了不一样的 AD。

响应 `409`：

```json
{
  "detail": {
    "message": "ad_info conflict: not sent to customer groups",
    "project_id": "WW-001",
    "sheet_ad_info": "tk_abc123",
    "request_ad_info": "wrong_ad_key",
    "admin_alerted": true
  }
}
```

## 6. 重复通知处理

去重窗口默认 **600 秒**，可用 `notify_dedup_window_seconds` 调整。

- **去重键**：调用方给了 `notify_id` 就用 `notify_id`；没给则用请求内容指纹 —— `sha256(project_id | apk_url | ad_info | machine_configured)`。
- 同一去重键在窗口内**成功发过** → 本次**不再发群**，直接返回 `200`：

```json
{
  "ok": true,
  "deduped": true,
  "project_id": "WW-001",
  "matched_by": "project_id_exact",
  "chat_ids": ["-1001111111"],
  "sent": 0,
  "failed": 0,
  "detail": "duplicate notification skipped"
}
```

- 建议调用方**每次构建产出唯一 `notify_id`**（构建号 / 时间戳 / CI run id），这样重试和超时重发都不会刷屏。
- 发送成功的记录落 SQLite `notify_log` 表（含成功和失败），便于排查"为什么没发出去"。
- 发送失败的**不算已发送**（`success=0`），窗口内重试仍会真正发出去。

## 7. 响应格式

### `200` 发送成功

```json
{
  "ok": true,
  "deduped": false,
  "project_id": "WW-001",
  "project_name": "塔防",
  "matched_by": "project_id_exact",
  "chat_ids": ["-1001111111"],
  "sent": 1,
  "failed": 0,
  "status_updated": true,
  "message_preview": "📦 *`WW-001` 塔防*\n▸ 包名：`com.gggame.towerup`\n..."
}
```

`message_preview` 是实际发出去的那条消息全文（已按 MarkdownV2 转义），方便调用方自查。

`status_updated`（2026-12-08 新增）：消息发出后，后台会把该项目在 Google Sheets 里的
状态写成「对方验收中」；`true` = 这次真的改了，`false` = 已经是该状态（没重复写）或
写回失败（**不影响本次通知**，失败会记日志并告警管理员群）。一个项目关联多个群时也只写一次。

### 错误码一览

| HTTP | `detail` | 含义 / 调用方该做什么 |
|---|---|---|
| `400` | `apk_url is required` | APK 地址没传或只有空格，补上重发 |
| `400` | `project_id is required` | 没传项目编号（或只有空格）。项目编号是唯一标识，补上重发 |
| `401` | `missing api key` | 没带 KEY |
| `401` | `invalid api key` | KEY 错了 |
| `404` | `{message: "project not found", admin_alerted: bool}` | 项目列表里没这个编号/包名。**已告警管理员群**，人工核对后重发 |
| `404` | `no enabled customer group mapped for project <编号>` | 项目匹配到了，但没配客户群 —— 需要管理员在「项目群映射」里加一行 |
| `409` | `{message: "ambiguous project", candidates: [...]}` | 匹配到多个项目，用候选里的完整编号重发 |
| `409` | `{message: "project_id and package_name point to different projects", candidates: [...]}` | 对方多传的包名指向别的项目，数据不一致，人工核对（正常不用传包名） |
| `409` | `{message: "ad_info conflict: not sent to customer groups", sheet_ad_info, request_ad_info, admin_alerted}` | AD 信息与后台不一致。**未发客户群，已告警管理员群**，技术排查后再重发（见 §5.2） |
| `422` | pydantic 校验详情 | 字段类型不对（如 `machine_configured` 传了字符串） |
| `502` | `mapping load failed: ...` / `{message: "telegram send failed", sent, failed, errors}` | 读映射表或发 Telegram 失败，可重试 |
| `503` | `Telegram bot not configured` | 机器人没起来（token 没配或启动失败） |
| `503` | `cache not ready` | 项目缓存还没加载好，稍后重试 |

**404 / 409 都不会把消息发到客户群**，只报错（其中匹配不到项目、AD 冲突两种还会额外告警管理员群）。

## 8. 消息模板

发到客户群的消息固定五行 + 一行落款：

```
📦 *`WW-001` 塔防*
▸ 包名：`com.gggame.towerup`
▸ APK 下载地址：`https://cdn.example.com/builds/WW-001/app-release.apk`
▸ AD 信息：`tk_abc123`
▸ 机器配置：✅ 已完成

— `12-07 22:36` 通知接口
```

字段来源：

| 消息行 | 来源 |
|---|---|
| 编号 / 项目名 | 项目列表（表里的 `项目编号` / `项目名` 列） |
| 包名 | 项目列表（`包名` 列） |
| APK 下载地址 | **请求的 `apk_url`**（表里没有这一列） |
| AD 信息 | **后台的 `ADJUST KEY`**（唯一权威值）。表里为空时才用请求的 `ad_info`；冲突时不发客户群（见 §5.2） |
| 机器配置 | 请求的 `machine_configured`（表里没有这一列） |
| 备注 | 请求的 `note`（可选） |
| 落款时间 | 服务端本地时间（`display_timezone` 配置，默认 UTC） |

取值缺省：项目名 → `（未命名）`；包名 / APK 地址 / AD 信息 → `—`；机器配置 → `— 未知`。

### 8.1 管理员群告警模板

匹配不到项目时：

```
⚠️ *通知未匹配到项目*
▸ 项目编号：`ZZZ-999`
▸ 包名：`—`
▸ APK 下载地址：`https://x/y.apk`

该通知没有发到任何客户群 —— 请检查项目编号/包名是否与后台项目列表一致。

— `12-07 15:06` 通知接口
```

AD 信息冲突时：

```
⚠️ *通知 AD 信息冲突 — 未发送客户群*
▸ 项目：`WW-001` 塔防
▸ 后台 AD 信息：`tk_abc123`
▸ 调用方传入：`wrong_ad_key`

以后台为准，本条通知没有发到客户群。请技术排查调用方传入的 AD 信息。

— `12-07 15:06` 通知接口
```

MarkdownV2 处理：项目名等自由文本会转义保留字符（`.` `-` `(` 等），URL 和包名放在代码实体里（只转义 `` ` `` 和 `\`），所以群里看到的地址和包名是干净的，不会出现多余反斜杠。

## 9. 调用示例

### curl

```bash
KEY='你的通知KEY'
BASE='https://你的域名'

curl -fsSL -X POST "$BASE/api/v1/notify/project" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "project_id": "WW-001",
    "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
    "ad_info": "tk_abc123",
    "machine_configured": true,
    "notify_id": "build-2026-12-07-001"
  }'
```

### Python

```python
import requests

r = requests.post(
    "https://你的域名/api/v1/notify/project",
    headers={"Authorization": "Bearer 你的KEY"},
    json={
        "project_id": "WW-001",
        "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
        "machine_configured": True,
        "notify_id": "build-2026-12-07-001",
    },
    timeout=10,
)
r.raise_for_status()
print(r.json()["sent"], "个群已收到")
```

## 10. 怎么测试（本地，不碰生产）

工作树里带了三个脚本，都在 `scripts/` 下：

| 脚本 | 用途 | 发真消息？ |
|---|---|---|
| `serve_notify_test.py` | 起一个只有通知接口的本地服务器 | `--dry-run` 不发；不加参数**真发** |
| `verify_notify_real_e2e.py` | 真实数据端到端验证 + 断言 | 不发（用替身接住） |
| `verify_notify_real.py` | 真实 Sheets + 真实 bot token 只读校验 | 不发 |
| `verify_notify_auth.py` | 鉴权验证（真实 KEY / 错误 KEY / 没 KEY） | 不发（用替身接住） |
| `gen_notify_key.py` | 生成通知 KEY 并写入 `secrets.yaml` | 不涉及 |
| `deploy/scripts/deploy_notify.sh` | **服务器**：同步代码 + 配 KEY + 重启 + 验证 | 最后打印的 curl 会真发 |
| `deploy/scripts/server_apply_notify.sh` | 服务器：备份 + 复制文件 + 打补丁 + 重启 | 否 |
| `deploy/scripts/server_verify_public.sh` | 服务器：公网 HTTPS 入口验证 | 否 |
| `start-test.bat` | **Windows 双击**即可跑本机测试 | 不发（dry-run） |

> 脚本会自动探测环境：本地读工作树/主仓库的 `config/`，服务器读 `/etc/checkgprobot/`。
> 本地和服务器用同一套脚本，不用改路径。

### 10.1 最快：自测一遍（推荐先跑这个）

```bash
cd D:\soft\checkGPRobot\.worktrees\notify-api
python scripts/serve_notify_test.py --dry-run --selftest
```

它会自己起服务、自己发 4 次请求、打印结果后退出：

- 正常通知 → 200，`sent=1`，消息打到该项目真实客户群（dry-run 只打印不真发）
- 重复投递（同 `notify_id`） → 200，`deduped=true`，`sent=0`
- 匹配不到项目 → 404 + `admin_alerted=true`，告警发管理员群
- AD 冲突 → 409 + `admin_alerted=true`，**只**告警管理员群，客户群零消息

### 10.2 手动测（像外部服务器那样调）

```bash
cd D:\soft\checkGPRobot\.worktrees\notify-api

# 演练：消息只打印，不发 Telegram
python scripts/serve_notify_test.py --dry-run

# 真发：会真的把消息发到 Telegram 群！
python scripts/serve_notify_test.py
```

脚本启动后会打印地址、KEY（就是配置里那把，跟生产一致）和**可直接复制的 curl 命令**，把 `project_id` 换成别的项目号就能测那个项目的群。

> ⚠️ **真发模式会真的发到客户群** —— 客户能看到这条消息。先用 `--dry-run` 确认内容，再决定要不要真发。

**这个脚本为什么安全**：

- **不启动 scheduler** → 不会有定时播报/状态变更播报打客户群（完整跑 `run.py` 会启动，它是每 5 分钟刷新 + 状态变更播报，测试时千万别跑那个）。
- **不启动 bot polling** → 只 `getMe` 校验 token，不 `getUpdates`，不会跟生产实例抢 bot（`Conflict: terminated by other getUpdates request`）。
- **只监听 127.0.0.1** → 外部访问不到。
- **KEY 用配置里那把**（跟生产一致）；配置里没有才随机生成一个仅本机测试用的。
- 配置从主目录 `config/` 读（gitignored，不进版本库），工作树里不留密钥。

### 10.3 上生产后测

**服务器已部署完成**（2026-12-08）。公网地址：

```
POST https://gplove.me/api/v1/notify/project
```

KEY 存在服务器 `/root/notify_api_key.txt`（`chmod 600`），也写在
`/etc/checkgprobot/secrets.yaml` 的 `notify_api_key`。

**服务器上的目录结构**（跟本地不一样，别用本地路径）：

| | 路径 |
|---|---|
| 代码 | `/opt/checkgprobot`（含 `.venv/`） |
| 配置 | `/etc/checkgprobot/secrets.yaml`、`sheets.yaml`、`scheduler.yaml` |
| 凭据 | `/etc/checkgprobot/gcp-sa.json` |
| 应用端口 | `8080`（只听 127.0.0.1，公网走 nginx 80/443） |
| Python | `python3`（不是 `python`），venv 在 `/opt/checkgprobot/.venv/bin/python` |

**步骤**：

```bash
# 1) 服务器上要有 notify 代码（服务器 git pull 的是远端分支）
cd /opt/checkgprobot
git fetch origin
git checkout feature/notify-api        # 或把 feature/notify-api 合进你部署的分支
git pull --ff-only

# 2) 部署 + 配 KEY + 重启 + 验证（一条命令搞定）
bash deploy/scripts/deploy_notify.sh
```

`deploy_notify.sh` 会：检查代码在不在 → 没有 `notify_api_key` 就生成并写进
`/etc/checkgprobot/secrets.yaml` → 重启服务 → 用真实 HTTP 请求验证
（不带 KEY 期望 401、错项目期望 404 + 管理员群告警）→ 最后打印可直接复制的 curl。

> ⚠️ 脚本最后那条 curl **会真的发到客户群**，客户可见。先用不存在的项目号验证链路通不通，再拿真实项目号发。

**从外部服务器调用**（公网入口，走 nginx）：

```bash
curl -sS -X POST "https://gplove.me/api/v1/notify/project" \
  -H "Authorization: Bearer $NOTIFY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"project_id":"WW-001","apk_url":"https://cdn.example.com/a.apk","machine_configured":true}'
```

服务器上也可以直接打本地端口（绕过 nginx，排查用）：

```bash
curl -sS -X POST "http://127.0.0.1:8080/api/v1/notify/project" \
  -H "Authorization: Bearer $NOTIFY_KEY" \
  -H "Content-Type: application/json" \
  -d '{"project_id":"WW-001","apk_url":"https://cdn.example.com/a.apk"}'
```

> ⚠️ **服务器上不要用 `python run.py` 测**：那会再起一个实例跟 systemd 抢 bot
> （`Conflict: terminated by other getUpdates request`），而且会拉起 scheduler
> 往真实客户群发定时播报。

## 11. 运维：怎么把接口开出去

### 11.1 生成 KEY

```bash
python scripts/gen_notify_key.py
```

生成 64 位十六进制随机串（`secrets.token_hex(32)`，256 bit 熵）并写入
`config/secrets.yaml` 的 `notify_api_key`（该文件 gitignored，不进版本库）。

- 已有 KEY 时不会覆盖，要重新生成加 `--force`。
- 也可用环境变量 `CHECKGPROBOT_NOTIFY_API_KEY` 覆盖。

### 11.2 配置

在 `config/secrets.yaml`（服务器上是 `/etc/checkgprobot/secrets.yaml`）填 KEY：

```yaml
notify_api_key: "一串随机字符串"
notify_dedup_window_seconds: 600
```

也可以用环境变量 `CHECKGPROBOT_NOTIFY_API_KEY` 覆盖。

**注意**：这个 KEY 是**写权限**（会往客户群发消息），只发给可信的调用方。
查询接口的 `public_api_key` 是另一把，只读。

### 11.3 nginx 放行

nginx 要放行 `/api/v1/`（其余路径仍有 Basic Auth 守着）。部署模板
   [deploy/nginx/checkgprobot.conf](../deploy/nginx/checkgprobot.conf) 和
   [checkgprobot-http.conf](../deploy/nginx/checkgprobot-http.conf) 里已经带好这段：

   ```nginx
   location /api/v1/ {
       auth_basic off;
       proxy_pass http://127.0.0.1:8080;
       ...
   }
   ```

3. 改完 `systemctl restart checkgprobot` + `nginx -t && systemctl reload nginx`。

## 12. 边界

- **有副作用**：每次成功调用都会往客户群发消息。KEY 只发给可信的调用方。
- **只发项目自己的群**：正常通知只发到该项目关联的客户群，不会发到管理员私聊或内部管理群。
- **异常走管理员群**：匹配不到项目、AD 信息冲突这两种情况**只发管理员群**，不碰客户群。
- **不写表**：本接口不改 Google Sheets 的任何数据（不改状态、不回填 APK 地址）。
- **不保证向后兼容的破坏性变更**：新增字段允许；删除/改名字段会提前通知。
- **暂无限流**：调用方自己控制频率；真需要了再加 nginx `limit_req`。
