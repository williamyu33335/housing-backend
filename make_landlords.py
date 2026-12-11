"""把内测账号升级成"房东/经纪人"：写 app_agents（active）+ role='landlord'。

用途：测试发布房源、上传照片、卖房/出租。
用法：
    python backend/make_landlords.py                 # 所有有手机号的账号
    python backend/make_landlords.py --like 内测     # 只改昵称包含"内测"的
    python backend/make_landlords.py --dry-run
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db  # noqa: E402
import sales_db  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--like", default="", help="只处理昵称包含该词的账号")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not db.enabled():
        print("DATABASE_URL 没配置")
        return 2

    conn = db._connect()
    try:
        with conn:
            with conn.cursor() as cur:
                if args.like:
                    cur.execute("SELECT id, nickname, phone FROM app_users "
                                "WHERE phone IS NOT NULL AND nickname ILIKE %s ORDER BY id",
                                ("%" + args.like + "%",))
                else:
                    cur.execute("SELECT id, nickname, phone FROM app_users "
                                "WHERE phone IS NOT NULL ORDER BY id")
                users = cur.fetchall()
    finally:
        conn.close()

    print(f"待处理 {len(users)} 个账号")
    for uid, nickname, phone in users:
        if args.dry_run:
            print(f"  [dry] {uid} {nickname} {phone}")
            continue
        rec = sales_db.apply_agent(uid, {
            "display_name": nickname or ("用户" + str(phone)[-4:]),
            "real_name": nickname or "",
            "company": "房东直租",
            "license_no": "",
            "city_code": "450100",
            "service_areas": ["青秀区", "兴宁区", "江南区", "西乡塘区", "良庆区", "邕宁区"],
            "bio": "内测房东账号，可发布房源/出租。",
            "contact_phone": phone,
            "avatar_url": "",
        })
        conn = db._connect()
        try:
            with conn:
                with conn.cursor() as cur:
                    cur.execute("UPDATE app_agents SET status='active', reviewed_at=now() "
                                "WHERE user_id=%s", (int(uid),))
                    cur.execute("UPDATE app_users SET role='landlord' WHERE id=%s", (int(uid),))
        finally:
            conn.close()
        print(f"  {uid} {nickname} -> landlord / agent active")
    return 0


if __name__ == "__main__":
    sys.exit(main())
