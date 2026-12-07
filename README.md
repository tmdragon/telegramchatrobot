# checkGPRobot

多 Google Sheets 可视化 + Telegram 群播报机器人（个人用、本机跑）。

## 状态

- [x] **Phase 1**: 数据接入层（SheetRepo + 状态机 + 持久化 + main 入口）
- [ ] Phase 2: 可视化 UI
- [ ] Phase 3: Telegram Bot
- [ ] Phase 4: 定时调度与播报

设计文档：[docs/superpowers/specs/2026-09-18-checkgprobot-design.md](docs/superpowers/specs/2026-09-18-checkgprobot-design.md)
实施计划：[docs/superpowers/plans/2026-09-18-checkgprobot-phase1-data-layer.md](docs/superpowers/plans/2026-09-18-checkgprobot-phase1-data-layer.md)

## 平台支持

- **Google Play**：`project_id` 不含 "IOS" 子串 → 自动识别为 GP 项目
- **iOS App Store**：`project_id` 含 "IOS" 子串（如 `PRJ-IOS-001`）→ 自动识别为 iOS 项目

iOS 项目的"商店地址"列填写完整 App Store URL（如 `https://apps.apple.com/app/id1234567890`），系统通过 iTunes Search API 判断上架状态。

> 注：platform 派生为大小写敏感子串匹配 — 仅 `IOS`（大写）触发 iOS 识别，`ios` / `Ios` 等仍视为 GP 项目。

平台支持可通过提交 commit history 追溯：
- GP：HTML 启发式解析
- iOS：`https://itunes.apple.com/lookup?id={N}`

## 安装

```bash
pip install -r requirements.txt
```

## 配置

```bash
cp config/secrets.yaml.example config/secrets.yaml
cp config/sheets.yaml.example config/sheets.yaml
# 编辑两个文件填入实际值
```

`secrets.yaml` 需要：
- Google 服务账号 JSON 路径（`data/credentials/gcp-sa.json`）
- Telegram bot token（Phase 3 才需要）
- 管理员 Telegram user_id（Phase 3 才需要）

`sheets.yaml` 列出所有要接入的 spreadsheets。

## 运行（Phase 1）

```bash
python run.py --secrets config/secrets.yaml --sheets config/sheets.yaml
```

应看到：

```
[config] N spreadsheets configured
[store] SQLite initialized at data/checkgprobot.db
[data] Loaded M projects
  • PRJ-001 项目一 — MAKING
  ...
[mapping] Loaded K mappings
```

## 运行（Phase 2）

Phase 1 完成后，再执行一次 `python run.py` —— 同一个入口会顺带启动 FastAPI：

```bash
python run.py --secrets config/secrets.yaml --sheets config/sheets.yaml
```

应看到：

```
[config] N spreadsheets configured
[store] SQLite initialized at data/checkgprobot.db
[data] Loaded M projects
  • PRJ-001 项目一 — MAKING
  ...
[mapping] Loaded K mappings
[ui] Listening on http://127.0.0.1:80
```

浏览器打开 `http://127.0.0.1/` 可访问：

| 路径 | 页面 |
|---|---|
| `/` | 项目总览（所有项目 + 当前状态 + 在当前状态停留时长） |
| `/project/{project_id}` | 项目详情（所有 sheet 字段 + 内联编辑） |
| `/mappings` | 项目 ↔ Telegram 群 映射管理（CRUD） |
| `/health` | 健康检查 JSON |

JSON API：`/api/projects`、`/api/projects/{id}`、`/api/projects/{id}/fields/{field_id}`（PUT）、`/api/refresh`（POST）、`/api/mappings`（GET/POST/PUT/DELETE）。

对外接口：`/api/v1/projects/{id}` —— 外部系统凭 KEY 查单个项目的详细信息（项目名称 / 开关服地址 / ADJUST KEY / 包名 / B 入口名称）。需在 `secrets.yaml` 配 `public_api_key`，详见 [docs/public-api.md](docs/public-api.md)。

对外通知接口：`POST /api/v1/notify/project` —— 外部服务器凭 KEY 调用，后台匹配到项目后把 APK 下载地址和基础信息（包名 / 项目名 / AD 信息 / 机器配置状态）发到该项目的客户群。需在 `secrets.yaml` 配 `notify_api_key`，详见 [docs/notify-api.md](docs/notify-api.md)。

停止：`Ctrl+C` 优雅退出。

**注意**：服务绑定 `127.0.0.1:80`，外部网络访问不到（spec §10.4）。

## Phase 3 — Telegram Bot & 定时播报

### 1. 创建 Telegram Bot

1. 跟 [@BotFather](https://t.me/BotFather) 对话：`/newbot`
2. 拿到 token → 填到 `config/secrets.yaml` 的 `telegram_bot_token`
3. 把 admin 账号发给 bot，启动后 `/help` 第一行会回显你的 chat_id → 填到 `admin_chat_id`
4. 把 bot 邀请进目标群（用于群播报）

### 2. 复制调度配置模板

```bash
cp config/scheduler.yaml.example config/scheduler.yaml
# 按需改 times / weekdays_only / per_status_thresholds
```

### 3. 启动

```bash
python run.py --secrets config/secrets.yaml --sheets config/sheets.yaml
# 看到 [bot] token=xxx... admin=xxx
# 看到 [scheduler] 2 cron jobs, weekdays_only=True
# 浏览器打开 http://127.0.0.1/
```

### 4. 测试发送

UI 项目映射管理页 → 选中 mapping → 「测试发送」按钮（Phase 3 已激活）。
后端：`POST /api/mappings/{project_id}/test-send` body `{"chat_id": "可选 override"}`。

### 5. Bot 命令

| 命令 | 权限 |
|---|---|
| `/status PRJ-001` | 所有人 |
| `/projects` | 所有人 |
| `/help` | 所有人 |
| `/force_broadcast` | 仅 admin |
| `/reload` | 仅 admin |
| `/dryrun` | 仅 admin |

### 6. 播报逻辑

- 默认 09:00 / 18:00（UTC 触发；本地时区取决于部署）；`weekdays_only=true` 跳过周末
- 状态无变化 → 跳过（spec §6.3 skip_if_no_change）
- 超过 per_status_thresholds 天数 → 文案带 ⚠
- Telegram API 失败 → 1s/2s/4s 指数退避重试；最终失败标记 mapping `❌ 无法发送`，管理员私聊告警
- **多群分发**：`scheduler.yaml` 的 `admin_broadcast_chats` 列出的群会收**所有项目**的播报；项目群映射 sheet 里配的客户群只收**自己的项目**

### 7. 依赖

新增（已加入 requirements.txt）：
- `python-telegram-bot[asyncio]>=20.7`
- `APScheduler>=3.10`
- `pytest-asyncio>=1.0`

## 生产部署（阿里云国内版 / 轻量应用服务器 / 香港节点 / Ubuntu 22.04）

适用于把本项目从 `127.0.0.1:80` 本地模式推到云端 HTTPS 入口。

**前置**：[aliyun.com](https://www.aliyun.com/) 账号；域名 DNS A 记录指向实例公网 IP；GCP service account JSON 准备好（访问 Google Sheets 用）。

**为什么香港节点**：免 ICP 备案，当晚上线；大陆节点需要备案（7-20 天）。

流程概要：

1. 阿里云国内版控制台 → 轻量应用服务器 → 创建（Ubuntu 22.04 LTS，香港区，约 ¥24-35/月）
2. 实例创建后自带固定公网 IP（**不用单独买 EIP**）
3. DNS 把 A 记录指向实例的公网 IP
4. `scp gcp-sa.json root@<公网IP>:~/`
5. SSH 进 VM（默认用户 `root`），`apt install -y git`，`git clone <repo> /opt/checkgprobot`
6. 把 gcp-sa.json 移到 `/etc/checkgprobot/gcp-sa.json`，`chmod 600`
7. `bash deploy/scripts/setup.sh your.domain.com you@example.com`
8. 编辑 `/etc/checkgprobot/secrets.yaml` + `/etc/checkgprobot/sheets.yaml`
9. `systemctl restart checkgprobot`
10. 浏览器打开 `https://your.domain.com/`，弹 Basic Auth 框

升级：

```bash
cd /opt/checkgprobot && sudo bash deploy/scripts/deploy.sh
```

日常排错：

```bash
sudo journalctl -u checkgprobot -f     # 应用日志
sudo tail -f /var/log/nginx/error.log  # nginx 错误
sudo systemctl restart checkgprobot
```

环境变量可以覆盖 `secrets.yaml` 的字段(优先级从高到低)：

1. systemd EnvironmentFile(`/etc/checkgprobot/secrets.env`)
2. `GOOGLE_APPLICATION_CREDENTIALS`(Google SDK 标准)
3. `CHECKGPROBOT_TELEGRAM_BOT_TOKEN` / `CHECKGPROBOT_ADMIN_CHAT_ID` 等
4. `secrets.yaml` 字段值

详见 [deploy/README.md](deploy/README.md)。

## 测试

```bash
python -m pytest -v
```

## 目录结构

```
src/
├── main.py              # 入口
├── config.py            # YAML 配置加载
├── models/
│   ├── status.py        # 状态枚举 + 别名 + 状态机
│   └── project.py       # 业务数据模型
├── sheets/
│   ├── auth.py          # Google 认证
│   ├── parser.py        # 列识别 + 字段解析
│   ├── repo.py          # SheetRepo 读写
│   └── mapping_repo.py  # 映射表 CRUD
└── store/
    └── db.py            # SQLite 封装
config/                  # 配置（secrets.yaml 不进 git）
data/                    # 运行时数据（不进 git）
tests/                   # 测试
```