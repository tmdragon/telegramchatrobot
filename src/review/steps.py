"""提审自动化的步骤序列（worker 与构建流程共用）。

抽出来是为了让 :mod:`src.review.worker` 和 :mod:`src.review.build_flow` 都能拿到同一份
步骤键，而不必互相 import。
"""
from __future__ import annotations

BUILD_STEP_KEY = "build_aab"

STEP_KEYS = (
    "resolve_inputs",
    BUILD_STEP_KEY,
    "open_remote_desktop",
    "download_aab_on_vps",
    "verify_sha256",
    "upload_to_play_console",
    "submit_for_review",
)

# 前五步由 worker 自动完成（build_aab 没链接时才会真跑，否则直接 skipped）；
# 后两步等人工。
AUTOMATED_STEP_KEYS = STEP_KEYS[:5]
UPLOAD_STEP_KEY = "upload_to_play_console"
