# -*- coding: utf-8 -*-
"""分析库：消息存档 + 任务跟踪（原话追溯）"""
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  account TEXT NOT NULL,          -- 微信账号目录名
  server_id INTEGER NOT NULL,     -- 服务器消息ID
  local_id INTEGER DEFAULT 0,
  sort_seq INTEGER DEFAULT 0,
  msg_type INTEGER,               -- 微信消息类型
  sub_type INTEGER,
  is_sender INTEGER,              -- 1=我发的
  create_time INTEGER NOT NULL,   -- 消息实际发送时间(秒)
  talker TEXT NOT NULL,           -- 会话ID(wxid或xxx@chatroom)
  sender TEXT,                    -- 群内实际发送人wxid(单聊为对方或自己)
  content TEXT,                   -- 原始消息内容
  PRIMARY KEY(account, talker, server_id)
);
CREATE INDEX IF NOT EXISTS idx_msg_time ON messages(create_time);
CREATE INDEX IF NOT EXISTS idx_msg_talker_time ON messages(talker, create_time);

CREATE TABLE IF NOT EXISTS contacts(
  account TEXT NOT NULL,
  wxid TEXT NOT NULL,
  nickname TEXT,
  remark TEXT,
  alias TEXT,
  PRIMARY KEY(account, wxid)
);

CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL,             -- requirement/bug/todo/discussion
  summary TEXT NOT NULL,          -- 一句话摘要
  detail TEXT,                    -- 补充说明
  status TEXT NOT NULL DEFAULT 'open',  -- open/done/dropped
  priority TEXT DEFAULT 'normal', -- high/normal/low
  related INTEGER DEFAULT 1,      -- 1=与我相关(人事/新房/聊天系统)，0=其他团队动态
  project_id INTEGER,             -- 所属项目(projects.id)，NULL=未分类；不加外键，删项目时置空
  first_seen TEXT NOT NULL,       -- 首次发现日期
  last_seen TEXT NOT NULL,        -- 最近一次被提及日期
  created_at TEXT DEFAULT (datetime('now','localtime')),
  updated_at TEXT DEFAULT (datetime('now','localtime')),
  done_date TEXT,                    -- 实际完结日期(YYYY-MM-DD)，NULL=未完结
  waiting_on TEXT,                   -- 下一拍等谁(人名或"我")，NULL=未设
  next_action TEXT,                  -- 下一步动作(一句话)，NULL=未设
  due_date TEXT,                     -- 该回头看的日子(YYYY-MM-DD)，NULL=未设
  last_nudge TEXT                    -- 上次"戳一下"催办的日期(YYYY-MM-DD)
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

-- 原话追溯表：任务的所有相关原话，逐字摘录，用户可复制去微信搜索
CREATE TABLE IF NOT EXISTS evidence(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  account TEXT,
  talker TEXT,                    -- 会话ID
  session_name TEXT,              -- 会话显示名(群名/联系人备注名)
  speaker TEXT,                   -- 发言人显示名
  msg_time TEXT,                  -- 精确到分的时间
  quote TEXT NOT NULL,            -- 原话(逐字摘录)
  msg_server_id INTEGER,          -- 消息服务器ID(可反查库)
  created_at TEXT DEFAULT (datetime('now','localtime')),
  FOREIGN KEY(task_id) REFERENCES tasks(id)
);
CREATE INDEX IF NOT EXISTS idx_evidence_task ON evidence(task_id);

CREATE TABLE IF NOT EXISTS meta(
  k TEXT PRIMARY KEY,
  v TEXT
);

-- 沟通态度表（V1.9.0）：每日与各沟通对象的双向态度观察，客观陈述，随日报渲染
CREATE TABLE IF NOT EXISTS attitudes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,                 -- 日报日期 YYYY-MM-DD
  person TEXT NOT NULL,               -- 沟通对象人名
  session_name TEXT,                  -- 会话名（私聊=人名；群聊互动=群名）
  my_attitude TEXT NOT NULL,          -- 我方态度（客观描述一句话）
  their_attitude TEXT NOT NULL,       -- 对方态度（客观描述一句话）
  created_at TEXT DEFAULT (datetime('now','localtime')),
  UNIQUE(date, person)
);

CREATE TABLE IF NOT EXISTS projects(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL UNIQUE,      -- 项目名(看板筛选条显示)
  color TEXT DEFAULT '#64748b',   -- 色点颜色
  sort INTEGER DEFAULT 0,         -- 排序
  created_at TEXT DEFAULT (datetime('now','localtime')),
  archived TEXT,                  -- 归档时间（NULL=在用；非空=已归档）
  parent_id INTEGER               -- 父项目(大项)id；NULL=自身即大项/顶级。只允许两层
);
"""


def connect(store_db):
    os.makedirs(os.path.dirname(store_db), exist_ok=True)
    conn = sqlite3.connect(store_db)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # 迁移：旧表补 related 列
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "related" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN related INTEGER DEFAULT 1")
        conn.commit()
    if "stage" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN stage TEXT DEFAULT 'todo'")
        # 历史推断：done→done；open 且有多次提及/多条证据→doing；其余 todo
        conn.execute("UPDATE tasks SET stage='done' WHERE status='done'")
        conn.execute(
            "UPDATE tasks SET stage='doing' WHERE status='open' AND "
            "(last_seen > first_seen OR id IN "
            " (SELECT task_id FROM evidence GROUP BY task_id HAVING COUNT(*) > 1))")
        conn.commit()
    # 迁移：旧表补 project_id 列
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "project_id" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN project_id INTEGER")
        conn.commit()
    # 迁移：projects 表补 archived 列（归档时间，NULL=在用）
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
    if "archived" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN archived TEXT")
        conn.commit()
    # 迁移：projects 表补 parent_id 列（两级项目：大项 → 子项目，只允许两层）
    if "parent_id" not in pcols:
        conn.execute("ALTER TABLE projects ADD COLUMN parent_id INTEGER")
        conn.commit()
    # 迁移：tasks 表补 done_date 列；历史 done 任务用 updated_at 的日期部分回填
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "done_date" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN done_date TEXT")
        conn.execute(
            "UPDATE tasks SET done_date=substr(updated_at,1,10) "
            "WHERE status='done' AND updated_at IS NOT NULL")
        conn.commit()
    # 迁移：tasks 表补 wrong 列（人工标记"AI 误抓"，看板上标 ⚑ 用）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "wrong" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN wrong INTEGER DEFAULT 0")
        conn.commit()
    # 迁移：tasks 表补 wontdo 列（人工标记"不予处理"：真实事项但决定不跟进）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    if "wontdo" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN wontdo INTEGER DEFAULT 0")
        conn.commit()
    # 迁移：V1.7.0 心跳四列——等谁/下一步/该看日/上次催办（老任务全空=不进行动单，随 AI 分析逐日填充）
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
    for col in ("waiting_on", "next_action", "due_date", "last_nudge"):
        if col not in cols:
            conn.execute("ALTER TABLE tasks ADD COLUMN %s TEXT" % col)
            conn.commit()
    return conn


def get_meta(conn, k, default=None):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def set_meta(conn, k, v):
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
    conn.commit()
