#!/usr/bin/env bash
# 服务器：往真实客户群发一条真实的测试通知（默认项目 WW-001）。
#
# 用法：
#   bash /tmp/server_send_real_test.sh                      # 真发（会出现在客户群里）
#   bash /tmp/server_send_real_test.sh dry                  # 只打印请求内容，不发
#   bash /tmp/server_send_real_test.sh WW-002 https://cdn.example.com/x.apk
#
# KEY 只在服务器上读取（/root/notify_api_key.txt），不会落到本机。
set -uo pipefail

MODE="${3:-send}"
PROJECT_ID="${1:-WW-001}"
APK_URL="${2:-https://cdn.example.com/WW-001-test.apk}"

KEY_FILE=/root/notify_api_key.txt
if [ ! -f "$KEY_FILE" ]; then
    echo "找不到 KEY 文件 ${KEY_FILE}" >&2
    exit 1
fi
KEY=$(cat "$KEY_FILE")

BODY="{\"project_id\":\"${PROJECT_ID}\",\"apk_url\":\"${APK_URL}\",\"machine_configured\":true}"

echo "模式      : ${MODE}"
echo "项目编号  : ${PROJECT_ID}"
echo "APK 地址  : ${APK_URL}"
echo "KEY       : 已从 ${KEY_FILE} 读取（不显示）"
echo "请求体    : ${BODY}"
echo

if [ "$MODE" = "dry" ]; then
    echo "[dry] 未发送。"
    exit 0
fi

echo "发送中…"
curl -sS -i -X POST http://127.0.0.1:8080/api/v1/notify/project \
    -H "Authorization: Bearer ${KEY}" \
    -H "Content-Type: application/json" \
    -d "${BODY}"
echo
