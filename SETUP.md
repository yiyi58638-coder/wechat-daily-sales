# 初始化向导（给 AI 的操作指南）—— 房产销售版

> 本文档写给 **AI 助手**（Qoder/Cursor/Claude Code/WorkBuddy 等任何能执行命令的 AI）：
> 当销售员把本项目代码交给你时，请按以下步骤检测环境、生成并完善 `config.json`，
> 建好项目分组，直到自动跑出第一份客户跟进日报。每步都有验证命令和预期结果，遇到不符先排查再继续。

## 0. 前提条件（不满足则告知用户）

- Windows 10/11 + **微信 4.1.x PC 版**且已登录（提密钥需要微信进程活着）
- Python 3.10+（安装时勾选 Add to PATH）
- 一个 **DeepSeek API Key**（platform.deepseek.com 注册，充值 10 元即可用数月）——本版分析主力是自动链路，Key 必配
- 项目所有个人配置都在 `config.json`（已被 .gitignore 排除），代码零硬编码

## 1. 安装依赖并初始化

```powershell
cd <项目目录>
pip install -r requirements.txt
python main.py setup
```

预期输出：依赖检查 OK；找到 `xwechat_files` 目录并列出 wxid_* 账号（含活跃时间）；
生成 `config.json` 骨架（已存在则跳过生成，只报告环境）。

## 2. 确定工作账号（accounts）

- 多账号时让用户指认哪个是**工作号**（提示用户看微信登录名）；`db_storage` 最近变动时间新的通常是活跃号
- 填入 `config.json` 的 `accounts`（只留工作号，**私人号绝不配置**）
- 验证：`python main.py decrypt` → 各库显示解密 OK
  - 失败排查：微信是否登录中；微信大版本更新后 `pip install -U wechatauto-replica`

## 3. 导入与白名单（whitelist）

```powershell
python main.py import-msgs    # 首次全量，几万条约几分钟
python main.py sessions       # 列出会话（按近30天消息量排序）
```

- 把会话清单给用户看，让用户挑出要跟的会话填入 `whitelist`：
  **客户单聊、业主单聊、主管/店长、要好的同事、门店群、盘源群、一手分销群**
- 注意：白名单里每个会话的当天文本都会发给所配的 LLM API，纯灌水群不值得加
- 验证：再次 `python main.py sessions` 显示白名单标记

## 4. 相关性规则（relevance，问用户三个问题）

| 字段 | 问用户 | 作用 |
|---|---|---|
| `my_systems` | 你主要做什么业务？（如：二手房买卖、租赁、学位房、某区域） | 涉及这些关键词的事项优先算"我的" |
| `secondary_team` | 有没有不想看动态的人/群？ | 他们互相讨论且未@用户 → 归"其他动态" |
| `mention_me` | 你的微信名/@写法 | 被@ → 算"我的事项" |

## 5. 建项目分组（销售看板的分类条）

```powershell
python -X utf8 -c "from wxai import taskstore; s=taskstore.connect('data/store.db'); [s.execute('INSERT OR IGNORE INTO projects(name,color,sort) VALUES(?,?,?)', v) for v in [('客户跟单','#3b82f6',1),('房源开发','#0d9488',2),('门店与团队','#f59e0b',3),('一手分销','#8b5cf6',4)]]; s.commit(); s.close(); print('项目分组已建：客户跟单/房源开发/门店与团队/一手分销')"
```

（需先跑过一次 import-msgs 使 store.db 建表；用户想改分组名可在看板 ⚙项目管理 里改）

## 6. LLM（llm，必配）

填入 DeepSeek 的 base_url/api_key/model（模板已给，只需填 key）。
验证：`python main.py analyze --date <昨天>` 能跑通不报"LLM 未配置"。

## 7. 试跑一天（端到端验证）

```powershell
python main.py daily
```

一条龙 = 解密 + 导入 + 自动分析 + 出日报。预期产出 `data/reports/<昨天>.md`：
新增跟进/进展/了结分段、每个事项带原话、文末"沟通态度观察"逐人（客户热度/配合度/抗拒点）。

- 想回填历史：`python backfill.py 2026-12-01 2026-12-17`（自动逐日早→晚补跑）
- 看板核对：`python main.py board` → 浏览器看任务/行动单/到期提醒

## 8. 可选：AI 助手对话式入口

把 `skills/wx-daily/` 整个目录复制到所用 AI 的个人技能目录（如 Qoder: `%USERPROFILE%\.qoder-cn\skills\wx-daily\`），
并把 SKILL.md 里的 `<WXAI_DIR>` 替换为本项目绝对路径。
之后对 AI 说"跑微信日报"即走会话链路（分析更细，规则见 SKILL.md 销售版）。
**日常推荐第 9 步的自动模式，无需任何对话。**

## 9. 每日自动化（推荐）

1. 先手动验证一遍：`python main.py daily`
2. 以管理员身份运行 `tools\register_daily_task.ps1` 注册计划任务（默认每天 09:30 自动出昨天的日报）
3. 前提：电脑开机 + PC 微信登录工作号（建议微信设为开机自启）
   - 下班关机期间手机收的消息，次日 PC 登录时微信会自动从服务器同步，程序按消息时间归档不漏
   - 日志：`data\daily.log`

## 已知边界（提前告知用户）

- 手机消息依赖 PC 微信同步，偶有缺口；漏了的让用户口头转述给 AI 手动补录
- 纯图片消息（户型图/房源截图）导出无文字内容，AI 只能看到"[图片]"标记
- "已完成"语义 = 我这端动作交付（已约看/已发资料/客户已回复/已签约），不是"必然成交"
- `data/` 目录含全部明文聊天记录，注意保管；LLM 只接收白名单会话当日文本
