' 微信任务看板开机自启（后台静默运行 pythonw，无窗口）
' 安装：把下方路径改为本项目实际目录后，将本文件复制到 启动文件夹（Win+R 输入 shell:startup）
CreateObject("WScript.Shell").Run "cmd /c cd /d <WXAI_DIR> && pythonw -X utf8 main.py board --quiet", 0, False
