"""幂等迁移：新建按门店 API Key 表 t_llm_store_key。

背景：系统管理员可为每家门店配独立 API Key；没单独配的门店仍用全店默认 Key。
用法：python migrate_llm_store_keys.py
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
    conn.execute(
        "CREATE TABLE IF NOT EXISTS t_llm_store_key ("
        " store_id VARCHAR(16) NOT NULL PRIMARY KEY,"
        " api_key VARCHAR(256) NOT NULL,"
        " updated_by VARCHAR(64),"
        " updated_at VARCHAR(19))")
    conn.commit()
    conn.close()
    print("t_llm_store_key 已就绪")


if __name__ == "__main__":
    main()
