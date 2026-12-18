' 微信日报系统自启无窗壳（V1.12.1）：计划任务/启动文件夹调 wscript 跑本文件，零窗口闪现
' ps1 路径按本文件所在目录动态推导（同目录），项目整体挪位置不用改这里
Dim sh, here, ps1
Set sh = CreateObject("WScript.Shell")
here = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
ps1 = """" & here & "\autostart.ps1"""
sh.Run "powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File " & ps1, 0, False
