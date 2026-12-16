@echo off
chcp 65001 >nul
setlocal
title DigitalPlat 自动续期 - Windows 一键部署
fltmc >nul 2>&1
if errorlevel 1 (
    echo 正在请求管理员权限...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b 0
)
echo 正在启动 Windows 一键部署脚本...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Windows一键部署.ps1" %*
set "RC=%ERRORLEVEL%"
echo.
if not defined DIGITALPLAT_NO_PAUSE pause
exit /b %RC%