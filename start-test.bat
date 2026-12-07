@echo off
chcp 65001 >nul
title checkGPRobot Notify API - Local Test
cd /d "D:\soft\checkGPRobot\.worktrees\notify-api"

echo ============================================================
echo   checkGPRobot Notify API - Local Test
echo   Real project data, real group mappings.
echo   DRY RUN: messages are printed only, NOT sent to Telegram.
echo ============================================================
echo.

python scripts\serve_notify_test.py --dry-run --selftest

echo.
echo ============================================================
echo   Done. Press any key to close.
echo ============================================================
pause >nul
