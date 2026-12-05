"""清理没有被任何消息引用的聊天媒体（图片 / 语音）。

为什么会留孤儿：撤回会删媒体的引用，但上传到一半、发送失败、或早期版本
没有清理路径，都会在 app_chat_media 里留下一行字节。Neon 的存储是花钱的。

用法：
    python cleanup_media.py            # 只统计，不删（默认）
    python cleanup_media.py --apply    # 真删
    python cleanup_media.py --days 3 --apply

建议：Render 的 cron 或本机计划任务每天跑一次 --apply。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="清理孤立的聊天媒体")
    ap.add_argument("--days", type=int, default=7, help="只清理 N 天前的（默认 7）")
    ap.add_argument("--apply", action="store_true", help="真的删除；不加只统计")
    args = ap.parse_args()

    if not db.enabled():
        print("DATABASE_URL 没配置，什么也没做")
        return 2

    n = db.cleanup_orphan_media(days=max(0, args.days), do_delete=bool(args.apply))
    if args.apply:
        print(f"已删除 {n} 条孤立媒体（{args.days} 天前）")
    else:
        print(f"有 {n} 条孤立媒体（{args.days} 天前）；加 --apply 才真删")
    return 0


if __name__ == "__main__":
    sys.exit(main())
