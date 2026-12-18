# -*- coding: utf-8 -*-
"""Markdown 日报生成（分区：我的事项 / 其他团队动态）"""
import datetime
import os

TYPE_LABEL_ZH = {"requirement": "需求", "bug": "BUG", "todo": "待办", "discussion": "讨论"}


def evidence_block(store, task_id, limit=5):
    rows = store.execute(
        "SELECT session_name, speaker, msg_time, quote FROM evidence WHERE task_id=? "
        "ORDER BY id DESC LIMIT ?", (task_id, limit * 2)).fetchall()
    lines = []
    seen = set()
    shown = 0
    for r in rows:
        if r["quote"] in seen:
            continue
        seen.add(r["quote"])
        lines.append(f"  > **[{r['msg_time']}] {r['speaker']}**（{r['session_name']}）：{r['quote']}")
        shown += 1
        if shown >= limit:
            break
    more = store.execute("SELECT COUNT(*) FROM evidence WHERE task_id=?", (task_id,)).fetchone()[0]
    if more > limit * 2:
        lines.append(f"  > ...共 {more} 条原话，详见任务库")
    return "\n".join(lines)


def _is_related(entry):
    """entry: (task_id, item, ...)；related 可能是 bool 或 int(0/1)"""
    rel = entry[1].get("related", True)
    return not (rel is False or rel == 0)


def _action_lines(store, today):
    """今日行动单：⏰到期 / 💤停在别人身上≥5天 / ✋我的下一步（口径与看板 renderActions 一致）"""
    rows = store.execute(
        "SELECT id, type, summary, waiting_on, next_action, due_date, last_nudge, last_seen "
        "FROM tasks WHERE status='open' AND related=1 AND IFNULL(wontdo,0)=0 AND IFNULL(wrong,0)=0").fetchall()

    def stale_days(r):
        base = r["last_nudge"] or r["last_seen"] or today
        try:
            return (datetime.datetime.strptime(today, "%Y-%m-%d").date()
                    - datetime.datetime.strptime(base[:10], "%Y-%m-%d").date()).days
        except ValueError:
            return 0

    due = sorted((r for r in rows if r["due_date"] and r["due_date"] <= today),
                 key=lambda r: r["due_date"])
    due_ids = {r["id"] for r in due}
    stale = sorted((r for r in rows if r["id"] not in due_ids and r["waiting_on"]
                    and r["waiting_on"] != "我" and stale_days(r) >= 5),
                   key=stale_days, reverse=True)
    stale_ids = {r["id"] for r in stale}
    mine_next = [r for r in rows if r["id"] not in due_ids and r["id"] not in stale_ids
                 and (not r["waiting_on"] or r["waiting_on"] == "我") and r["next_action"]]

    out = []
    if due:
        out.append(f"#### ⏰ 今天到期（{len(due)}）")
        for r in due:
            flag = " **已逾期**" if r["due_date"] < today else ""
            out.append(f"- **#{r['id']}**（{TYPE_LABEL_ZH.get(r['type'], r['type'])}）{r['summary']}"
                       f"—— 等 {r['waiting_on'] or '—'} · {r['due_date']} 该看{flag}")
        out.append("")
    if stale:
        out.append(f"#### 💤 停在别人身上 ≥5 天没动静（{len(stale)}）")
        for r in stale:
            nudge = f"（上次戳 {r['last_nudge']}）" if r["last_nudge"] else ""
            out.append(f"- **#{r['id']}**（{TYPE_LABEL_ZH.get(r['type'], r['type'])}）{r['summary']}"
                       f"—— 等 {r['waiting_on']} · {stale_days(r)} 天没动{nudge}：戳一下 / 放手 / 再等等")
        out.append("")
    if mine_next:
        out.append(f"#### ✋ 我的下一步（{len(mine_next)}）")
        for r in mine_next:
            due_note = f" · {r['due_date']} 该看" if r["due_date"] else ""
            out.append(f"- **#{r['id']}**（{TYPE_LABEL_ZH.get(r['type'], r['type'])}）{r['summary']}"
                       f"—— {r['next_action']}{due_note}")
        out.append("")
    return out


def _attitude_lines(store, date_str):
    """沟通态度观察（V1.9.0）：当日与各沟通对象的双向态度，客观陈述，从 attitudes 表读
    （apply 与 rerender 都走 generate_report，写库后两条链路自动带出）"""
    rows = store.execute(
        "SELECT person, session_name, my_attitude, their_attitude FROM attitudes "
        "WHERE date=? ORDER BY id", (date_str,)).fetchall()
    if not rows:
        return []
    out = [f"## 六、沟通态度观察（{len(rows)} 人）",
           "",
           "*客观陈述当日对话呈现的态度，不评判不猜测动机。*",
           ""]
    for r in rows:
        sess = f"｜{r['session_name']}" if r["session_name"] and r["session_name"] != r["person"] else ""
        out.append(f"- **{r['person']}**{sess}")
        out.append(f"  - 我方：{r['my_attitude']}")
        out.append(f"  - 对方：{r['their_attitude']}")
    out.append("")
    return out


def generate_report(cfg, store, date_str, analyze_result, progress=print):
    today = datetime.date.today().strftime("%Y-%m-%d")
    new, updated, closed = analyze_result["new"], analyze_result["updated"], analyze_result["closed"]
    rel = cfg.raw.get("relevance") or {}
    systems = "、".join(rel.get("my_systems") or []) or "指定系统"
    scope_note = f"个人负责：{systems}" if rel else ""

    def sec(items):
        by_type = {}
        for it in items:
            t = it[1].get("type", "todo")
            by_type.setdefault(t, []).append(it)
        parts = []
        label_order = ["bug", "requirement", "todo", "discussion"]
        for t in label_order + [x for x in by_type if x not in label_order]:
            if t not in by_type:
                continue
            parts.append(f"#### {TYPE_LABEL_ZH.get(t, t)}（{len(by_type[t])}）")
            for task_id, item, *rest in by_type[t]:
                pri = item.get("priority", "normal")
                pri_mark = {"high": "🔴", "normal": "", "low": "⬇"}[pri] if pri in ("high", "normal", "low") else ""
                detail = f"：{item.get('detail')}" if item.get("detail") else ""
                parts.append(f"- **#{task_id} {pri_mark}{item.get('summary','')}**{detail}")
                quotes = rest[0] if rest else None
                if quotes:
                    seen = set()
                    for q in quotes[:8]:
                        if q["text"] in seen:
                            continue
                        seen.add(q["text"])
                        parts.append(f"  > **[{q['time']}] {q['speaker']}**：{q['text']}")
                else:
                    parts.append(evidence_block(store, task_id))
            parts.append("")
        return "\n".join(parts)

    def others_line(items):
        """其他团队动态：一行一条，不带原话"""
        parts = []
        for entry in items:
            task_id, item = entry[0], entry[1]
            parts.append(f"- （{TYPE_LABEL_ZH.get(item.get('type', 'todo'), item.get('type'))}）"
                         f"{item.get('summary','')} `#{task_id}`")
        return "\n".join(parts)

    new_mine = [e for e in new if _is_related(e)]
    new_other = [e for e in new if not _is_related(e)]
    upd_mine = [e for e in updated if _is_related(e)]
    upd_other = [e for e in updated if not _is_related(e)]
    closed_mine = [e for e in closed if _is_related(e)]
    closed_other = [e for e in closed if not _is_related(e)]

    open_tasks = store.execute(
        "SELECT id, type, summary, first_seen FROM tasks WHERE status='open' AND related=1 "
        "AND last_seen < ? ORDER BY first_seen", (date_str,)).fetchall()

    lines = [f"# 微信工作日报 {date_str}",
             f"",
             f"> 生成时间：{today} | 数据来源：工作微信白名单会话（{scope_note}）",
             f"> 我的事项：新增 **{len(new_mine)}** | 进展 **{len(upd_mine)}** | 完成 **{len(closed_mine)}**"
             f" | 历史待办 **{len(open_tasks)}** | 其他团队动态 {len(new_other) + len(upd_other) + len(closed_other)} 条",
             ""]

    # ⭐ 今日行动单（V1.7.0）：直接查库，与看板 renderActions 同口径（rerender 走假 result 也不受影响）
    acts = _action_lines(store, today)
    if acts:
        lines.append(f"## ⭐ 今日行动单（面向 {today}）")
        lines.extend(acts)
        lines.append("")

    if new_mine:
        lines.append("## 一、昨日新增（我的事项）")
        lines.append(sec(new_mine))
    if upd_mine:
        lines.append("## 二、昨日有进展（我的事项）")
        lines.append(sec(upd_mine))
    if closed_mine:
        lines.append("## 三、已完成/关闭")
        for task_id, item in closed_mine:
            detail = f"：{item.get('detail')}" if item.get("detail") else ""
            lines.append(f"- ~~#{task_id} {item.get('summary','')}~~{detail}")
            ev = evidence_block(store, task_id, limit=2)
            if ev:
                lines.append(ev)
        lines.append("")

    lines.append(f"## 四、历史未完结（我的事项，共 {len(open_tasks)}）")
    if open_tasks:
        for t in open_tasks:
            age = (datetime.date.today() - datetime.datetime.strptime(t["first_seen"], "%Y-%m-%d").date()).days
            lines.append(f"- **#{t['id']}**（{TYPE_LABEL_ZH.get(t['type'], t['type'])}）{t['summary']}  "
                         f"`首次:{t['first_seen']} 已{age}天`")
    else:
        lines.append("- 无 🎉")
    lines.append("")

    other_all = new_other + upd_other + closed_other
    if other_all:
        lines.append(f"## 五、其他团队动态（与我不直接相关，{len(other_all)} 条）")
        lines.append(others_line(other_all))
        lines.append("")

    # 六、沟通态度观察（V1.9.0）：从 attitudes 表读，apply/rerender 两链路自动带出
    lines.extend(_attitude_lines(store, date_str))

    lines.append("---")
    lines.append("*追溯提示：每个事项下的引用为微信原话（时间/发言人/会话），复制原话到微信聊天记录搜索即可定位上下文。*")

    os.makedirs(cfg.report_dir, exist_ok=True)
    path = os.path.join(cfg.report_dir, f"{date_str}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    progress(f"日报已生成: {path}")
    return path


def generate_weekly(cfg, store, date_str, progress=print):
    """一键周报（V1.8.0 汇报版）：date_str 所在周（周一~周日），按顶层大项分块，
    块内 ✔本周完成 在前 ◐进行中 在后，末尾"下周计划"取活任务的下一步/等谁。
    只收 related=1 且未被 ⚑误抓/⊘不予处理 标记的任务——误抓不算工作量，⊘不跟的不进汇报。"""
    d = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    monday = d - datetime.timedelta(days=d.weekday())
    sunday = monday + datetime.timedelta(days=6)
    m_str, s_str = monday.strftime("%Y-%m-%d"), sunday.strftime("%Y-%m-%d")
    today = datetime.date.today().strftime("%Y-%m-%d")

    rel = cfg.raw.get("relevance") or {}
    systems = "、".join(rel.get("my_systems") or []) or "指定系统"

    # 项目树 → 顶层大项解析（project_id 可能指向三层中任一层，向上走到根）
    projects = {r["id"]: dict(r) for r in store.execute(
        "SELECT id, name, parent_id, sort FROM projects").fetchall()}

    def root_of(pid):
        seen = set()
        while pid and pid in projects and pid not in seen:
            seen.add(pid)
            if projects[pid]["parent_id"] is None:
                return pid
            pid = projects[pid]["parent_id"]
        return None  # 坏链/未分类 → 其他

    roots = sorted(((p["sort"] or 0, pid, p["name"]) for pid, p in projects.items()
                    if p["parent_id"] is None))

    done_rows = store.execute(
        "SELECT id, type, summary, project_id, done_date FROM tasks "
        "WHERE status='done' AND related=1 AND IFNULL(wrong,0)=0 AND IFNULL(wontdo,0)=0 "
        "AND done_date BETWEEN ? AND ? ORDER BY done_date, id", (m_str, s_str)).fetchall()
    open_rows = store.execute(
        "SELECT t.id, t.type, t.summary, t.project_id, t.waiting_on, t.next_action, t.last_seen "
        "FROM tasks t LEFT JOIN projects p ON p.id=t.project_id "
        "WHERE t.status='open' AND t.related=1 AND IFNULL(t.wrong,0)=0 AND IFNULL(t.wontdo,0)=0 "
        "AND (p.id IS NULL OR p.archived IS NULL) "
        "ORDER BY t.id").fetchall()
    new_cnt = store.execute(
        "SELECT COUNT(*) FROM tasks WHERE first_seen BETWEEN ? AND ? AND related=1 "
        "AND IFNULL(wrong,0)=0 AND IFNULL(wontdo,0)=0", (m_str, s_str)).fetchone()[0]

    blocks = {}  # root_id(None=其他) → {"done": [], "open": []}
    for r in done_rows:
        blocks.setdefault(root_of(r["project_id"]), {"done": [], "open": []})["done"].append(r)
    for r in open_rows:
        blocks.setdefault(root_of(r["project_id"]), {"done": [], "open": []})["open"].append(r)

    lines = [f"# 工作周报 {m_str} ~ {s_str}",
             "",
             f"> 负责系统：{systems} | 生成于 {today}",
             f"> 本周：新增 **{new_cnt}** · 完成 **{len(done_rows)}** · 进行中 **{len(open_rows)}**",
             ""]

    def open_note(r):
        """进行中行的括号注：下一步优先，其次等谁；都没有就只标最后提及"""
        if r["next_action"]:
            return f"（下一步：{r['next_action']}）"
        if r["waiting_on"] and r["waiting_on"] != "我":
            return f"（等 {r['waiting_on']}）"
        return f"（最后提及 {r['last_seen'][:10]}）"

    for _, pid, name in roots:
        b = blocks.get(pid)
        if not b:
            continue
        lines.append(f"## {name}")
        for r in b["done"]:
            lines.append(f"- ✔ #{r['id']} {r['summary']}（{r['done_date'][5:]} 完成）")
        for r in b["open"]:
            lines.append(f"- ◐ #{r['id']} {r['summary']}{open_note(r)}")
        lines.append("")
    if None in blocks:
        b = blocks[None]
        lines.append("## 其他")
        for r in b["done"]:
            lines.append(f"- ✔ #{r['id']} {r['summary']}（{r['done_date'][5:]} 完成）")
        for r in b["open"]:
            lines.append(f"- ◐ #{r['id']} {r['summary']}{open_note(r)}")
        lines.append("")

    plan = [r for r in open_rows if r["next_action"] or (r["waiting_on"] and r["waiting_on"] != "我")]
    if plan:
        lines.append("## 下周计划")
        for r in plan:
            if r["next_action"]:
                lines.append(f"- #{r['id']} {r['next_action']}")
            else:
                lines.append(f"- #{r['id']} 等 {r['waiting_on']}（{r['summary']}）")
        lines.append("")

    if len(done_rows) + len(open_rows) == 0:
        lines.insert(4, "本周无事项。")

    os.makedirs(cfg.report_dir, exist_ok=True)
    path = os.path.join(cfg.report_dir, f"week-{m_str}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    progress(f"周报已生成: {path}")
    return path
