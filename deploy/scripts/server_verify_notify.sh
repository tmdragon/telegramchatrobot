#!/usr/bin/env bash
# 服务器端通知接口验证（只读验证，不往客户群发消息）。
set -uo pipefail

API=http://127.0.0.1:8080/api/v1/notify/project
KEY=$(cat /root/notify_api_key.txt)

echo "=== 1) 没带 KEY（期望 401）==="
curl -sS -o /tmp/_n1.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H 'Content-Type: application/json' \
    -d '{"project_id":"WW-001","apk_url":"https://e.com/a.apk"}'
cat /tmp/_n1.txt; echo

echo "=== 2) 错误 KEY（期望 401）==="
curl -sS -o /tmp/_n2.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H 'Authorization: Bearer wrong-key-xxx' \
    -H 'Content-Type: application/json' \
    -d '{"project_id":"WW-001","apk_url":"https://e.com/a.apk"}'
cat /tmp/_n2.txt; echo

echo "=== 3) 真 KEY + 不存在的项目（期望 404 + admin_alerted）==="
curl -sS -o /tmp/_n3.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d '{"project_id":"__NOT_A_REAL_PROJECT__","apk_url":"https://e.com/a.apk"}'
cat /tmp/_n3.txt; echo

echo "=== 4) 真 KEY + 真实项目 + 错的 AD（期望 409 + admin_alerted，不发客户群）==="
curl -sS -o /tmp/_n4.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d '{"project_id":"WW-001","apk_url":"https://e.com/a.apk","ad_info":"__WRONG_AD__"}'
cat /tmp/_n4.txt; echo

echo "=== 5) nginx 公网入口（带 KEY 打不存在项目）==="
PUBLIC_HOST=$(grep -rhoP 'server_name\s+\K[^;]+' /etc/nginx/sites-enabled/* 2>/dev/null | head -1)
echo "server_name: ${PUBLIC_HOST:-未找到}"
if [ -n "${PUBLIC_HOST:-}" ]; then
    curl -sS -o /tmp/_n5.txt -w 'HTTP %{http_code}\n' -X POST "http://$PUBLIC_HOST/api/v1/notify/project" \
        -H "Authorization: Bearer $KEY" \
        -H 'Content-Type: application/json' \
        -d '{"project_id":"__NOT_A_REAL_PROJECT__","apk_url":"https://e.com/a.apk"}'
    cat /tmp/_n5.txt; echo
fi

echo
echo "=== KEY（交给外部服务器用）==="
echo "$KEY"
