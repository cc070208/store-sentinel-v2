# -*- coding: utf-8 -*-
"""
分库 + 库级权限验收。

覆盖三件必须成立的事：
  1. 每家店的业务数据落在自己的 .db 里，互不混行；
  2. 一份含多家店的 CSV 上传时，按「门店编号」自动拆到各自的库；
  3. 权限之外的库打不开（不是"查不到"，是抛 PermissionError）。
"""
from __future__ import annotations

import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="sentinel_split_")
os.environ["SENTINEL_DB"] = os.path.join(_TMP, "public.db")
os.environ["SENTINEL_STORE_DIR"] = os.path.join(_TMP, "stores")

import pandas as pd  # noqa: E402

import sentinel_db as db  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  {detail}" if detail and not cond else ""))


def _rows(store: str, key: str) -> int:
    src = db.read_sources_from_db(store)
    df = src.get(key)
    return 0 if df is None else len(df)


def main() -> int:
    print("=" * 60)
    print("分库与库级权限验收")
    print("=" * 60)

    db.init_db()
    check("公共库初始化", os.path.exists(db.DB_PATH))
    check("门店库目录建立", os.path.isdir(db.STORE_DIR))

    # ---------- 1. 上传自动分库 ----------
    print("\n1. 一份 CSV 含两家店 → 拆到两个库")
    df = pd.DataFrame([
        {"门店编号": "S01", "日期": "2026-10-01", "到店客户数": 20,
         "新增预约数": 22, "成交率": 0.5, "缺货型号数": 1, "平均等待时长_分钟": 6},
        {"门店编号": "S01", "日期": "2026-10-02", "到店客户数": 21,
         "新增预约数": 23, "成交率": 0.5, "缺货型号数": 0, "平均等待时长_分钟": 5},
        {"门店编号": "S02", "日期": "2026-10-01", "到店客户数": 10,
         "新增预约数": 12, "成交率": 0.4, "缺货型号数": 3, "平均等待时长_分钟": 9},
    ])
    n = db.upsert_dataframe("daily_report", df)
    check("写入 3 行", n == 3, str(n))
    check("S01 库已创建", os.path.exists(db.store_db_path("S01")))
    check("S02 库已创建", os.path.exists(db.store_db_path("S02")))
    check("S01 只有自己的 2 行", _rows("S01", "daily_report") == 2,
          str(_rows("S01", "daily_report")))
    check("S02 只有自己的 1 行", _rows("S02", "daily_report") == 1,
          str(_rows("S02", "daily_report")))

    # ---------- 2. 库内不串店 ----------
    print("\n2. 门店库里不出现别家店的行")
    s01 = db.read_sources_from_db("S01").get("daily_report")
    check("S01 行内门店编号只有 S01",
          sorted(s01["门店编号"].astype(str).unique()) == ["S01"],
          str(sorted(s01["门店编号"].astype(str).unique())))

    # ---------- 3. 跨店合并 ----------
    print("\n3. 不指定门店时合并所有库")
    merged = db.read_sources_from_db().get("daily_report")
    check("合并后 3 行", len(merged) == 3, str(len(merged)))
    check("合并后含两家店",
          sorted(merged["门店编号"].astype(str).unique()) == ["S01", "S02"],
          str(sorted(merged["门店编号"].astype(str).unique())))

    # ---------- 4. 数据状态汇总 ----------
    print("\n4. data_status 跨库汇总")
    st = db.data_status()
    check("日报合计 3 行", st["daily_report"]["rows"] == 3, str(st["daily_report"]))
    check("日期区间取并集", st["daily_report"]["min"] == "2026-10-01",
          str(st["daily_report"]))

    # ---------- 5. 版本号随库变化 ----------
    print("\n5. 任一门店铺数据变了，全局版本就变")
    v1 = db.data_version()
    db.upsert_dataframe("daily_report", df.head(1))
    v2 = db.data_version()
    check("版本号变化", v1 != v2)

    # ---------- 6. 权限：越权打不开 ----------
    print("\n6. 库级权限（店长只能开本店库）")
    db.set_allowed_stores(["S01"])
    check("允许列表生效", db.allowed_stores() == ["S01"], str(db.allowed_stores()))
    check("S01 可读", _rows("S01", "daily_report") == 2)
    try:
        db.read_sources_from_db("S02")
        check("S02 被拒绝", False, "竟然读到了")
    except PermissionError:
        check("S02 被拒绝", True)
    only = db.read_sources_from_db().get("daily_report")
    check("合并读取只含 S01",
          sorted(only["门店编号"].astype(str).unique()) == ["S01"],
          str(sorted(only["门店编号"].astype(str).unique())))

    # 上传时夹带无权门店：跳过，不报错，不串写
    n2 = db.upsert_dataframe("daily_report", df)
    check("越权门店被跳过（只写 S01 的 2 行）", n2 == 2, str(n2))
    check("S02 行数未变", _rows("S01", "daily_report") == 2)

    # ---------- 7. 放开权限 ----------
    print("\n7. 放开权限后恢复全量")
    db.set_allowed_stores(None)
    check("允许列表清空", db.allowed_stores() is None)
    check("S02 又可读", _rows("S02", "daily_report") == 1)

    # ---------- 8. 清空只动业务表 ----------
    print("\n8. 清空指定门店业务表")
    db.clear_data_tables("S01")
    check("S01 业务表清空", _rows("S01", "daily_report") == 0)
    check("S02 不受影响", _rows("S02", "daily_report") == 1)

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "、".join(FAIL))
    print(f"（临时目录 {_TMP}，可删）")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    raise SystemExit(main())
