#!/usr/bin/env bash
# 服务器：把线上分支上的两个补丁文件取出来（基于 release/play-review-workflow）。
set -euo pipefail
cd /opt/checkgprobot
git show HEAD:src/config.py > /tmp/server_config.py
git show HEAD:src/web/app.py > /tmp/server_app.py
echo "config.py lines: $(wc -l < /tmp/server_config.py)"
echo "app.py lines: $(wc -l < /tmp/server_app.py)"
echo "--- config.py notify 相关:"
grep -n 'notify' /tmp/server_config.py || echo "(无)"
echo "--- app.py notify 相关:"
grep -n 'notify' /tmp/server_app.py || echo "(无)"
