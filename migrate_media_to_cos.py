"""把数据库里已有的聊天图片/语音迁到对象存储（幂等）。

用法：
    python backend/migrate_media_to_cos.py             # 只统计
    python backend/migrate_media_to_cos.py --apply     # 真迁（迁完把 bytes 置空）
    python backend/migrate_media_to_cos.py --apply --limit 20

需要环境变量（和 Render 上一致）：
    S3_ENDPOINT / S3_REGION / S3_BUCKET / S3_ACCESS_KEY / S3_SECRET_KEY / S3_ADDRESSING=virtual

也可以部署后在管理员接口触发（不用本机放密钥）：
    curl -X POST "$API/api/admin/media/migrate?apply=1&limit=200" -H "Authorization: Bearer <admin>"
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402
import media_store  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=500)
    args = ap.parse_args()

    if not media_store.enabled():
        print("对象存储没配置（S3_*），什么也没做")
        return 2
    if not db.enabled():
        print("DATABASE_URL 没配置，什么也没做")
        return 2

    res = db.migrate_chat_media_to_cos(limit=max(1, args.limit), do_migrate=bool(args.apply))
    print(res)
    if res.get("dry_run"):
        print("统计模式：加 --apply 才迁移")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
