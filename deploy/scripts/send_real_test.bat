@echo off
chcp 65001 >nul
title checkGPRobot Notify API - REAL send to customer group
setlocal

set SSH=%SystemRoot%\System32\OpenSSH\ssh.exe
set SCP=%SystemRoot%\System32\OpenSSH\scp.exe
set KEY=%USERPROFILE%\.ssh\id_aliyun.pem
set SH=D:\soft\checkGPRobot\.worktrees\notify-api\deploy\scripts\server_send_real_test.sh
set SERVER=root@8.212.154.142

echo ============================================================
echo   checkGPRobot Notify API - REAL TEST MESSAGE
echo.
echo   A REAL message will be posted into the REAL customer
echo   Telegram group of the project you type below.
echo   The message cannot be deleted automatically.
echo.
echo   The API key stays on the server, it is never copied here.
echo ============================================================
echo.

set PROJ=WW-001
set APK=https://cdn.example.com/WW-001-test.apk
set /p PROJ="Project id [Enter = WW-001]: "
set /p APK="APK download url [Enter = test url]: "
if "%PROJ%"=="" set PROJ=WW-001
if "%APK%"=="" set APK=https://cdn.example.com/WW-001-test.apk

echo.
echo ---------------------------------------------------
echo   Project id : %PROJ%
echo   APK url    : %APK%
echo ---------------------------------------------------
echo.

set ANS=
set /p ANS="Type YES to send it now: "
if /i not "%ANS%"=="YES" (
    echo.
    echo Cancelled - nothing was sent.
    pause >nul
    exit /b 0
)

%SCP% -i "%KEY%" -o StrictHostKeyChecking=no "%SH%" %SERVER%:/tmp/server_send_real_test.sh
if errorlevel 1 (
    echo.
    echo UPLOAD FAILED - nothing was sent.
    pause >nul
    exit /b 1
)

%SSH% -i "%KEY%" -o StrictHostKeyChecking=no %SERVER% "bash /tmp/server_send_real_test.sh '%PROJ%' '%APK%'"
echo.
echo ============================================================
echo   Sent. Open the customer group of %PROJ% in Telegram
echo   to see the message.
echo.
echo   Note: the same message is skipped within 10 minutes
echo   (dedup window). Press any key to close.
echo ============================================================
pause >nul
