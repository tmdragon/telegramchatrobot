#!/usr/bin/env bash
# 最终确认：用唯一内容重测，验证 admin_alerted=true 且告警真的发出。
set -uo pipefail

API=http://127.0.0.1:8080/api/v1/notify/project
KEY=$(cat /root/notify_api_key.txt)
STAMP=$(date +%s)

echo "=== 唯一内容重测：匹配不到项目 ==="
curl -sS -o /tmp/_f1.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d "{\"project_id\":\"__FINAL_${STAMP}__\",\"apk_url\":\"https://e.com/${STAMP}.apk\"}"
cat /tmp/_f1.txt; echo

echo "=== 唯一内容重测：AD 冲突 ==="
curl -sS -o /tmp/_f2.txt -w 'HTTP %{http_code}\n' -X POST "$API" \
    -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d "{\"project_id\":\"WW-001\",\"apk_url\":\"https://e.com/${STAMP}.apk\",\"ad_info\":\"__WRONG_${STAMP}__\"}"
cat /tmp/_f2.txt; echo

echo
echo "=== notify_log 最近记录 ==="
cd /opt/checkgprobot
python3 - <<'PYEOF'
import sqlite3
c = sqlite3.connect('data/checkgprobot.db')
for r in c.execute("SELECT id, substr(dedup_key,1,50), chat_id, success, sent_at "
                    "FROM notify_log ORDER BY id DESC LIMIT 5"):
    print(f"  {r}")
PYEOF

echo
echo "=== 服务状态 ==="
systemctl is-active checkgprobot
journalctl -u checkgprobot --since '3 minutes ago' --no-pager | grep -ciE 'traceback|error' | xargs -I{} echo "近 3 分钟错误行数: {}"
