# 提审自动化：AAB 构建回调（gp-packer → checkGPRobot）

2026-12-08 新增。**本轮只做本机实现与验证，未部署生产、未推送远端。**

## 1. 为什么需要

提审自动化原本假设 gp-packer 上已经有 AAB：worker 在 `resolve_inputs` 里
`GET /api/v1/public-link/<appid>?type=aab` 取下载地址，拿不到就判失败。
实际线上会遇到「这个 appid 还没有 AAB」——这时应该**让对方构建一次**，而不是让任务失败。

现在：拿不到链接（404）→ 发起一次 `build_type=aab` 的构建 → 等终态结果 →
成功就取权威链接继续走「在项目 VPS 上下载 AAB 并校验 SHA256」。

硬边界不变：自动化仍到 `verify_sha256` 为止，Play Console 上传与提交审核保持人工
（`upload_to_play_console = blocked_human`，任务回 `waiting_human`）。

## 2. 流程与任务状态

| 步骤 | 说明 |
|---|---|
| `resolve_inputs` | 解析 VPS 信息 + 取 public-link。**404 → 进入构建分支**，其余错误照旧判失败 |
| `build_aab` | 新增。发起一次构建后挂 `awaiting_build`；已有链接则直接 `skipped` |
| `open_remote_desktop` / `download_aab_on_vps` / `verify_sha256` | 不变；校验仍以 gp-packer 返回的权威 `size` / `sha256` 为准 |
| `upload_to_play_console` / `submit_for_review` | 人工 |

任务状态新增 **`awaiting_build`**（`running → awaiting_build → running / failed / cancelled`）。
等待期间：

- worker 的领取规则是「`waiting_human` 且零步骤」，所以挂起的任务不会被当成新任务重跑；
- 构建记录（`review_build` 表）按任务存，**`ensure_build()` 已有记录就不再发请求** → 不会重复发起；
- worker 每轮先跑 `BuildFlow.advance()`（处理等结果的任务），再领新任务。判据是
  「构建记录还没被处置（`consumed = 0`）」而不是任务状态——发起后进程崩了、任务还停在
  `running` 也照样能被捡回来，不会卡死。

## 3. 回调接口

```
POST /api/review/build-callback/{task_id}?token={一次性令牌}
Content-Type: application/json
```

对方（gp-packer）在构建进入终态时投递一次，**不转发我们的 Bearer token**、超时 5 秒、
任何 2xx 视为确认、不跟随重定向。所以这条路由自带鉴权：

- 令牌按任务一次性生成（`secrets.token_urlsafe(32)`），**库里只存 SHA256 哈希**，
  用 `hmac.compare_digest` 比对；明文只出现在发起构建时的 `callback_url` 里。
- 令牌无效 / 任务没有构建记录 / 已经处理过 / 载荷里的构建 id 或 appid 与记录对不上
  → **同一句** `401 {"detail": "invalid build callback token"}`（不泄露任务是否存在）。
- 载荷本身不合法（非 JSON、超 16 KiB、状态不是终态）→ `400`。
- 成功 → `200 {"ok": true}`，落库 `build id / status / version_code / artifacts / error`，
  写一条 `build_result_received` 审计（**不写令牌、不写请求体原文**）。
- 处理只落库，不做网络请求 —— 必须快（对方 5 秒超时）。取下载链接由 worker 下一轮做。

> 令牌在 URL 里，nginx access log 会记到它。它是**一次性、绑定单个任务**的令牌，
> 拿到也只能「给这个任务报一次构建结果」。如果不想让它进日志，需要在 nginx 里用自定义
> `log_format` 把 `?token=` 之后的部分抹掉（见第 6 节）。

## 4. 兜底轮询

对方只投递一次、可能投递失败，所以必须有轮询兜底：

- `GET /api/v1/builds/<id>`，由 worker 每轮（60 秒）扫一次 → **每个任务每分钟最多 1 次**；
  每轮最多轮询 `MAX_POLLS_PER_RUN = 3` 个任务，远低于对方 60 次/分钟的限流。
- 回调已经把结果落库时，**不再发轮询请求**（`result_received` 为真直接返回）。
- `429` / 网络错误：只记日志、下一轮再试，**不判任务失败**。
- `401/403`：token 被吊销或没有 `builds` 授权 → 直接判失败（等 30 分钟也没用）。
- 总时长上限 `BUILD_TIMEOUT_SECONDS = 1800`（30 分钟）：超时判失败，**不自动重试**。
- 客户端层另有 429 退避重试（最多 3 次，2s → 4s）。

### 409（同一 appid 已有构建在跑）

**不重复发起**。改为 `GET /api/v1/builds/` 找该 appid 最新的一条：

- 非终态 → 领养它（记 `adopted = 1`），之后只能靠轮询（回调是别人配的，不会打给我们）；
- 已经是终态 → 直接把结果落库；
- 列表里找不到该 appid → 判失败并写明原因。

## 5. 终态之后

- `succeeded`：`GET /api/v1/public-link/<appid>?type=aab` 取权威 `url / filename / size / sha256`；
  把 `artifact_sha256` 与 `version_code` 填回任务（**链接是凭据，不落库**），然后续跑
  「开远程桌面 → 下载 → 校验」。如果构建结果里报了产物文件名，而链接解析到的不是同一个文件
  → 判失败（说明已有更新的构建，不能拿旧产物去校验）。
- `failed` / `canceled`：`build_aab` 落 `failed` 并写明 error，任务落 `failed`，**不自动重试**。

## 6. nginx 需要怎么改（本次未执行）

回调路径**不在**现有的 `location /api/review/vps-` 段里，所以对方投递会被 Basic Auth 挡住。
部署时要在 `/etc/nginx/sites-available/checkgprobot` 的 443 server 块里加一段
（与 `vps-` 段同构）：

```nginx
location /api/review/build-callback/ {
    auth_basic off;
    proxy_pass http://127.0.0.1:8080;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 15s;
}
```

改完 `nginx -t && systemctl reload nginx`。同时确认 `review_callback_base_url` 是
**公网 HTTPS + 443**（代码里会先校验：非 https、非 443 直接判失败，不发请求）。

可选：不想让一次性令牌进 access log，就给这段（或全局）换一份 `log_format`，把查询串里的
`token` 抹掉，例如用 `$uri`（不含查询串）代替 `$request_uri` 记录。

## 7. 需要的授权（重要）

`POST /api/v1/builds` 要 **`builds`** 授权，`GET /api/v1/public-link` 要 **`files`** 授权。
2026-12-08 对生产 gp-packer 做只读核对（`GET /api/v1/me`），现有 token（name=`gploveme`）的
grants 是：

```
keys:*  keyhash:*  files:*  notifications:*
```

→ **`files` 有，`builds` 没有**。所以真发构建会 403。代码里这种情况会判失败并写明
「token 可能没有 builds 授权，需要找对方加授权」，**不会绕过、不会伪造**。
要真正跑通，需要对方给这把 token 加 `builds:*`（或覆盖到目标 appid 的 builds 授权）。

## 8. 代码位置

| 文件 | 作用 |
|---|---|
| `src/review/steps.py` | 步骤序列（含新增 `build_aab`） |
| `src/review/build.py` | 构建编排：发起 / 领养（409）/ 兜底轮询 / 超时 |
| `src/review/build_callback.py` | 回调令牌、回调地址校验（https + 443）、终态结果落库 |
| `src/review/build_link.py` | 构建成功后取权威链接，并与构建结果交叉核对 |
| `src/review/build_flow.py` | worker 侧的构建分支：挂起、兜底轮询、续跑、判失败 |
| `src/review/vps_ops.py` | VPS 侧操作（canary 自检、下载、校验），从 worker 拆出 |
| `src/gp_packer_builds.py` | 构建 API 客户端（POST/GET builds、409、429 退避） |
| `src/gp_packer_errors.py` | 错误层级（打破 gp_packer ↔ gp_packer_builds 的循环依赖） |
| `src/store/review_build.py` | `review_build` 表 |
| `src/web/routes/review_build_callback.py` | 回调接口 |
| `src/models/review.py` | 新增 `awaiting_build` 任务/步骤状态、`ReviewBuild` |

测试：`tests/unit/test_review_build.py`、`tests/unit/test_gp_packer_builds.py`、
`tests/unit/test_review_worker.py`（构建分支）、`tests/integration/test_review_build_callback_api.py`、
`tests/integration/test_review_build_flow_e2e.py`（端到端 stub）。
