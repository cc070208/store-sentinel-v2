"""
进阶功能自检：追问 / 角色 / 飞书回传 / 复盘

用法：
    python test_extended.py

覆盖老师给的 5 个进阶方向里剩下的 3 个（02 追问、04 角色、05 回传）以及复盘闭环。
全部用临时库，不碰 data/sentinel.db。
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import date

_TMP = tempfile.mkdtemp(prefix="sentinel_ext_")
os.environ["SENTINEL_DB"] = os.path.join(_TMP, "ext.db")
os.environ.pop("SENTINEL_FEISHU_WEBHOOK", None)

import ask                       # noqa: E402
import feedback as fb            # noqa: E402
import notify                    # noqa: E402
import review                    # noqa: E402
import roles                     # noqa: E402
import sentinel_db as db         # noqa: E402
from agent_logic import (        # noqa: E402
    detect_anomalies, load_demo_sources, load_tables,
)

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f"  — {detail}" if detail and not cond else ""))


def main() -> int:
    print(f"临时库：{db.DB_PATH}\n" + "-" * 60)
    info = db.init_db()
    check("建库成功", info["ok"], str(info))

    # ---------- 准备一条真实异常 ----------
    tables, quality = load_tables(load_demo_sources())
    anomalies, snapshot = detect_anomalies(tables, "S01", date(2026, 11, 3), quality=quality)
    check("检出异常", len(anomalies) >= 1, f"{len(anomalies)} 条")
    a = anomalies[0]
    a["AI结果"] = {"归因": "产能不足", "置信度": 0.7,
                   "建议": ["核对排班饱和度", "优先消化积压批次"]}

    # ============ 01 追问上下文 ============
    ctx = ask.build_context(tables, a, snapshot, lookback=7)
    titles = [s["title"] for s in ctx["segments"]]
    check("上下文共 5 段", len(titles) == 5, str(titles))
    check("含事实段", any("事实" in t for t in titles))
    check("含基线段", any("基线" in t for t in titles))
    check("含规则段", any("规则" in t for t in titles))
    check("含同期关联", any("同期" in t for t in titles))
    check("含历史经验", any("经验" in t for t in titles))
    check("上下文携带字段清单", len(ctx["fields"]) >= 3, str(ctx["fields"]))
    check("上下文含当日值", f"{a['触发依据'][:6]}" in ctx["text"] or "当日值" in ctx["text"])

    # 规则段必须来自配置表，而不是前端文案
    rule_line = ctx["segments"][2]["lines"][0]
    check("规则段有规则编号", "R-0" in rule_line, rule_line)

    # ============ 02 护栏 ============
    check("空问题被拒", ask.precheck("", a) != "")
    check("预测类被拒", "预测" in ask.precheck("下周会不会好起来", a))
    check("跨店被拒", "门店" in ask.precheck("其他门店也这样吗", a))
    check("超长被拒", ask.precheck("查" * 300, a) != "")
    check("正常问题放行", ask.precheck("为什么这天投诉变多了", a) == "")

    # ============ 03 离线回答 ============
    r1 = ask.ask("为什么这天交付这么慢", ctx, a, llm_config=None, use_llm=False)
    check("离线也能回答", r1["answered"] and len(r1["answer"]) > 20, r1["answer"][:60])
    check("离线引擎标记正确", r1["engine"] == "offline", r1["engine"])
    check("回答里有规则依据", "基线" in r1["answer"] or "规则" in r1["answer"], r1["answer"][:80])

    r2 = ask.ask("我该怎么办", ctx, a, llm_config=None, use_llm=False)
    check("处置类问题给动作", "核对排班饱和度" in r2["answer"], r2["answer"][:80])

    r3 = ask.ask("下周会好转吗", ctx, a, llm_config=None, use_llm=False)
    check("预测问题走护栏分支", r3["engine"] == "guard" and not r3["answered"], r3["engine"])
    check("护栏回答写明原因", "预测" in r3["answer"], r3["answer"][:50])

    # 模拟模型不可用（配置缺失）→ 必须降级而不是抛错
    class _BadCfg:
        is_mock = False
        model = "x"

        def is_usable(self):
            return False

    r4 = ask.ask("为什么", ctx, a, llm_config=_BadCfg(), use_llm=True)
    check("模型不可用时降级", r4["engine"] == "offline" and r4["answered"], r4["engine"])

    # 追问落库
    db.log_ask(a["异常编号"], "为什么这天交付这么慢", r1["answer"],
               ctx["fields"], answered=True, model="offline", latency_ms=12)
    check("追问写入日志", db.ask_count(a["异常编号"]) == 1)
    check("追问历史可读", len(db.ask_history(a["异常编号"])) == 1)

    # ============ 04 角色 ============
    ids = ["S09-T05", "S01-T01"]
    check("补演示姓名", roles.seed_demo_names(ids) == 2)
    check("店长看人名", roles.display("S09-T05", "store_manager") in
          [roles.name_of("S09-T05")], roles.display("S09-T05", "store_manager"))
    check("区域经理看人名加工号",
          "S09-T05" in roles.display("S09-T05", "regional"), roles.display("S09-T05", "regional"))
    check("审计只看工号", roles.display("S09-T05", "auditor") == "S09-T05")
    check("审计不看全部门店名", roles.can_see_name("auditor") is False)
    check("店长不能切店", roles.scope_stores("store_manager", ["S01", "S09"], "S01") == ["S01"])
    check("区域经理可切店", len(roles.scope_stores("regional", ["S01", "S09"], "S01")) == 2)

    # 关键：审计角色走的代码路径**不能碰姓名**
    _orig = roles.name_of
    try:
        roles.name_of = lambda eid: (_ for _ in ()).throw(AssertionError("不该查姓名"))
        check("审计分支不查姓名表", roles.display("S09-T05", "auditor") == "S09-T05")
    except AssertionError as exc:
        check("审计分支不查姓名表", False, str(exc))
    finally:
        roles.name_of = _orig

    # ============ 05 飞书回传 ============
    check("未配置时判定不可用", notify.enabled() is False)
    prev = notify.push(a, "派给某人", "某人", dry_run=True)
    check("预览能生成文案", "【异常处置】" in prev["msg"] and "触发依据" in prev["msg"], prev["msg"][:50])
    skipped = notify.push(a, "派给某人", "某人")
    check("未配置时标记 skipped", skipped["status"] == "skipped", skipped["msg"][:40])
    check("跳过也留痕", any(p["status"] == "skipped" for p in db.push_history()))

    # 签名：同输入必须同输出（否则飞书会判 sign invalid）
    s1 = notify._sign("secret", "1700000000")
    s2 = notify._sign("secret", "1700000000")
    check("签名确定性", s1 == s2 and len(s1) > 20, s1[:12])
    check("签名随 timestamp 变化", notify._sign("secret", "1700000001") != s1)

    # 模拟成功 / 失败重试（替换网络层，不打真实飞书）
    calls = {"n": 0}
    _orig_post = notify._post

    def _ok_post(url, payload, timeout=8):
        calls["n"] += 1
        assert payload["msg_type"] == "text"
        return True, '{"code":0}'

    os.environ["SENTINEL_FEISHU_WEBHOOK"] = "https://open.feishu.cn/open-apis/bot/v2/hook/test"
    notify._post = _ok_post
    try:
        ok = notify.push(a, "派给某人", "某人")
        check("配置后推送成功", ok["ok"] and ok["status"] == "success", ok["msg"])
    finally:
        notify._post = _orig_post

    def _fail_post(url, payload, timeout=8):
        calls["n"] += 1
        return False, "HTTP 500: boom"

    notify._post = _fail_post
    try:
        bad = notify.push(a, "派给某人", "某人")
        check("失败时如实返回", bad["ok"] is False and bad["status"] == "failed", bad["msg"])
        check("失败写入日志", any(p["status"] == "failed" for p in db.push_history()))
    finally:
        notify._post = _orig_post
        os.environ.pop("SENTINEL_FEISHU_WEBHOOK", None)

    # ============ 06 复盘闭环 ============
    fb.submit_feedback(a["异常编号"], "建议补排班", "误报", "当天商场停电", "S01-T01",
                       rule_code="R-02")
    for i in range(5):
        fb.submit_feedback(f"ANM-20261103-S01-9{i}", "建议", "误报", f"理由{i}", "S01-T01",
                           rule_code="R-04")
    tips = fb.threshold_suggestions()
    check("误报率高时给出建议", len(tips) >= 1, str(tips))
    check("建议里有具体动作", tips and len(tips[0]["建议"]) > 10)

    st = review.disposition_stats(days=30)
    check("复盘统计可读", isinstance(st, dict) and "触达" in st)

    ap = review.submit_threshold_change("R-04", "增量门槛 +3 → +4", "S01-T01", "近四周误报 40%")
    check("提交阈值审批", ap["ok"], ap["msg"])
    check("版本号递增", ap["version"].startswith("v2."), ap["version"])
    check("审批列表可读", not review.approval_list().empty)

    rep = review.weekly_report(days=30)
    check("周报打包完整", all(k in rep for k in
                          ("处置", "反馈汇总", "阈值建议", "待审经验", "推送记录")))

    print("-" * 60)
    print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：" + "、".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
