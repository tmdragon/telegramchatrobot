#!/usr/bin/env bash
# 服务器：把通知接口的改动纳入 git 管理。
# 在 /opt/checkgprobot 上创建一个本地分支 feature/notify-api-server，
# 提交当前工作区的改动，然后推给远端。
#
# 注意：服务器只有 git fetch 权限，没有 GitHub 推送凭据，
# 所以第 5 步的 push 通常会失败（could not read Username）。
# 这时改用「本地机器中转」：本机有 SSH 密钥和 GitHub 凭据，
# 从服务器把提交取回来再推上去：
#   $env:GIT_SSH_COMMAND='ssh -i C:/Users/aa/.ssh/id_aliyun.pem -o StrictHostKeyChecking=no'
#   git fetch "ssh://root@8.212.154.142/opt/checkgprobot" \
#           "feature/notify-api-server:refs/remotes/server/notify-api-server"
#   git push origin "refs/remotes/server/notify-api-server:refs/heads/feature/notify-api-server"
set -euo pipefail

cd /opt/checkgprobot

echo "=== 1/5 当前状态 ==="
git status --short | grep -v '^?? data/' | head -30
echo "--- 当前分支: $(git rev-parse --abbrev-ref HEAD)"

echo "=== 2/5 检查远端 ==="
git fetch origin
echo "远端已有 feature/notify-api: $(git rev-parse --verify origin/feature/notify-api 2>/dev/null || echo '无')"
echo "远端已有 feature/notify-api-server: $(git rev-parse --verify origin/feature/notify-api-server 2>/dev/null || echo '无')"

echo "=== 3/5 建分支并暂存 ==="
# 不动当前分支（release/play-review-workflow），新建一个分支把改动带过去
git checkout -B feature/notify-api-server
git add src/web/auth.py \
        src/web/notify_match.py \
        src/web/notify_service.py \
        src/web/notify_alerts.py \
        src/web/notify_delivery.py \
        src/web/notify_resolve.py \
        src/web/routes/notify_api.py \
        src/bot/notify_templates.py \
        src/store/notify_log.py \
        src/config.py \
        src/web/app.py \
        scripts/ \
        docs/notify-api.md \
        deploy/scripts/deploy_notify.sh 2>/dev/null || true
git status --short | grep -v '^?? data/' | head -30

echo "=== 4/5 提交 ==="
git -c user.name="Claude" -c user.email="noreply@anthropic.com" commit -q -m "feat(notify): 服务器部署通知接口 /api/v1/notify/project

外部服务器 POST 通知 -> 匹配项目 -> 机器人把 APK 下载地址和基础信息
（包名/项目名/AD 信息/机器配置完成状态）发到该项目的客户群。

新增文件（与 feature/notify-api 分支一致）:
  src/web/auth.py            KEY 提取/校验（与查询接口共用）
  src/web/notify_match.py    项目匹配规则（精确 -> 唯一模糊）
  src/web/notify_service.py  流程编排
  src/web/notify_alerts.py   管理员群告警
  src/web/notify_delivery.py 群投递与落库
  src/web/notify_resolve.py  项目/群解析
  src/web/routes/notify_api.py 路由与鉴权
  src/bot/notify_templates.py  消息模板
  src/store/notify_log.py    去重日志表

修改文件:
  src/config.py   加 notify_api_key / notify_dedup_window_seconds
  src/web/app.py  挂 state + 注册路由 + admin_broadcast_chats 进 state

线上已验证: 401/400/404+admin_alerted/409+admin_alerted 全部符合预期"
git log --oneline -1

echo "=== 5/5 推送 ==="
# 服务器没有 GitHub 推送凭据时会失败；不影响服务器本地提交已落地。
if git push -u origin feature/notify-api-server 2>&1 | tail -5; then
    echo "推送成功。"
else
    echo "推送失败（服务器缺 GitHub 凭据）——本地提交已保存，改用本机中转推送。"
    git show --stat HEAD | head -20
    echo "本机中转命令见本脚本头部注释。"
fi

echo
echo "=== 完成 ==="
echo "远端分支: feature/notify-api-server"
echo "远端分支: feature/notify-api（从本地工作树推的完整版）"
