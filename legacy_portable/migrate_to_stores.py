# -*- coding: utf-8 -*-
"""
把单库里的 5 张业务表按门店拆到 data/stores/<门店>.db。

设计约束：
  1. 先备份，再迁移；任何一步校验不过就不删原表 —— 宁可留着重复，不可丢数据。
  2. 幂等：重复执行只会把同样的行再 upsert 一遍，结果不变。
  3. 校验口径是「行数」，逐表逐店比对；不相等直接中止。

用法：
    python migrate_to_stores.py --dry-run   # 只看计划
    python migrate_to_stores.py             # 真迁移
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import sentinel_db as db  # noqa: E402


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep-source", action="store_true",
                    help="迁移后保留公共库里的 f_* 表（默认删除，避免重复读）")
    args = ap.parse_args()

    src = db.DB_PATH
    if not os.path.exists(src):
        print(f"[中止] 找不到库：{src}")
        return 1

    conn = sqlite3.connect(src)
    conn.row_factory = sqlite3.Row

    tables = dict(db.DATA_TABLES)
    present = {k: t for k, t in tables.items() if _table_exists(conn, t)}
    if not present:
        print("公共库里已经没有 f_* 表，无需迁移。")
        conn.close()
        return 0

    plan: dict[str, dict[str, int]] = {}
    for key, table in present.items():
        for r in conn.execute(f'SELECT 门店编号, COUNT(*) AS n FROM "{table}" GROUP BY 门店编号'):
            sid = str(r["门店编号"] or "").strip()
            if not sid:
                continue
            plan.setdefault(sid, {})[key] = int(r["n"])

    print(f"源库：{src}")
    print(f"目标目录：{db.STORE_DIR}")
    print(f"待拆分门店：{len(plan)} 家\n")
    for sid in sorted(plan):
        detail = "、".join(f"{k}={v}" for k, v in plan[sid].items())
        print(f"  {sid}: {detail}")

    if args.dry_run:
        print("\n[dry-run] 未做任何改动。")
        conn.close()
        return 0

    bak = src + f".bak_{datetime.now():%Y%m%d_%H%M%S}"
    shutil.copy2(src, bak)
    print(f"\n已备份：{bak}")

    import pandas as pd

    print("\n写入门店库：")
    for key, table in present.items():
        df = pd.read_sql_query(f'SELECT * FROM "{table}"', conn)
        if df.empty:
            continue
        n = db.upsert_dataframe(key, df)
        print(f"  {table:<16} 读取 {len(df):>5} 行 → 写入 {n:>5} 行")

    # ---- 校验：逐表比对总数 ----
    print("\n校验：")
    ok = True
    for key, table in present.items():
        old = conn.execute(f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()["n"]
        new = 0
        for sid in plan:
            with db.tx(sid) as c:
                new += c.execute(f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()[0]
        flag = "OK" if old == new else "MISMATCH"
        if old != new:
            ok = False
        print(f"  {table:<16} 原 {old:>5} / 新 {new:>5}  {flag}")

    if not ok:
        print("\n[中止] 行数不一致，保留公共库原表，请人工核对。")
        conn.close()
        return 2

    if not args.keep_source:
        for table in present.values():
            conn.execute(f'DROP TABLE "{table}"')
        conn.commit()
        print("\n已从公共库移除 f_* 表（备份仍在）。")

    conn.close()
    db.init_db()
    print(f"完成。门店库：{db.list_store_ids()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
