# -*- coding: utf-8 -*-
"""微信4.x 数据库快照与解密。

微信运行中数据库处于 WAL 模式，新消息往往还在 -wal 文件里未合并进主库，
因此必须连 -wal 一起快照，解密主库后再把 WAL 帧按页应用上去。

SQLCipher4(微信4.x) 参数：AES-256-CBC + HMAC-SHA512，页4096，reserve=80(IV16+HMAC64)，
内存中提取的是派生后的 raw key，HMAC key = PBKDF2-SHA512(key, salt^0x3a, 2, 32)。
"""
import os
import shutil
import struct

from Crypto.Cipher import AES

from .wxkey import (PAGE_SIZE, SALT_SIZE, IV_SIZE, HMAC_SIZE, RESERVE_SIZE,
                    derive_mac_key, read_db_salt)

SQLITE_HEADER = b"SQLite format 3\x00"
WAL_HEADER_SIZE = 32
WAL_FRAME_HEADER_SIZE = 24


def snapshot(src_db, dst_dir):
    """复制 db 及 -wal/-shm 到快照目录，返回快照 db 路径（即使源文件不存在也尽力）"""
    os.makedirs(dst_dir, exist_ok=True)
    base = os.path.basename(src_db)
    dst_db = os.path.join(dst_dir, base)
    shutil.copy2(src_db, dst_db)
    for suffix in ("-wal", "-shm"):
        src = src_db + suffix
        if os.path.isfile(src):
            try:
                shutil.copy2(src, dst_db + suffix)
            except PermissionError:
                pass  # -shm 被微信独占时忽略，读取明文库时会自动重建
    return dst_db


def decrypt_page(page, pgno, key, mac_key, page1_head=None):
    """解密单个4096字节加密页，返回明文页。
    pgno==1：默认前16字节为 salt 位置（输出替换为 SQLite 标准头）；
    48字节key(明文头模式)：前16字节为明文头，原样保留（page1_head 传入原明文头）。"""
    iv = page[PAGE_SIZE - RESERVE_SIZE:PAGE_SIZE - RESERVE_SIZE + IV_SIZE]
    raw_key = key[:32] if len(key) == 48 else key
    if pgno == 1:
        cipher = page[SALT_SIZE:PAGE_SIZE - RESERVE_SIZE]
        head = page1_head if page1_head is not None else SQLITE_HEADER
        plain = head + AES.new(raw_key, AES.MODE_CBC, iv).decrypt(cipher)
    else:
        cipher = page[:PAGE_SIZE - RESERVE_SIZE]
        plain = AES.new(raw_key, AES.MODE_CBC, iv).decrypt(cipher)
    # 保留区(80字节)原样保留，明文sqlite按 usable_size=4016 只读前4016字节
    return plain + page[PAGE_SIZE - RESERVE_SIZE:]


def decrypt_db(snap_db, out_db, key):
    """解密主库文件并应用 WAL，输出明文库。key 为 32 或 48 字节"""
    with open(snap_db, "rb") as f:
        data = f.read()
    if data[:15] == b"SQLite format 3":
        # 已是明文库
        shutil.copy2(snap_db, out_db)
        return out_db
    if len(data) < PAGE_SIZE:
        raise ValueError(f"文件过小或损坏: {snap_db}")
    if len(key) == 48:
        # Raw Key with Explicit Salt（明文头模式）：页1前16字节是明文头
        enc_key, salt = key[:32], key[32:]
        page1_head = data[:SALT_SIZE]
    else:
        enc_key, salt = key, data[:SALT_SIZE]
        page1_head = None
    mac_key = derive_mac_key(enc_key, salt)

    n_pages = len(data) // PAGE_SIZE
    pages = {}
    for i in range(n_pages):
        pgno = i + 1
        page = data[i * PAGE_SIZE:(i + 1) * PAGE_SIZE]
        pages[pgno] = decrypt_page(page, pgno, enc_key, mac_key, page1_head)

    # 应用 WAL 帧
    wal_path = snap_db + "-wal"
    if os.path.isfile(wal_path):
        with open(wal_path, "rb") as f:
            wal = f.read()
        if len(wal) >= WAL_HEADER_SIZE and wal[:4] in (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83"):
            big_endian = wal[:4] == b"\x37\x7f\x06\x82"  # magic：大端/小端校验和
            wal_salt1, wal_salt2 = struct.unpack(">II" if big_endian else "<II", wal[16:24])
            _apply_wal(wal, pages, enc_key, mac_key, wal_salt1, wal_salt2, big_endian, page1_head)

    with open(out_db, "wb") as f:
        max_pgno = max(pages.keys())
        for pgno in range(1, max_pgno + 1):
            page = pages.get(pgno)
            if page is None:
                page = b"\x00" * PAGE_SIZE
            f.write(page)
    return out_db


def _apply_wal(wal, pages, key, mac_key, wal_salt1, wal_salt2, big_endian, page1_head=None):
    """解析 WAL 帧并应用到页缓存。只应用到最后一个提交帧（帧头 dbSize 非0）"""
    endian = ">" if big_endian else "<"
    pos = WAL_HEADER_SIZE
    frames = []  # (pgno, db_size, frame_data)
    while pos + WAL_FRAME_HEADER_SIZE + PAGE_SIZE <= len(wal):
        hdr = wal[pos:pos + WAL_FRAME_HEADER_SIZE]
        pgno, db_size, s1, s2 = struct.unpack(endian + "IIII", hdr[:16])
        if (s1, s2) != (wal_salt1, wal_salt2):
            break  # 旧一代 WAL 内容，无效
        frame_data = wal[pos + WAL_FRAME_HEADER_SIZE:pos + WAL_FRAME_HEADER_SIZE + PAGE_SIZE]
        frames.append((pgno, db_size, frame_data))
        pos += WAL_FRAME_HEADER_SIZE + PAGE_SIZE

    # 找最后一个提交帧
    last_commit = -1
    for i, (_, db_size, _) in enumerate(frames):
        if db_size:
            last_commit = i

    for pgno, db_size, frame_data in frames[:last_commit + 1]:
        pages[pgno] = decrypt_page(frame_data, pgno, key, mac_key, page1_head)
        if db_size:
            # 提交帧：截断到 db_size 页
            for p in [p for p in pages if p > db_size]:
                del pages[p]


def decrypt_all(config, keystore, only_accounts=None, progress=print):
    """快照+解密所有配置的数据库。返回 {account: [解密后的db路径]}"""
    import glob

    results = {}
    accounts = config.account_dirs()
    if only_accounts:
        accounts = {k: v for k, v in accounts.items() if k in only_accounts}

    # 1. 快照
    targets = []  # (account, db_rel, snap_path)
    for account, root in accounts.items():
        storage = os.path.join(root, "db_storage")
        for pattern in config.db_patterns:
            sub, name_pat = pattern.split("/", 1)
            src_files = glob.glob(os.path.join(storage, sub, name_pat))
            # 排除 -wal/-shm/-material 等伴生文件，只处理主 db
            src_files = [p for p in src_files
                         if not p.endswith(("-wal", "-shm")) and not p.endswith(".material")]
            for src in sorted(src_files):
                rel = f"{account}/{sub}/{os.path.basename(src)}"
                dst_dir = os.path.join(config.snapshot_dir, account, sub)
                snap = snapshot(src, dst_dir)
                targets.append((account, rel, snap))

    # 2. 尝试缓存密钥，找出失效的
    pending = []
    for account, rel, snap in targets:
        key = keystore.key_for(rel, snap)
        if key is None:
            pending.append((rel, snap))

    # 3. 密钥提取（wechatauto 优先，自身扫描回退）
    if pending:
        progress(f"缓存密钥失效/缺失 {len(pending)} 个库，开始提取密钥...")
        # pending 里的库可能来自多个账号，按账号分组分别提取（单账号时直接传）
        by_account = {}
        for account, rel, snap in targets:
            if (rel, snap) in pending:
                by_account.setdefault(account, []).append((rel, snap))
        matched = {}
        for account, group in by_account.items():
            matched.update(keystore.refresh(group, db_dir=config.wechat_files_dir,
                                            account=account))
        for rel, snap in pending:
            if rel not in matched:
                progress(f"  [警告] 未能为 {rel} 找到密钥，跳过")

    # 4. 解密
    for account, rel, snap in targets:
        key = keystore.key_for(rel, snap)
        if key is None:
            continue
        out_db = os.path.join(config.decrypted_dir, rel.replace("/", os.sep))
        os.makedirs(os.path.dirname(out_db), exist_ok=True)
        try:
            decrypt_db(snap, out_db, key)
            results.setdefault(account, []).append(out_db)
        except Exception as e:
            progress(f"  [错误] 解密 {rel} 失败: {e}")
    return results
