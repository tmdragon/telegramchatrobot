#!/usr/bin/env bash
# 排查 notify_log 里的记录（去重是否挡住了告警）。
cd /opt/checkgprobot
python3 - <<'PYEOF'
import sqlite3, datetime
c = sqlite3.connect('data/checkgprobot.db')
rows = list(c.execute(
    "SELECT id, dedup_key, notify_id, project_id, chat_id, success, error, sent_at "
    "FROM notify_log ORDER BY id DESC LIMIT 20"))
print(f"notify_log 记录数: {len(rows)}")
for r in rows:
    print(f"  id={r[0]} key={str(r[1])[:44]} chat={r[4]} ok={r[5]} err={r[6]} at={r[7]}")
if not rows:
    print("  (空)")
PYEOF
