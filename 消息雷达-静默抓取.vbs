' ============================================================
' 消息雷达 · 静默抓取启动器（Windows 计划任务调用）
' 仿 同花顺博主追踪\run-hidden.vbs：无控制台窗口、Python 路径自动探测。
' 每轮执行一次单轮抓取（python -m pipeline.news_radar），节奏由计划任务控制。
' 输出追加到 logs\news-radar-task.log，便于排查；路径全部基于脚本自身位置推导，
' 换电脑 / 换目录无需改脚本。
' ============================================================
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

projectDir = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\") - 1)
sh.CurrentDirectory = projectDir

If Not fso.FolderExists(projectDir & "\logs") Then fso.CreateFolder projectDir & "\logs"
logFile = projectDir & "\logs\news-radar-task.log"
pyExe = projectDir & "\.venv\Scripts\python.exe"

If Not fso.FileExists(pyExe) Then
  fso.OpenTextFile(logFile, 8, True).WriteLine "[" & Now & "] [ERROR] python not found: " & pyExe
  WScript.Quit 1
End If

' 与野人 run-hidden.vbs 一致：直接运行解释器，不套 cmd /c（中文路径下 cmd 引号嵌套会失败）。
' 抓取结果写 data/news-radar.json，运行摘要由 pipeline 自己追加到日志。
sh.Run """" & pyExe & """ -m pipeline.news_radar", 0, False
