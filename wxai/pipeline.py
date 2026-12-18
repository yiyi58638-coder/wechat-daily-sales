# -*- coding: utf-8 -*-
"""三段式流水线：export（导出待分析内容）→ agent 分析 → apply（回写任务库+日报）。

设计目的：让 Qoder 会话内的 agent（用 coding plan 额度的 GLM）担任分析主力，
DeepSeek API 仅作为无人值守（Windows 计划任务）时的兜底。
export 附带 git/svn 昨日提交记录，agent 可据此判断"哪些事项已有代码实证（已做）"。
"""
import datetime
import json
import os
import re
import subprocess

from . import taskstore, report as report_mod
from .extractor import session_display_name
from .analyzer import render_messages, load_day_sessions, resolve_whitelist, TYPE_LABEL

# Windows 下 pythonw（无窗口 Python，看板/sync_loop 常驻用它）拉起 git/svn 这类控制台程序时，
# 系统会给子进程临时配一个一闪而过的黑控制台窗口；加 CREATE_NO_WINDOW 让子进程静默出生。
# 非 Windows 无此标志，getattr 取 0 即无影响。
CREATE_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _proj_info(proj):
    """project_dirs 元素兼容字符串或 {name,path,wiki} 对象"""
    if isinstance(proj, dict):
        return proj.get("name") or os.path.basename(proj.get("path", "").rstrip("/\\")), proj
    return os.path.basename(str(proj).rstrip("/\\")), {"path": proj}


def _wiki_title(path):
    """取 md 首个一级标题，否则首个非空行（跳过 YAML frontmatter）"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            in_fm = False
            first = True
            for line in f:
                s = line.strip()
                if first:
                    first = False
                    if s == "---":
                        in_fm = True
                        continue
                if in_fm:
                    if s == "---" or s == "...":
                        in_fm = False
                    continue
                if s.startswith("# "):
                    return s[2:].strip()
                if s and not s.startswith(("#", "-", ">", "```", "---", "|", "[", "title:")):
                    return s[:50]
    except OSError:
        pass
    return ""


def _collect_commits(cfg, date_str, progress=print):
    """拉取配置的 project_dirs 昨日 git/svn 提交（无则跳过）"""
    commits = []
    day = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    day_end = day + datetime.timedelta(days=1)
    git_since = day.strftime("%Y-%m-%d 00:00")
    git_until = day_end.strftime("%Y-%m-%d 00:00")
    for proj in cfg.raw.get("project_dirs") or []:
        _, info = _proj_info(proj)
        path = info.get("path") or info.get("repo")
        if not path or not os.path.isdir(path):
            continue
        try:
            if os.path.isdir(os.path.join(path, ".git")):
                out = subprocess.run(
                    ["git", "log", "--all", "--since", git_since, "--until", git_until,
                     "--pretty=format:%h|%ad|%s", "--date=format:%H:%M"],
                    cwd=path, capture_output=True, text=True, timeout=30,
                    encoding="utf-8", errors="replace", creationflags=CREATE_FLAGS).stdout.strip()
                for line in out.splitlines():
                    parts = line.split("|", 2)
                    if len(parts) == 3:
                        commits.append({"project": _, "vcs": "git",
                                        "rev": parts[0], "time": parts[1], "msg": parts[2]})
            elif os.path.isdir(os.path.join(path, ".svn")):
                d0 = day.strftime("%Y-%m-%d")
                d1 = day_end.strftime("%Y-%m-%d")
                out = subprocess.run(
                    ["svn", "log", "-r", f"{{{d0}}}:{{{d1}}}", "--verbose"],
                    cwd=path, capture_output=True, text=True, timeout=30,
                    encoding="utf-8", errors="replace", creationflags=CREATE_FLAGS).stdout
                for block in out.split("-" * 72):
                    block = block.strip()
                    if not block:
                        continue
                    lines = block.splitlines()
                    if lines and lines[0].startswith("r"):
                        commits.append({"project": _, "vcs": "svn",
                                        "rev": lines[0].split("|")[0].strip(),
                                        "time": lines[0].split("|")[2].strip() if lines[0].count("|") >= 2 else "",
                                        "msg": lines[1].strip() if len(lines) > 1 else ""})
        except Exception as e:
            progress(f"  [提交记录] {path} 拉取失败: {e}")
    return commits


def _collect_wiki(cfg, date_str, progress=print):
    """收集 WikiFlow：进行中变更(changes/active) + 近期更新的 wiki 文档(current)"""
    day = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    lo = day - datetime.timedelta(days=1)
    hi = day + datetime.timedelta(days=2)
    actives, docs = [], []
    for proj in cfg.raw.get("project_dirs") or []:
        name, info = _proj_info(proj)
        docs_root = info.get("wiki")
        if not docs_root or not os.path.isdir(docs_root):
            continue
        active_dir = os.path.join(docs_root, "changes", "active")
        if os.path.isdir(active_dir):
            for entry in os.scandir(active_dir):
                if not entry.is_dir():
                    continue
                spec = os.path.join(entry.path, "spec.md")
                tasks = os.path.join(entry.path, "tasks.md")
                title = _wiki_title(spec) or entry.name
                done = total = 0
                if os.path.isfile(tasks):
                    with open(tasks, "r", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            s = line.strip()
                            if s.startswith("- [x]") or s.startswith("- [X]"):
                                done += 1
                                total += 1
                            elif s.startswith("- [ ]"):
                                total += 1
                actives.append({"project": name, "dir": entry.name, "title": title,
                                "done": done, "total": total})
        cur = os.path.join(docs_root, "wiki", "current")
        for root, _, files in os.walk(cur):
            for fn in files:
                if not fn.endswith(".md"):
                    continue
                p = os.path.join(root, fn)
                try:
                    mt = datetime.datetime.fromtimestamp(os.path.getmtime(p))
                except OSError:
                    continue
                if lo <= mt < hi:
                    docs.append({"project": name, "file": os.path.relpath(p, cur),
                                 "mtime": mt.strftime("%m-%d %H:%M"),
                                 "title": _wiki_title(p)})
    return actives, docs


def export_day(cfg, date_str, out_md=None, progress=print):
    """导出指定日期的白名单会话消息 + 现有任务 + 代码提交记录，供 agent 分析"""
    store = taskstore.connect(cfg.store_db)
    account = cfg.accounts[0] if cfg.accounts else next(iter(cfg.account_dirs()))
    whitelist = resolve_whitelist(cfg, store, account)
    sessions = load_day_sessions(store, account, date_str, whitelist)

    out = {
        "date": date_str,
        "account": account,
        "sessions": [],
        "open_tasks": [],
        "commits": [],
    }
    md = [f"# 微信待分析内容 {date_str}", ""]

    # 会话消息
    for talker, rows in sessions.items():
        name = session_display_name(store, account, talker)
        dialog, index_map = render_messages(rows, account, store)
        if not dialog.strip():
            continue
        msgs = []
        for idx, row in index_map.items():
            msgs.append({
                "idx": idx,
                "time": datetime.datetime.fromtimestamp(row["create_time"]).strftime("%H:%M"),
                "server_id": row["server_id"],
            })
        out["sessions"].append({"talker": talker, "name": name, "count": len(index_map),
                                "messages_meta": msgs})
        md.append(f"## 会话：{name}（{len(index_map)}条）")
        md.append("```")
        md.append(dialog)
        md.append("```")
        md.append("")

    # 现有未完结任务（已归档项目的任务视为已随项目收尾，不再提示 AI 去 match）
    open_tasks = store.execute(
        "SELECT t.id, t.type, t.summary, t.detail, t.priority, t.first_seen, t.last_seen, "
        "p.name AS project "
        "FROM tasks t LEFT JOIN projects p ON p.id=t.project_id "
        "WHERE t.status='open' AND (p.id IS NULL OR p.archived IS NULL) "
        "ORDER BY t.first_seen").fetchall()
    out["open_tasks"] = [dict(r) for r in open_tasks]
    if open_tasks:
        md.append("## 现有未完结任务")
        for t in open_tasks:
            md.append(f"- [#{t['id']}] ({TYPE_LABEL.get(t['type'], t['type'])}) {t['summary']}"
                      f"  首次:{t['first_seen']} 最近提及:{t['last_seen']} "
                      f"[项目:{t['project'] or '未分类'}]")
        md.append("")

    # 项目树（新任务的 project 字段从这里选全名，AI 自动归类用；排除已归档）
    proj_rows = store.execute(
        "SELECT id, name, parent_id FROM projects WHERE archived IS NULL ORDER BY sort, id").fetchall()
    proj_children = {}
    for p in proj_rows:
        proj_children.setdefault(p["parent_id"], []).append(p)
    if proj_rows:
        md.append("## 项目树（新任务的 project 字段必须从这里选，写全名）")
        for top in proj_children.get(None, []):
            cats = proj_children.get(top["id"], [])
            if cats:
                md.append(f"- {top['name']}（大项）")
                for cat in cats:
                    leafs = proj_children.get(cat["id"], [])
                    if leafs:
                        md.append(f"  - {cat['name']}（类别）：" + "、".join(l["name"] for l in leafs))
                    else:
                        md.append(f"  - {cat['name']}（类别，任务直挂）")
            else:
                md.append(f"- {top['name']}（大项，任务直挂）")
        md.append("")

    # 代码提交（判断"已做"的实证）
    commits = _collect_commits(cfg, date_str, progress)
    out["commits"] = commits
    if commits:
        md.append(f"## 昨日代码提交（共{len(commits)}条，判断事项是否已做的实证）")
        for c in commits:
            md.append(f"- [{c['project']} {c['vcs']} {c['rev']} {c['time']}] {c['msg']}")
        md.append("")

    # WikiFlow：进行中变更 + 近期更新的 wiki 文档（判断"已做/进行中"的实证，弥补线下沟通盲区）
    actives, wiki_docs = _collect_wiki(cfg, date_str, progress)
    out["wiki_actives"] = actives
    out["wiki_docs"] = wiki_docs
    if actives:
        md.append(f"## 进行中的开发变更（WikiFlow active，共{len(actives)}个）")
        for a in actives:
            prog_s = f" 任务进度{a['done']}/{a['total']}" if a["total"] else ""
            md.append(f"- [{a['project']}] {a['title']}（{a['dir']}）{prog_s}")
        md.append("")
    if wiki_docs:
        md.append('## 近期更新的 wiki 文档（判断已做的实证，可能无微信消息）')
        for d in wiki_docs:
            t = f"：{d['title']}" if d["title"] else ""
            md.append(f"- [{d['project']}] {d['file']}（{d['mtime']}修改）{t}")
        md.append("")

    # 相关性规则（agent 判断"是否与用户相关"时应用）
    rel = cfg.raw.get("relevance") or {}
    if rel:
        md.append("## 相关性判断规则（用户只负责：" + "、".join(rel.get("my_systems") or []) + "等系统）")
        md.append(f"- 二手团队名单：{'、'.join(rel.get('secondary_team') or [])}")
        md.append("  群聊中若参与讨论者全部属于该名单、且未@用户、用户未发言 → 事项 related:false")
        md.append(f"- 小程序相关人：{'、'.join(rel.get('miniapp_people') or [])}")
        md.append("  他们发起/讨论的事项若未@用户且用户未参与 → related:false（若涉及聊天/微聊系统本身则 related:true）")
        my_team = rel.get("my_team") or []
        if my_team:
            md.append(f"- 组员（{'、'.join(my_team)}）：群聊中被@或需要其处理/回复的工作事项 → related:true（组员的事由用户管控，闲聊除外）")
        exclude_topics = rel.get("exclude_topics") or []
        if exclude_topics:
            md.append("- 排除话题（" + "、".join(exclude_topics) + "）：事项内容属于这些话题的，无论谁发起/是否@用户、是否@了用户 → **直接跳过，不建任务、不进日报**（不是用户的工作范围；此条优先级最高，高于下面所有规则）")
        md.append("- 事项内容涉及用户负责的系统关键词（" + "、".join(rel.get("my_systems") or []) + "等）或用户直接处理/承诺过 → related:true")
        md.append("- 拿不准时 related:true（宁可多显示）")
        md.append("")

    data_dir = cfg.data_dir
    out_md = out_md or os.path.join(data_dir, f"export-{date_str}.md")
    out_json = os.path.join(data_dir, f"export-{date_str}.json")
    with open(out_md, "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    store.close()
    progress(f"导出完成: {out_md}")
    progress(f"元数据:   {out_json}")
    progress(f"会话 {len(out['sessions'])} 个，未完结任务 {len(out['open_tasks'])} 个，提交 {len(commits)} 条")
    return out_md, out_json


def apply_result(cfg, date_str, result, progress=print, force=False):
    """把 agent 的分析结果写入任务库并生成日报。
    result: {"items":[{"decision":"new|match","task_id":..,"action":"update|close",
               "type","summary","detail","priority",
               "quotes":[{"idx":1,"talker":..,"speaker":..,"time":..,"text":..}]}]}
    force=True 时跳过"当日已回写"防重复保护（慎用：会造成任务翻倍）"""
    store = taskstore.connect(cfg.store_db)
    # 防重复回写：同一日期的 analysis 只允许 apply 一次（重复 apply 会让 new 事项整批翻倍）
    applied_at = taskstore.get_meta(store, f"applied:{date_str}")
    if applied_at and not force:
        store.close()
        raise RuntimeError(
            f"{date_str} 的分析结果已于 {applied_at} 回写过，拒绝重复回写。\n"
            f"如确认要重跑（如补充分析了新消息），请加 --force；"
            f"注意 new 事项会重复入库，重跑前建议先看板核对。")
    data_dir = cfg.data_dir
    # 反查 server_id：用导出的 json 元数据
    meta_path = os.path.join(data_dir, f"export-{date_str}.json")
    server_index = {}
    meta = {}
    if os.path.isfile(meta_path):
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        for sess in meta.get("sessions", []):
            for m in sess.get("messages_meta", []):
                server_index[(sess["name"], m["idx"])] = m["server_id"]

    analyze_result = {"new": [], "updated": [], "closed": []}
    name2talker = {s["name"]: s["talker"] for s in meta.get("sessions", [])}
    # 项目名 → id 映射（AI 分析结果里的 project 字段按名回写；查不到就忽略）
    proj_ids = {r["name"]: r["id"] for r in store.execute("SELECT id, name FROM projects")}
    now = date_str
    for item in result.get("items", []):
        quotes = []
        for q in item.get("quotes", []):
            quotes.append({
                "speaker": q.get("speaker", ""),
                "time": q.get("time", ""),
                "text": q.get("text", ""),
                "talker": q.get("talker") or name2talker.get(q.get("session", ""), ""),
                "session": q.get("session", ""),
                "server_id": server_index.get((q.get("session", ""), int(q.get("idx", 0) or 0))),
            })
        if item.get("decision") == "match" and item.get("task_id"):
            task_id = item["task_id"]
            # 回填时序保护：first_seen 取更早；last_seen 取更晚；仅 open 的允许 close
            store.execute(
                "UPDATE tasks SET last_seen=CASE WHEN ? > last_seen THEN ? ELSE last_seen END, "
                "first_seen=CASE WHEN ? < first_seen THEN ? ELSE first_seen END, "
                "updated_at=datetime('now','localtime') WHERE id=?",
                (now, now, now, now, task_id))
            pid = proj_ids.get(item.get("project") or "")
            if pid:
                store.execute("UPDATE tasks SET project_id=? WHERE id=?", (pid, task_id))
            # 时间承诺三格（V1.7.0）：字段存在才回写；due_date 必须是 YYYY-MM-DD，不合法忽略
            if item.get("waiting_on") is not None:
                store.execute("UPDATE tasks SET waiting_on=? WHERE id=?",
                              (str(item["waiting_on"]).strip() or None, task_id))
            if item.get("next_action") is not None:
                store.execute("UPDATE tasks SET next_action=? WHERE id=?",
                              (str(item["next_action"]).strip() or None, task_id))
            if item.get("due_date") is not None:
                dv = str(item["due_date"]).strip()
                if re.match(r"^\d{4}-\d{2}-\d{2}$", dv):
                    store.execute("UPDATE tasks SET due_date=? WHERE id=?", (dv, task_id))
            if item.get("related") is not None:
                store.execute("UPDATE tasks SET related=? WHERE id=?",
                              (0 if item.get("related") is False else 1, task_id))
            for q in quotes:
                store.execute(
                    "INSERT INTO evidence(task_id,account,talker,session_name,speaker,msg_time,quote,msg_server_id) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (task_id, meta.get("account", ""), q.get("talker", ""), q.get("session", ""),
                     q["speaker"], q["time"], q["text"], q["server_id"]))
            if item.get("action") == "close":
                store.execute("UPDATE tasks SET status='done', stage='done', done_date=?, "
                              "updated_at=datetime('now','localtime') WHERE id=?",
                              (now, task_id,))
                analyze_result["closed"].append((task_id, item))
            elif item.get("action") == "reopen":
                store.execute("UPDATE tasks SET status='open', stage='doing', "
                              "updated_at=datetime('now','localtime') WHERE id=?",
                              (task_id,))
                analyze_result["updated"].append((task_id, item, quotes))
            else:
                store.execute("UPDATE tasks SET stage='doing' WHERE id=? AND status='open'", (task_id,))
                analyze_result["updated"].append((task_id, item, quotes))
        else:
            item_status = "done" if item.get("status") == "done" else "open"
            item_stage = "done" if item_status == "done" else "todo"
            new_pid = proj_ids.get(item.get("project") or "")
            # 时间承诺三格（V1.7.0）：AI 抓到才带，due_date 不合法不带
            new_due = str(item.get("due_date") or "").strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", new_due):
                new_due = None
            cur = store.execute(
                "INSERT INTO tasks(type,summary,detail,status,priority,related,stage,project_id,"
                "first_seen,last_seen,done_date,waiting_on,next_action,due_date) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (item.get("type", "todo"), item.get("summary", ""), item.get("detail", ""),
                 item_status, item.get("priority", "normal"),
                 0 if item.get("related") is False else 1, item_stage, new_pid, now, now,
                 now if item_status == "done" else None,
                 str(item.get("waiting_on") or "").strip() or None,
                 str(item.get("next_action") or "").strip() or None,
                 new_due))
            task_id = cur.lastrowid
            for q in quotes:
                store.execute(
                    "INSERT INTO evidence(task_id,account,talker,session_name,speaker,msg_time,quote,msg_server_id) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (task_id, meta.get("account", ""), q.get("talker", ""), q.get("session", ""),
                     q["speaker"], q["time"], q["text"], q["server_id"]))
            if item_status == "done":
                analyze_result["closed"].append((task_id, item))
            else:
                analyze_result["new"].append((task_id, item, quotes))

    # 沟通态度汇总（V1.9.0）：analysis 顶层 attitude 数组写库，同日同人重跑覆盖
    for at in result.get("attitude") or []:
        person = str(at.get("person") or "").strip()
        mine = str(at.get("my_attitude") or "").strip()
        theirs = str(at.get("their_attitude") or "").strip()
        if not person or not mine or not theirs:
            continue
        store.execute(
            "INSERT INTO attitudes(date,person,session_name,my_attitude,their_attitude) "
            "VALUES(?,?,?,?,?) ON CONFLICT(date,person) DO UPDATE SET "
            "session_name=excluded.session_name, my_attitude=excluded.my_attitude, "
            "their_attitude=excluded.their_attitude",
            (now, person, str(at.get("session") or "").strip(), mine, theirs))
    store.commit()

    # 登记本次回写（防重复的依据；rerender 不走这里所以不受影响）
    taskstore.set_meta(store, f"applied:{date_str}",
                       datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    path = report_mod.generate_report(cfg, store, date_str, analyze_result)
    store.close()
    progress(f"已回写任务库并生成日报: {path}")
    return path
