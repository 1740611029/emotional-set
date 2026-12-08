@echo off
chcp 65001 >nul
setlocal
set "TASK=消息雷达抓取"

REM 停止抓取 = 删除已注册的 Windows 计划任务
REM 先结束正在运行中的实例（若有），再删除注册

schtasks /End /TN "%TASK%" >nul 2>&1
schtasks /Delete /TN "%TASK%" /F >nul 2>&1

if errorlevel 1 (
  echo 未找到计划任务「%TASK%」，可能之前已经停止过。
) else (
  echo 已删除计划任务「%TASK%」，消息雷达抓取已停止。
  echo 页面只读已生成的产物，停止后列表不再更新；如需重新开启，请双击「开启消息雷达抓取.bat」。
)
echo.
pause
