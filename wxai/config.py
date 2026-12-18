# -*- coding: utf-8 -*-
"""配置加载与路径工具"""
import json
import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")


class Config:
    def __init__(self, data):
        self.raw = data
        self.wechat_files_dir = data["wechat_files_dir"]
        self.accounts = data.get("accounts") or []
        self.db_patterns = data.get("db_patterns") or [
            "message/message_*.db",
            "contact/contact.db",
            "session/session.db",
        ]
        data_dir = data.get("data_dir") or "data"
        self.data_dir = data_dir if os.path.isabs(data_dir) else os.path.join(BASE_DIR, data_dir)
        report_dir = data.get("report_dir") or os.path.join(self.data_dir, "reports")
        self.report_dir = report_dir
        self.llm = data.get("llm") or {}
        self.whitelist = data.get("whitelist") or []
        self.daily = data.get("daily") or {}

        self.snapshot_dir = os.path.join(self.data_dir, "snapshots")
        self.decrypted_dir = os.path.join(self.data_dir, "decrypted")
        self.keys_file = os.path.join(self.data_dir, "keys.json")
        self.store_db = os.path.join(self.data_dir, "store.db")
        for d in (self.data_dir, self.snapshot_dir, self.decrypted_dir, self.report_dir):
            os.makedirs(d, exist_ok=True)

    def account_dirs(self):
        """返回需要处理的账号目录（目录名 -> 绝对路径）。accounts 为空则取全部 wxid_* 目录"""
        result = {}
        entries = {}
        if os.path.isdir(self.wechat_files_dir):
            for name in os.listdir(self.wechat_files_dir):
                p = os.path.join(self.wechat_files_dir, name)
                # 微信 4.x 账号目录为 wxid_xxx 或 自定义微信号_xxx，需含 db_storage 才算
                if os.path.isdir(p) and os.path.isdir(os.path.join(p, "db_storage")):
                    entries[name] = p
        if self.accounts:
            for name in self.accounts:
                if name in entries:
                    result[name] = entries[name]
        else:
            result = entries
        return result

    def db_storage_dir(self, account):
        return os.path.join(self.account_dirs()[account], "db_storage")


def load_config(path=CONFIG_PATH):
    with open(path, "r", encoding="utf-8") as f:
        return Config(json.load(f))
