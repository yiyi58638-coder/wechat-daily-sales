# -*- coding: utf-8 -*-
"""任务看板本地 Web 服务（零依赖，Python 标准库）

用法: python main.py board [--port 8899]
"""
import json
import os
import re
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import taskstore


def _depth(conn, pid):
    """项目层级：大项=1，类别=2，功能项目=3。最多三层"""
    d, cur = 1, pid
    while True:
        row = conn.execute("SELECT parent_id FROM projects WHERE id=?", (cur,)).fetchone()
        if not row or row["parent_id"] is None:
            return d
        d += 1
        cur = row["parent_id"]
        if d > 5:
            return d  # 防脏数据死循环


def run_server(store_db, port=8899, progress=print):
    html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "board.html")

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                try:
                    with open(html_path, "rb") as f:
                        self._send(200, f.read(), "text/html; charset=utf-8")
                except OSError:
                    self._send(500, {"error": f"board.html 不存在: {html_path}"})
            elif self.path.startswith("/api/tasks"):
                conn = taskstore.connect(store_db)
                rows = conn.execute(
                    "SELECT t.id, t.type, t.summary, t.detail, t.status, t.stage, t.priority, "
                    "t.related, t.wrong, t.wontdo, t.project_id, p.name AS project_name, p.color AS project_color, "
                    "t.first_seen, t.last_seen, t.updated_at, t.done_date, "
                    "t.waiting_on, t.next_action, t.due_date, t.last_nudge, "
                    "(SELECT speaker FROM evidence e WHERE e.task_id=t.id ORDER BY e.id LIMIT 1) AS proposer, "
                    "(SELECT msg_time FROM evidence e WHERE e.task_id=t.id ORDER BY e.id LIMIT 1) AS propose_time, "
                    "(SELECT COUNT(*) FROM evidence e WHERE e.task_id=t.id) AS ev_count "
                    "FROM tasks t LEFT JOIN projects p ON p.id=t.project_id "
                    "ORDER BY t.stage!='doing', t.id DESC").fetchall()
                self._send(200, [dict(r) for r in rows])
                conn.close()
            elif self.path == "/api/projects":
                conn = taskstore.connect(store_db)
                rows = conn.execute(
                    "SELECT p.id, p.name, p.color, p.sort, p.archived, p.parent_id, "
                    "(SELECT COUNT(*) FROM tasks t WHERE t.project_id=p.id) AS task_count, "
                    "(SELECT COUNT(*) FROM tasks t WHERE t.project_id=p.id AND t.status='open') AS open_count "
                    "FROM projects p ORDER BY p.archived IS NOT NULL, p.sort, p.id").fetchall()
                self._send(200, [dict(r) for r in rows])
                conn.close()
            elif self.path == "/api/attitudes":  # V1.11.0 汇报视图"沟通观察"数据源（量小全量返回，前端按期筛）
                conn = taskstore.connect(store_db)
                try:
                    rows = conn.execute(
                        "SELECT date, person, session_name, my_attitude, their_attitude "
                        "FROM attitudes ORDER BY date, id").fetchall()
                except sqlite3.OperationalError:  # 老库无表兜底
                    rows = []
                self._send(200, [dict(r) for r in rows])
                conn.close()
            else:
                m = re.match(r"^/api/task/(\d+)$", self.path)
                if not m:
                    self._send(404, {"error": "not found"})
                    return
                conn = taskstore.connect(store_db)
                t = conn.execute("SELECT * FROM tasks WHERE id=?", (int(m.group(1)),)).fetchone()
                if not t:
                    self._send(404, {"error": "not found"})
                    conn.close()
                    return
                ev = conn.execute(
                    "SELECT session_name, speaker, msg_time, quote FROM evidence "
                    "WHERE task_id=? ORDER BY id", (int(m.group(1)),)).fetchall()
                self._send(200, {"task": dict(t), "evidence": [dict(e) for e in ev]})
                conn.close()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except Exception:
                body = None

            m = re.match(r"^/api/task/(\d+)/stage$", self.path)
            if m:
                stage = (body or {}).get("stage")
                if stage not in ("todo", "doing", "done"):
                    self._send(400, {"error": "bad request"})
                    return
                done_date = ((body or {}).get("done_date") or "").strip()
                if stage == "done":
                    # 实际完结日期：前端可传，缺省当天；格式必须 YYYY-MM-DD
                    if done_date and not re.match(r"^\d{4}-\d{2}-\d{2}$", done_date):
                        self._send(400, {"error": "done_date 应为 YYYY-MM-DD"})
                        return
                    sql = ("UPDATE tasks SET stage=?, status=?, "
                           "done_date=COALESCE(?, date('now','localtime')), "
                           "updated_at=datetime('now','localtime') WHERE id=?")
                    args = (stage, "done", done_date or None, int(m.group(1)))
                else:
                    # 重新打开时清掉完结日期
                    sql = ("UPDATE tasks SET stage=?, status=?, done_date=NULL, "
                           "updated_at=datetime('now','localtime') WHERE id=?")
                    args = (stage, "open", int(m.group(1)))
                conn = taskstore.connect(store_db)
                conn.execute(sql, args)
                conn.commit()
                conn.close()
                self._send(200, {"ok": True})
                return

            m = re.match(r"^/api/task/(\d+)/summary$", self.path)
            if m:
                summary = ((body or {}).get("summary") or "").strip()
                if not summary:
                    self._send(400, {"error": "summary required"})
                    return
                conn = taskstore.connect(store_db)
                cur = conn.execute(
                    "UPDATE tasks SET summary=?, updated_at=datetime('now','localtime') WHERE id=?",
                    (summary, int(m.group(1))))
                conn.commit()
                conn.close()
                self._send(200, {"ok": True, "changed": cur.rowcount})
                return  # 修复：此处原缺 return，成功响应后还会多发一个 404

            m = re.match(r"^/api/task/(\d+)/wrong$", self.path)
            if m:
                # 误抓标记：body {"wrong": true|false}，人工标注 AI 分析抓错的事项
                wrong = 1 if (body or {}).get("wrong") else 0
                conn = taskstore.connect(store_db)
                conn.execute(
                    "UPDATE tasks SET wrong=?, updated_at=datetime('now','localtime') WHERE id=?",
                    (wrong, int(m.group(1))))
                conn.commit()
                conn.close()
                self._send(200, {"ok": True, "wrong": bool(wrong)})
                return

            m = re.match(r"^/api/task/(\d+)/wontdo$", self.path)
            if m:
                # 不予处理标记：body {"wontdo": true|false}，标记后从行动清单/统计退场，可在"不予处理"视图查看
                wontdo = 1 if (body or {}).get("wontdo") else 0
                conn = taskstore.connect(store_db)
                conn.execute(
                    "UPDATE tasks SET wontdo=?, updated_at=datetime('now','localtime') WHERE id=?",
                    (wontdo, int(m.group(1))))
                conn.commit()
                conn.close()
                self._send(200, {"ok": True, "wontdo": bool(wontdo)})
                return

            m = re.match(r"^/api/task/(\d+)/plan$", self.path)
            if m:
                # 时间承诺三格统一入口（V1.7.0）：
                #   {waiting_on/next_action/due_date: "值"} 填格（空串=清空）；{due_date:"YYYY-MM-DD"} 顺延
                #   {nudge: true} 戳一下 → last_nudge=今天（烂尾提醒静默 5 天）
                b = body or {}
                sets, args = [], []
                if "waiting_on" in b:
                    sets.append("waiting_on=?"); args.append(str(b["waiting_on"]).strip() or None)
                if "next_action" in b:
                    sets.append("next_action=?"); args.append(str(b["next_action"]).strip() or None)
                if "due_date" in b:
                    dv = str(b["due_date"]).strip()
                    if dv and not re.match(r"^\d{4}-\d{2}-\d{2}$", dv):
                        self._send(400, {"error": "due_date 应为 YYYY-MM-DD"})
                        return
                    sets.append("due_date=?"); args.append(dv or None)
                if b.get("nudge"):
                    sets.append("last_nudge=date('now','localtime')")
                if not sets:
                    self._send(400, {"error": "无可更新字段"})
                    return
                sets.append("updated_at=datetime('now','localtime')")
                args.append(int(m.group(1)))
                conn = taskstore.connect(store_db)
                conn.execute("UPDATE tasks SET %s WHERE id=?" % ", ".join(sets), args)
                conn.commit()
                conn.close()
                self._send(200, {"ok": True})
                return

            if self.path == "/api/projects":
                name = ((body or {}).get("name") or "").strip()
                if not name:
                    self._send(400, {"error": "name required"})
                    return
                parent_id = (body or {}).get("parent_id")
                conn = taskstore.connect(store_db)
                if parent_id is not None and parent_id != "":
                    try:
                        parent_id = int(parent_id)
                    except (TypeError, ValueError):
                        parent_id = None
                else:
                    parent_id = None
                if parent_id is not None:
                    prow = conn.execute(
                        "SELECT id, parent_id FROM projects WHERE id=?", (parent_id,)).fetchone()
                    if not prow or _depth(conn, parent_id) >= 3:
                        conn.close()
                        self._send(400, {"error": "父项目不存在或层级超限（只允许 大项→类别→功能项目 三层）"})
                        return
                try:
                    color = (body or {}).get("color") or "#64748b"
                    cur = conn.execute(
                        "INSERT INTO projects(name,color,parent_id) VALUES(?,?,?)",
                        (name, color, parent_id))
                    conn.commit()
                    pid = cur.lastrowid
                except Exception:
                    conn.close()
                    self._send(400, {"error": "同名项目已存在"})
                    return
                conn.close()
                self._send(200, {"ok": True, "id": pid})
                return

            if self.path == "/api/tasks/assign":
                ids = (body or {}).get("ids") or []
                pid = (body or {}).get("project_id")  # None=未分类
                if not isinstance(ids, list) or not ids:
                    self._send(400, {"error": "ids required"})
                    return
                conn = taskstore.connect(store_db)
                if pid is not None:
                    row = conn.execute("SELECT id FROM projects WHERE id=?", (pid,)).fetchone()
                    if not row:
                        conn.close()
                        self._send(400, {"error": "project not found"})
                        return
                marks = ",".join("?" for _ in ids)
                conn.execute(
                    f"UPDATE tasks SET project_id=?, updated_at=datetime('now','localtime') WHERE id IN ({marks})",
                    tuple([pid] + [int(i) for i in ids]))
                conn.commit()
                conn.close()
                self._send(200, {"ok": True, "count": len(ids)})
                return

            self._send(404, {"error": "not found"})

        def do_PUT(self):
            # 归档/恢复项目：PUT /api/project/<id>/archive  body={"archived": true|false}
            m = re.match(r"^/api/project/(\d+)/archive$", self.path)
            if m:
                length = int(self.headers.get("Content-Length", 0))
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                except Exception:
                    body = {}
                archived = bool((body or {}).get("archived"))
                conn = taskstore.connect(store_db)
                pid = int(m.group(1))
                row = conn.execute("SELECT id FROM projects WHERE id=?", (pid,)).fetchone()
                if not row:
                    conn.close()
                    self._send(404, {"error": "project not found"})
                    return
                if archived:
                    conn.execute(
                        "UPDATE projects SET archived=datetime('now','localtime') WHERE id=?", (pid,))
                else:
                    conn.execute("UPDATE projects SET archived=NULL WHERE id=?", (pid,))
                conn.commit()
                conn.close()
                self._send(200, {"ok": True, "archived": archived})
                return

            m = re.match(r"^/api/project/(\d+)$", self.path)
            if not m:
                self._send(404, {"error": "not found"})
                return
            length = int(self.headers.get("Content-Length", 0))
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                name = (body.get("name") or "").strip()
                if not name:
                    raise ValueError
            except Exception:
                self._send(400, {"error": "bad request"})
                return
            pid = int(m.group(1))
            conn = taskstore.connect(store_db)
            # 可选：调整父项目（parent_id：null/0=升为大项；数字=挂到该大项下）
            if "parent_id" in body:
                np = body.get("parent_id")
                np = None if np in (None, 0, "") else int(np)
                if np is not None:
                    if np == pid:
                        conn.close()
                        self._send(400, {"error": "不能把自己设为父项目"})
                        return
                    prow = conn.execute(
                        "SELECT id, parent_id FROM projects WHERE id=?", (np,)).fetchone()
                    has_child = conn.execute(
                        "SELECT 1 FROM projects WHERE parent_id=? LIMIT 1", (pid,)).fetchone()
                    if not prow:
                        conn.close()
                        self._send(400, {"error": "目标父项目不存在"})
                        return
                    # 三层限制：移动后 目标父深度 + 自身子树高度 ≤ 3（带子=子树高2，只能挂大项下；叶子可挂大项或类别下）
                    if _depth(conn, np) + (2 if has_child else 1) > 3:
                        conn.close()
                        self._send(400, {"error": "层级超限：只允许 大项→类别→功能项目 三层，带子项目的只能挂到大项下"})
                        return
                conn.execute("UPDATE projects SET parent_id=? WHERE id=?", (np, pid))
            try:
                color = body.get("color")
                if color:
                    conn.execute("UPDATE projects SET name=?, color=? WHERE id=?",
                                 (name, color, pid))
                else:
                    conn.execute("UPDATE projects SET name=? WHERE id=?", (name, pid))
                conn.commit()
            except Exception:
                conn.close()
                self._send(400, {"error": "同名项目已存在"})
                return
            conn.close()
            self._send(200, {"ok": True})

        def do_DELETE(self):
            # 删任务（含证据）：DELETE /api/task/<id>
            m = re.match(r"^/api/task/(\d+)$", self.path)
            if m:
                tid = int(m.group(1))
                conn = taskstore.connect(store_db)
                row = conn.execute("SELECT id FROM tasks WHERE id=?", (tid,)).fetchone()
                if not row:
                    conn.close()
                    self._send(404, {"error": "task not found"})
                    return
                conn.execute("DELETE FROM evidence WHERE task_id=?", (tid,))
                conn.execute("DELETE FROM tasks WHERE id=?", (tid,))
                conn.commit()
                conn.close()
                self._send(200, {"ok": True, "id": tid})
                return

            m = re.match(r"^/api/project/(\d+)$", self.path)
            if not m:
                self._send(404, {"error": "not found"})
                return
            conn = taskstore.connect(store_db)
            pid = int(m.group(1))
            has_child = conn.execute(
                "SELECT 1 FROM projects WHERE parent_id=? LIMIT 1", (pid,)).fetchone()
            if has_child:
                conn.close()
                self._send(400, {"error": "该大项下还有子项目，请先移走或删除子项目"})
                return
            conn.execute("UPDATE tasks SET project_id=NULL WHERE project_id=?", (pid,))
            conn.execute("DELETE FROM projects WHERE id=?", (pid,))
            conn.commit()
            conn.close()
            self._send(200, {"ok": True})

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    progress(f"看板服务: http://127.0.0.1:{port} （Ctrl+C 停止）")
    srv.serve_forever()
