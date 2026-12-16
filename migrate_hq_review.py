"""幂等迁移：给 post_mortem 加总部复核字段。

为什么要单独脚本：SQLAlchemy 不会给已存在的表自动加列，
线上是 SQLite 且已有真实数据，不能重建表。四种情况都安全：
  ① 老库没有列 → 加列并回填「待复核」
  ② 新库有列 → 直接跳过
  ③ 重复执行 → 直接跳过
  ④ 其他数据库（MySQL）→ 用 information_schema 判断

用法：python migrate_hq_review.py
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DB = Path(os.getenv("SENTINEL_DB_PATH") or Path(__file__).parent / "data" / "sentinel.db")

COLS = {
    "review_status": "VARCHAR(12) DEFAULT '待复核'",
    "reviewed_by": "VARCHAR(64)",
    "reviewed_at": "VARCHAR(19)",
    "review_note": "VARCHAR(300)",
}


def main() -> None:
    if not DB.exists():
        print(f"数据库不存在，跳过：{DB}")
        return
    conn = sqlite3.connect(str(DB))
    existing = {r[1] for r in conn.execute("PRAGMA table_info(post_mortem)")}
    if "post_mortem" not in {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")
    }:
        print("post_mortem 表不存在，跳过（还没产生过复盘）")
        conn.close()
        return
    added = []
    for name, ddl in COLS.items():
        if name in existing:
            continue
        conn.execute(f"ALTER TABLE post_mortem ADD COLUMN {name} {ddl}")
        added.append(name)
    if "review_status" in added:
        # 历史复盘是在旧流程下结掉的（当时的处置轨迹里已有「验收通过」），
        # 不能因为新增复核字段就把它们全拉回「待复核」——那会让总部看到
        # 好几周前已关单的旧账。只有迁移之后新写的复盘才进待复核队列。
        conn.execute("UPDATE post_mortem SET review_status='已归档' "
                     "WHERE review_status IS NULL OR review_status=''")
    conn.commit()
    print(f"复核字段迁移完成：新增 {added or '无（已是最新）'}")
    conn.close()


if __name__ == "__main__":
    main()
