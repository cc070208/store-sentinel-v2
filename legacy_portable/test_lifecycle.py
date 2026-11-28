"""
test_lifecycle.py —— 处置日志的生命周期与门店隔离（需求一的验收）

三个口径必须同时成立，缺一个就会出问题：
  1. 工作台只看到"未闭环 + 近 7 天" —— 否则列表会随月份越滚越长；
  2. 历史台账能按区间查到全部 —— 否则审计时查不到三个月前那笔；
  3. 两者都按门店隔离 —— 否则店长看到别家店的处置人。

跑法：
    python test_lifecycle.py
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta

os.environ.setdefault("SENTINEL_DB", "./data/_lifecycle_test.db")
os.environ.setdefault("SENTINEL_STORE_DIR", "./data/_lifecycle_stores")

import health  # noqa: E402
import sentinel_db as db  # noqa: E402

_PASS = 0
_FAIL: list[str] = []


def check(name: str, cond: bool, extra: str = "") -> None:
    global _PASS
    if cond:
        _PASS += 1
        print(f"  ✓ {name}" + (f"  {extra}" if extra else ""))
    else:
        _FAIL.append(name + (f"  [{extra}]" if extra else ""))
        print(f"  ✗ {name}" + (f"  {extra}" if extra else ""))


def _ts(days_ago: float) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _seed() -> None:
    """造四类记录：进行中 / 3 天前完成 / 10 天前完成 / 别家店的记录。"""
    with db.tx() as c:
        # 归档表是懒建的（第一次查询时才建），测试里先显式建一次
        for stmt in db.ARCHIVE_STATEMENTS:
            c.execute(stmt)
        c.execute("DELETE FROM fact_disposition")
        c.execute("DELETE FROM fact_disposition_archive")
        rows = [
            # 进行中（S01）：未闭环，无论多久都要出现在工作台
            ("A1", "S01", "ANM-OLD-S01-1", "指派", "待处理", "已指派 · S01-T01", _ts(20)),
            # 3 天前完成（S01）：在 7 天窗口内，工作台要显示
            ("A2", "S01", "ANM-NEW-S01-2", "指派", "待处理", "已指派 · S01-T02", _ts(4)),
            ("A2", "S01", "ANM-NEW-S01-2", "完成确认", "已指派 · S01-T02", "已完成", _ts(3)),
            # 10 天前完成（S01）：超出 7 天，工作台不显示，历史台账要能查到
            ("A3", "S01", "ANM-OLD-S01-3", "指派", "待处理", "已指派 · S01-T03", _ts(11)),
            ("A3", "S01", "ANM-OLD-S01-3", "完成确认", "已指派 · S01-T03", "已完成", _ts(10)),
            # 别家店（S02）：任何口径下都不该出现在 S01 的结果里
            ("A4", "S02", "ANM-NEW-S02-1", "指派", "待处理", "已指派 · S02-T01", _ts(1)),
        ]
        for aid, store, anm, action, before, after, at in rows:
            c.execute(
                "INSERT INTO fact_disposition(anomaly_id, store_id, biz_date, rule_name, "
                "action, status_before, status_after, owner_emp_id, owner_role, at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (anm, store, "2026-11-01", "投诉激增", action, before, after,
                 f"{store}-T01", "店长", at),
            )


def main() -> int:
    print("=" * 62)
    print("处置日志生命周期 / 门店隔离 验收")
    print("=" * 62)
    db.init_db()
    _seed()

    # ---------- 1. 工作台口径 ----------
    print("\n1. 工作台：未闭环 或 近 7 天有动作")
    act = db.disposition_active("S01", recent_days=7)
    ids = {r["anomaly_id"] for r in act}
    check("进行中的异常在列表里", "ANM-OLD-S01-1" in ids, str(sorted(ids)))
    check("3 天前完成的仍在列表里", "ANM-NEW-S01-2" in ids)
    check("10 天前完成的已移出工作台", "ANM-OLD-S01-3" not in ids)
    check("每笔异常只回一行（取最后状态）",
          len(act) == len({r["anomaly_id"] for r in act}), f"{len(act)} 行")
    _a2 = next((r for r in act if r["anomaly_id"] == "ANM-NEW-S01-2"), {})
    check("带回完成时间", bool(_a2.get("completed_at")), str(_a2.get("completed_at")))
    check("带回首次指派时间", bool(_a2.get("assigned_at")))

    # ---------- 2. 历史台账 ----------
    print("\n2. 历史台账：默认 30 天 + 日期区间")
    led = db.disposition_ledger("S01")
    check("默认区间能看到 10 天前那条", any(r["anomaly_id"] == "ANM-OLD-S01-3" for r in led),
          f"{len(led)} 条")
    check("默认区间含全部 S01 记录", len(led) == 5, f"{len(led)} 条")
    check("条数统计与明细一致", db.disposition_ledger_count("S01") == len(led))

    _today = datetime.now()
    narrow = db.disposition_ledger("S01", str((_today - timedelta(days=5)).date()),
                                   str(_today.date()))
    # 近 5 天只有 A2 的两条（指派 -4d、完成 -3d）；A1 的指派是 20 天前
    check("收窄到近 5 天只剩 2 条", len(narrow) == 2, f"{len(narrow)} 条")
    check("收窄后不含 10 天前那条",
          not any(r["anomaly_id"] == "ANM-OLD-S01-3" for r in narrow))

    # 单日查询：end 必须补到 23:59:59，否则 at 带时分秒会漏掉当天全部记录
    _d4 = str((_today - timedelta(days=4)).date())
    one_day = db.disposition_ledger("S01", _d4, _d4)
    check("按单日能查到当天那条（end 补到 23:59:59）", len(one_day) == 1,
          f"{len(one_day)} 条")
    check("单日查不会连带别天", all(r["at"].startswith(_d4) for r in one_day))

    # ---------- 3. 门店隔离 ----------
    print("\n3. 门店隔离：所有口径都带 store_id")
    check("工作台不含别家店", not any(r["store_id"] != "S01" for r in act))
    check("历史台账不含别家店", not any(r["store_id"] != "S01" for r in led))
    s02 = db.disposition_ledger("S02")
    check("查 S02 只有它自己的 1 条", len(s02) == 1, f"{len(s02)} 条")
    check("S02 的条数统计独立", db.disposition_ledger_count("S02") == 1)

    # ---------- 4. 归档 ----------
    print("\n4. 归档：只搬已闭环且超期的，不删除")
    before_total = db.disposition_ledger_count("S01", "2000-01-01", "2100-01-01")
    dry = db.archive_closed(older_than_days=7, dry_run=True)
    check("dry-run 不删数据",
          db.disposition_ledger_count("S01", "2000-01-01", "2100-01-01") == before_total)
    check("dry-run 能算出可归档条数", dry.get("moved", 0) >= 2, str(dry))

    do = db.archive_closed(older_than_days=7, dry_run=False)
    check("执行归档成功", do.get("ok") and do.get("moved", 0) >= 2, str(do))
    with db.tx() as c:
        arch = c.execute("SELECT COUNT(*) AS n FROM fact_disposition_archive"
                         ).fetchone()["n"]
        left_open = c.execute(
            "SELECT COUNT(*) AS n FROM fact_disposition WHERE anomaly_id='ANM-OLD-S01-1'"
        ).fetchone()["n"]
    check("归档表里有数据", arch >= 2, f"{arch} 行")
    check("未闭环的不被归档", left_open >= 1, f"{left_open} 行")

    # ---------- 5. 数据体检 ----------
    print("\n5. 数据体检：分表判定，不搞一个红叉")
    bad = health.check({}, {})
    check("空数据 → 不通过", not bad["ok"])
    check("缺失项逐表列出", len(bad["missing"]) == 5, str(bad["missing"]))
    check("提示语含置信度", "置信度" in bad["summary"], bad["summary"])

    good_tables = {k: __import__("pandas").DataFrame({"日期": ["2026-11-01"]})
                   for k in ("daily_report", "appointment", "delivery", "complaint")}
    good_tables["staff_roster"] = good_tables["daily_report"]
    good = health.check(good_tables, {})
    check("五表齐全 → 通过", good["ok"], good["summary"])
    check("全通时提示是已就绪", "已就绪" in good["summary"], good["summary"])

    partial = health.check({**good_tables, "appointment": None}, {})
    check("缺一张表时仍算不通过", not partial["ok"])
    check("只点名缺的那张", partial["missing"] == ["预约到店"], str(partial["missing"]))

    print("\n" + "=" * 62)
    if _FAIL:
        print(f"通过 {_PASS} 项，失败 {len(_FAIL)} 项")
        for f in _FAIL:
            print("  ✗", f)
        return 1
    print(f"全部通过 {_PASS} 项 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
