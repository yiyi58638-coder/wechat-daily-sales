# -*- coding: utf-8 -*-
"""微信日报系统每日备份核心（V1.12.1）

用 SQLite 在线备份 API 先做一致性快照（规避备份时 sync_loop 正在写库导致半写坏库），
再与 config.json 一起打 zip 写到多位置，滚动保留最近 14 份。
备份位置从 config.json 的可选字段 backup_dirs 读（个人环境归个人配置，程序零个人路径；
未配置则默认 <项目上级>/wechat_todo_backup）。幂等可手动重跑；动作追加 data/autostart.log。
"""
import datetime
import json
import logging
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "store.db"
CONFIG = ROOT / "config.json"
LOG = ROOT / "data" / "autostart.log"
KEEP = 14
logging.getLogger().setLevel(logging.WARNING)  # 压 zip 内部的滚动日志降噪


def targets() -> list:
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        dirs = cfg.get("backup_dirs")
    except Exception:
        dirs = None
    return [Path(d) for d in dirs] if dirs else [ROOT.parent / "wechat_todo_backup"]


def log(msg: str) -> None:
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{stamp}  {msg}\n")


def snapshot(dst: Path) -> None:
    """SQLite 在线备份 API：任何时刻取到的都是完整一致的库文件。"""
    src = sqlite3.connect(STORE)
    out = sqlite3.connect(dst)
    with out:
        src.backup(out)
    out.close()
    src.close()


def main() -> None:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    name = f"wxdata-{stamp}.zip"
    tmp = Path(tempfile.mkdtemp(prefix="wxbackup-"))
    try:
        snapshot(tmp / "store.db")
        if CONFIG.exists():
            shutil.copy(CONFIG, tmp / "config.json")
        for d in targets():
            if not Path(d.anchor).exists():
                log(f"备份位置 {d} 所在盘不在线，跳过")
                continue
            d.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(d / name, "w", zipfile.ZIP_DEFLATED) as z:
                for p in sorted(tmp.iterdir()):
                    z.write(p, p.name)
            olds = sorted(d.glob("wxdata-*.zip"), reverse=True)
            for old in olds[KEEP:]:
                old.unlink()
            log(f"备份完成 -> {d / name}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
