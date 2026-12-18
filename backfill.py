# -*- coding: utf-8 -*-
"""批量回填历史分析（DeepSeek API 自动逐天分析，从早到晚保证任务时间线正确）

用法:
  python backfill.py 2026-08-01 2026-08-30     # 回填 8月（含端点）
  python backfill.py 2026-08-30 2026-08-30     # 只跑单天

说明:
  - 跳过无白名单消息的日期
  - 单日失败不影响后续，最后汇总
  - 费用参考：每天约几万 token（deepseek-chat 约几分钱）
  - 已分析过的日期会重复追加，请勿重跑（任务合并由 LLM 兜底但可能重复）
"""
import datetime
import sys

from wxai.config import load_config
from wxai import taskstore, analyzer, report


def daterange(d0, d1):
    d = datetime.datetime.strptime(d0, "%Y-%m-%d").date()
    end = datetime.datetime.strptime(d1, "%Y-%m-%d").date()
    while d <= end:
        yield d.strftime("%Y-%m-%d")
        d += datetime.timedelta(days=1)


def main():
    if len(sys.argv) != 3:
        print(__doc__)
        sys.exit(1)
    cfg = load_config()
    store = taskstore.connect(cfg.store_db)
    account = cfg.accounts[0] if cfg.accounts else next(iter(cfg.account_dirs()))
    ok, skipped, failed = [], [], []
    for date_str in daterange(sys.argv[1], sys.argv[2]):
        sessions = analyzer.load_day_sessions(store, account, date_str,
                                              analyzer.resolve_whitelist(cfg, store, account))
        if not sessions:
            print(f"[{date_str}] 无白名单消息，跳过", flush=True)
            skipped.append(date_str)
            continue
        n_msgs = sum(len(v) for v in sessions.values())
        print(f"[{date_str}] 开始分析（{len(sessions)} 会话 {n_msgs} 条）...", flush=True)
        try:
            result = analyzer.analyze_day(cfg, store, account, date_str,
                                          progress=lambda m: print(f"    {m}", flush=True))
            report.generate_report(cfg, store, date_str, result,
                                   progress=lambda m: print(f"    {m}", flush=True))
            print(f"[{date_str}] 完成：新增{len(result['new'])} 进展{len(result['updated'])} "
                  f"关闭{len(result['closed'])}", flush=True)
            ok.append(date_str)
        except Exception as e:
            print(f"[{date_str}] 失败: {e}", flush=True)
            failed.append((date_str, str(e)[:80]))
    print(f"\n=== 汇总：成功 {len(ok)} 天，跳过 {len(skipped)} 天，失败 {len(failed)} 天 ===")
    for d, e in failed:
        print(f"  失败 {d}: {e}")
    store.close()


if __name__ == "__main__":
    main()
