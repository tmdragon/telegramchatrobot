# 项目通知接口 · 对外接入文档

> 用途：你的服务器在包构建完成后调用一次本接口，后台会**自动找到对应项目**，
> 把 APK 下载地址和项目基础信息（包名、项目名、广告信息、机器配置状态）
> 发到该项目的客户 Telegram 群。
>
> **你要提供的只有两样：项目编号 + APK 下载地址。**
> 包名、项目名、广告信息（AD）由我方后台按项目编号查出来，不用你传。
>
> 本文档面向**对接方的技术**。KEY 由我方单独提供（请用私聊/密钥渠道接收，不要贴在群里）。

---

## 1. 接口地址与方法

```
POST https://gplove.me/api/v1/notify/project
Content-Type: application/json
```

- 固定 POST，路径固定，不需要拼参数。
- HTTPS 自带证书，无需特殊配置。
- 建议超时 10 秒；网络层失败可重试（见 §6 去重）。

## 2. 鉴权

每次请求都要带 KEY，三种带法任选其一：

```http
Authorization: Bearer <KEY>     # 推荐
X-API-Key: <KEY>                # 等价写法
POST /api/v1/notify/project?key=<KEY>   # 兜底（简单脚本用）
```

| 情况 | HTTP | 响应 |
|---|---|---|
| 没带 KEY | `401` | `{"detail":"missing api key"}` |
| KEY 不对 | `401` | `{"detail":"invalid api key"}` |

> ⚠️ 这把 KEY 是**写权限**（调用会真的往客户群发消息），只放在你的服务端，
> 不要写进前端代码、公开仓库或日志。

## 3. 请求字段

> **你只需要给「项目编号」。** 包名和广告信息**不用你传** ——
> 我们按项目编号在后台项目列表里找到对应项目后，包名和 AD 信息我们自己从后台取。

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `project_id` | string | **是** | 项目编号，如 `WW-001`。自动 trim + 忽略大小写。**唯一的项目标识** |
| `apk_url` | string | **是** | APK 下载地址，原样出现在客户群里 |
| `machine_configured` | bool | 否 | 机器是否配置完成。不传显示「— 未知」 |
| `notify_id` | string | 否 | 幂等键，见 §6 |
| `note` | string | 否 | 附言，追加到消息末尾 |

要点：

- `project_id` **必填**，只传包名不行（会返回 `400 project_id is required`）。
- `apk_url` 传空字符串或纯空格 → `400 apk_url is required`。
- `machine_configured` 只接受 JSON 布尔 `true` / `false`；传字符串 `"true"` 会被拒绝（`422`）。

### 请求示例

```json
{
  "project_id": "WW-001",
  "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
  "machine_configured": true,
  "notify_id": "build-2026-12-08-001",
  "note": "第三版包"
}
```

### 关于包名和广告信息

老版本接口还让你传 `package_name` 和 `ad_info`，**现在这两个字段不需要传了**：

| 字段 | 现在怎么处理 |
|---|---|
| 包名 | 我们按 `project_id` 查到项目后，直接用后台表里的包名 |
| 广告信息（AD） | 一律用后台表里的 ADJUST KEY，后台是唯一权威值 |

万一你（老客户端）还带着这两个字段发过来，接口照样接受，不会报错：
- `package_name` 只用来做一致性校验 —— 如果它指向的是另一个项目，会返回 `409`（宁可不发，也不发错群）。
- `ad_info` 只用来做校验 —— 如果和后台记录不一致，会返回 `409` 并且不发客户群（见 §5）。

**最简单：这两个字段都别传。**

## 4. 项目匹配规则

后台拿你传的**项目编号**去项目列表里定位项目，**按"越确定越优先"的顺序**试：

| 优先级 | 规则 | 命中方式（响应里的 `matched_by`） |
|---|---|---|
| 1 | `project_id` 完全相等 | `project_id_exact` |
| 2 | `project_id` 子串包含（唯一命中才接受） | `project_id_fuzzy` |

- **模糊命中多个项目** → `409`，响应里给候选编号列表，请改用完整编号重发。
- **模糊命中唯一一个** → 接受，`matched_by` 会标明是哪种模糊匹配。
- 响应的 `project_id` 始终返回**我方后台表里的原始写法**（你传 `ww-001`，响应还是 `WW-001`）。

> 建议直接传**完整项目编号**，避免走到模糊匹配。

## 5. 广告信息（ad_info）的处理

**你不用传 `ad_info`。** 消息里的 AD 信息一律是我方后台表里记录的 `ADJUST KEY`（唯一权威值）。

如果你的老代码还在传 `ad_info`，我们会跟后台记录比对：

| 情况 | 结果 |
|---|---|
| 后台没有记录 AD 值 | 不算冲突，正常发（消息里显示「—」） |
| 你传的值和后台一致（忽略大小写） | 正常发，消息里用后台的写法 |
| 你传的值和后台**不一致** | `409`，**不发客户群**，我方管理员群会收到告警 |

> 只改大小写（`TK_ABC` vs `tk_abc`）**不算冲突**，视为同一个 key。

**建议：不传 `ad_info`，永远不会有冲突。**

## 6. 重复通知处理（幂等）

去重窗口 **600 秒（10 分钟）**。

- **去重键**：传了 `notify_id` 就用它；没传则用请求内容指纹 `sha256(project_id | apk_url | ad_info | machine_configured)`。
- 同一去重键在窗口内已成功发过 → 本次**不再发群**，直接返回 `200` 且 `deduped: true`、`sent: 0`。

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

**强烈建议**：每次构建产出传一个唯一 `notify_id`（构建号 / 时间戳 / CI run id）。
这样超时重发、网络重试都不会把客户群刷屏。

> 注意：发送**失败**（比如 Telegram 临时不可用）不算已发送，窗口内重试仍会真正发出去。

## 7. 响应格式

### `200` 发送成功

```json
{
  "ok": true,
  "deduped": false,
  "project_id": "WW-001",
  "project_name": "Tower up up",
  "matched_by": "project_id_exact",
  "chat_ids": ["-1001111111"],
  "sent": 1,
  "failed": 0,
  "message_preview": "📦 *`WW-001` Tower up up*\n▸ 包名：`com.gggame.towerupup.game1`\n..."
}
```

- `sent` = 成功收到消息的群数量；`failed` = 失败数量。
- 一个项目关联多个客户群时，**每个群各发一条**，`chat_ids` 里能看到全部。
- `message_preview` 是实际发出去的那条消息全文，方便你自查。

### 错误码一览

| HTTP | 含义 | 你该做什么 |
|---|---|---|
| `200` | 已发送（或被去重跳过） | 看 `sent` 和 `deduped` |
| `400` | `apk_url` 没传或只有空格 | 补上重发 |
| `400` | `project_id` 没传或只有空格 | 项目编号必填，补上重发 |
| `401` | `missing api key` / `invalid api key` | 检查 KEY 和请求头 |
| `404` | `project not found` | 后台项目列表里没有这个编号/包名，请核对我方给的项目清单 |
| `404` | `no enabled customer group mapped for project <编号>` | 项目找到了，但没配客户群，需要我方管理员配置 |
| `409` | `ambiguous project` | 匹配到多个项目，响应里 `candidates` 是候选编号，请用完整编号重发 |
| `409` | `project_id and package_name point to different projects` | 你多传的包名指向别的项目，数据不一致，请人工核对（正常不用传包名） |
| `409` | `ad_info conflict` | AD 信息与后台不一致，**未发客户群**，修正 `ad_info` 后重发 |
| `422` | 字段类型不对 | 例如 `machine_configured` 传了字符串 `"true"` |
| `502` | `mapping load failed` / `telegram send failed` | 我方内部读表或发 Telegram 失败，可重试 |
| `503` | `Telegram bot not configured` | 我方机器人没起来，请稍后重试或联系我方 |
| `503` | `cache not ready` | 项目缓存刚加载，稍后重试 |

> **所有 404 / 409 都不会把消息发到客户群**，请勿据此认为"已通知成功"。

## 8. 客户群里收到的消息长什么样

固定五行 + 一行落款：

```
📦 *`WW-001` Tower up up*
▸ 包名：`com.gggame.towerupup.game1`
▸ APK 下载地址：`https://cdn.example.com/builds/WW-001/app-release.apk`
▸ AD 信息：`r3v14pzwpt6o`
▸ 机器配置：✅ 已完成

— `12-08 00:33` 通知接口
```

各行来源：

| 消息行 | 来源 |
|---|---|
| 编号 / 项目名 | 后台项目列表 |
| 包名 | 后台项目列表 |
| APK 下载地址 | **你传的 `apk_url`** |
| AD 信息 | **后台记录**（唯一权威值） |
| 机器配置 | **你传的 `machine_configured`** |
| 备注 | 你传的 `note`（可选） |
| 落款时间 | 我方服务器时间 |

机器配置取值：`true` → ✅ 已完成；`false` → ⏳ 未完成；不传 → — 未知。

**只有「APK 下载地址 / 机器配置 / 备注」三行来自你的请求**；
编号、项目名、包名、AD 信息**全部来自我方后台项目列表**（你按项目编号就能对上号）。

## 9. 调用示例

### curl

```bash
KEY='我方提供的通知KEY'

curl -fsSL -X POST "https://gplove.me/api/v1/notify/project" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "project_id": "WW-001",
    "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
    "machine_configured": true,
    "notify_id": "build-2026-12-08-001"
  }'
```

### Python（requests）

```python
import requests

r = requests.post(
    "https://gplove.me/api/v1/notify/project",
    headers={"Authorization": "Bearer <KEY>"},
    json={
        "project_id": "WW-001",
        "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
        "machine_configured": True,
        "notify_id": "build-2026-12-08-001",
    },
    timeout=10,
)
r.raise_for_status()
body = r.json()
print(body["sent"], "个群已收到", "| 去重跳过:", body["deduped"])
```

### Node.js（fetch / Node 18+）

```js
const res = await fetch("https://gplove.me/api/v1/notify/project", {
  method: "POST",
  headers: {
    "Authorization": `Bearer ${process.env.NOTIFY_KEY}`,
    "Content-Type": "application/json",
  },
  body: JSON.stringify({
    project_id: "WW-001",
    apk_url: "https://cdn.example.com/builds/WW-001/app-release.apk",
    machine_configured: true,
    notify_id: "build-2026-12-08-001",
  }),
});
console.log(await res.json());
```

## 10. 联调建议

1. **先用不存在的项目号测链路**（不会打扰任何客户群）：

   ```bash
   curl -sS -X POST "https://gplove.me/api/v1/notify/project" \
     -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
     -d '{"project_id":"TEST-NOT-A-REAL-PROJECT","apk_url":"https://example.com/a.apk"}'
   ```

   期望返回 `404` 且 `admin_alerted: true` —— 说明**鉴权通过、接口可达、错误处理正常**，
   只是项目号不存在。

2. **再用真实项目号测一次**（这条会真的出现在客户群）。

3. **验证幂等**：把同一个 `notify_id` 再发一次，期望 `200` + `deduped: true` + `sent: 0`。

## 11. 常见问题

**Q：返回 404 project not found，但我的项目号没问题？**
项目编号以我方后台列表为准。请核对大小写和前后空格；也可能是你传了包名而没传项目编号
（现在项目编号是必填的）。

**Q：返回 409 ad_info conflict 怎么办？**
你传了 `ad_info`，但它跟我方后台记录不一致。按 §5：**干脆别传 `ad_info`**（推荐 —— 不传就自动用后台值，
永远不会有冲突），消息里的 AD 一样是对的。

**Q：包名和 AD 我到底要不要传？**
**不用传。** 按项目编号就能查到项目，包名和 AD 我们自己从后台取。
老代码里带着这两个字段也没事，只要别写错就行。

**Q：返回 200 但 `sent` 是 0？**
两种情况：`deduped: true`（10 分钟内重复，已跳过，正常）；或该项目还没配客户群（返回的是 404 而不是 200）。

**Q：消息发出去的时间和我对不上？**
落款时间是我方服务器时间（UTC+8）。

**Q：接口有副作用吗？**
有。每次成功调用都会真的往客户群发消息。请控制调用频率，不要用测试循环反复调。

## 12. 其他约定

- **不写表**：本接口不改我方任何项目数据（不改状态、不回填 APK 地址）。
- **只发该项目自己的群**：正常通知只发到该项目关联的客户群。
- **你要传的只有项目编号**：包名 / 项目名 / AD 由我方后台提供（老客户端多传的包名、AD 仍被接受并做校验）。
- **变更**：新增字段向后兼容；删除或改名字段会提前通知。字段增删不影响现有调用。

## 13. 对接人

- 接口负责人：（留空，由我方填写）
- 疑问请直接联系我方对接人；紧急问题请走电话/IM 急联。
