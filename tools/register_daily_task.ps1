# 注册每日微信分析计划任务（需以管理员身份运行本脚本）
# 时间从 config.json 的 daily.report_hour / report_minute 读取，默认 09:30
# 注意：任务以最高权限运行（密钥提取需要读取微信进程内存）
# 安装：把 $workDir 改为本项目实际目录

$ErrorActionPreference = "Stop"
$taskName = "WeChatDailyReport"
$workDir = "<WXAI_DIR>"

# 读取配置时间
$cfg = Get-Content (Join-Path $workDir "config.json") -Encoding UTF8 | ConvertFrom-Json
$hour = $cfg.daily.report_hour
if (-not $hour) { $hour = 9 }
$minute = $cfg.daily.report_minute
if (-not $minute) { $minute = 30 }
$time = "{0:D2}:{1:D2}" -f [int]$hour, [int]$minute

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -Command `"Set-Location '$workDir'; python -X utf8 main.py daily *>> '$workDir\data\daily.log'`""
$trigger = New-ScheduledTaskTrigger -Daily -At $time
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -RunLevel Highest -LogonType Interactive

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $Principal -Force | Out-Null

Write-Host "已注册计划任务 [$taskName]：每天 $time 运行（最高权限）"
Write-Host "前提：电脑开机且微信已登录工作号（建议微信设为开机自启并自动登录）"
Write-Host "手动测试：schtasks /run /tn $taskName 或在任务计划程序中运行"
