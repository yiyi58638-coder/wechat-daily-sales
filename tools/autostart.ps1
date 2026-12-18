# 微信日报系统开机自启（V1.12.1）：看板(8899) + sync_loop 缺谁补谁，幂等可重复执行
# 触发：启动文件夹快捷方式「微信日报自启」(登录时) → autostart.vbs 无窗壳 → 本脚本
# 路径全部动态推导（项目根=本脚本上级），pythonw 路径优先读 config.json 的可选字段 pythonw，
# 未配置则用 PATH 里的——本机首次使用请在 config.json 加 "pythonw": "你的pythonw绝对路径"
$ErrorActionPreference = 'SilentlyContinue'
Start-Sleep -Seconds 15  # 开机缓冲：等别的自启程序先跑，减少资源争抢
$root = Split-Path $PSScriptRoot -Parent
$log = Join-Path $root 'data\autostart.log'

$py = $null
try { $py = (Get-Content (Join-Path $root 'config.json') -Raw | ConvertFrom-Json).pythonw } catch {}
if (-not $py) { $py = (Get-Command pythonw -ErrorAction SilentlyContinue).Source }
if (-not $py) { "pythonw 未找到：请在 config.json 配置 pythonw 字段" | Out-File $log -Append -Encoding utf8; exit 1 }

function Log($msg) {
    (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + '  ' + $msg | Out-File -FilePath $log -Append -Encoding utf8
}

# 1) 看板：8899 端口在监听 = 活着（比查进程名可靠，防止起第二个绑不上端口）
$board = Get-NetTCPConnection -LocalPort 8899 -State Listen
if ($board) {
    Log '看板已在运行(8899)，跳过'
} else {
    Start-Process $py -ArgumentList '-X','utf8','main.py','board','--quiet' -WorkingDirectory $root
    Log '看板已拉起'
}

# 2) sync_loop：按命令行匹配（pythonw 无窗口，只能查 Win32_Process 的 CommandLine）
$loop = Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -match 'sync_loop' }
if ($loop) {
    Log 'sync_loop 已在运行，跳过'
} else {
    Start-Process $py -ArgumentList (Join-Path $root 'tools\sync_loop.py') -WorkingDirectory $root
    Log 'sync_loop 已拉起'
}
