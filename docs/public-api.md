# 对外项目查询 API（/api/v1）

> 给外部系统用的只读接口：拿一把 KEY，直接查单个项目的详细信息。

## 用途

外部系统（投放、投放工具、其它内部服务）需要拿到某个项目的这几项信息：

- 项目名称
- 开关服地址（游戏激活 URL）
- ADJUST KEY（广告/统计 key）
- 包名
- B 入口名称

用 `GET /api/v1/projects/{项目编号}` 一次调用取回。

## 认证

所有请求都要带 **KEY**。三种带法任选其一：

```http
Authorization: Bearer <KEY>     # 推荐
X-API-Key: <KEY>                # 等价写法
GET /api/v1/projects/WW-001?key=<KEY>   # 兜底(浏览器/简单脚本)
```

KEY 是全局一把，由运维方发放，**没有自助申请入口**。要 KEY 请联系管理员，说明用途和对接方。

| 情况 | HTTP | `detail` |
|---|---|---|
| 没带 KEY | `401` | `missing api key` |
| KEY 不对 | `401` | `invalid api key` |

- 服务端用常量时间比较（`hmac.compare_digest`），不会因响应时间差异泄露 KEY。
- 服务端没配置 KEY 时，**整套 `/api/v1` 路由不注册**，外部访问一律 404 —— 不会出现"忘了配还对外开着"。

## 端点

### `GET /api/v1/projects/{project_id}`

**Auth:** KEY（三种写法任选）。

**Response 200:**

```json
{
  "project_id": "WW-001",
  "project_name": "塔防",
  "open_service_url": "https://example.com/activate",
  "adjust_key": "tk_abc123",
  "package_name": "com.gggame.towerup",
  "b_entry_name": "B-Entry-Default"
}
```

| 字段 | 含义 | 表里没填时 |
|---|---|---|
| `project_id` | 项目编号 | 不会为空 |
| `project_name` | 项目名称 | `null` |
| `open_service_url` | 开关服地址（激活 URL，**不是**商店地址） | `null` |
| `adjust_key` | ADJUST KEY（广告/统计 key） | `null` |
| `package_name` | 包名 | `null` |
| `b_entry_name` | B 入口名称 | `null` |

**Response 404:** `{"detail": "project not found"}` —— 项目编号不存在。

项目编号查询不区分大小写。先尝试完整编号精确匹配；没有完整匹配时，再按编号片段进行不区分大小写的子串匹配。比如 `ww-001` 可匹配 `WW-001`，`001` 也可匹配 `WW-001`。

如果片段匹配到多个项目，不会任意挑选，而是返回 **409 Conflict** 和候选编号：

```json
{
  "detail": {
    "message": "ambiguous project_id",
    "candidates": ["GW-001", "WW-001"]
  }
}
```

这时请用候选列表中的完整项目编号重新请求。成功响应的 `project_id` 始终返回表里的原始编号写法。

**Response 503:** `{"detail": "cache not ready"}` —— 服务刚启动还没拉到数据，稍后重试。

## 数据时效

接口读的是服务内存里的项目缓存，由后台定时从 Google Sheets 刷新（周期见 `config/scheduler.yaml` 的 `refresh_interval_minutes`）。

- 好处：毫秒级返回，不占 Google API 配额
- 代价：表里刚改的值，最多等一个刷新周期才对得上

需要"此刻表里的最新值"时，先确认服务已刷新（网页总览页会显示最近刷新时间）。

## 调用示例

```bash
KEY='你的KEY'
BASE='https://你的域名'

# Bearer（推荐）
curl -fsSL "$BASE/api/v1/projects/WW-001" -H "Authorization: Bearer $KEY"

# X-API-Key
curl -fsSL "$BASE/api/v1/projects/WW-001" -H "X-API-Key: $KEY"

# query 参数
curl -fsSL "$BASE/api/v1/projects/WW-001?key=$KEY"
```

```python
import requests

r = requests.get(
    "https://你的域名/api/v1/projects/WW-001",
    headers={"Authorization": "Bearer 你的KEY"},
    timeout=10,
)
r.raise_for_status()
info = r.json()
print(info["adjust_key"], info["open_service_url"])
```

## 运维：怎么把接口开出去

1. 在 `config/secrets.yaml`（服务器上是 `/etc/checkgprobot/secrets.yaml`）填 KEY：

   ```yaml
   public_api_key: "一串随机字符串"
   ```

   生成：`python -c "import secrets; print(secrets.token_hex(32))"`
   也可以用环境变量 `CHECKGPROBOT_PUBLIC_API_KEY` 覆盖。

2. nginx 要放行 `/api/v1/`（其余路径仍有 Basic Auth 守着）。部署模板
   [deploy/nginx/checkgprobot.conf](../deploy/nginx/checkgprobot.conf) 和
   [checkgprobot-http.conf](../deploy/nginx/checkgprobot-http.conf) 里已经带好这段：

   ```nginx
   location /api/v1/ {
       auth_basic off;
       proxy_pass http://127.0.0.1:8765;
       ...
   }
   ```

3. 改完 `systemctl restart checkgprobot` + `nginx -t && systemctl reload nginx`。

## 边界

- **只读**：这套接口只有 GET，没有任何写入路径。
- **只给这几个字段**：状态、支付、群映射、hash、隐私政策等内部信息一律不返回。
- **不保证向后兼容的破坏性变更**：新增字段是允许的（客户端别硬拒未知字段）；删除/改名字段会提前通知。
- **暂无限流**：调用方自己控制频率；真需要了再加 nginx `limit_req`。
