#!/usr/bin/env bash
# 通过公网 HTTPS 入口验证通知接口。
set -uo pipefail

KEY=$(cat /root/notify_api_key.txt)
API=https://gplove.me/api/v1/notify/project

echo "=== 1) 公网 HTTPS + 真 KEY + 不存在的项目（期望 404 + admin_alerted）==="
curl -sS -o /tmp/_p1.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d '{"project_id":"__NOT_A_REAL_PROJECT__","apk_url":"https://e.com/a.apk"}'
cat /tmp/_p1.txt; echo

echo "=== 2) 公网 HTTPS + 错误 KEY（期望 401）==="
curl -sS -o /tmp/_p2.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H 'Authorization: Bearer wrong-key-xxx' \
    -H 'Content-Type: application/json' \
    -d '{"project_id":"WW-001","apk_url":"https://e.com/a.apk"}'
cat /tmp/_p2.txt; echo

echo "=== 3) 公网 HTTPS + 真 KEY + 真实项目 + 错的 AD（期望 409，不发客户群）==="
curl -sS -o /tmp/_p3.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d '{"project_id":"WW-001","apk_url":"https://e.com/a.apk","ad_info":"__WRONG_AD__"}'
cat /tmp/_p3.txt; echo

echo "=== 4) 公网 HTTPS + 缺参数（期望 400）==="
curl -sS -o /tmp/_p4.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d '{"apk_url":"https://e.com/a.apk"}'
cat /tmp/_p4.txt; echo
