"""回填门店人员姓名（dim_staff）。

排班表只有 `S01-T05` 这种工号，指派界面写着"S01-T05 · 客服"没人认得出是谁。
本脚本把工号补成姓名，供前端显示"叶强 · 客服（早班）"。

用法：
    python migrate_staff_names.py            # 补齐缺失的姓名（幂等）
    python migrate_staff_names.py --dry-run  # 只看要补哪些人

两条原则：
- **不覆盖已有姓名**：姓名是人事口径，脚本只填空缺，避免把人名改回去。
- 以 f_roster 里出现过的工号为准：名单外的工号不会被造出来，
  否则选人列表里会出现一个"有名字但没排班"的幽灵员工。
"""
from __future__ import annotations

import argparse

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from shared.database import SessionLocal, engine, init_db
from shared.models import DimStaff, Roster

# 演示用姓名名单：工号 -> 姓名。**全部为虚构演示数据**，与任何真实员工无关。
# 上线时由 HR 系统同步替换本表；仓库公开前已确认此名单不含真实个人信息。
NAMES: dict[str, str] = {
    # S01
    "S01-T01": "陈建国", "S01-T02": "李红", "S01-T03": "周敏",
    "S01-T04": "王强", "S01-T05": "叶强",
    # S02
    "S02-T01": "赵鹏", "S02-T02": "孙丽", "S02-T03": "吴倩", "S02-T04": "郑凯",
    # S03
    "S03-T01": "冯磊", "S03-T02": "何静", "S03-T03": "许文",
    "S03-T04": "邓超", "S03-T05": "曹颖",
    # S05
    "S05-T01": "罗军", "S05-T02": "谢婷", "S05-T03": "韩雪", "S05-T04": "唐斌",
    # S06
    "S06-T01": "黄伟", "S06-T02": "林芳", "S06-T03": "徐亮", "S06-T04": "高翔",
    "S06-T05": "马莉", "S06-T06": "朱宁", "S06-T07": "胡杰", "S06-T08": "郭涛",
    # S07
    "S07-T01": "杨帆", "S07-T02": "沈悦", "S07-T03": "卢静",
    "S07-T04": "梁宇", "S07-T05": "苏晴",
    # S09
    "S09-T01": "任浩", "S09-T02": "崔岚", "S09-T03": "段雪", "S09-T04": "汪洋",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    init_db()

    with SessionLocal() as db:
        roster = db.execute(
            select(Roster.store_id, Roster.staff_id, Roster.post).distinct()
        ).all()
        if not roster:
            print("[skip] f_roster 没有数据，先跑 migrate_business.py")
            return 1

        existing = {r.staff_id: r.name for r in db.scalars(select(DimStaff)).all()}
        rows, missing = [], []
        for store_id, staff_id, post in roster:
            name = NAMES.get(staff_id)
            if not name:
                missing.append(staff_id)
                continue
            if existing.get(staff_id):
                continue
            rows.append({"staff_id": staff_id, "store_id": store_id,
                         "name": name, "post": post, "active": 1})

        print(f"排班工号 {len(roster)} 个，已有姓名 {len(existing)} 个，待补 {len(rows)} 个")
        if missing:
            print("[warn] 名单里没有这些工号，未补姓名：" + "、".join(sorted(missing)))
        if args.dry_run:
            for r in rows[:50]:
                print("  +", r["staff_id"], r["name"], r["post"])
            return 0
        if rows:
            with engine.begin() as conn:
                stmt = sqlite_insert(DimStaff.__table__).values(rows)
                # 只补空缺：并发跑两次也不会把手工改过的姓名覆盖回去
                conn.execute(stmt.on_conflict_do_nothing(index_elements=["staff_id"]))
        print(f"[ok] 已补 {len(rows)} 条姓名")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
