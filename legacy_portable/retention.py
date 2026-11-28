"""
retention.py —— 数据生命周期与保留策略（问题 2 的落地）

背景
----
原型阶段所有表都是"只进不出"：跑三个月后 fact_ask_log / fact_push_log
会攒到几十万行，而其中 99% 是没人会再看的运行时日志。这不只是磁盘问题 ——
`recent_feedback(30)` 这类查询在没索引的大表上会慢到影响首屏。

分层原则（按"能不能事后追责"划分）
--------------------------------
1. **事实层，永久保留**：f_daily_report / f_appointment / f_delivery /
   f_complaint / f_roster。它们是所有指标的原始凭证，删了就再也算不出来。
   医疗/零售场景通常还有法规要求（留存 ≥ 3 年）。
2. **档案层，永久保留**：fact_anomaly / fact_disposition / fact_feedback /
   fact_experience。"为什么那天报了警、谁怎么处理的"——这是复盘与审计的对象。
3. **日志层，滚动保留**：fact_ask_log（90 天）/ fact_push_log（180 天）/
   audit_log（730 天）。它们只服务于"最近出过什么事"的排查。
   注意 audit_log 保留最久：合规审计通常要求 2 年，且它是唯一记录
   "谁改了阈值"的地方，删早了等于没有审计。

为什么写成可执行的清理，而不是一张说明表
--------------------------------------
写在文档里的保留策略 100% 会失效 —— 没人会记得每月手动删。
所以这里给出 `purge(dry_run=True)` 并明确接在哪（启动时 / 定时任务）。
默认 **dry_run**，必须先看到"会删多少行"再决定执行。
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from typing import Any

import sentinel_db as db

# 表 → (保留天数, 时间列, 说明)
# None 表示永久保留，不参与清理。
POLICY: dict[str, tuple[int | None, str, str]] = {
    "f_daily_report": (None, "日期", "经营日报原始数据（永久）"),
    "f_appointment": (None, "日期", "预约明细（永久）"),
    # f_delivery 没有「日期」列，业务日期是「评估日期」。
    # 写成「日期」不会报错 —— SQLite 把解析不了的 "双引号标识符" 当成字符串字面量，
    # MIN("日期") 会老老实实返回 "日期" 这三个字。这种静默错误最难查。
    "f_delivery": (None, "评估日期", "交付明细（永久）"),
    "f_complaint": (None, "日期", "投诉明细（永久）"),
    "f_roster": (None, "日期", "排班（永久）"),
    "fact_anomaly": (None, "biz_date", "异常档案（永久，复盘对象）"),
    "fact_disposition": (None, "biz_date", "处置流水（永久，责任人留痕）"),
    "fact_feedback": (None, "decided_at", "反馈记录（永久，AI 校准依据）"),
    "fact_experience": (None, "created_at", "经验库（永久）"),
    "fact_ask_log": (90, "created_at", "追问记录（90 天，仅排查用）"),
    "fact_push_log": (180, "created_at", "推送记录（180 天）"),
    "audit_log": (730, "at", "审计日志（730 天，合规要求 2 年）"),
}

# 表名 → 实际物理表（业务表在 schema.sql 里叫 f_*，与 DATA_TABLES 对应）
TABLE_BY_KEY = {k: k for k in POLICY}


def _columns(conn, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
    except Exception:
        return set()


def _resolve_time_col(conn, table: str, col: str) -> str:
    """
    校验时间列真的存在。

    不做这一步的话，SQLite 的"双引号标识符解析失败即当字符串"特性会让
    MIN("不存在的列") 返回列名本身，统计结果看着有值、其实是垃圾。
    """
    cols = _columns(conn, table)
    if col in cols:
        return col
    for cand in sorted(cols):
        if cand.endswith("日期") or cand.endswith("_at") or cand == "date":
            return cand
    return ""


def _cutoff(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def survey() -> list[dict[str, Any]]:
    """盘点每张表的行数与最老记录，给「数据与留痕」页做一眼可见的说明。"""
    out = []
    for table, (days, col, note) in POLICY.items():
        row = {"表": table, "保留": "永久" if days is None else f"{days} 天",
               "行数": 0, "最早": "", "说明": note}
        try:
            with db.tx() as conn:
                row["行数"] = conn.execute(
                    f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()["n"]
                real = _resolve_time_col(conn, table, col)
                if real:
                    r = conn.execute(
                        f'SELECT MIN("{real}") AS m FROM "{table}"').fetchone()
                    row["最早"] = (r["m"] or "") if r else ""
        except Exception:
            row["行数"] = -1          # 表不存在
        out.append(row)
    return out


def purge(dry_run: bool = True) -> list[dict[str, Any]]:
    """
    按 POLICY 删除过期日志行。

    只删日志层（POLICY 里 days 不为 None 的表）。事实层和档案层
    无论多老都不动 —— 这条边界写在代码里，而不是靠调用方自觉。
    """
    results = []
    for table, (days, col, _note) in POLICY.items():
        if days is None:
            continue
        cut = _cutoff(days)
        item = {"表": table, "阈值": cut, "删除": 0, "dry_run": dry_run}
        try:
            with db.tx() as conn:
                real = _resolve_time_col(conn, table, col)
                if not real:
                    item["错误"] = "找不到可用的时间列，跳过（不做猜测式删除）"
                    results.append(item)
                    continue
                n = conn.execute(
                    f'SELECT COUNT(*) AS n FROM "{table}" WHERE "{real}" < ?',
                    (cut,)).fetchone()["n"]
                item["删除"] = int(n or 0)
                if not dry_run and n:
                    conn.execute(
                        f'DELETE FROM "{table}" WHERE "{real}" < ?', (cut,))
        except Exception as exc:
            item["错误"] = f"{type(exc).__name__}: {str(exc)[:80]}"
        results.append(item)
    return results


def total_deletable() -> int:
    return sum(r.get("删除", 0) for r in purge(dry_run=True))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="按保留策略清理过期日志")
    ap.add_argument("--apply", action="store_true",
                    help="真的删除（默认只统计，不删）")
    args = ap.parse_args()

    print(f"{'表':<20}{'保留策略':<10}{'行数':>8}  最早")
    print("-" * 60)
    for r in survey():
        print(f"{r['表']:<20}{r['保留']:<10}{r['行数']:>8}  {r['最早'] or '—'}")

    print("\n清理预览" + ("" if args.apply else "（dry-run，加 --apply 才真删）"))
    print("-" * 60)
    for r in purge(dry_run=not args.apply):
        err = f"  ⚠️ {r['错误']}" if r.get("错误") else ""
        print(f"{r['表']:<20}早于 {r['阈值']} : {r['删除']:>6} 行{err}")
