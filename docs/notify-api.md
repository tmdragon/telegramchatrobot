# 项目通知接口（/api/v1/notify/project）

> 给外部服务器用的写接口：外部服务器调用一次，后台在项目列表里匹配到项目，
> 把 APK 下载地址和基础信息发到该项目的客户群（Telegram）。

配套只读接口见 [public-api.md](public-api.md)。两者的区别：

| | `/api/v1/projects/{id}`（查询） | `/api/v1/notify/project`（通知） |
|---|---|---|
| 副作用 | 无，只读 | **有**：会往客户群发消息 |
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

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `apk_url` | string | **是** | APK 下载地址。原样出现在群里。表里没有这一列，只能由调用方给 |
| `project_id` | string | 二选一 | 项目编号，如 `WW-001`。trim + 忽略大小写 |
| `package_name` | string | 二选一 | 包名，如 `com.gggame.towerup`。trim + 忽略大小写 |
| `ad_info` | string | 否 | 广告信息。不传则取表里的 `ADJUST KEY` 列；传了以调用方为准 |
| `machine_configured` | bool | 否 | 机器是否配置完成。不传显示 `— 未知` |
| `notify_id` | string | 否 | 调用方幂等键。用于重复投递去重（见 §6） |
| `note` | string | 否 | 附言，追加到消息末尾 |

- `project_id` 和 `package_name` **至少给一个**，两个都给也可以（会做一致性校验）。
- `apk_url` 传空字符串或纯空格 → `400 apk_url is required`。
- `machine_configured` 只接受 JSON 布尔 `true` / `false`；传字符串 `"true"` 会被 pydantic 拒绝（`422`）。

### 请求示例

```json
{
  "project_id": "WW-001",
  "package_name": "com.gggame.towerup",
  "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
  "ad_info": "tk_abc123",
  "machine_configured": true,
  "notify_id": "build-2026-12-07-001",
  "note": "第三版包"
}
```

## 4. 项目匹配规则

后台拿请求里的标识去项目列表（内存缓存，来源是 Google Sheets）里定位项目。**按"越确定越优先"的顺序试**：

| 优先级 | 规则 | 命中方式（`matched_by`） |
|---|---|---|
| 1 | `project_id` 完全相等（trim + 忽略大小写） | `project_id_exact` |
| 2 | `package_name` 完全相等（trim + 忽略大小写） | `package_name_exact` |
| 3 | `project_id` 子串包含（唯一命中才接受） | `project_id_fuzzy` |
| 4 | `package_name` 子串包含（唯一命中才接受） | `package_name_fuzzy` |

补充规则：

- **两个标识同时给且精确命中不同项目** → `409`，不猜。响应带两个候选编号，说明表里数据不一致。
- **模糊命中多个项目** → `409`，返回候选编号列表，让调用方改用完整编号重发。绝不擅自挑一个。
- **模糊命中唯一一个** → 接受，响应里 `matched_by` 会标明是哪种模糊匹配。
- **项目列表为空（服务刚启动还没拉到数据）** → `503 cache not ready`，稍后重试。
- 响应的 `project_id` 始终返回**表里的原始写法**（表里写 `WW-001`，你传 `ww-001`，响应还是 `WW-001`）。

## 5. 发送目标

- 目标群来自「项目群映射」表里**该项目所有启用（enabled=TRUE）的映射行**。
- 一个项目关联多个客户群时，**每个群发一条**（`chat_ids` 数组里能看到全部）。
- 该项目没有任何启用的客户群 → `404 no enabled customer group mapped for project <编号>`。这时消息**不会**被发到任何地方。
- 消息用 Telegram MarkdownV2 发送（跟系统其它播报一致）。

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
  "message_preview": "📦 *`WW-001` 塔防*\n▸ 包名：`com.gggame.towerup`\n..."
}
```

`message_preview` 是实际发出去的那条消息全文（已按 MarkdownV2 转义），方便调用方自查。

### 错误码一览

| HTTP | `detail` | 含义 / 调用方该做什么 |
|---|---|---|
| `400` | `apk_url is required` | APK 地址没传或只有空格，补上重发 |
| `400` | `one of project_id or package_name is required` | 两个标识都没传，补一个 |
| `401` | `missing api key` | 没带 KEY |
| `401` | `invalid api key` | KEY 错了 |
| `404` | `project not found` | 项目列表里没这个编号/包名，核对后重发 |
| `404` | `no enabled customer group mapped for project <编号>` | 项目匹配到了，但没配客户群 —— 需要管理员在「项目群映射」里加一行 |
| `409` | `{message: "ambiguous project", candidates: [...]}` | 匹配到多个项目，用候选里的完整编号重发 |
| `409` | `{message: "project_id and package_name point to different projects", candidates: [...]}` | 两个标识指向不同项目，数据不一致，人工核对 |
| `422` | pydantic 校验详情 | 字段类型不对（如 `machine_configured` 传了字符串） |
| `502` | `mapping load failed: ...` / `{message: "telegram send failed", sent, failed, errors}` | 读映射表或发 Telegram 失败，可重试 |
| `503` | `Telegram bot not configured` | 机器人没起来（token 没配或启动失败） |
| `503` | `cache not ready` | 项目缓存还没加载好，稍后重试 |

**404 / 409 都不会发消息**，只报错。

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
| AD 信息 | 请求的 `ad_info`，没传则取表里的 `ADJUST KEY` 列 |
| 机器配置 | 请求的 `machine_configured`（表里没有这一列） |
| 备注 | 请求的 `note`（可选） |
| 落款时间 | 服务端本地时间（`display_timezone` 配置，默认 UTC） |

取值缺省：项目名 → `（未命名）`；包名 / APK 地址 / AD 信息 → `—`；机器配置 → `— 未知`。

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

## 10. 运维：怎么把接口开出去

1. 在 `config/secrets.yaml`（服务器上是 `/etc/checkgprobot/secrets.yaml`）填 KEY：

   ```yaml
   notify_api_key: "一串随机字符串"
   notify_dedup_window_seconds: 600
   ```

   生成：`python -c "import secrets; print(secrets.token_hex(32))"`
   也可以用环境变量 `CHECKGPROBOT_NOTIFY_API_KEY` 覆盖。

2. nginx 要放行 `/api/v1/`（其余路径仍有 Basic Auth 守着）。部署模板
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

## 11. 边界

- **有副作用**：每次成功调用都会往客户群发消息。KEY 只发给可信的调用方。
- **只发项目自己的群**：不会发到管理员私聊或内部管理群。
- **不写表**：本接口不改 Google Sheets 的任何数据（不改状态、不回填 APK 地址）。
- **不保证向后兼容的破坏性变更**：新增字段允许；删除/改名字段会提前通知。
- **暂无限流**：调用方自己控制频率；真需要了再加 nginx `limit_req`。
