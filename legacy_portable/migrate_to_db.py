"""
把现有 CSV 数据搬进 SQLite（一次性迁移，可反复执行）

迁移什么
--------
1. `data/*.csv` 五张业务表 → f_daily_report / f_appointment / f_delivery / f_complaint / f_roster
2. 从排班表派生出 `dim_store`、`dim_employee`（**姓名留空**，只存工号与岗位）
3. `disposition_log.csv` 历史处置 → fact_disposition（保留原始时间戳）

为什么姓名留空
--------------
老师的方向是「由后端按角色决定返回人名还是工号」。
那姓名就必须是一张独立的映射表、独立授权，而不是顺手抄进主库。
迁移阶段不带姓名，等于默认最严格的一档；要显示人名，后续接 `dim_employee_name`
（受控表）再补，权限逻辑不会因为迁移时偷懒而失效。

用法
----
    python migrate_to_db.py                 # 用默认 data/ 和 disposition_log.csv
    python migrate_to_db.py --data-dir X --log Y
    python migrate_to_db.py --dry-run       # 只看会导入多少行
"""

from __future__ import annotations

import argparse
import os
import sys

import pandas as pd

import sentinel_db as db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# CSV 文件名 → 目标表 + 主键列 + 需要转数字的列
TABLES = [
    ("daily_report.csv", "f_daily_report", ["门店编号", "日期"],
     ["到店客户数", "新增预约数", "成交率", "缺货型号数", "平均等待时长_分钟"]),
    ("appointment.csv", "f_appointment", ["预约编号"], []),
    ("delivery.csv", "f_delivery", ["验配编号"], ["周期_天"]),
    ("complaint.csv", "f_complaint", ["投诉编号"], ["处理天数"]),
    ("staff_roster.csv", "f_roster", ["门店编号", "日期", "验配师编号"],
     ["司龄_月"]),
]

# uploads 里的文件名可能带中文前缀，用关键字模糊匹配
ALIASES = {
    "daily_report.csv": ["daily_report", "门店日报"],
    "appointment.csv": ["appointment", "预约到店"],
    "delivery.csv": ["delivery", "交付"],
    "complaint.csv": ["complaint", "投诉"],
    "staff_roster.csv": ["staff_roster", "排班"],
}


def _find(data_dir: str, name: str) -> str | None:
    """先在 data/ 精确找，再按关键字模糊找。"""
    exact = os.path.join(data_dir, name)
    if os.path.exists(exact):
        return exact
    keys = ALIASES.get(name, [])
    if not os.path.isdir(data_dir):
        return None
    for fn in os.listdir(data_dir):
        low = fn.lower()
        if low.endswith(".csv") and any(k.lower() in low for k in keys):
            return os.path.join(data_dir, fn)
    return None


def _numeric(series: pd.Series, cols: list[str], df: pd.DataFrame) -> pd.DataFrame:
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c].replace("", None), errors="coerce")
    return df


def import_business(data_dir: str, dry_run: bool = False) -> dict[str, int]:
    """导入五张业务表。先清空再灌，保证可重复执行且不产生重复行。"""
    report: dict[str, int] = {}
    for fname, table, keys, num_cols in TABLES:
        path = _find(data_dir, fname)
        if not path:
            report[table] = -1          # -1 表示没找到文件
            continue

        df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding="utf-8-sig")
        df = _numeric(df, num_cols, df)

        # 只保留目标表里存在的列，防止 CSV 多一列就整批失败
        with db.tx() as conn:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        use = [c for c in df.columns if c in cols]
        df = df[use].fillna("")

        if dry_run:
            report[table] = len(df)
            continue

        with db.tx() as conn:
            conn.execute(f"DELETE FROM {table}")
            if not df.empty:
                ph = ", ".join("?" * len(use))
                collist = ", ".join(f'"{c}"' for c in use)
                conn.executemany(
                    f"INSERT OR REPLACE INTO {table} ({collist}) VALUES ({ph})",
                    df.astype(object).where(df.notna(), None).values.tolist(),
                )
        report[table] = len(df)
    return report


def derive_dims(dry_run: bool = False) -> dict[str, int]:
    """从业务表派生门店与员工维度。姓名一律留空。"""
    out = {"dim_store": 0, "dim_employee": 0}
    try:
        with db.tx() as conn:
            stores = [r[0] for r in conn.execute(
                "SELECT DISTINCT 门店编号 FROM f_roster WHERE 门店编号 <> ''").fetchall()]
            if not stores:
                stores = [r[0] for r in conn.execute(
                    "SELECT DISTINCT 门店编号 FROM f_daily_report WHERE 门店编号 <> ''").fetchall()]
            staff = conn.execute(
                """SELECT 验配师编号, 门店编号, 岗位, 资质等级, MAX(司龄_月),
                          MAX(CASE WHEN 是否可独立验配 IN ('是','1','true','True') THEN 1 ELSE 0 END)
                   FROM f_roster WHERE 验配师编号 <> ''
                   GROUP BY 验配师编号, 门店编号, 岗位, 资质等级"""
            ).fetchall()

            if not dry_run:
                for s in stores:
                    conn.execute(
                        "INSERT INTO dim_store(store_id, name, active) VALUES(?,?,1) "
                        "ON CONFLICT(store_id) DO NOTHING", (s, s))
                for r in staff:
                    conn.execute(
                        """INSERT INTO dim_employee(emp_id, name, store_id, role, level,
                                                    tenure_month, can_verify)
                           VALUES(?,NULL,?,?,?,?,?)
                           ON CONFLICT(emp_id) DO UPDATE SET
                             store_id=excluded.store_id, role=excluded.role,
                             level=excluded.level, tenure_month=excluded.tenure_month,
                             can_verify=excluded.can_verify""",
                        (r["验配师编号"], r["门店编号"], r["岗位"], r["资质等级"],
                         r["MAX(司龄_月)"], r["MAX(CASE WHEN 是否可独立验配 IN ('是','1','true','True') THEN 1 ELSE 0 END)"]),
                    )
            out["dim_store"] = len(stores)
            out["dim_employee"] = len(staff)
    except Exception as exc:
        out["error"] = str(exc)     # type: ignore[assignment]
    return out


def import_dispositions(log_path: str, dry_run: bool = False) -> int:
    """
    把 disposition_log.csv 的历史搬进 fact_disposition，保持时间顺序。

    必须幂等：这个脚本会被反复执行（每次部署都可能跑一遍），
    如果不去重，第二次导入会让每条处置翻倍 —— 「未完成退回」翻倍意味着
    retry 计数错乱，页面上会显示「已退回 2 次」但其实只退过 1 次。

    去重键用 (异常编号, 时间, 动作)：CSV 没有主键，但这三项组合足以定位一次操作。
    """
    if not os.path.exists(log_path):
        return -1
    try:
        df = pd.read_csv(log_path, encoding="utf-8-sig", dtype=str).fillna("")
    except Exception:
        return -1
    if df.empty:
        return 0
    if dry_run:
        return len(df)

    with db.tx() as conn:
        existing = {
            (r["anomaly_id"], r["at"], r["action"])
            for r in conn.execute(
                "SELECT anomaly_id, at, action FROM fact_disposition").fetchall()
        }

    n = 0
    for _, r in df.iterrows():
        key = (str(r.get("异常编号", "")), str(r.get("时间", "")), str(r.get("动作", "")))
        if key in existing:
            continue
        if db.log_disposition(r.to_dict()):
            existing.add(key)
            n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description="CSV → SQLite 迁移")
    ap.add_argument("--data-dir", default=os.path.join(BASE_DIR, "data"))
    ap.add_argument("--log", default=os.path.join(BASE_DIR, "disposition_log.csv"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    info = db.init_db()
    if not info["ok"]:
        print(f"建库失败：{info['error']}")
        return 1
    print(f"数据库：{db.DB_PATH}")
    print(f"（{info['tables']} 张表 / {info['views']} 个视图）\n")

    biz = import_business(args.data_dir, args.dry_run)
    print("业务表：")
    for t, n in biz.items():
        print(f"  {t:<18} {'未找到文件' if n < 0 else str(n) + ' 行'}")

    dims = derive_dims(args.dry_run)
    print("\n维度表：")
    if args.dry_run:
        print("  （dry-run 未写入业务表，门店/员工需实际导入后再派生）")
    else:
        for t, n in dims.items():
            print(f"  {t:<18} {n if isinstance(n, str) else str(n) + ' 行'}")

    nd = import_dispositions(args.log, args.dry_run)
    print(f"\n处置留痕：{'未找到日志' if nd < 0 else str(nd) + ' 条'}")

    if args.dry_run:
        print("\n[dry-run] 没有写入任何数据")
    else:
        print("\n各表当前行数：", db.table_counts())
        print("\n提示：dim_employee.name 全部为空是**有意为之** ——")
        print("      姓名属于受控字段，由角色层单独授权后还原，不随业务数据一起落库。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
