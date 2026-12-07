#!/usr/bin/env bash
# 生产服务器：部署通知接口 + 本地验证。
#
# 用法（在服务器 /opt/checkgprobot 下跑）：
#   bash deploy/scripts/deploy_notify.sh
#
# 做四件事：
#   1) 确认 feature/notify-api 分支的代码已在服务器上
#   2) 把 notify_api_key 写进 /etc/checkgprobot/secrets.yaml（没有才生成）
#   3) 重启 checkgprobot
#   4) 用真实 HTTP 请求打本地接口验证（不发客户群消息 —— 只验证鉴权和匹配）
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/checkgprobot}"
ETC_DIR="${ETC_DIR:-/etc/checkgprobot}"
SECRETS="$ETC_DIR/secrets.yaml"
API="http://127.0.0.1:8080/api/v1/notify/project"

echo "=== 1/4 检查代码 ==="
if [[ ! -d "$APP_DIR" ]]; then
    echo "❌ $APP_DIR 不存在 —— 先按 deploy/README.md 部署一次" >&2
    exit 1
fi
cd "$APP_DIR"
if [[ ! -f src/web/routes/notify_api.py ]]; then
    echo "❌ 当前代码没有通知接口（src/web/routes/notify_api.py 不存在）" >&2
    echo "   服务器上需要先切到含 notify 的分支，例如：" >&2
    echo "     cd $APP_DIR && git fetch origin && git checkout feature/notify-api" >&2
    echo "     （或把 feature/notify-api 合进你部署的分支后再 git pull）" >&2
    exit 1
fi
echo "✅ 通知接口代码在位"

echo "=== 2/4 配置 notify_api_key ==="
if [[ ! -f "$SECRETS" ]]; then
    echo "❌ 找不到 $SECRETS" >&2
    exit 1
fi
if grep -qE '^notify_api_key:' "$SECRETS"; then
    echo "✅ 已有 notify_api_key，不覆盖"
else
    KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
    printf 'notify_api_key: "%s"\n' "$KEY" >> "$SECRETS"
    chmod 600 "$SECRETS"
    echo "✅ 已生成并写入 notify_api_key"
    echo "   KEY: $KEY"
    echo "   ⚠ 记下来 —— 外部服务器要用这把 KEY 调用接口"
fi

echo "=== 3/4 重启服务 ==="
systemctl restart checkgprobot
sleep 3
if systemctl is-active --quiet checkgprobot; then
    echo "✅ 服务起来了"
else
    echo "❌ 服务没起来，看日志:" >&2
    echo "   journalctl -u checkgprobot -n 50 --no-pager" >&2
    exit 1
fi

# 确认路由注册了（没配 KEY 时路由不注册，外部访问 404）
if ! grep -qE 'notify_api_key' /opt/checkgprobot/src/config.py; then
    echo "❌ 当前分支的 src/config.py 不认识 notify_api_key —— 代码版本不对" >&2
    exit 1
fi

echo "=== 4/4 验证 ==="
KEY_VAL=$(python3 -c "
import yaml
print(yaml.safe_load(open('$SECRETS'))['notify_api_key'])
")

echo "--- 没带 KEY（期望 401）---"
curl -sS -o /tmp/_notify_noauth.txt -w "HTTP %{http_code}\n" -X POST "$API" \
    -H "Content-Type: application/json" \
    -d '{"project_id":"WW-001","apk_url":"https://example.com/a.apk"}'
cat /tmp/_notify_noauth.txt; echo

echo "--- 带 KEY + 不存在的项目（期望 404 + 管理员群告警，不发客户群）---"
curl -sS -o /tmp/_notify_404.txt -w "HTTP %{http_code}\n" -X POST "$API" \
    -H "Authorization: Bearer $KEY_VAL" \
    -H "Content-Type: application/json" \
    -d '{"project_id":"__NOT_A_REAL_PROJECT__","apk_url":"https://example.com/a.apk"}'
cat /tmp/_notify_404.txt; echo

echo
echo "=============================================================="
echo "接口已就绪: $API"
echo "KEY: $KEY_VAL"
echo
echo "接下来在真实客户群里发一条（会真的发出去，客户可见）："
cat <<EOF
curl -sS -X POST "$API" \\
  -H "Authorization: Bearer $KEY_VAL" \\
  -H "Content-Type: application/json" \\
  -d '{"project_id":"<真实项目号>","apk_url":"https://<你的APK地址>","machine_configured":true}'
EOF
echo "=============================================================="
