#!/usr/bin/env bash
# 升级脚本：在 VM 上 git pull → pip install → 重启
# 用法: sudo bash deploy/scripts/deploy.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "❌ 请用 root 跑: sudo bash $0" >&2
    exit 1
fi

APP_DIR="/opt/checkgprobot"
cd "$APP_DIR"

echo "=== git pull ==="
# 先备份 db（万一升级搞坏了能回滚）
ts=$(date +%Y%m%d-%H%M%S)
mkdir -p data/backups
if [[ -f data/checkgprobot.db ]]; then
    cp data/checkgprobot.db "data/backups/db-${ts}.bak"
    echo "📦 已备份到 data/backups/db-${ts}.bak"
fi

# bash 已经把脚本内容读进缓冲区了 —— git pull 如果更新了本脚本，
# 继续往下跑的还是旧逻辑。发现自身变了就 exec 重新跑一遍新版本。
SELF_HASH_BEFORE=$(sha256sum "$0" | cut -d' ' -f1)
git pull --ff-only
SELF_HASH_AFTER=$(sha256sum "$0" | cut -d' ' -f1)
if [[ "$SELF_HASH_BEFORE" != "$SELF_HASH_AFTER" ]]; then
    echo "ℹ deploy.sh 本身被这次更新改了，重新执行新版本"
    exec bash "$0" "$@"
fi

echo "=== pip install ==="
.venv/bin/pip install -r requirements.txt

echo "=== 提审自动化：Chromium ==="
# 只在浏览器还没装时下载（约 150MB），避免每次升级都重拉。
# 没开 review_worker_enabled 的话这一步装完就闲置，不影响现有功能。
if [[ ! -d "${HOME}/.cache/ms-playwright" ]]; then
    .venv/bin/playwright install --with-deps chromium
    echo "✅ Chromium 已安装"
else
    echo "ℹ Chromium 已存在，跳过"
fi

echo "=== 同步 systemd unit ==="
# unit 里的 CHECKGPROBOT_UI_PORT 决定应用听哪个端口，代码更新不会自动带过去
cp deploy/systemd/checkgprobot.service /etc/systemd/system/checkgprobot.service
systemctl daemon-reload

echo "=== 同步 nginx 配置 ==="
NGINX_SITE=/etc/nginx/sites-available/checkgprobot
APP_PORT=$(grep -m1 -oP 'CHECKGPROBOT_UI_PORT=\K[0-9]+' deploy/systemd/checkgprobot.service || true)
APP_PORT="${APP_PORT:-8765}"
if [[ -f "$NGINX_SITE" ]]; then
    cp "$NGINX_SITE" "$NGINX_SITE.bak-$(date +%Y%m%d-%H%M%S)"
    # 上游端口跟着应用走
    sed -i -E "s|http://127\.0\.0\.1:[0-9]+|http://127.0.0.1:${APP_PORT}|g" "$NGINX_SITE"
    # HTTP-only 站点：监听端口跟着仓库模板走（模板是 80，公网入口就是 80）。
    # HTTPS 站点带 443，监听端口别动 —— 证书路径也在这个文件里。
    if ! grep -qE 'listen[[:space:]]+443' "$NGINX_SITE"; then
        NGINX_PORT=$(grep -m1 -oP '^\s*listen\s+\K[0-9]+' deploy/nginx/checkgprobot-http.conf || true)
        if [[ -n "$NGINX_PORT" ]]; then
            sed -i -E "s|^([[:space:]]*listen[[:space:]]+(\[::\]:)?)[0-9]+|\1${NGINX_PORT}|" "$NGINX_SITE"
        fi
    fi
    nginx -t
    systemctl reload nginx
    echo "✅ nginx 上游 → 127.0.0.1:${APP_PORT}"
else
    echo "⚠ 没有 $NGINX_SITE，跳过 nginx 配置同步"
fi

# secrets.yaml 的 ui_port 跟着实际端口走（env 优先级更高，但保持一致免得以后踩坑）
if [[ -f /etc/checkgprobot/secrets.yaml ]]; then
    sed -i -E "s|^ui_port:.*|ui_port: ${APP_PORT}|" /etc/checkgprobot/secrets.yaml
fi

echo "=== 重启 checkgprobot ==="
systemctl restart checkgprobot

# 等几秒看进程是否起来
sleep 3
if systemctl is-active --quiet checkgprobot; then
    echo "✅ 服务起来了"
    echo "看日志: journalctl -u checkgprobot -n 50 -f"
else
    echo "❌ 服务挂了，看日志: journalctl -u checkgprobot -n 50 --no-pager"
    exit 1
fi