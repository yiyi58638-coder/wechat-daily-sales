# -*- coding: utf-8 -*-
"""从运行中的微信(4.x Weixin.exe)进程内存提取数据库密钥。

原理：微信的 WCDB(SQLCipher封装) 在进程内存中以 x'<64hex enc_key><32hex salt>'
的字符串形式缓存派生后的 raw key。扫描所有 Weixin.exe 进程的可读内存区域，
用正则找出候选，再对目标数据库文件的第一页做 HMAC 校验确定对应关系。
不依赖固定偏移，抗微信小版本更新。
"""
import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import os
import re
import struct

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
MEM_COMMIT = 0x1000
PAGE_READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}  # READONLY, READWRITE, WRITECOPY, EXECUTE_READ, EXECUTE_READWRITE, EXECUTE_WRITECOPY

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
psapi = ctypes.WinDLL("psapi", use_last_error=True)
psapi.EnumProcesses.argtypes = [ctypes.POINTER(wt.DWORD), wt.DWORD, ctypes.POINTER(wt.DWORD)]
psapi.GetModuleBaseNameW.argtypes = [wt.HANDLE, wt.HANDLE, ctypes.c_wchar_p, wt.DWORD]

class MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_ulonglong),
        ("AllocationBase", ctypes.c_ulonglong),
        ("AllocationProtect", ctypes.c_ulong),
        ("__alignment1", ctypes.c_ulong),
        ("RegionSize", ctypes.c_ulonglong),
        ("State", ctypes.c_ulong),
        ("Protect", ctypes.c_ulong),
        ("Type", ctypes.c_ulong),
        ("__alignment2", ctypes.c_ulong),
    ]


def _iter_processes():
    ARRAY_SIZE = 1024
    pids = (wt.DWORD * ARRAY_SIZE)()
    cb = ctypes.sizeof(pids)
    returned = wt.DWORD()
    if not psapi.EnumProcesses(pids, cb, ctypes.byref(returned)):
        return []
    count = returned.value // ctypes.sizeof(wt.DWORD)
    names = {}
    for i in range(count):
        pid = pids[i]
        if not pid:
            continue
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            continue
        try:
            buf = ctypes.create_unicode_buffer(512)
            if psapi.GetModuleBaseNameW(h, None, buf, 512):
                names[pid] = buf.value
        finally:
            k32.CloseHandle(h)
    return names


def find_weixin_pids():
    """返回所有 Weixin.exe 进程 pid 列表"""
    pids = []
    for pid, name in _iter_processes().items():
        if name.lower() in ("weixin.exe", "wechat.exe"):
            pids.append(pid)
    return pids


KEY_RE = re.compile(rb"x'([0-9a-f]{64})([0-9a-f]{32})'")


def scan_keys(progress=None):
    """扫描所有 Weixin.exe 进程内存，返回候选 [(key_bytes, salt_bytes), ...]（去重）"""
    found = {}
    pids = find_weixin_pids()
    if not pids:
        raise RuntimeError("未找到运行中的微信进程(Weixin.exe)，请先登录微信再运行")
    for pid in pids:
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
        if not h:
            continue
        try:
            _scan_process(h, pid, found, progress)
        finally:
            k32.CloseHandle(h)
    return list(found.keys())


def _scan_process(h, pid, found, progress=None):
    addr = 0
    mbi = MEMORY_BASIC_INFORMATION()
    read_buf = ctypes.create_string_buffer(4 * 1024 * 1024)  # 4MB 块
    total_read = 0
    while addr < 0x7FFFFFFFFFFF:
        if not k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            break
        region_size = mbi.RegionSize
        if mbi.State == MEM_COMMIT and (mbi.Protect & 0xFF) in PAGE_READABLE and (mbi.Protect & 0x100) == 0:
            # PAGE_GUARD(0x100) 区域不可读
            offset = 0
            while offset < region_size:
                chunk = min(len(read_buf), region_size - offset)
                nread = ctypes.c_size_t()
                if k32.ReadProcessMemory(h, ctypes.c_void_p(mbi.BaseAddress + offset), read_buf, chunk, ctypes.byref(nread)) and nread.value:
                    total_read += nread.value
                    data = read_buf.raw[:nread.value]
                    for m in KEY_RE.finditer(data):
                        key = bytes.fromhex(m.group(1).decode())
                        salt = bytes.fromhex(m.group(2).decode())
                        found.setdefault((key, salt), 0)
                        found[(key, salt)] += 1
                offset += chunk
            if progress:
                progress(pid, mbi.BaseAddress)
        addr = mbi.BaseAddress + region_size
    return total_read


# ---------------- 密钥与数据库匹配 ----------------

PAGE_SIZE = 4096
SALT_SIZE = 16
IV_SIZE = 16
HMAC_SIZE = 64
RESERVE_SIZE = IV_SIZE + HMAC_SIZE  # 80


def derive_mac_key(key, salt):
    mac_salt = bytes(b ^ 0x3A for b in salt)
    return hashlib.pbkdf2_hmac("sha512", key, mac_salt, 2, 32)


def read_db_salt(db_path):
    with open(db_path, "rb") as f:
        head = f.read(SALT_SIZE)
    if len(head) < SALT_SIZE:
        return None
    # 明文库（已解密）以 SQLite format 3 开头
    if head.startswith(b"SQLite format 3"):
        return None
    return head


def verify_key_for_db(db_path, key, salt=None):
    """用 page1 HMAC 校验 key 是否能解密该库。
    key 支持 32 字节裸 key 或 48 字节(key+salt 明文头模式)。"""
    if salt is None and len(key) == 48:
        salt = key[32:]
        key = key[:32]
    if salt is None:
        salt = read_db_salt(db_path)
        if salt is None:
            return False
    with open(db_path, "rb") as f:
        page1 = f.read(PAGE_SIZE)
    if len(page1) < PAGE_SIZE:
        return False
    mac_key = derive_mac_key(key, salt)
    content = page1[SALT_SIZE:PAGE_SIZE - RESERVE_SIZE]
    iv = page1[PAGE_SIZE - RESERVE_SIZE:PAGE_SIZE - RESERVE_SIZE + IV_SIZE]
    stored = page1[PAGE_SIZE - HMAC_SIZE:]
    h = hmac.new(mac_key, digestmod="sha512")
    h.update(content)
    h.update(iv)
    h.update(struct.pack("<I", 1))
    return hmac.compare_digest(h.digest(), stored)


def extract_keys_wechatauto(db_dir, account=None, progress=print):
    """调用 wechatauto 库提取当前登录账号的密钥（微信 4.1.12+ 主路径）。
    返回 ({相对db_storage路径: key_bytes}, 账号目录名)。key 可能为 32/48 字节。"""
    from wechatauto.db import WeChatDB
    wdb = WeChatDB(db_dir=db_dir, account=account)
    progress(f"wechatauto 提取完成：账号 {wdb.account}，密钥 {len(wdb._keys)} 个")
    if wdb.master_key:
        progress(f"主密钥: {wdb.master_key[:16]}...(已缓存，离线可派生)")
    return dict(wdb._keys), wdb.account, wdb.master_key


class KeyStore:
    """密钥缓存：db相对路径 -> hex key。缓存失效时重新提取。
    提取优先级：wechatauto(Config.Cipher扫描 + cfg主密钥派生) > 自身x'...'扫描(旧版微信)"""

    def __init__(self, keys_file):
        self.keys_file = keys_file
        self.cache = {}
        if os.path.isfile(keys_file):
            try:
                with open(keys_file, "r", encoding="utf-8") as f:
                    self.cache = json.load(f)
            except Exception:
                self.cache = {}

    def key_for(self, db_rel_path, db_path):
        cached = self.cache.get(db_rel_path)
        salt = read_db_salt(db_path)
        if cached and salt:
            key = bytes.fromhex(cached)
            if verify_key_for_db(db_path, key, salt):
                return key
        return None

    def refresh(self, db_targets, progress=None, db_dir=None, account=None):
        """重新提取密钥，为 db_targets 中缓存失效的库匹配。
        db_targets: [(db_rel_path, db_path), ...]
        返回 {db_rel_path: key_bytes}
        """
        matched = {}
        # 优先：wechatauto（4.1.12+ Config.Cipher XOR掩码 + cfg主密钥）
        if db_dir:
            try:
                keys, account, master = extract_keys_wechatauto(
                    db_dir, account=account, progress=progress or (lambda *a: None))
                # keys 的 rel 相对 db_storage（如 message\message_0.db，Windows反斜杠），
                # 我们的目标 rel 格式为 account/sub/name.db（正斜杠）
                norm_keys = {k.replace("\\", "/"): v for k, v in keys.items()}
                for rel, path in db_targets:
                    parts = rel.split("/", 1)
                    if len(parts) == 2:
                        key = norm_keys.get(parts[1])
                        if key and verify_key_for_db(path, key):
                            matched[rel] = key
                for rel, key in matched.items():
                    self.cache[rel] = key.hex()
                # 同时缓存主密钥，便于离线重派生
                if master:
                    self.cache["__master__"] = master
                self.save()
                if progress and matched:
                    progress(f"wechatauto 路径匹配 {len(matched)}/{len(db_targets)} 个库")
                if len(matched) == len(db_targets):
                    return matched
            except Exception as e:
                if progress:
                    progress(f"wechatauto 提取失败({e})，回退到自身内存扫描...")

        # 回退：直接扫 x'...' 明文格式（适用于 4.0~4.1.11 旧版）
        candidates = scan_keys(progress)
        salt_map = {}
        for rel, path in db_targets:
            if not os.path.isfile(path):
                continue
            salt = read_db_salt(path)
            if salt is None:
                continue  # 明文库或异常文件
            salt_map[rel] = (path, salt)
        # 先按 salt 精确匹配缩小范围，再 HMAC 校验
        for key, salt in candidates:
            for rel, (path, db_salt) in salt_map.items():
                if rel in matched:
                    continue
                if salt == db_salt or verify_key_for_db(path, key, db_salt):
                    if verify_key_for_db(path, key, db_salt):
                        matched[rel] = key
        for rel, key in matched.items():
            self.cache[rel] = key.hex()
        self.save()
        return matched

    def save(self):
        with open(self.keys_file, "w", encoding="utf-8") as f:
            json.dump(self.cache, f, ensure_ascii=False, indent=2)
