# -*- coding: utf-8 -*-
"""房产销售微信日报（客户跟进+关系洞察）- 主入口

用法:
  python main.py accounts          列出微信账号目录及活跃时间
  python main.py decrypt           快照+解密数据库（密钥缓存失效时自动扫内存）
  python main.py schema [库名]     查看解密后数据库的表结构（探测用）
  python main.py import-msgs       增量导入消息到分析库
  python main.py sessions          列出会话（用于配置白名单）
  python main.py analyze [--date YYYY-MM-DD]  LLM分析指定日期(默认昨天)
  python main.py daily             一条龙：decrypt + import + analyze
"""
import os
import sys
import json
import argparse
import datetime


def cmd_accounts(args, cfg):
    from wxai.config import Config
    print(f"微信数据目录: {cfg.wechat_files_dir}")
    for name, path in sorted(cfg.account_dirs().items()):
        msg_dir = os.path.join(path, "db_storage", "message")
        latest = ""
        if os.path.isdir(msg_dir):
            times = [f.stat().st_mtime for f in os.scandir(msg_dir) if f.name.endswith(".db")]
            if times:
                latest = datetime.datetime.fromtimestamp(max(times)).strftime("%Y-%m-%d %H:%M")
        print(f"  {name}  最近消息库写入: {latest or '无'}")


def cmd_decrypt(args, cfg):
    from wxai.wxkey import KeyStore
    from wxai.wxdb import decrypt_all
    keystore = KeyStore(cfg.keys_file)
    results = decrypt_all(cfg, keystore)
    total = sum(len(v) for v in results.values())
    print(f"完成：共解密 {total} 个库")
    for account, dbs in results.items():
        print(f"  [{account}]")
        for db in dbs:
            print(f"    {db}")


def cmd_schema(args, cfg):
    import sqlite3
    import glob
    name_filter = args.db or ""
    dbs = glob.glob(os.path.join(cfg.decrypted_dir, "**", "*.db"), recursive=True)
    for db in sorted(dbs):
        rel = os.path.relpath(db, cfg.decrypted_dir)
        if name_filter and name_filter not in rel:
            continue
        print(f"\n===== {rel} =====")
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            print("表: " + ", ".join(tables))
            if args.tables:
                for t in tables:
                    print(f"\n  -- {t} --")
                    for row in conn.execute(f"PRAGMA table_info({t})"):
                        print(f"     {row[1]} {row[2]}")
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    print(f"     行数: {cnt}")
            conn.close()
        except Exception as e:
            print(f"  打开失败: {e}")


def cmd_import(args, cfg):
    from wxai import taskstore, extractor
    store = taskstore.connect(cfg.store_db)
    extractor.import_contacts(cfg, store)
    extractor.import_messages(cfg, store, overlap_seconds=int(cfg.daily.get("overlap_minutes", 30)) * 60)
    total = store.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    print(f"分析库消息总数: {total}")


def cmd_sessions(args, cfg):
    """从分析库列出会话清单（按近期活跃+总消息量排序），供配置白名单"""
    import sqlite3
    import time
    from wxai import taskstore
    from wxai.extractor import session_display_name
    store = taskstore.connect(cfg.store_db)
    month_ago = int(time.time()) - 30 * 86400
    for account in cfg.account_dirs():
        print(f"\n===== 账号 {account} =====")
        rows = store.execute(
            "SELECT talker, COUNT(*) total, SUM(CASE WHEN create_time>=? THEN 1 ELSE 0 END) recent "
            "FROM messages WHERE account=? GROUP BY talker ORDER BY recent DESC, total DESC LIMIT 60",
            (month_ago, account)).fetchall()
        if not rows:
            print("  分析库无消息，请先运行 decrypt + import-msgs")
            continue
        print(f"  {'近30天':>5} {'总数':>5}  会话名")
        for r in rows:
            name = session_display_name(store, account, r["talker"])
            kind = "群" if r["talker"].endswith("@chatroom") else "单聊"
            print(f"  {r['recent'] or 0:5d} {r['total']:5d}  [{kind}] {name}")
    print("\n→ 把需要分析的会话名（备注名优先）或 wxid 填入 config.json 的 whitelist 数组")


def cmd_analyze(args, cfg):
    from wxai import taskstore, analyzer, report
    date_str = getattr(args, "date", None) or (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    store = taskstore.connect(cfg.store_db)
    account = cfg.accounts[0] if cfg.accounts else next(iter(cfg.account_dirs()))
    result = analyzer.analyze_day(cfg, store, account, date_str)
    report.generate_report(cfg, store, date_str, result)


def cmd_export(args, cfg):
    """导出待分析内容（消息+任务+提交），供 Qoder agent 分析"""
    from wxai.pipeline import export_day
    date_str = getattr(args, "date", None) or (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    export_day(cfg, date_str)


def cmd_apply(args, cfg):
    """把 agent 分析结果 JSON 回写任务库并生成日报"""
    import json
    from wxai.pipeline import apply_result
    with open(args.result, "r", encoding="utf-8") as f:
        result = json.load(f)
    date_str = result.get("date") or getattr(args, "date", None) \
        or (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        apply_result(cfg, date_str, result, force=getattr(args, "force", False))
    except RuntimeError as e:
        # 防重复回写保护触发：明确告知用户原因和出路
        print(f"\n⛔ {e}")
        raise SystemExit(1)


def cmd_prep(args, cfg):
    """数据准备一条龙：decrypt + import + export（供 agent 分析前拉最新数据）"""
    cmd_decrypt(args, cfg)
    cmd_import(args, cfg)
    cmd_export(args, cfg)


def cmd_rerender(args, cfg):
    """从任务库重建指定日期的日报（不重新分析，适用于修正标注后重出日报）"""
    from wxai import taskstore
    from wxai.report import generate_report
    date_str = getattr(args, "date", None) or (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    store = taskstore.connect(cfg.store_db)
    result = {"new": [], "updated": [], "closed": []}
    rows = store.execute(
        "SELECT id, type, summary, detail, priority, related, status, first_seen, last_seen "
        "FROM tasks WHERE ? BETWEEN first_seen AND last_seen ORDER BY id", (date_str,)).fetchall()
    for r in rows:
        item = dict(r)
        quotes = [dict(q) for q in store.execute(
            "SELECT speaker, msg_time AS time, quote AS text FROM evidence WHERE task_id=? "
            "ORDER BY id DESC", (r["id"],))]
        if r["status"] == "done":
            result["closed"].append((r["id"], item))
        elif r["first_seen"] == date_str:
            result["new"].append((r["id"], item, quotes))
        else:
            result["updated"].append((r["id"], item, quotes))
    generate_report(cfg, store, date_str, result)
    store.close()


def cmd_setup(args, cfg=None):
    """首次使用向导：检测环境，生成 config.json 骨架（已存在则只报告环境）"""
    import importlib
    import subprocess
    print("=== 1. 依赖检查 ===")
    missing = []
    for mod, pkg in [("zstandard", "zstandard"), ("wechatauto", "wechatauto-replica"),
                     ("Crypto", "pycryptodome"), ("requests", "requests")]:
        try:
            importlib.import_module(mod)
            print(f"  [OK] {pkg}")
        except ImportError:
            missing.append(pkg)
            print(f"  [缺] {pkg}  →  pip install {pkg}")

    print("\n=== 2. 微信数据目录检测 ===")
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, "Documents", "xwechat_files"),
    ]
    # 常见自定义位置（微信安装时可改盘）
    for drive in "DEFG":
        candidates += [
            f"{drive}:\\xwechat_files",
            f"{drive}:\\WeChatFiles\\xwechat_files",
        ]
    found = None
    for base in candidates:
        if os.path.isdir(base):
            found = base
            print(f"  [找到] {base}")
            break
    wx_accounts = []
    if found:
        for name in sorted(os.listdir(found)):
            p = os.path.join(found, name)
            if os.path.isdir(p) and name.startswith("wxid_"):
                db_dir = os.path.join(p, "db_storage")
                if os.path.isdir(db_dir):
                    try:
                        mtime = datetime.datetime.fromtimestamp(os.path.getmtime(db_dir))
                    except OSError:
                        mtime = "?"
                    wx_accounts.append((name, mtime))
        if wx_accounts:
            print("  检测到以下账号目录（近期活跃的大概率是工作号）：")
            for name, mt in sorted(wx_accounts, key=lambda x: str(x[1]), reverse=True):
                print(f"    {name}  (db_storage 最近变动: {mt})")
        else:
            print("  [警告] 目录存在但未发现含 db_storage 的 wxid_* 账号目录，请确认微信已在 PC 登录过")
    else:
        print("  [未找到] 请确认微信 4.x 已在 PC 登录，或在 config.json 手动填写 wechat_files_dir")

    print("\n=== 3. 微信进程 ===")
    try:
        out = subprocess.run(["tasklist"], capture_output=True, text=True, timeout=10).stdout
        proc = [l.split()[0] for l in out.splitlines() if "wechat" in l.lower() or "weixin" in l.lower()]
        print("  [运行中] " + ", ".join(sorted(set(proc))) if proc else "  [未运行] 微信未启动（提取密钥需要登录中）")
    except Exception as e:
        print(f"  [跳过] {e}")

    if missing:
        print(f"\n请先安装缺失依赖: pip install {' '.join(missing)}")

    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if os.path.isfile(cfg_path):
        print(f"\nconfig.json 已存在: {cfg_path}（如需重置请先删除）")
        return
    skeleton = {
        "wechat_files_dir": found or "C:\\Users\\你的用户名\\Documents\\xwechat_files",
        "accounts": [wx_accounts[0][0]] if wx_accounts else [],
        "db_patterns": ["message/message_*.db", "contact/contact.db", "session/session.db"],
        "data_dir": "data",
        "report_dir": "",
        "llm": {},
        "whitelist": [],
        "project_dirs": [],
        "relevance": {"my_systems": [], "my_team": [], "secondary_team": [],
                      "miniapp_people": [], "mention_me": []},
        "daily": {"overlap_minutes": 30, "chunk_size": 200, "report_hour": 8, "report_minute": 30},
    }
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(skeleton, f, ensure_ascii=False, indent=2)
    print(f"\n已生成配置骨架: {cfg_path}")
    print("下一步：按 SETUP.md 向导完善配置（whitelist/relevance/project_dirs 等），")
    print("或直接把 SETUP.md 交给你的 AI 助手执行。")


def cmd_board(args, cfg):
    """启动本地任务看板（默认 http://127.0.0.1:8899）；已在运行则直接打开浏览器"""
    import socket
    import threading
    import webbrowser
    from wxai.board import run_server
    port = getattr(args, "port", None) or 8899
    url = f"http://127.0.0.1:{port}"
    quiet = bool(getattr(args, "quiet", False))
    s = socket.socket()
    try:
        s.connect(("127.0.0.1", port))
        s.close()
        webbrowser.open(url)
        print(f"看板已在运行: {url}")
        return
    except OSError:
        pass
    finally:
        s.close()
    if not quiet:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        run_server(cfg.store_db, port)
    except KeyboardInterrupt:
        print("\n看板已停止")


def cmd_daily(args, cfg):
    cmd_decrypt(args, cfg)
    cmd_import(args, cfg)
    cmd_analyze(args, cfg)


def cmd_weekly(args, cfg):
    """一键周报（V1.8.0）：按项目分块汇总一周完成/进行中 + 下周计划，默认昨天所在周"""
    from wxai import taskstore
    from wxai.report import generate_weekly
    date_str = getattr(args, "date", None) or (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    store = taskstore.connect(cfg.store_db)
    generate_weekly(cfg, store, date_str)
    store.close()


def main():
    parser = argparse.ArgumentParser(description="微信消息导出与分析")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("accounts", help="列出微信账号")
    sub.add_parser("decrypt", help="快照+解密数据库")
    p = sub.add_parser("schema", help="查看解密库表结构")
    p.add_argument("db", nargs="?", help="库名过滤(如 message_0)")
    p.add_argument("--tables", action="store_true", help="打印各表字段")
    sub.add_parser("import-msgs", help="增量导入消息")
    sub.add_parser("sessions", help="列出会话")
    p = sub.add_parser("analyze", help="LLM分析")
    p.add_argument("--date", help="分析日期 YYYY-MM-DD，默认昨天")
    p = sub.add_parser("export", help="导出待分析内容(供Qoder agent分析)")
    p.add_argument("--date", help="分析日期 YYYY-MM-DD，默认昨天")
    p = sub.add_parser("prep", help="数据准备一条龙：decrypt+import+export")
    p.add_argument("--date", help="分析日期 YYYY-MM-DD，默认昨天")
    p = sub.add_parser("apply", help="回写分析结果并生成日报")
    p.add_argument("--result", required=True, help="分析结果JSON路径")
    p.add_argument("--force", action="store_true", help="跳过防重复保护强制回写（new 事项会重复入库，慎用）")
    p = sub.add_parser("rerender", help="从任务库重建日报（不重新分析）")
    p.add_argument("--date", help="日期 YYYY-MM-DD，默认昨天")
    sub.add_parser("setup", help="首次使用向导：检测环境并生成 config.json 骨架")
    p = sub.add_parser("board", help="启动任务看板 Web 服务")
    p.add_argument("--port", type=int, default=8899, help="端口，默认8899")
    p.add_argument("--quiet", action="store_true", help="静默模式，不自动打开浏览器")
    sub.add_parser("daily", help="每日一条龙")
    p = sub.add_parser("weekly", help="一键周报（按项目分块，默认昨天所在周）")
    p.add_argument("--date", help="该周内任意一天 YYYY-MM-DD，默认昨天")
    args = parser.parse_args()

    if args.cmd == "setup":
        cmd_setup(args)  # 无 config.json 也要能跑
        return

    from wxai.config import load_config
    cfg = load_config()

    handlers = {
        "accounts": cmd_accounts,
        "decrypt": cmd_decrypt,
        "schema": cmd_schema,
        "import-msgs": cmd_import,
        "sessions": cmd_sessions,
        "analyze": cmd_analyze,
        "export": cmd_export,
        "prep": cmd_prep,
        "apply": cmd_apply,
        "rerender": cmd_rerender,
        "setup": cmd_setup,
        "board": cmd_board,
        "daily": cmd_daily,
        "weekly": cmd_weekly,
    }
    handlers[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
