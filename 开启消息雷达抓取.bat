@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

REM 开启抓取 = 调用注册脚本，重新注册 Windows 计划任务
REM 触发规则：工作日 09:00-15:30 每 2 分钟、其余时段每 15 分钟、周末每 15 分钟
REM 注：消息雷达只写 data/news-radar.json，页面只读，不参与任何信号计算

echo 正在注册计划任务「消息雷达抓取」……
echo.
powershell -NoProfile -ExecutionPolicy Bypass -File "初始化-3-注册消息雷达抓取任务.ps1"
echo.
pause
