# -*- coding: utf-8 -*-
"""每 10 分钟自动同步一次微信消息到看板（decrypt + import，不含 AI 分析）

原理：
- 微信 PC 版登录状态下，快照+解密+增量导入最新消息到分析库 store.db
- 看板页面每 60 秒轮询 /api/tasks，读的就是 store.db → 数据自动变新
- AI 分析（提取任务）不在此循环内：那步要人（或 AI 会话）做判断，
  继续走"跑微信日报"流程

用法：
  python tools/sync_loop.py            # 前台运行（Ctrl+C 停止）
  pythonw tools/sync_loop.py           # 后台静默运行（任务管理器里结束 pythonw）
"""
import os
import subprocess
import sys
import time
import traceback

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(BASE, "main.py")
LOG = os.path.join(BASE, "data", "sync.log")
INTERVAL = 10 * 60  # 10 分钟

# 规避本机代理（127.0.0.1:7897 常没开）导致的 pip/requests 卡死问题
ENV = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy")}
ENV["NO_PROXY"] = "*"
ENV["PYTHONIOENCODING"] = "utf-8"

# Windows 下无窗口进程（pythonw）起子进程时，若对方是控制台程序会闪黑框；
# 加 CREATE_NO_WINDOW 抑制（非 Windows 无此标志，取 0）
CREATE_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def sync_once():
    # decrypt + import-msgs；--quiet 不存在则输出也无妨，日志里能看到进度
    r = subprocess.run([sys.executable, "-X", "utf8", MAIN, "prep", "--date",
                        time.strftime("%Y-%m-%d")],
                       cwd=BASE, env=ENV, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=300,
                       creationflags=CREATE_FLAGS)
    tail = (r.stdout or "").strip().splitlines()
    ok = r.returncode == 0
    log(("同步成功 | " if ok else "同步失败: ") + (tail[-1] if tail else r.stderr[-200:]))
    return ok


if __name__ == "__main__":
    log(f"同步循环启动，每 {INTERVAL // 60} 分钟一次（微信需保持登录）")
    while True:
        try:
            sync_once()
        except KeyboardInterrupt:
            log("手动停止")
            break
        except Exception:
            log("异常:\n" + traceback.format_exc())
        # sleep 可被 Ctrl+C 打断
        try:
            time.sleep(INTERVAL)
        except KeyboardInterrupt:
            log("手动停止")
            break
