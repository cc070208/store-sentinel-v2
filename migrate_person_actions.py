"""幂等迁移：给 t_disposition 加 person_actions 字段。

背景：指派时店长可以给每个人写动作（用推荐或自己写），飞书指派卡片
按人展示；动作要落在处置记录里，重新打开详情还能看到当时怎么派的。

用法：python migrate_person_actions.py
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DB = Path(os.getenv("SENTINEL_DB_PATH") or Path(__file__).parent / "data" / "sentinel.db")


def main() -> None:
    if not DB.exists():
        print(f"数据库不存在，跳过：{DB}")
        return
    conn = sqlite3.connect(str(DB))
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "t_disposition" not in tables:
        print("t_disposition 表不存在，跳过")
        conn.close()
        return
    cols = {r[1] for r in conn.execute("PRAGMA table_info(t_disposition)")}
    if "person_actions" in cols:
        print("person_actions 字段已存在，无需迁移")
        conn.close()
        return
    conn.execute("ALTER TABLE t_disposition ADD COLUMN person_actions VARCHAR(1024)")
    conn.commit()
    print("已新增字段：t_disposition.person_actions")
    conn.close()


if __name__ == "__main__":
    main()
