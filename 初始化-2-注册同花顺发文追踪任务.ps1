# 注册「同花顺发文追踪-全能的野人」计划任务
# 触发规则：
#   1) 周一至周五 00:00 起，每 30 分钟一次，持续 9 小时（至 09:00）
#   2) 周一至周五 09:00 起，每 1 分钟一次，持续 6 小时 30 分（至 15:30）
#   3) 周一至周五 15:30 起，每 3 分钟一次，持续 8 小时 30 分（至 24:00）
#   4) 周六、周日 00:00 起，每 15 分钟一次，持续 24 小时（至次日 00:00）
# 桌面通知：检出新发文时发 Windows 系统 Toast（双通道，网页侧同时弹浏览器通知）。

$ErrorActionPreference = 'Stop'

$TaskName = '同花顺发文追踪-全能的野人'
# 本脚本在仓库根目录，vbs 在「同花顺博主追踪」子目录；基于脚本自身位置推导，换电脑 / 换目录无需改脚本
$VbsPath = Join-Path $PSScriptRoot '同花顺博主追踪\run-hidden.vbs'
if (-not (Test-Path -LiteralPath $VbsPath)) {
    throw "找不到启动脚本：$VbsPath"
}

$Action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument ('"' + $VbsPath + '"')

$Rep1  = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
          -RepetitionInterval (New-TimeSpan -Minutes 1) `
          -RepetitionDuration (New-TimeSpan -Hours 6 -Minutes 30)
$Rep3  = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
          -RepetitionInterval (New-TimeSpan -Minutes 3) `
          -RepetitionDuration (New-TimeSpan -Hours 8 -Minutes 30)
$Rep30Night = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
          -RepetitionInterval (New-TimeSpan -Minutes 30) `
          -RepetitionDuration (New-TimeSpan -Hours 9)
$Rep15Weekend = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
          -RepetitionInterval (New-TimeSpan -Minutes 15) `
          -RepetitionDuration (New-TimeSpan -Hours 24)

$T1 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '09:00'
$T1.Repetition = $Rep1.Repetition

$T2 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '15:30'
$T2.Repetition = $Rep3.Repetition

$T3 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At '00:00'
$T3.Repetition = $Rep30Night.Repetition

$T4 = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Saturday,Sunday -At '00:00'
$T4.Repetition = $Rep15Weekend.Repetition

$Settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10)

$Principal = New-ScheduledTaskPrincipal -UserId ("$env:USERDOMAIN\$env:USERNAME") -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger @($T1, $T2, $T3, $T4) `
    -Settings $Settings -Principal $Principal `
    -Description '抓取【全能的野人】新发文：工作日 00:00-09:00 每 30 分钟、09:00-15:30 每 1 分钟、15:30-24:00 每 3 分钟；周末每 15 分钟；检出新发文时发桌面系统通知' `
    -Force | Out-Null

Write-Output '任务注册完成'
Get-ScheduledTask -TaskName $TaskName | Select-Object TaskName, State | Format-List
(Get-ScheduledTask -TaskName $TaskName).Triggers | ForEach-Object {
    "触发: $($_.StartBoundary) | 间隔: $($_.Repetition.Interval) | 持续: $($_.Repetition.Duration)"
}
