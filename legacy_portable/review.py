"""
复盘页：把「反馈 → 误报率 → 阈值建议 → 规则版本」串成一条能走通的路。

老师的第 3 条要求里有一半是流程：
「定期汇总误判类型，用来调整阈值或提示词。」
只做统计不给动作，等于把报表递给店长然后让他自己想办法。

这里把三件事拼在一起：
    统计     —— 按规则看反馈数、误报率、采纳率
    诊断     —— 误报率高且样本够，给出**具体**怎么调（改哪个数、改成多少）
    动作     —— 一键提交阈值调整建议（进 fact_approval），或直接确认经验入库
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pandas as pd

import feedback as fb
import sentinel_db as db


def disposition_stats(days: int = 7) -> dict:
    """
    处置效率指标。这几个数是店长最关心的：
      · 报了多少、处理了多少、还剩多少
      · 平均多久闭环（慢了说明人手不够，不是系统问题）
      · 退回率（高说明派错人了，该调指派规则）
    """
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    out = {"触达": 0, "已指派": 0, "已完成": 0, "已忽略": 0,
           "平均闭环分钟": None, "退回率": "—", "退回次数": 0}
    try:
        with db.tx() as conn:
            rows = conn.execute(
                "SELECT action, status_after, elapsed_min FROM fact_disposition WHERE at >= ?",
                (since,),
            ).fetchall()
    except sqlite3.Error:
        return out

    out["触达"] = len(rows)
    out["退回次数"] = sum(1 for r in rows if (r["action"] or "") == "未完成退回")
    assigns = sum(1 for r in rows if (r["action"] or "") in ("指派", "改派"))
    out["已指派"] = assigns
    out["已完成"] = sum(1 for r in rows if (r["status_after"] or "").startswith("已完成"))
    out["已忽略"] = sum(1 for r in rows if (r["status_after"] or "").startswith("已忽略"))

    mins = [r["elapsed_min"] for r in rows
            if r["elapsed_min"] is not None and (r["status_after"] or "").startswith("已完成")]
    if mins:
        out["平均闭环分钟"] = int(sum(mins) / len(mins))
    if assigns:
        out["退回率"] = f"{out['退回次数'] / assigns:.0%}"
    return out


def weekly_report(days: int = 7) -> dict:
    """复盘页要展示的全部内容，一次取齐，避免页面上到处查库。"""
    return {
        "区间天数": days,
        "处置": disposition_stats(days),
        "反馈汇总": fb.feedback_summary(days=days),
        "阈值建议": fb.threshold_suggestions(),
        "待审经验": fb.pending_experiences(),
        "最近反馈": fb.recent_feedback(15),
        "推送记录": pd.DataFrame(db.push_history(10)),
    }


def submit_threshold_change(rule_code: str, suggestion: str,
                            actor: str, note: str = "") -> dict:
    """
    提交一条阈值调整建议，进 fact_approval 等审批。

    为什么不直接改 dim_rule：
    阈值一改，全部门店第二天的报警就变了。必须有版本、有依据、有人签字，
    否则出问题回溯不到是谁、因为什么改的。
    """
    aid = f"APV-{datetime.now():%Y%m%d%H%M%S}-{rule_code}"
    version = f"v2.{2 + len(_versions(rule_code)) + 1}"
    payload = {"rule_code": rule_code, "suggestion": suggestion, "note": note}
    try:
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO fact_approval(approval_id, rules, note, version, status, "
                "submitted_by, submitted_at) VALUES(?,?,?,?,?,?,?)",
                (aid, json.dumps(payload, ensure_ascii=False), note, version,
                 "已提交", actor, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
            conn.execute(
                "INSERT INTO audit_log(actor, action, target, before_json, after_json, at) "
                "VALUES(?,?,?,?,?,?)",
                (actor, "提交阈值调整", rule_code, "", suggestion,
                 datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
        return {"ok": True, "approval_id": aid, "version": version,
                "msg": f"已提交审批，单号 {aid}（预计生效版本 {version}）"}
    except sqlite3.Error as exc:
        return {"ok": False, "approval_id": None, "version": None,
                "msg": f"提交失败：{exc}"}


def _versions(rule_code: str) -> list[str]:
    try:
        with db.tx() as conn:
            rows = conn.execute(
                "SELECT approval_id FROM fact_approval WHERE rules LIKE ?",
                (f"%{rule_code}%",),
            ).fetchall()
        return [r["approval_id"] for r in rows]
    except sqlite3.Error:
        return []


def approval_list(limit: int = 20) -> pd.DataFrame:
    try:
        with db.tx() as conn:
            rows = conn.execute(
                "SELECT approval_id, rules, version, status, submitted_by, submitted_at "
                "FROM fact_approval ORDER BY submitted_at DESC LIMIT ?", (limit,)
            ).fetchall()
    except sqlite3.Error:
        return pd.DataFrame()

    data = []
    for r in rows:
        try:
            rules = json.loads(r["rules"] or "{}")
        except json.JSONDecodeError:
            rules = {}
        data.append({
            "单号": r["approval_id"],
            "规则": rules.get("rule_code", "—"),
            "调整内容": rules.get("suggestion", "—"),
            "版本": r["version"],
            "状态": r["status"],
            "提交人": r["submitted_by"],
            "提交时间": r["submitted_at"],
        })
    return pd.DataFrame(data)


if __name__ == "__main__":
    print(db.init_db())
    r = weekly_report(7)
    print("处置：", r["处置"])
    print("反馈汇总：")
    print(r["反馈汇总"].to_string(index=False) if not r["反馈汇总"].empty else "（空）")
    print("阈值建议：", r["阈值建议"])
    print("提交审批：", submit_threshold_change("R-04", "投诉激增增量门槛 +3 → +4", "S01-T01"))
    print(approval_list().to_string(index=False))
