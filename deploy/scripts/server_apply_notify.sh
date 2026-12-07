#!/usr/bin/env bash
# 服务器：部署通知接口（从本机推送的代码包）。
# 由助手执行；用户不需要手动跑这个脚本。
set -euo pipefail

APP_DIR=/opt/checkgprobot
ETC_DIR=/etc/checkgprobot
STAGE=/tmp/notify-deploy
TS=$(date +%Y%m%d-%H%M%S)
BACKUP=/root/backup-notify-${TS}

echo "=== 0/6 备份 ==="
mkdir -p "$BACKUP"
cd "$APP_DIR"
cp -a src "$BACKUP/src"
cp -a "$ETC_DIR/secrets.yaml" "$BACKUP/secrets.yaml"
[ -f "$ETC_DIR/scheduler.yaml" ] && cp -a "$ETC_DIR/scheduler.yaml" "$BACKUP/scheduler.yaml"
echo "备份: $BACKUP"

echo "=== 1/6 解包新代码 ==="
rm -rf "$STAGE"
mkdir -p "$STAGE"
tar -xzf /tmp/notify-code.tar.gz -C "$STAGE"
echo "解包完成:"; ls "$STAGE"

echo "=== 2/6 复制新增文件 ==="
cd "$STAGE"
# 新增文件（不存在于线上，直接放）
for f in \
    src/web/auth.py \
    src/web/notify_match.py \
    src/web/notify_service.py \
    src/web/notify_alerts.py \
    src/web/notify_delivery.py \
    src/web/routes/notify_api.py \
    src/bot/notify_templates.py \
    src/store/notify_log.py \
    scripts/env_paths.py \
    scripts/serve_notify_test.py \
    scripts/verify_notify_auth.py \
    scripts/verify_notify_real.py \
    scripts/verify_notify_real_e2e.py \
    scripts/gen_notify_key.py \
    deploy/scripts/deploy_notify.sh \
    docs/notify-api.md
do
    if [ -f "$f" ]; then
        mkdir -p "$APP_DIR/$(dirname "$f")"
        cp "$f" "$APP_DIR/$f"
        echo "  + $f"
    fi
done

echo "=== 3/6 打补丁（改已有文件）==="
cd "$APP_DIR"
python3 - <<'PYEOF'
import re, pathlib, sys

def patch(path, old, new, count=1):
    p = pathlib.Path(path)
    text = p.read_text(encoding="utf-8")
    if new in text:
        print(f"  = {path}: 已是新版本，跳过")
        return
    if old not in text:
        print(f"  ! {path}: 没找到锚点，失败")
        sys.exit(1)
    p.write_text(text.replace(old, new, count), encoding="utf-8")
    print(f"  * {path}: 已补丁")

# --- src/config.py: 加 notify_api_key + notify_dedup_window_seconds ---
patch("src/config.py",
"""    public_api_key: str = ""
""",
"""    public_api_key: str = ""
    # 通知接口(/api/v1/notify/project)的 KEY。跟查询接口分开一把:
    # 查询只读,通知会往客户群发消息,权限级别不同。
    # 空 = 不注册该路由(外部访问 404)。
    notify_api_key: str = ""
    # 通知去重窗口(秒):同一 dedup_key 在窗口内成功发过就跳过。
    notify_dedup_window_seconds: int = 600
""")

patch("src/config.py",
"""        public_api_key=(
            _env("CHECKGPROBOT_PUBLIC_API_KEY")
            or secrets.get("public_api_key", "")
        ),
""",
"""        public_api_key=(
            _env("CHECKGPROBOT_PUBLIC_API_KEY")
            or secrets.get("public_api_key", "")
        ),
        notify_api_key=(
            _env("CHECKGPROBOT_NOTIFY_API_KEY")
            or secrets.get("notify_api_key", "")
        ),
        notify_dedup_window_seconds=int(
            _env("CHECKGPROBOT_NOTIFY_DEDUP_WINDOW_SECONDS")
            or secrets.get("notify_dedup_window_seconds", 600)
        ),
""")

# --- src/web/app.py: 挂 state + 注册路由 ---
patch("src/web/app.py",
"""from src.store.db import Store
""",
"""from src.store.db import Store
from src.store.notify_log import NotifyLog
""")

patch("src/web/app.py",
"""    broadcast_cfg: Optional[object] = None,
) -> FastAPI:""",
"""    broadcast_cfg: Optional[object] = None,
    notify_log: Optional[NotifyLog] = None,
) -> FastAPI:""")

patch("src/web/app.py",
"""    raw_key = getattr(cfg, "public_api_key", "")
    app.state.public_api_key = raw_key.strip() if isinstance(raw_key, str) else ""
""",
"""    raw_key = getattr(cfg, "public_api_key", "")
    app.state.public_api_key = raw_key.strip() if isinstance(raw_key, str) else ""
    # 通知接口(/api/v1/notify):独立一把 KEY。
    raw_notify_key = getattr(cfg, "notify_api_key", "")
    app.state.notify_api_key = (
        raw_notify_key.strip() if isinstance(raw_notify_key, str) else ""
    )
    app.state.notify_dedup_window_seconds = int(
        getattr(cfg, "notify_dedup_window_seconds", 600) or 600
    )
    if notify_log is None:
        db_path = getattr(store, "db_path", None)
        if db_path is not None:
            try:
                notify_log = NotifyLog(db_path)
            except Exception:
                notify_log = None
    if notify_log is not None:
        try:
            notify_log.init_schema()
        except Exception:
            notify_log = None
    app.state.notify_log = notify_log
""")

patch("src/web/app.py",
"""    if app.state.public_api_key:
        from src.web.routes import public_api as public_api_routes
        app.include_router(public_api_routes.router)
""",
"""    if app.state.public_api_key:
        from src.web.routes import public_api as public_api_routes
        app.include_router(public_api_routes.router)

    # 通知接口:只有配了 notify_api_key 才注册(同 /api/v1 的安全约定)。
    if app.state.notify_api_key:
        from src.web.routes import notify_api as notify_api_routes
        app.include_router(notify_api_routes.router)
""")

# --- src/web/app.py: admin_broadcast_chats 进 state(通知告警要用) ---
patch("src/web/app.py",
"""    app.state.admin_chat_id = admin_chat_id
""",
"""    app.state.admin_chat_id = admin_chat_id
    # 内部管理群 chat_id 列表(scheduler.yaml 的 admin_broadcast_chats)。
    # 通知接口的异常告警要往管理员群发(匹配不到项目 / AD 冲突时)。
    app.state.admin_broadcast_chats = list(admin_broadcast_chats or [])
""")
PYEOF

echo "=== 4/6 配置 notify_api_key ==="
if grep -qE '^notify_api_key:' "$ETC_DIR/secrets.yaml"; then
    echo "已有 notify_api_key，不覆盖"
else
    KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
    printf 'notify_api_key: "%s"\n' "$KEY" >> "$ETC_DIR/secrets.yaml"
    chmod 600 "$ETC_DIR/secrets.yaml"
    echo "$KEY" > /root/notify_api_key.txt
    chmod 600 /root/notify_api_key.txt
    echo "已生成 KEY（同时存到 /root/notify_api_key.txt）"
fi

echo "=== 5/6 重启服务 ==="
systemctl restart checkgprobot
sleep 5
if systemctl is-active --quiet checkgprobot; then
    echo "服务 active"
else
    echo "服务没起来！日志："
    journalctl -u checkgprobot -n 40 --no-pager
    exit 1
fi

echo "=== 6/6 验证 ==="
KEY_VAL=$(python3 -c "
import yaml
print(yaml.safe_load(open('$ETC_DIR/secrets.yaml'))['notify_api_key'])
")
API=http://127.0.0.1:8080/api/v1/notify/project

echo "--- 路由是否注册（带 KEY 打错项目，期望 404 + admin_alerted）---"
curl -sS -o /tmp/_n1.txt -w "HTTP %{http_code}\n" -X POST "$API" \
    -H "Authorization: Bearer $KEY_VAL" \
    -H "Content-Type: application/json" \
    -d '{"project_id":"__NOT_A_REAL_PROJECT__","apk_url":"https://example.com/a.apk"}'
cat /tmp/_n1.txt; echo

echo "--- 没带 KEY（期望 401）---"
curl -sS -o /tmp/_n2.txt -w "HTTP %{http_code}\n" -X POST "$API" \
    -H "Content-Type: application/json" \
    -d '{"project_id":"WW-001","apk_url":"https://example.com/a.apk"}'
cat /tmp/_n2.txt; echo

echo
echo "=============================================================="
echo "部署完成。KEY: $KEY_VAL"
echo "接口: $API"
echo "公网: https://<你的域名>/api/v1/notify/project"
echo "=============================================================="
