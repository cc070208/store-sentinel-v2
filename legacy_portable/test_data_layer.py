"""
数据层与反馈层自检（不依赖 Streamlit，几秒跑完）

用法：
    python test_data_layer.py

会用一个独立的临时库，不会碰 data/sentinel.db 里的真实数据。
覆盖：建库 → 处置写入 → 状态机回放 → 反馈 → 误报率 → 经验池 → 追问 → 推送 → UI 状态 → 导出
"""

from __future__ import annotations

import os
import sys
import tempfile

# 必须在 import sentinel_db 之前设好，否则会连到真实库
_TMP = tempfile.mkdtemp(prefix="sentinel_test_")
os.environ["SENTINEL_DB"] = os.path.join(_TMP, "test.db")

import sentinel_db as db          # noqa: E402
import feedback as fb             # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {name}" + (f"  — {detail}" if detail and not cond else ""))


def main() -> int:
    print(f"临时库：{db.DB_PATH}\n" + "-" * 58)

    # ---------- 1. 建库 ----------
    info = db.init_db()
    check("建库成功", info["ok"], str(info))
    check("公共库表数量 = 19（5 张业务表已分到门店库）",
      info["tables"] == 19, f"实际 {info['tables']}")
    check("视图数量 = 2", info["views"] == 2, f"实际 {info['views']}")

    # ---------- 2. 处置写入 + 回放 ----------
    base = {"异常编号": "ANM-20261103-S01-02", "门店编号": "S01",
            "日期": "2026-11-03", "类型": "投诉激增"}
    seq = [
        ("2026-11-03 09:00:00", "指派", "待处理", "已指派", "S09-T05", "验配师", "S09-T05"),
        ("2026-11-03 15:30:00", "未完成退回", "已指派", "已指派", "S09-T05", "验配师", ""),
        ("2026-11-04 10:10:00", "确认完成", "已指派", "已完成", "S09-T05", "验配师", ""),
    ]
    for at, act, before, after, owner, role, sugg in seq:
        ok = db.log_disposition({
            **base, "时间": at, "动作": act, "状态前": before, "状态后": after,
            "处理人": owner, "岗位": role, "系统建议": sugg,
            "是否采纳建议": "是" if sugg else "", "理由": "测试", "耗时分钟": "123",
        })
        check(f"写入处置：{act}", ok)

    disp = db.load_dispositions().get("S01|2026-11-03|ANM-20261103-S01-02", {})
    check("回放终态 = 已完成", disp.get("status") == "已完成", str(disp.get("status")))
    check("回放 retry = 1", disp.get("retry") == 1, str(disp.get("retry")))
    check("回放处理人 = S09-T05（工号）", disp.get("owner") == "S09-T05", str(disp.get("owner")))
    check("回放轨迹 3 条", len(disp.get("history", [])) == 3, str(len(disp.get("history", []))))
    check("完成时间已记录", bool(disp.get("completed_at")))

    # ---------- 3. 反馈 ----------
    r1 = fb.submit_feedback("ANM-20261103-S01-02", "建议补排班", "采纳", "", "S01-M01",
                            rule_code="R-04")
    check("反馈：采纳写入成功", r1["ok"], r1["msg"])
    check("采纳不产生经验", r1["experience_id"] is None, str(r1["experience_id"]))

    r2 = fb.submit_feedback("ANM-20261103-S01-02", "建议补排班", "误报",
                            "当天商场停电，客流本来就少", "S01-M01", rule_code="R-04")
    check("反馈：误报写入成功", r2["ok"], r2["msg"])
    check("误报自动生成待审经验", r2["experience_id"] is not None, str(r2))

    r3 = fb.submit_feedback("ANM-20261103-S01-02", "x", "瞎写", "y", "S01-M01")
    check("非法判定被拒", not r3["ok"], r3["msg"])

    r4 = fb.submit_feedback("ANM-20261103-S01-02", "x", "采纳", "", "")
    check("缺工号被拒", not r4["ok"], r4["msg"])

    # ---------- 4. 汇总与阈值建议 ----------
    s = fb.feedback_summary(days=90)
    check("汇总非空", not s.empty)
    if not s.empty:
        check("反馈归到 R-04（投诉激增）", "投诉激增" in set(s["规则"]), str(s["规则"].tolist()))
        check("样本 < 5 时不下结论",
              "样本不足" in str(s.iloc[0]["判断"]), str(s.iloc[0]["判断"]))

    tips_small = fb.threshold_suggestions()
    check("样本不足时不给阈值建议", tips_small == [], str(tips_small))

    # 灌够样本，验证建议会出现
    for i in range(6):
        fb.submit_feedback(f"ANM-20261103-S01-0{i+3}", "建议", "误报",
                           f"理由{i}", "S01-M01", rule_code="R-04")
    tips = fb.threshold_suggestions()
    check("样本足够时给出阈值建议", len(tips) >= 1, str(tips))
    if tips:
        check("建议里带具体动作", "投诉激增" in tips[0]["规则"] and len(tips[0]["建议"]) > 10)

    # ---------- 5. 经验池 ----------
    pend = fb.pending_experiences()
    check("待审经验非空", not pend.empty)
    if not pend.empty:
        eid = int(pend.iloc[0]["经验编号"])
        check("未确认的经验不进提示词", fb.experience_pool(only_active=True) == [])
        check("审核通过", fb.approve_experience(eid, True, "S01-M01"))
        pool = fb.experience_pool(only_active=True)
        check("确认后进提示词", len(pool) >= 1, str(pool))

    # ---------- 6. 追问 ----------
    check("写追问日志", db.log_ask("ANM-20261103-S01-02", "为什么投诉多了？",
                                   "当日 7 件，基线 0.87 件。", ["当日值", "基线", "规则"],
                                   answered=True, model="gpt-4o-mini", latency_ms=820))
    check("追问计数 = 1", db.ask_count("ANM-20261103-S01-02") == 1)
    hist = db.ask_history("ANM-20261103-S01-02")
    check("追问历史可读回", len(hist) == 1 and "基线" in hist[0]["answer"], str(hist))

    db.log_ask("ANM-20261103-S01-02", "下周会怎样？", "数据不足，无法判断。", [],
               answered=False, guard_hit="数据不足")
    check("拒答也留痕", db.ask_count("ANM-20261103-S01-02") == 2)

    # ---------- 7. 推送 ----------
    check("写推送日志", db.log_push("ANM-20261103-S01-02", {"text": "已处理"}, "success"))
    check("写失败推送", db.log_push("ANM-20261103-S01-02", {"text": "x"}, "failed",
                                    msg="timeout", retry=1))
    ph = db.push_history()
    check("推送历史 2 条", len(ph) == 2, str(len(ph)))
    check("失败记录可追溯", any(p["status"] == "failed" and p["retry"] == 1 for p in ph))

    # ---------- 8. UI 状态 ----------
    check("UI 状态写入", db.save_ui_state({"经营日": "2026-11-03", "基线区间": ["2026-10-27", "2026-11-02"]}))
    st = db.load_ui_state()
    check("UI 状态读回", st.get("经营日") == "2026-11-03", str(st))
    check("区间保持类型", st.get("基线区间") == ["2026-10-27", "2026-11-02"], str(st.get("基线区间")))
    db.save_ui_state({"经营日": "2026-11-04"})
    st2 = db.load_ui_state()
    check("合并写入不清空其他键", st2.get("基线区间") is not None and st2.get("经营日") == "2026-11-04")

    # ---------- 9. 导出 ----------
    rows = db.export_dispositions()
    check("导出为中文列名", rows and "异常编号" in rows[0], str(rows[:1]))
    check("导出含 3 条处置", len(rows) == 3, str(len(rows)))

    # ---------- 10. 幂等 ----------
    info2 = db.init_db()
    check("重复建库幂等", info2["ok"] and info2["tables"] == 19)
    check("重复建库不丢数据", db.ask_count("ANM-20261103-S01-02") == 2)

    print("-" * 58)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "、".join(FAIL))
    print(f"（临时库留在 {_TMP}，可删）")
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
