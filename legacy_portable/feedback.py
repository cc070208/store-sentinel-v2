"""
反馈沉淀：把「店长觉得 AI 说错了」的每一次判断，变成下周能改阈值的依据。

对应进阶方向 03：
    建「反馈表」：异常编号 / AI建议 / 店长决定 / 理由。
    定期汇总误判类型，用来调整阈值或提示词。

以前的闭环是断的：店长点了「忽略」，理由写进 CSV，然后没人再看。
这里补三件事：
    1. 写入 fact_feedback（带 AI 建议快照，事后审计看到的是当时那条）
    2. 误报理由自动转成一句「经验」，进 fact_experience，供追问上下文第 5 段使用
    3. 按规则算误报率 → 给出**具体阈值调整建议**（不是笼统的「建议优化」）

误报率的坑：样本太小时比例没意义。所以阈值建议只在「样本 ≥ 5 且误报率 ≥ 30%」时才出，
否则显示「样本不足，继续观察」——避免第 1 条反馈就 trigger 一次改规则。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta

import pandas as pd

import sentinel_db as db

# decision 是英文（schema 有 CHECK 约束），展示用中文
DECISION_CN = {
    "adopt": "采纳",
    "partial": "部分采纳",
    "reject": "不采纳",
    "false_alarm": "误报",
}
DECISION_EN = {v: k for k, v in DECISION_CN.items()}

# 规则编号 → 店长语言，周报里不显示 R-04 这种码
RULE_CN = {
    "R-01": "到店异常",
    "R-02": "交付超时",
    "R-03": "投诉滞留",
    "R-04": "投诉激增",
}

# 误报率高时往哪个方向调。key 是规则，value 是「放宽」的说法
_ADJUST_HINT = {
    "R-01": "把到店率触发线从「基线 × 70%」放宽到 × 65%，或在排班少于 N 人时不计入",
    "R-02": "把交付周期阈值从「基线 + 3 天」放宽到「+ 4~5 天」，并排除缺货单（EX-04）",
    "R-03": "把投诉滞留的单数门槛从 ≥ 2 单提到 ≥ 3 单",
    "R-04": "把投诉激增的绝对增量门槛从 + 3 件提到 + 4 件（低基数时比例本身不稳定）",
}


# ============================================================
# 写入
# ============================================================
def submit_feedback(anomaly_id: str, ai_suggestion: str, decision: str,
                    reason: str, employee_id: str,
                    ai_answer_feedback: str = "",
                    rule_code: str | None = None,
                    auto_experience: bool = True) -> dict:
    """
    记一条反馈。

    decision 传中文（采纳/部分采纳/不采纳/误报）或英文（adopt/...）都认，
    统一转成 schema 要求的英文枚举。

    返回 {"ok": bool, "feedback_id": int|None, "experience_id": int|None, "msg": str}
    """
    dec = DECISION_EN.get(decision, decision)
    if dec not in DECISION_CN:
        return {"ok": False, "feedback_id": None, "experience_id": None,
                "msg": f"未知的判定：{decision}"}
    if not anomaly_id:
        return {"ok": False, "feedback_id": None, "experience_id": None,
                "msg": "异常编号为空"}
    if not employee_id:
        return {"ok": False, "feedback_id": None, "experience_id": None,
                "msg": "缺少操作人工号"}

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fb_id = None
    exp_id = None
    try:
        with db.tx() as conn:
            _ensure_anomaly_row(conn, anomaly_id, rule_code)
            cur = conn.execute(
                "INSERT INTO fact_feedback(anomaly_id, ai_suggestion, decision, reason, "
                "decided_at, employee_id, ai_answer_feedback) VALUES(?,?,?,?,?,?,?)",
                (anomaly_id, ai_suggestion, dec, reason, now, employee_id, ai_answer_feedback),
            )
            fb_id = cur.lastrowid

            # 误报/不采纳 且有理由 → 沉淀成待审经验。
            # 为什么不直接置 active：一条理由可能带个人情绪或个案特殊性，
            # 要让店长/区域经理确认后才进提示词，否则会污染后续归因。
            if auto_experience and dec in ("reject", "false_alarm") and reason.strip():
                rule = _rule_of(conn, anomaly_id, rule_code)
                text = f"【{RULE_CN.get(rule, rule or '异常')}】{reason.strip()[:120]}"
                cur2 = conn.execute(
                    "INSERT INTO fact_experience(text, source, scope, status, created_at) "
                    "VALUES(?,?,?,?,?)",
                    (text, f"feedback:{fb_id}", "global", "pending", now),
                )
                exp_id = cur2.lastrowid

            conn.execute(
                "INSERT INTO audit_log(actor, action, target, before_json, after_json, at) "
                "VALUES(?,?,?,?,?,?)",
                (employee_id, "提交反馈", anomaly_id, "", dec, now),
            )
        return {"ok": True, "feedback_id": fb_id, "experience_id": exp_id,
                "msg": f"已记录：{DECISION_CN[dec]}"}
    except sqlite3.Error as exc:
        return {"ok": False, "feedback_id": None, "experience_id": None,
                "msg": f"写入失败：{exc}"}


def _ensure_anomaly_row(conn: sqlite3.Connection, anomaly_id: str,
                        rule_code: str | None) -> None:
    """
    反馈先于异常入库时（比如接口直接调 /feedback），补一条占位行。

    不补的话 fact_feedback LEFT JOIN fact_anomaly 会拿到 NULL，
    周报里这条反馈就归到「未知」规则，误报率算不进 R-04 头上。

    注意 fact_anomaly.biz_date 是 NOT NULL，必须从编号里解析出日期
    （ANM-20261103-S01-01 → 2026-11-03），解析不出来才退到当天。
    """
    try:
        if conn.execute("SELECT 1 FROM fact_anomaly WHERE anomaly_id=?",
                        (anomaly_id,)).fetchone():
            return
        biz_date = _date_from_anomaly_id(anomaly_id)
        conn.execute(
            "INSERT INTO fact_anomaly(anomaly_id, biz_date, rule_code, status, created_at) "
            "VALUES(?,?,?,?,?)",
            (anomaly_id, biz_date, rule_code or None, "待处理",
             datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        )
    except sqlite3.Error as exc:
        if os.environ.get("SENTINEL_DEBUG"):
            print(f"[feedback] 占位异常写入失败 {anomaly_id}: {exc}")


def _date_from_anomaly_id(anomaly_id: str) -> str:
    """ANM-20261103-S01-01 → 2026-11-03；解析不出就用今天。"""
    import re
    m = re.search(r"(20\d{2})(\d{2})(\d{2})", anomaly_id or "")
    if m:
        y, mo, d = m.groups()
        try:
            return f"{y}-{mo}-{d}"
        except ValueError:
            pass
    return datetime.now().strftime("%Y-%m-%d")


def _rule_of(conn: sqlite3.Connection, anomaly_id: str, fallback: str | None) -> str:
    if fallback:
        return fallback
    try:
        row = conn.execute(
            "SELECT rule_code FROM fact_anomaly WHERE anomaly_id=?", (anomaly_id,)
        ).fetchone()
        return (row["rule_code"] if row else "") or ""
    except sqlite3.Error:
        return ""


# ============================================================
# 汇总：周报与阈值建议
# ============================================================
def feedback_summary(days: int = 7) -> pd.DataFrame:
    """
    按规则汇总最近 N 天的反馈，直接能放进 st.dataframe。

    列：规则 / 反馈数 / 误报数 / 误报率 / 采纳率 / 判断
    """
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db.tx() as conn:
            rows = conn.execute(
                """SELECT COALESCE(a.rule_code,'未知') AS rule_code,
                          COUNT(*) AS cnt,
                          SUM(CASE WHEN f.decision='false_alarm' THEN 1 ELSE 0 END) AS miss_cnt,
                          SUM(CASE WHEN f.decision IN ('adopt','partial') THEN 1 ELSE 0 END) AS adopt_cnt
                   FROM fact_feedback f
                   LEFT JOIN fact_anomaly a ON a.anomaly_id=f.anomaly_id
                   WHERE f.decided_at >= ?
                   GROUP BY 1 ORDER BY cnt DESC""",
                (since,),
            ).fetchall()
    except sqlite3.Error:
        return pd.DataFrame(columns=["规则", "反馈数", "误报数", "误报率", "采纳率", "判断"])

    out = []
    for r in rows:
        cnt = r["cnt"] or 0
        miss = r["miss_cnt"] or 0
        adopt = r["adopt_cnt"] or 0
        miss_rate = miss / cnt if cnt else 0.0
        adopt_rate = adopt / cnt if cnt else 0.0
        if cnt < 5:
            verdict = "样本不足，继续观察"
        elif miss_rate >= 0.3:
            verdict = "误报偏高，建议放宽阈值"
        elif miss_rate <= 0.1 and adopt_rate >= 0.6:
            verdict = "表现稳定，可保持"
        else:
            verdict = "正常范围"
        out.append({
            "规则": RULE_CN.get(r["rule_code"], r["rule_code"]),
            "反馈数": cnt,
            "误报数": miss,
            "误报率": f"{miss_rate:.0%}",
            "采纳率": f"{adopt_rate:.0%}",
            "判断": verdict,
            "_miss_rate": miss_rate,
            "_rule_code": r["rule_code"],
        })
    df = pd.DataFrame(out)
    return df


def threshold_suggestions(min_samples: int = 5, miss_rate_floor: float = 0.3) -> list[dict]:
    """
    把「误报偏高」翻译成**具体动作**，给阈值审批页用。

    返回 [{rule_code, 规则, 误报率, 样本, 建议, 依据}]
    """
    df = feedback_summary(days=90)
    if df.empty:
        return []
    tips = []
    for _, r in df.iterrows():
        if r["反馈数"] < min_samples or r["_miss_rate"] < miss_rate_floor:
            continue
        code = r["_rule_code"]
        tips.append({
            "rule_code": code,
            "规则": r["规则"],
            "误报率": f"{r['_miss_rate']:.0%}",
            "样本": int(r["反馈数"]),
            "建议": _ADJUST_HINT.get(code, "结合误报理由，人工复核该规则的额外条件"),
            "依据": f"近 90 天 {int(r['反馈数'])} 条反馈中 {int(r['误报数'])} 条判为误报",
        })
    return sorted(tips, key=lambda x: -x["样本"])


def recent_feedback(limit: int = 30, store_id: str | None = None) -> pd.DataFrame:
    """
    最近反馈明细，给「反馈台账」用。人名已按工号展示（角色层再决定是否还原）。

    store_id：传入则只返回该门店的反馈。

    为什么这个参数必须存在：fact_feedback 表本身**没有 store_id** ——
    它只记 anomaly_id。而 anomaly_id 里虽然含门店（ANM-20261024-S01-01），
    但用字符串 LIKE 前缀去过滤是隐患：换个编号规则（比如门店放中间）
    过滤就悄悄失效，而且不会报错，只会"多显示几条"。
    正确做法是 JOIN fact_anomaly 用它的 store_id 真列。
    """
    try:
        with db.tx() as conn:
            if store_id:
                rows = conn.execute(
                    """SELECT f.anomaly_id, a.rule_code, f.ai_suggestion, f.decision,
                              f.reason, f.employee_id, f.decided_at, f.ai_answer_feedback
                       FROM fact_feedback f
                       JOIN fact_anomaly a ON a.anomaly_id=f.anomaly_id
                       WHERE a.store_id=?
                       ORDER BY f.feedback_id DESC LIMIT ?""",
                    (store_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT f.anomaly_id, a.rule_code, f.ai_suggestion, f.decision,
                              f.reason, f.employee_id, f.decided_at, f.ai_answer_feedback
                       FROM fact_feedback f
                       LEFT JOIN fact_anomaly a ON a.anomaly_id=f.anomaly_id
                       ORDER BY f.feedback_id DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
        data = [{
            "异常编号": r["anomaly_id"],
            "规则": RULE_CN.get(r["rule_code"] or "", r["rule_code"] or "—"),
            "AI建议": r["ai_suggestion"],
            "店长决定": DECISION_CN.get(r["decision"], r["decision"]),
            "理由": r["reason"] or "",
            "工号": r["employee_id"],
            "时间": r["decided_at"],
        } for r in rows]
        return pd.DataFrame(data)
    except sqlite3.Error:
        return pd.DataFrame()


# ============================================================
# 经验池：追问上下文的第 5 段
# ============================================================
def experience_pool(scope: str = "global", limit: int = 8,
                    only_active: bool = True) -> list[str]:
    """
    取经验用于注入追问提示词。只取 active —— pending 还没人确认，不能拿来教模型。
    """
    sql = "SELECT text FROM fact_experience WHERE scope IN (?, 'global')"
    args: list = [scope]
    if only_active:
        sql += " AND status='active'"
    sql += " ORDER BY exp_id DESC LIMIT ?"
    args.append(limit)
    try:
        with db.tx() as conn:
            return [r["text"] for r in conn.execute(sql, tuple(args)).fetchall()]
    except sqlite3.Error:
        return []


def pending_experiences(limit: int = 50) -> pd.DataFrame:
    try:
        with db.tx() as conn:
            rows = conn.execute(
                "SELECT exp_id, text, source, scope, status, created_at "
                "FROM fact_experience WHERE status='pending' ORDER BY exp_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return pd.DataFrame([{
            "经验编号": r["exp_id"], "内容": r["text"], "来源": r["source"],
            "范围": r["scope"], "状态": r["status"], "创建时间": r["created_at"],
        } for r in rows])
    except sqlite3.Error:
        return pd.DataFrame()


def approve_experience(exp_id: int, approve: bool = True, actor: str = "system") -> bool:
    """确认后进提示词；驳回则标记 archived，永不进入。"""
    status = "active" if approve else "archived"
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        with db.tx() as conn:
            conn.execute("UPDATE fact_experience SET status=? WHERE exp_id=?", (status, exp_id))
            conn.execute(
                "INSERT INTO audit_log(actor, action, target, before_json, after_json, at) "
                "VALUES(?,?,?,?,?,?)",
                (actor, "审核经验", str(exp_id), "pending", status, now),
            )
        return True
    except sqlite3.Error:
        return False


# ============================================================
# 自检
# ============================================================
if __name__ == "__main__":
    print(db.init_db())
    print("--- 写两条反馈 ---")
    print(submit_feedback("SELFTEST-F1", "建议补排班", "采纳", "", "S01-M01", rule_code="R-01"))
    print(submit_feedback("SELFTEST-F1", "建议补排班", "误报",
                          "当天商场停电，客流本来就少", "S01-M01", rule_code="R-01"))
    print("--- 汇总 ---")
    print(feedback_summary(days=90).to_string(index=False))
    print("--- 阈值建议 ---")
    print(threshold_suggestions())
    print("--- 待审经验 ---")
    print(pending_experiences().to_string(index=False))
