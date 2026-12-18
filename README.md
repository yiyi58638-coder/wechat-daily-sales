# 房产销售微信日报：客户跟进 + 关系洞察

针对 **微信 4.1.x Windows PC 版**：每天自动分析微信里客户/业主/主管/门店群的聊天，
提取**客户跟进待办、需求变化、阻碍异议、意向信号**，生成带**原话追溯**的日报和任务看板，
并逐人记录**双向关系温度**（客户热度/配合度/抗拒点/成交信号），帮你记住每个客户聊到哪、该谁动、哪天催。
为二手房销售定制，兼顾一手分销。

## 核心特性

- **全量历史 + 每日增量**：首次导入 5 年历史（约 6 万条实测），之后按水位线增量，重叠窗口防漏
- **原话追溯**：每个事项关联逐字摘录的原话（时间/发言人/会话），复制到微信搜索即可定位上下文
- **客户跟单闭环**：任务库跟踪 open/done；自动合并同一客户的延续对话，不重复建卡
- **跟进三格**：每个事项带"等谁 / 下一步 / 哪天回头"，看板"今日行动单"自动到期提醒——该催的客户不会忘
- **关系剖析**：日报"沟通态度观察"逐人记录双向态度，客户冷热变化有迹可循
- **本地处理**：快照→解密→入库全在本机完成，只有白名单会话文本会发给所配的 LLM API

## 依赖与原理

微信 4.1.12+ 的数据库密钥不再以明文存在于内存，本项目通过 [wechatauto](https://pypi.org/project/wechatauto-replica/) 的方案提取
（Config.Cipher XOR 掩码扫描 + cfg 主密钥 PBKDF2 派生），再用自研的 SQLCipher4 解密器（含 WAL 帧应用）解密数据库。

消息库结构（4.1 实测）：`message_N.db` 中每个会话一张 `Msg_<md5(username)>` 表，`Name2Id` 表 rowid 映射发送人，
消息内容可能为 zstd 压缩，群消息 content 带 `wxid:\n` 前缀。

## 安装与初始化

```powershell
pip install -r requirements.txt
python main.py setup      # 环境自检 + 生成 config.json 骨架
```

详细配置步骤见 **[SETUP.md](SETUP.md)**（写给 AI 的向导：把代码交给任意 AI 助手，
它按步骤检测环境、完善配置、试跑出第一份日报，不需要手工摸索）。
个人化的东西全部在 `config.json`（已 gitignore）：账号、白名单（客户/主管/群）、相关性规则、LLM Key——**代码零硬编码**。

## 配置（config.json，完整模板见 config.example.json）

```jsonc
{
  "wechat_files_dir": "C:\\Users\\xxx\\Documents\\xwechat_files",  // 微信数据目录
  "accounts": ["wxid_xxxx_aaaa"],            // 只处理工作号目录（在 xwechat_files 下看目录名）
  "whitelist": ["123456@chatroom", "wxid_yyy"], // 要跟的会话：客户/业主/主管/门店群/盘源群
  "relevance": {                             // 相关性规则：决定日报里"我的事项" vs "其他动态"
    "my_systems": ["二手房", "租赁", "学位房"],  // 你主要做的业务关键词
    "secondary_team": ["灌水群里的某人"],        // 不想看动态的对象
    "mention_me": ["@你的微信名"]
  },
  "llm": { "base_url": "https://api.deepseek.com/v1", "api_key": "sk-...", "model": "deepseek-chat" },
  "daily": { "report_hour": 8, "report_minute": 30 }
}
```

## 命令

```powershell
python main.py setup               # 首次向导：环境自检 + 生成 config.json 骨架
python main.py sessions             # 列出会话清单（近30天/总量），用于选白名单
python main.py decrypt              # 快照+解密（微信需登录，密钥缓存失效时自动提取）
python main.py import-msgs          # 增量导入消息到分析库（首次=全量）
python main.py daily                # 每日一条龙：decrypt + import + 自动分析 + 出日报 ★日常用这个
python backfill.py 起止日期          # 批量回填历史（自动逐日早→晚，装好后先补近两周）
python main.py prep [--date 日期]   # 数据准备一条龙（AI 助手会话分析前跑）
python main.py export [--date 日期] # 导出待分析内容（消息+存量任务清单）
python main.py apply --result xx.json # 回写 AI 助手分析结果并生成日报
python main.py rerender [--date 日期] # 从任务库重建日报（改标注后用，不重复入库）
python main.py board [--port 8899]   # 任务看板（今日行动单/到期提醒/客户分类/60秒刷新）
```

日报输出到 `config.json` 的 `report_dir`（默认 `data/reports/YYYY-MM-DD.md`）。

## 两种分析模式

1. **主力：每日自动（推荐）** — 配好 DeepSeek Key 后 `python main.py daily` 一条龙出日报；
   再用管理员运行 `tools\register_daily_task.ps1` 注册计划任务（默认每天 09:30），
   之后**每天零操作**，早上直接看日报和看板。分析规则已按销售场景定制（跟进/意向/异议/关系温度）。
2. **可选：AI 助手对话式** — 装上 `skills/wx-daily` 技能（见 SETUP.md 第 8 步），
   对 AI 说"跑微信日报"，分析更细更贴身，适合偶尔想深聊某天/某客户时用。

## 数据与安全

- `data/` 目录：快照、解密库（明文）、分析库（store.db）、密钥缓存（keys.json）、日志——**含全部聊天记录明文，注意保管**
- 私人号不快照、不解密、不分析（accounts 只配工作号）
- LLM 只接收白名单会话前一天的消息文本；白名单别放纯灌水群

## 常见问题

- **解密失败/找不到密钥**：确认微信已登录工作号；密钥在微信重启后会变，程序会自动重提取（需计划任务以最高权限运行）
- **微信版本大更新后提取失效**：wechatauto 的锚点（CFG_PTR_BACK 等）随版本漂移，升级 wechatauto：`pip install -U wechatauto-replica`
- **消息漏了**：重叠窗口默认 30 分钟（`daily.overlap_minutes`），按 `server_id` 去重不会重复入库；确认当天 PC 微信登录过
- **误报/漏报**：调整 `wxai/analyzer.py` 的提示词；单块消息数默认 200（`daily.chunk_size`）

## 来源与致谢

本项目基于开源项目 [jsqy/wechat_todo](https://gitee.com/jsqy/wechat_todo) 衍生改造为销售跟单场景，感谢原作者。
微信数据库解密依赖 [wechatauto-replica](https://pypi.org/project/wechatauto-replica/)。
