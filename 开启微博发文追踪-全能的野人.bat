@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

REM 开启追踪 = 调用已有的注册脚本，重新注册 Windows 计划任务
REM 注册脚本内含触发规则：全天每 10 分钟一次（脚本在 微博博主追踪 目录下）

echo 正在注册计划任务「微博发文追踪-全能的野人」……
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0微博博主追踪\注册微博发文追踪任务.ps1"
echo.
pause
