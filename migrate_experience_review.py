"""幂等迁移：给 fact_experience 补来源/审核/向量字段。

背景（2026-12-18）：「待审经验」原来只有读侧，店长忽略误报不会产生候选，
审核通过也不会进检索库。这次把 fact_experience 用作「误报候选 → 总部审核 →
进入经验检索库」的闭环，新增来源与审核留痕字段；老库直接 ALTER，不重建表。

用法：python migrate_experience_review.py
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DB = Path(os.getenv("SENTINEL_DB_PATH") or Path(__file__).parent / "data" / "sentinel.db")

COLS = {
    "anomaly_id": "VARCHAR(64)",
    "store_id": "VARCHAR(16)",
    "reviewed_by": "VARCHAR(64)",
    "reviewed_at": "VARCHAR(19)",
    "review_note": "VARCHAR(300)",
    "vector_id": "VARCHAR(64)",
    "updated_at": "VARCHAR(19)",
}


def main() -> None:
    if not DB.exists():
        print(f"数据库不存在，跳过：{DB}")
        return
    conn = sqlite3.connect(str(DB))
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "fact_experience" not in tables:
        print("fact_experience 表不存在，跳过")
        conn.close()
        return
    existing = {r[1] for r in conn.execute("PRAGMA table_info(fact_experience)")}
    added = []
    for name, ddl in COLS.items():
        if name in existing:
            continue
        conn.execute(f"ALTER TABLE fact_experience ADD COLUMN {name} {ddl}")
        added.append(name)
    if "anomaly_id" in added:
        # 旧候选来源形如 feedback:ANM-...；只回填能确认是异常编号的，乱写的保留原样
        conn.execute(
            "UPDATE fact_experience SET anomaly_id = substr(source, 10) "
            "WHERE anomaly_id IS NULL AND source LIKE 'feedback:ANM-%'")
    if "store_id" in added:
        conn.execute(
            "UPDATE fact_experience SET store_id = scope "
            "WHERE store_id IS NULL AND scope IS NOT NULL AND scope <> '' AND scope <> 'global'")
    if "updated_at" in added:
        conn.execute("UPDATE fact_experience SET updated_at = created_at "
                     "WHERE updated_at IS NULL")
    conn.commit()
    print(f"经验审核字段迁移完成：新增 {added or '无（已是最新）'}")
    conn.close()


if __name__ == "__main__":
    main()
