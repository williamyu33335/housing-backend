"""清理长期没有动静的会话（默认 24 个月）。

用户口径：一年或两年没继续沟通/没再打开的对话，删掉，免得消息越堆越多。

用法：
    python cleanup_chats.py                 # 只统计，不删
    python cleanup_chats.py --apply         # 真删（级联删消息/媒体/成员/申请）
    python cleanup_chats.py --months 12 --apply

建议：Render 的 cron 或本机计划任务每月跑一次（先不带 --apply 看数量）。
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="清理长期不活跃的会话")
    ap.add_argument("--months", type=int, default=24, help="超过多少个月没动静就清理（默认 24）")
    ap.add_argument("--apply", action="store_true", help="真的删除；不加只统计")
    args = ap.parse_args()

    if not db.enabled():
        print("DATABASE_URL 没配置，什么也没做")
        return 2

    n = db.cleanup_stale_conversations(months=max(1, args.months), do_delete=bool(args.apply))
    if args.apply:
        print(f"已删除 {n} 个 {args.months} 个月没动静的会话")
    else:
        print(f"有 {n} 个会话超过 {args.months} 个月没动静；加 --apply 才真删")
    return 0


if __name__ == "__main__":
    sys.exit(main())
