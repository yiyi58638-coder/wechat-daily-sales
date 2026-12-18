# -*- coding: utf-8 -*-
"""AI 分析核心：从消息提取需求/bug/待办，关联原话证据，合并进任务库。

两阶段：
  1) 提取：按会话分块送 LLM，输出事项 + 原话（要求逐字摘录，附 msg_index 便于回绑定）
  2) 合并：当日事项 vs 现有 open 任务，LLM 判断新建/并入/关闭
"""
import datetime
import html
import json
import re

from . import llm as llm_mod
from .extractor import session_display_name, contact_display_name

TYPE_LABEL = {"requirement": "需求", "bug": "BUG", "todo": "待办", "discussion": "讨论"}

EXTRACT_SYSTEM = """你是资深房产销售跟单助理（服务一位以二手房为主、兼顾一手分销的销售员），从他的微信聊天记录中识别跟单信息。

四类事项（type 固定用这四个英文值，语义如下）：
- requirement: 客户需求——预算/区域/户型/楼层/朝向/学位等需求确认或变化；业主放盘委托意向；买卖/租赁类型变化
- bug: 阻碍与异议——客户抗拒点(价高/位置远/楼层差)、议价分歧、贷款资质问题、流程卡点、投诉、房源纠纷
- todo: 跟进待办——约看/回访/发房源资料/带看安排/催回复/议价沟通等具体动作
- discussion: 意向与关系信号——客户热度升降、决策进展(和家人商量/对比别家)、临成交信号(问首付问费用)，以及主管店长指令、业绩要求、门店任务

规则：
1. 客户、业主、主管、同事、门店群、盘源群、一手分销群里的实质工作内容都要抓；佣金、带看、报备是销售的核心工作，绝不跳过
2. 忽略：纯广告刷屏、同行灌水闲聊、鸡汤养生、投票点赞、纯表情红包
3. "我"(销售员本人)说过的话也是证据：我的承诺("明天发给您")、我的动作("房本我拍了")
4. 每个事项必须带 quotes 原话证据，text 必须从对话中逐字复制，禁止改写概括，msg_index 填该原话对应对话中第几条消息(从1开始)
5. 同一客户同一件事的多条消息合并为一个事项，quotes 收集关键节点(提出/补充/异议/答复/推进)
6. 判断不出来的宁可不要，不要编造

每个事项输出：
{"type": "...", "summary": "一句话摘要(30字内，尽量带客户/业主称呼)", "detail": "补充说明", "priority": "high|normal|low",
 "waiting_on": "下一拍等谁(客户名/业主名/店长名，我自己做则填'我')，没有则null",
 "next_action": "下一步动作一句话，没有则null",
 "due_date": "该跟进的日期YYYY-MM-DD(把'明天/后天/周五/月底'按会话日期换算成绝对日期)，拿不准则null",
 "status": "该事项当天已了结(已约好看/客户已回复/已签约/已明确流失)填'done'，否则省略此字段",
 "quotes": [{"msg_index": 1, "speaker": "发言人", "time": "HH:MM", "text": "原话"}]}

priority 参考：high=临近签约/重要客户异动/主管点名；normal=常规跟进；low=弱信号

同时输出沟通态度数组 attitude（逐人，本会话当日有实质互动才写；群聊只写与我你来我往的对象）：
[{"person": "人名", "my_attitude": "我方态度一句话(跟进积极度/语气温度)", "their_attitude": "对方态度一句话(热度/配合度/抗拒点/成交信号)"}]
只客观陈述不评判、不给沟通建议，各30字内；同人多会话只写一条。

输出JSON：
{"items": [...], "attitude": [...]}
没有事项时 {"items": [], "attitude": []}"""

MERGE_SYSTEM = """你是销售跟单管理助手。左边是新提取的今日事项，右边是现有跟单任务清单（可能含已关闭的）。
判断每个新事项：
- new: 全新任务
- match: 与某个现有任务是同一件事(同一客户的延续/同一房源的事)，填 task_id，并给 action: "update"(推进/补充信息) 或 "close"(这轮跟进已了结：已签约成交/我要做的动作已交付且对方确认/客户明确流失)。
注意：客户"考虑中/等回复/约了下周看"不算 close，保持 update；回填历史日期时不要超前 close。已关闭任务再次 match 时给 action:"update" 即可（不重新打开），若客户回头重新活跃才给 "reopen"。

输出JSON：
{"assignments": [{"index": 0, "decision": "new|match", "task_id": null, "action": "update|close|reopen"}]}"""


def render_messages(rows, account, store):
    """把消息行渲染为带序号的对话文本，返回 (对话文本, 序号->row 映射)"""
    lines = []
    index_map = {}
    idx = 0
    peer_name = None
    for row in rows:
        idx += 1
        index_map[idx] = row
        t = datetime.datetime.fromtimestamp(row["create_time"]).strftime("%H:%M")
        if row["talker"].endswith("@chatroom"):
            if row["is_sender"]:
                who = "我"
            else:
                who = contact_display_name(store, account, row["sender"] or "")
        else:
            if peer_name is None:
                peer_name = session_display_name(store, account, row["talker"])
            who = "我" if row["is_sender"] else peer_name
        text = render_content(row["msg_type"], row["sub_type"] or 0, row["content"] or "")
        if text is None:
            idx -= 1  # 完全无法渲染的消息不占序号
            del index_map[idx + 1]
            continue
        lines.append(f"{idx}. [{t}] {who}: {text}")
    return "\n".join(lines), index_map


def render_content(msg_type, sub_type, content):
    """按消息类型渲染为可读文本；返回 None 表示跳过"""
    if msg_type == 1:
        return content.strip()
    if msg_type == 3:
        return "[图片]"
    if msg_type == 34:
        return "[语音]"
    if msg_type == 43:
        return "[视频]"
    if msg_type == 47:
        return "[表情]"
    if msg_type == 10000:
        c = content.strip()
        if "撤回" in c or "拍了拍" in c:
            return None
        return f"[系统] {c}"
    if msg_type == 10002:
        return None
    if msg_type == 244813135921 or msg_type == 49:
        # 微信4.x：引用回复(244813135921)与普通 appmsg(49)；正文在 <title>，引用源在 <refermsg>
        title = extract_xml_text(content, "title")
        if not title:
            return "[卡片消息]"
        ref = extract_ref_source(content)
        ref_content = html.unescape(extract_xml_text(content, "content"))[:80]  # refermsg 内被引原文
        if sub_type in (57, 10051) or msg_type == 244813135921:
            out = f"[引用回复] {title}"
            if ref:
                out += f"（{ref}）"
            if ref_content and ref_content != title and not ref_content.startswith(('<msg', '<?xml', '<msg>')):
                out += f" 引用原话：{ref_content}"
            return out
        des = extract_xml_text(content, "des")
        return f"[链接/文件] {title}" + (f" - {des[:50]}" if des else "")
    # 兔底：其它未知 XML 类型，若能提取到 title 则保留
    if (content or "").lstrip().startswith(("<msg", "<?xml")):
        title = extract_xml_text(content, "title")
        if title:
            return f"[消息] {title}"
    return None


def extract_xml_text(xml, tag):
    """纯正则提取标签文本，避免 XML 实体解析风险"""
    m = re.search(f"<{tag}><!\\[CDATA\\[(.*?)\\]\\]></{tag}>", xml, re.S)
    if not m:
        m = re.search(f"<{tag}>(.*?)</{tag}>", xml, re.S)
    return m.group(1).strip() if m else ""


def extract_ref_source(xml):
    m = re.search(r"<sourceusr>(.*?)</sourceusr>", xml)
    if m:
        return f"引自 {m.group(1)}"
    m = re.search(r"<displayname>(.*?)</displayname>", xml)
    return f"引自 {m.group(1)}" if m else ""


def load_day_sessions(store, account, date_str, whitelist):
    """取指定日期白名单会话的消息，按会话分组"""
    day_start = int(datetime.datetime.strptime(date_str, "%Y-%m-%d").timestamp())
    day_end = day_start + 86400
    sessions = {}
    for talker in whitelist:
        rows = store.execute(
            "SELECT * FROM messages WHERE account=? AND talker=? AND create_time>=? "
            "AND create_time<? ORDER BY create_time",
            (account, talker, day_start, day_end)).fetchall()
        if rows:
            sessions[talker] = rows
    return sessions


def relevance_rules_text(cfg):
    """从 config 生成相关性规则说明（注入提取提示词）"""
    rel = cfg.raw.get("relevance") or {}
    if not rel:
        return ""
    systems = "、".join(rel.get("my_systems") or [])
    team = "、".join(rel.get("secondary_team") or [])
    mini = "、".join(rel.get("miniapp_people") or [])
    myteam = "、".join(rel.get("my_team") or [])
    team_rule = (f"\n- 组员（{myteam}）在群聊中被@或需要其处理/回复的工作事项 → related:true"
                 f"（组员的事由用户管控；组员间的闲聊除外）") if myteam else ""
    exclude_topics = "、".join(rel.get("exclude_topics") or [])
    exclude_rule = (f"\n- 排除话题（{exclude_topics}）：事项内容属于这些话题的，无论谁发起/是否@用户 → 直接跳过，不提取为事项（不是用户的工作范围；此条优先级最高）") if exclude_topics else ""
    return (f"\n\n相关性判断（用户只负责{systems}等业务）：\n"
            f"- 群聊中参与讨论者全部属于二手团队（{team}）且未@用户、用户未发言 → related:false\n"
            f"- 小程序相关人（{mini}）发起/讨论的事项，未@用户且不涉及聊天/微聊系统 → related:false"
            f"{team_rule}{exclude_rule}\n"
            f"- 涉及{systems}等系统关键词，或用户被@/直接处理/承诺过 → related:true\n"
            f"- 拿不准时 related:true。每个事项输出 related 布尔字段")


def analyze_day(cfg, store, account, date_str, progress=print):
    """分析指定日期，返回 {"new": [...], "updated": [...], "closed": [...]}；attitude 写 attitudes 表"""
    llm_cfg = cfg.llm
    whitelist = resolve_whitelist(cfg, store, account)
    if not whitelist:
        raise ValueError("白名单为空，请先运行 python main.py sessions 配置 config.json 的 whitelist")
    sessions = load_day_sessions(store, account, date_str, whitelist)
    if not sessions:
        progress(f"{date_str} 白名单会话无消息")
        return {"new": [], "updated": [], "closed": []}

    # 项目名 → id（事项带 project 字段时归档；查不到就忽略）
    proj_ids = {r["name"]: r["id"] for r in store.execute(
        "SELECT id, name FROM projects WHERE archived IS NULL")}
    proj_hint = "、".join(proj_ids) if proj_ids else "（尚未建项目，忽略 project 字段）"

    chunk_size = int(cfg.daily.get("chunk_size", 200))
    all_items = []  # (item, session_name, index_map)
    attitudes = {}  # person -> attitude 记录（同人多会话取后写者）
    for talker, rows in sessions.items():
        session_name = session_display_name(store, account, talker)
        for i in range(0, len(rows), chunk_size):
            chunk = rows[i:i + chunk_size]
            dialog, index_map = render_messages(chunk, account, store)
            if not dialog.strip():
                continue
            user_prompt = (f"会话: {session_name} 日期: {date_str}\n"
                           f"对话(格式 序号. [时间] 人: 内容):\n{dialog}"
                           f"{relevance_rules_text(cfg)}"
                           f"\n\n事项可选 project 值(有把握才填): {proj_hint}")
            progress(f"分析 {session_name} 第{i//chunk_size + 1}块({len(chunk)}条)...")
            try:
                resp = llm_mod.chat(llm_cfg, [
                    {"role": "system", "content": EXTRACT_SYSTEM},
                    {"role": "user", "content": user_prompt}])
                data = llm_mod.parse_json(resp)
            except Exception as e:
                progress(f"  [LLM错误，跳过该块] {e}")
                continue
            for item in data.get("items", []):
                all_items.append((item, session_name, talker, index_map))
            for att in data.get("attitude") or []:
                p = str(att.get("person") or "").strip()
                if p and att.get("my_attitude") and att.get("their_attitude"):
                    attitudes[p] = {"person": p, "session_name": session_name,
                                    "my_attitude": str(att["my_attitude"])[:60],
                                    "their_attitude": str(att["their_attitude"])[:60]}
    progress(f"共提取 {len(all_items)} 个候选事项，{len(attitudes)} 位沟通对象态度")

    # 第二阶段：与现有任务合并（含已关闭的，供回填时参照；只关闭当前仍 open 的）
    open_tasks = store.execute(
        "SELECT id, type, summary, detail, status, first_seen, last_seen FROM tasks "
        "ORDER BY id").fetchall()
    result = {"new": [], "updated": [], "closed": []}
    if not all_items:
        return result

    task_list = "\n".join(
        f"[{t['id']}] ({TYPE_LABEL.get(t['type'], t['type'])}{'|已关闭' if t['status'] != 'open' else ''}) "
        f"{t['summary']} | 首次:{t['first_seen']} 最近:{t['last_seen']}"
        for t in open_tasks) or "(无)"
    items_desc = "\n".join(
        f"{{index: {i}, type: {it[0].get('type')}, summary: {it[0].get('summary')}}}"
        for i, it in enumerate(all_items))
    try:
        resp = llm_mod.chat(llm_cfg, [
            {"role": "system", "content": MERGE_SYSTEM},
            {"role": "user", f"content": f"新提取事项:\n{items_desc}\n\n现有未关闭任务:\n{task_list}"}])
        merge = llm_mod.parse_json(resp)
        assignments = {a["index"]: a for a in merge.get("assignments", [])}
    except Exception as e:
        progress(f"[合并阶段LLM错误，全部按新任务处理] {e}")
        assignments = {}

    now = date_str
    for i, (item, session_name, talker, index_map) in enumerate(all_items):
        a = assignments.get(i, {"decision": "new"})
        quotes = build_quotes(item.get("quotes", []), index_map, account, talker, session_name, store)
        # 三格解析（waiting_on/next_action/due_date；due_date 只认合法格式，宁缺勿错）
        waiting_on = str(item.get("waiting_on") or "").strip() or None
        next_action = str(item.get("next_action") or "").strip() or None
        dd = str(item.get("due_date") or "").strip()
        due_date = dd if re.match(r"^\d{4}-\d{2}-\d{2}$", dd) else None
        pid = proj_ids.get(str(item.get("project") or "").strip())
        if a.get("decision") == "match" and a.get("task_id"):
            task_id = a["task_id"]
            action = a.get("action", "update")
            # 回填时序保护：first_since 取更早日期；仅未关闭的任务允许 close
            store.execute(
                "UPDATE tasks SET last_seen=CASE WHEN ? > last_seen THEN ? ELSE last_seen END, "
                "first_seen=CASE WHEN ? < first_seen THEN ? ELSE first_seen END, "
                "updated_at=datetime('now','localtime') WHERE id=?",
                (now, now, now, now, task_id))
            if item.get("related") is not None:
                store.execute("UPDATE tasks SET related=? WHERE id=?",
                              (0 if item.get("related") is False else 1, task_id))
            # 新捕捉到的三格/项目非空才覆盖旧值
            if waiting_on or next_action or due_date:
                store.execute(
                    "UPDATE tasks SET waiting_on=COALESCE(?,waiting_on), "
                    "next_action=COALESCE(?,next_action), due_date=COALESCE(?,due_date) WHERE id=?",
                    (waiting_on, next_action, due_date, task_id))
            if pid:
                store.execute("UPDATE tasks SET project_id=? WHERE id=?", (pid, task_id))
            for q in quotes:
                store.execute(
                    "INSERT INTO evidence(task_id,account,talker,session_name,speaker,msg_time,quote,msg_server_id) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (task_id, account, talker, session_name, q["speaker"], q["time"], q["text"], q["server_id"]))
            if action == "close":
                store.execute("UPDATE tasks SET status='done', stage='done', "
                              "updated_at=datetime('now','localtime') "
                              "WHERE id=? AND status='open'", (task_id,))
                result["closed"].append((task_id, item))
            elif action == "reopen":
                store.execute("UPDATE tasks SET status='open', stage='doing', "
                              "updated_at=datetime('now','localtime') WHERE id=?", (task_id,))
                result["updated"].append((task_id, item, quotes))
            else:
                store.execute("UPDATE tasks SET stage='doing' WHERE id=? AND status='open'", (task_id,))
                result["updated"].append((task_id, item, quotes))
        else:
            cur = store.execute(
                "INSERT INTO tasks(type,summary,detail,status,priority,related,stage,first_seen,last_seen,"
                "waiting_on,next_action,due_date,project_id) "
                "VALUES(?,?,?,'open',?,?,?,?,?,?,?,?)",
                (item.get("type", "todo"), item.get("summary", ""), item.get("detail", ""),
                 item.get("priority", "normal"), 0 if item.get("related") is False else 1,
                 "done" if item.get("status") == "done" else "todo", now, now,
                 waiting_on, next_action, due_date, pid))
            task_id = cur.lastrowid
            for q in quotes:
                store.execute(
                    "INSERT INTO evidence(task_id,account,talker,session_name,speaker,msg_time,quote,msg_server_id) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (task_id, account, talker, session_name, q["speaker"], q["time"], q["text"], q["server_id"]))
            result["new"].append((task_id, item, quotes))
    # 沟通态度写 attitudes 表（UNIQUE(date,person)，后写覆盖；日报第六段自动渲染）
    for att in attitudes.values():
        store.execute(
            "INSERT OR REPLACE INTO attitudes(date,person,session_name,my_attitude,their_attitude) "
            "VALUES(?,?,?,?,?)",
            (date_str, att["person"], att["session_name"], att["my_attitude"], att["their_attitude"]))
    store.commit()
    return result


def build_quotes(quotes, index_map, account, talker, session_name, store):
    """LLM 返回的 quotes 绑定回真实消息行（server_id 用于精确反查）"""
    out = []
    for q in quotes:
        server_id = None
        row = index_map.get(int(q.get("msg_index", 0)))
        if row is not None:
            server_id = row["server_id"]
        speaker = q.get("speaker", "")
        if speaker in ("自己", "我方", "本人"):
            speaker = "我"
        out.append({
            "speaker": speaker,
            "time": q.get("time", ""),
            "text": q.get("text", ""),
            "server_id": server_id,
        })
    return out


def resolve_whitelist(cfg, store, account):
    """白名单支持 wxid / 群id / 显示名(备注或昵称)混配"""
    if not cfg.whitelist:
        return []
    resolved = []
    for w in cfg.whitelist:
        row = store.execute(
            "SELECT wxid FROM contacts WHERE account=? AND (remark=? OR nickname=? OR wxid=? OR alias=?) LIMIT 1",
            (account, w, w, w, w)).fetchone()
        resolved.append(row["wxid"] if row else w)
    return resolved
