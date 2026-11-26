"""把旧版数据合并进新版单库。

两类来源：
  data/stores/*.db   → 5 张业务表（按门店拆开的），合并成一张带 门店编号 的单表
  data/sentinel.db   → 治理表（规则/例外/参数/门店/经验/审批），原样搬

用法：
    python migrate_business.py --dry-run
    python migrate_business.py
幂等：业务表按主键 OR REPLACE，治理表先清后灌（都是配置，不累积）。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from shared.database import DATABASE_URL, SessionLocal, engine
from shared.models import (
    Appointment, Approval, Base, Complaint, DailyReport, Delivery, ExceptionRule,
    Experience, Roster, Rule, Store, StoreParam,
)

LEGACY_ROOT = Path(r"C:\Users\蔡长君\Desktop\store_sentinel_agent")
DEFAULT_SRC = LEGACY_ROOT / "data" / "stores"
LEGACY_PUBLIC = LEGACY_ROOT / "data" / "sentinel.db"

BIZ_TABLES = [
    (DailyReport, "f_daily_report"),
    (Appointment, "f_appointment"),
    (Delivery, "f_delivery"),
    (Complaint, "f_complaint"),
    (Roster, "f_roster"),
]
GOV_TABLES = [Rule, ExceptionRule, StoreParam, Store, Experience, Approval]


def read_table(db_path: Path, table: str) -> list[dict]:
    if not db_path.exists():
        return []
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f'SELECT * FROM "{table}"').fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(DEFAULT_SRC), help="旧版 data/stores 目录")
    ap.add_argument("--public", default=str(LEGACY_PUBLIC), help="旧版公共库 sentinel.db")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    src, public = Path(args.src), Path(args.public)
    if not src.exists():
        print(f"源目录不存在：{src}")
        return 1

    dbs = sorted(src.glob("*.db"))
    print(f"目标库：{DATABASE_URL}")
    print(f"业务来源：{len(dbs)} 个门店库 {[p.stem for p in dbs]}")
    print(f"治理来源：{public}（存在={public.exists()}）")

    Base.metadata.create_all(bind=engine)

    with SessionLocal() as db:
        for model, table in BIZ_TABLES:
            rows: list[dict] = []
            for p in dbs:
                rows.extend(read_table(p, table))
            if args.dry_run:
                print(f"  [业务] {table:16} 待写入 {len(rows):>5} 行")
                continue
            for i in range(0, len(rows), 400):
                db.execute(sqlite_insert(model).values(rows[i:i + 400]).on_conflict_do_nothing())
            db.commit()
            n = db.scalar(select(func.count()).select_from(model))
            print(f"  [业务] {table:16} 写入 {len(rows):>5} 行，库内 {n:>5} 行")

        for model in GOV_TABLES:
            table = model.__tablename__
            rows = read_table(public, table)
            if args.dry_run:
                print(f"  [治理] {table:16} 待写入 {len(rows):>5} 行")
                continue
            db.execute(delete(model))
            if rows:
                db.execute(sqlite_insert(model.__table__).values(rows))
            db.commit()
            n = db.scalar(select(func.count()).select_from(model))
            print(f"  [治理] {table:16} 写入 {len(rows):>5} 行，库内 {n:>5} 行")

    if not args.dry_run:
        print("完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
