# -*- coding: utf-8 -*-
"""从解密后的微信4.1数据库导入联系人与消息到分析库。

微信4.1 消息库结构（实测确认）：
  message_N.db:
    - 每个会话一张表: Msg_<md5(username)>，username 为 wxid 或 xxx@chatroom
    - 字段: local_id, server_id, local_type, sort_seq, real_sender_id,
            create_time, status, server_seq, message_content, compress_content, ...
    - message_content 可能是文本 / zstd压缩(28b52ffd) / 容器头+明文+填充
    - 群聊文本消息 content 带 "发送人wxid:\n" 前缀（与 real_sender_id 一致）
    - Name2Id 表: rowid -> user_name（real_sender_id 的映射）
  contact.db: contact(username, nick_name, remark, alias, ...)
"""
import glob
import hashlib
import os
import re
import sqlite3

from . import taskstore

ROOM_SENDER_RE = re.compile(r"^([A-Za-z0-9_-]+(@chatroom)?:)\n")
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

try:
    import zstandard as _zstd
    _ZDEC = _zstd.ZstdDecompressor()
except ImportError:
    _ZDEC = None


def _text_factory(data):
    """sqlite TEXT 列解码：utf-8 失败原样返回 bytes"""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data


def decode_content(content):
    """消息内容统一解码为 str，失败返回占位文本"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    # bytes：zstd 压缩 / 容器头+明文+填充 / XML等
    if content[:4] == ZSTD_MAGIC and _ZDEC is not None:
        try:
            return _ZDEC.decompress(content, max_output_size=200000).decode("utf-8", "replace")
        except Exception:
            pass
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        pass
    # 容器头剥离（参考 wechatauto）：找 UTF-8 可解码段
    for off in range(0, min(16, len(content))):
        try:
            t = content[off:].decode("utf-8", "ignore").split("\x01\x00")[0]
            t = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]+", "", t).strip()
            if t and sum(1 for ch in t if ch.isprintable()) / max(len(t), 1) >= 0.6:
                return t
        except Exception:
            continue
    return ""


def my_wxid(account_dir_name):
    """账号目录名 wxid_xxx_abcd -> 微信wxid（去末尾4位哈希后缀）"""
    return re.sub(r"_\w{4}$", "", account_dir_name)


def _load_msg_tables(conn):
    """返回 [(table_name, talker_username)] 及 rowid->username 映射"""
    name2id = {}
    md5_map = {}
    for rid, uname in conn.execute("SELECT rowid, user_name FROM Name2Id"):
        try:
            rid = int(rid)
            uname = uname if isinstance(uname, str) else uname.decode("utf-8", "replace")
        except (TypeError, ValueError):
            continue
        name2id[rid] = uname
        md5_map["Msg_" + hashlib.md5(uname.encode("utf-8")).hexdigest()] = uname
    sql = "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
    result = []
    for (t,) in conn.execute(sql):
        if isinstance(t, str) and len(t) == 36 and t in md5_map:
            result.append((t, md5_map[t]))
    return result, name2id


def import_contacts(cfg, store, progress=print):
    """导入所有账号的联系人 -> 分析库 contacts 表"""
    total = 0
    for account in cfg.account_dirs():
        pattern = os.path.join(cfg.decrypted_dir, account, "contact", "contact.db")
        for db in glob.glob(pattern):
            src = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
            src.text_factory = _text_factory
            cols = {r[1].lower() for r in src.execute("PRAGMA table_info(contact)")}
            if "username" not in cols:
                src.close()
                continue
            nick = "nick_name" if "nick_name" in cols else ("nickname" if "nickname" in cols else None)
            remark = "remark" if "remark" in cols else None
            alias = "alias" if "alias" in cols else None
            sel = ["username"] + [c for c in (nick, remark, alias) if c]
            for row in src.execute(f"SELECT {','.join(sel)} FROM contact"):
                def g(i, col):
                    v = row[i] if col and i < len(row) else None
                    return v if isinstance(v, str) or v is None else v.decode("utf-8", "replace")
                store.execute(
                    "INSERT OR IGNORE INTO contacts(account,wxid,nickname,remark,alias) VALUES(?,?,?,?,?)",
                    (account, g(0, "username"), g(1, nick), g(2, remark), g(3, alias)))
                total += 1
            src.close()
    store.commit()
    progress(f"联系人导入完成: {total} 条")


def import_messages(cfg, store, progress=print, overlap_seconds=3600):
    """增量导入消息。水位线 = 分析库中该账号最大 create_time，重叠窗口防漏。"""
    for account in cfg.account_dirs():
        dbs = sorted(glob.glob(os.path.join(cfg.decrypted_dir, account, "message", "message_*.db")))
        dbs = [d for d in dbs if not os.path.basename(d).endswith(("_fts.db", "_resource.db"))]
        me = my_wxid(account)
        watermark_key = f"msg_watermark_{account}"
        watermark = int(taskstore.get_meta(store, watermark_key, "0") or 0)
        since = max(0, watermark - overlap_seconds)
        inserted = 0
        for db in dbs:
            try:
                src = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
                src.text_factory = _text_factory
                msg_tables, name2id = _load_msg_tables(src)
                for table, talker in msg_tables:
                    q = (f"SELECT server_id, local_id, local_type, sort_seq, real_sender_id, "
                         f"create_time, message_content FROM {table} WHERE create_time > ? "
                         f"ORDER BY create_time")
                    for row in src.execute(q, (since,)):
                        server_id, local_id, mtype, sort_seq, sender_rid, ctime, raw = row
                        try:
                            server_id = int(server_id)
                            ctime = int(ctime)
                        except (TypeError, ValueError):
                            continue
                        # 注意：Name2Id rowid=2 映射用户自己，不能持除
                        sender = name2id.get(int(sender_rid)) if sender_rid not in (0, None) else None
                        content = decode_content(raw)
                        # 群消息剥离 "wxid:\n" 前缀
                        if talker.endswith("@chatroom") and sender:
                            m = ROOM_SENDER_RE.match(content)
                            if m and m.group(1)[:-1] == sender:
                                content = content[m.end():]
                        is_sender = 1 if sender == me else 0
                        try:
                            cur = store.execute(
                                "INSERT OR IGNORE INTO messages(account,server_id,local_id,sort_seq,"
                                "msg_type,sub_type,is_sender,create_time,talker,sender,content) "
                                "VALUES(?,?,?,?,?,0,?,?,?,?,?)",
                                (account, server_id, int(local_id or 0), int(sort_seq or 0),
                                 int(mtype or 0), is_sender, ctime, talker, sender, content))
                            inserted += cur.rowcount if cur.rowcount > 0 else 0
                        except (sqlite3.Error, ValueError, TypeError):
                            continue
                        if ctime > watermark:
                            watermark = ctime
                src.close()
            except sqlite3.Error as e:
                progress(f"  [错误] {os.path.basename(db)}: {e}")
        taskstore.set_meta(store, watermark_key, watermark)
        progress(f"[{account}] 新增消息 {inserted} 条，水位线 -> {watermark}")
    store.commit()


def session_display_name(store, account, talker):
    """会话显示名：备注 > 昵称 > wxid"""
    row = store.execute(
        "SELECT remark, nickname FROM contacts WHERE account=? AND wxid=?",
        (account, talker)).fetchone()
    if row:
        return row["remark"] or row["nickname"] or talker
    return talker


def contact_display_name(store, account, wxid):
    row = store.execute(
        "SELECT remark, nickname FROM contacts WHERE account=? AND wxid=?",
        (account, wxid)).fetchone()
    if row and (row["remark"] or row["nickname"]):
        return row["remark"] or row["nickname"]
    return wxid
