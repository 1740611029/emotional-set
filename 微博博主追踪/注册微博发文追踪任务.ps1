# 注册「微博发文追踪-全能的野人」计划任务
# 触发规则：全天每 10 分钟一次（微博转录稿多为盘后发布，全天覆盖比只盯盘中更稳妥）
# 单轮采集由 VBS 静默启动，脚本内部自带 3 分钟并发锁，撞车自动跳过。

$ErrorActionPreference = 'Stop'

$TaskName = '微博发文追踪-全能的野人'
$VbsPath = Join-Path $PSScriptRoot 'run-hidden.vbs'
if (-not (Test-Path -LiteralPath $VbsPath)) {
    throw "找不到启动脚本：$VbsPath"
}

$Action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument ('"' + $VbsPath + '"')

# 全天每 10 分钟一次：每日 00:00 由 Daily 触发器重新起算，持续 24 小时覆盖全天。
# 注意 1：不能用 -Once + 24h 重复，那只在注册当天有效，跨天后 StopAtDurationEnd 会永久停摆
#         （2026-12-18 事故：注册于 12-17，12-18 00:00 后任务再未运行，漏抓当日发文）。
# 注意 2：PowerShell 5.1 的 -Daily 参数集不接受 -RepetitionInterval/-RepetitionDuration，
#         需先由 -Once 生成 Repetition 对象再挂到 Daily 触发器上（实测有效）。
$Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
                 -RepetitionInterval (New-TimeSpan -Minutes 10) `
                 -RepetitionDuration (New-TimeSpan -Hours 24)).Repetition
$Trigger = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date
$Trigger.Repetition = $Repetition

$Settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 5)

$Principal = New-ScheduledTaskPrincipal -UserId ("$env:USERDOMAIN\$env:USERNAME") -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger `
    -Settings $Settings -Principal $Principal `
    -Description '采集【全能的野人_】微博转录发文（新浪聚合页），全天每 10 分钟一次，静默执行，输出追加到 微博博主追踪\logs\run.log' `
    -Force | Out-Null

Write-Output '任务注册完成'
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-List
(Get-ScheduledTask -TaskName $TaskName).Triggers | ForEach-Object {
    "触发: $($_.StartBoundary) | 间隔: $($_.Repetition.Interval) | 持续: $($_.Repetition.Duration)"
}
